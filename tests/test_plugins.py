"""Testy systemu dynamicznych wtyczek CI (`mutating/` -> `validating/`) oraz auto-tagowania dashboardów."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import yaml

from grafana_normalizer.cli import main as cli_main
from grafana_normalizer.models import IssueSeverity
from grafana_normalizer.plugins.loader import DEFAULT_PLUGINS_DIR
from grafana_normalizer.reconciler import reconcile_data_directory


def _git(repo: Path, *args: str) -> None:
    """Pomocnicza funkcja do uruchamiania poleceń git w katalogu repozytorium testowego."""
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_git_repo(repo: Path) -> None:
    """Inicjalizuje lokalne repozytorium Git z konfiguracją testowego autora."""
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")


def test_builtin_dashboard_folder_tags_applications_and_infrastructure(tmp_path: Path) -> None:
    """
    Sprawdza wbudowaną wtyczkę `01_dashboard_folder_tags.py`:
    - `Applications/<App>` oraz opcjonalnie `<env> Applications/<App>` / `<env> - Applications/<App>` -> `app` + slug aplikacji.
    - `Infrastructure/<Cloud>` oraz opcjonalnie `<env> Infrastructure/<Cloud>` / `<env> - Infrastructure/<Cloud>` -> `infra` + slug podfolderu.
    - Zachowanie własnych tagów autora, brak duplikatów (case-insensitive) oraz 100% idempotentność.
    """
    data_dir = tmp_path / "grafana"

    cases = [
        (
            data_dir / "Applications" / "Backend",
            {"title": "Orders API", "schemaVersion": 39, "panels": [], "tags": ["slo"]},
            "d-orders-api.yaml",
            ["slo", "app", "backend"],
        ),
        (
            data_dir / "Applications",
            {"title": "Root Apps", "schemaVersion": 39, "panels": []},
            "d-root-apps.yaml",
            ["app"],
        ),
        (
            data_dir / "Infrastructure" / "GCP",
            {"title": "GKE Nodes", "schemaVersion": 39, "panels": [], "tags": ["GCP"]},
            "d-gke-nodes.yaml",
            ["GCP", "infra"],
        ),
        (
            data_dir / "PRD Applications" / "Frontend",
            {"title": "Web Vitals", "schemaVersion": 39, "panels": [], "tags": ["custom-ux"]},
            "d-web-vitals.yaml",
            ["custom-ux", "app", "frontend"],
        ),
        (
            data_dir / "DEV - Applications" / "Payment API",
            {"title": "Checkout", "schemaVersion": 39, "panels": []},
            "d-checkout.yaml",
            ["app", "payment-api"],
        ),
        (
            data_dir / "PRD Applications",
            {"title": "All Apps", "schemaVersion": 39, "panels": []},
            "d-all-apps.yaml",
            ["app"],
        ),
        (
            data_dir / "PRD Infrastructure" / "Azure",
            {"title": "Azure VMs", "schemaVersion": 39, "panels": [], "tags": ["finops", "Azure"]},
            "d-azure-vms.yaml",
            ["finops", "Azure", "infra"],
        ),
        (
            data_dir / "TECH - Infrastructure" / "AWS" / "Networking",
            {"title": "VPC Flow", "schemaVersion": 39, "panels": []},
            "d-vpc-flow.yaml",
            ["infra", "aws"],
        ),
        (
            data_dir / "Sandbox" / "Experiments",
            {"title": "Playground", "schemaVersion": 39, "panels": [], "tags": ["lab"]},
            "d-playground.yaml",
            ["lab"],
        ),
    ]

    for folder, payload, _expected_name, _expected_tags in cases:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "raw.json").write_text(json.dumps(payload), encoding="utf-8")

    # AlertRule w PRD Applications/Frontend nie może dostać spec.tags z taggera dashboardów
    alert_raw = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-alert", "uid": "raw-alert"},
        "spec": {
            "title": "Frontend Errors",
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    (data_dir / "PRD Applications" / "Frontend" / "raw-alert.yaml").write_text(
        yaml.safe_dump(alert_raw), encoding="utf-8"
    )

    res1 = reconcile_data_directory(data_dir)
    assert not res1.has_errors

    for folder, _payload, expected_name, expected_tags in cases:
        manifest = yaml.safe_load((folder / expected_name).read_text(encoding="utf-8"))
        assert manifest["spec"]["tags"] == expected_tags

    alert_manifest = yaml.safe_load(
        (data_dir / "PRD Applications" / "Frontend" / "a-frontend-errors.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert "tags" not in alert_manifest["spec"]

    # Drugie uruchomienie musi być w 100% idempotentne (zero zapisów)
    res2 = reconcile_data_directory(data_dir)
    assert not res2.has_errors
    assert res2.written_files == []


def test_mutating_plugins_run_in_alphabetical_order_and_ignore_underscore_files(
    tmp_path: Path,
) -> None:
    """Sprawdza alfabetyczną kolejność ładowania wtyczek w `mutating/` oraz pomijanie plików `_*.py`."""
    plugins_dir = tmp_path / "plugins"
    mutating_dir = plugins_dir / "mutating"
    mutating_dir.mkdir(parents=True)

    (mutating_dir / "02_second.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    manifest['spec'].setdefault('tags', []).append('step-2')\n",
        encoding="utf-8",
    )
    (mutating_dir / "01_first.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    manifest['spec'].setdefault('tags', []).append('step-1')\n",
        encoding="utf-8",
    )
    (mutating_dir / "_disabled.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    manifest['spec'].setdefault('tags', []).append('should-not-run')\n",
        encoding="utf-8",
    )
    (mutating_dir / "__init__.py").write_text("", encoding="utf-8")

    data_dir = tmp_path / "grafana"
    folder = data_dir / "PRD Applications" / "Frontend"
    folder.mkdir(parents=True)
    (folder / "dash.json").write_text(
        json.dumps({"title": "Order Test", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    res = reconcile_data_directory(data_dir, plugins_dir=plugins_dir)
    assert not res.has_errors

    manifest = yaml.safe_load((folder / "d-order-test.yaml").read_text(encoding="utf-8"))
    assert manifest["spec"]["tags"] == ["step-1", "step-2"]


def test_validating_plugins_alphabetical_and_delta_only_on_pr(tmp_path: Path) -> None:
    """
    Sprawdza kluczową gwarancję pipeline'u PR:
    1. Wtyczki z `validating/` uruchamiają się alfabetycznie (z pominięciem `_*.py`).
    2. Walidowane są WYŁĄCZNIE zasoby dodane lub zmodyfikowane w PR (CREATE / UPDATE z git diff) —
       stare, nietknięte pliki w repozytorium nie blokują PR, podobnie jak zasoby usuwane (DESTROY).
    3. Błąd (ERROR) w nowym/zmienionym zasobie zwraca kod wyjścia 1 i trafia do raportu Markdown.
    """
    repo = tmp_path / "repo"
    data_dir = repo / "grafana"
    app_dir = data_dir / "PRD Applications" / "Frontend"
    app_dir.mkdir(parents=True)
    _init_git_repo(repo)

    # KROK 1: Commitujemy stary alert BEZ `labels.severity` (przed wprowadzeniem nowej reguły walidacji)
    old_alert = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-legacy-alert", "uid": "raw-legacy-alert"},
        "spec": {
            "title": "Legacy Alert",
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    (app_dir / "legacy.yaml").write_text(yaml.safe_dump(old_alert), encoding="utf-8")
    reconcile_data_directory(data_dir)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit with legacy alert")

    # KROK 2: Tworzymy katalog wtyczek (mutating: tagger + validating: 01_warn + 02_error + _ignored)
    plugins_dir = tmp_path / "plugins"
    mutating_dir = plugins_dir / "mutating"
    validating_dir = plugins_dir / "validating"
    mutating_dir.mkdir(parents=True)
    validating_dir.mkdir(parents=True)

    (mutating_dir / "01_tagger.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    if ctx.kind == 'Dashboard':\n"
        "        manifest['spec']['tags'] = ['app', 'frontend']\n",
        encoding="utf-8",
    )
    (validating_dir / "01_warn_summary.py").write_text(
        "def validate(manifest, ctx):\n"
        "    if ctx.kind == 'AlertRule' and not manifest.get('spec', {}).get('annotations', {}).get('summary'):\n"
        "        return [ctx.warning('W1: missing summary')]\n"
        "    return []\n",
        encoding="utf-8",
    )
    (validating_dir / "02_require_severity.py").write_text(
        "def validate(manifest, ctx):\n"
        "    if ctx.kind == 'AlertRule' and not manifest.get('spec', {}).get('labels', {}).get('severity'):\n"
        "        return [ctx.error('E2: missing severity label')]\n"
        "    return []\n",
        encoding="utf-8",
    )
    (validating_dir / "_ignored_validator.py").write_text(
        "def validate(manifest, ctx):\n"
        "    return [ctx.error('IGNORED_SHOULD_NOT_APPEAR')]\n",
        encoding="utf-8",
    )

    # KROK 3: W PR dodajemy TYLKO nowy poprawny Dashboard (nie ruszamy starego Legacy Alert!)
    (app_dir / "new-dash.json").write_text(
        json.dumps({"title": "Frontend Overview", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )
    summary_ok = tmp_path / "plan_ok.md"
    exit_code_ok = cli_main(
        [
            "plan",
            "--repo-root",
            str(repo),
            "--data-dir",
            "grafana",
            "--base-ref",
            "HEAD",
            "--plugins-dir",
            str(plugins_dir),
            "--skip-gcx",
            "--summary-file",
            str(summary_ok),
        ]
    )
    assert exit_code_ok == 0
    dash_manifest = yaml.safe_load((app_dir / "d-frontend-overview.yaml").read_text(encoding="utf-8"))
    assert dash_manifest["spec"]["tags"] == ["app", "frontend"]
    assert "E2: missing severity label" not in summary_ok.read_text(encoding="utf-8")
    assert "IGNORED_SHOULD_NOT_APPEAR" not in summary_ok.read_text(encoding="utf-8")

    # KROK 4: Teraz w PR dodajemy nowy AlertRule bez summary i bez severity -> walidatory 01 i 02 muszą go złapać!
    new_bad_alert = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-bad-alert", "uid": "raw-bad-alert"},
        "spec": {
            "title": "Broken New Alert",
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    (app_dir / "new-bad-alert.yaml").write_text(yaml.safe_dump(new_bad_alert), encoding="utf-8")
    summary_fail = tmp_path / "plan_fail.md"
    exit_code_fail = cli_main(
        [
            "plan",
            "--repo-root",
            str(repo),
            "--data-dir",
            "grafana",
            "--base-ref",
            "HEAD",
            "--plugins-dir",
            str(plugins_dir),
            "--skip-gcx",
            "--summary-file",
            str(summary_fail),
        ]
    )
    assert exit_code_fail == 1
    fail_text = summary_fail.read_text(encoding="utf-8")
    assert "W1: missing summary" in fail_text
    assert "E2: missing severity label" in fail_text
    # Weryfikacja alfabetycznej kolejności wykonania: 01_warn_summary przed 02_require_severity
    assert fail_text.index("W1: missing summary") < fail_text.index("E2: missing severity label")

    # KROK 5: Usuwamy błędny nowy alert oraz stary Legacy Alert (akcja DESTROY nie jest blokowana przez walidatory)
    (app_dir / "a-broken-new-alert.yaml").unlink()
    (app_dir / "a-legacy-alert.yaml").unlink()
    summary_destroy = tmp_path / "plan_destroy.md"
    exit_code_destroy = cli_main(
        [
            "plan",
            "--repo-root",
            str(repo),
            "--data-dir",
            "grafana",
            "--base-ref",
            "HEAD",
            "--plugins-dir",
            str(plugins_dir),
            "--skip-gcx",
            "--summary-file",
            str(summary_destroy),
        ]
    )
    assert exit_code_destroy == 0
    assert "E2: missing severity label" not in summary_destroy.read_text(encoding="utf-8")


def test_faulty_plugins_report_validation_errors_without_crashing(tmp_path: Path) -> None:
    """Sprawdza bezpieczną obsługę błędnych wtyczek (brak funkcji lub wyjątek runtime) bez awarii silnika."""
    repo = tmp_path / "repo"
    data_dir = repo / "grafana"
    folder = data_dir / "PRD Applications" / "Frontend"
    folder.mkdir(parents=True)
    _init_git_repo(repo)
    (data_dir / ".gitkeep").write_text("", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Empty init")

    raw_dash = folder / "dash.json"
    raw_dash.write_text(
        json.dumps({"title": "Fault Test", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    # 1. Mutator bez funkcji `mutate` oraz mutator rzucający wyjątek
    plugins_dir = tmp_path / "bad_plugins"
    (plugins_dir / "mutating").mkdir(parents=True)
    (plugins_dir / "validating").mkdir(parents=True)

    (plugins_dir / "mutating" / "01_missing_fn.py").write_text("X = 1\n", encoding="utf-8")
    (plugins_dir / "mutating" / "02_boom.py").write_text(
        "def mutate(manifest, ctx):\n    raise RuntimeError('mutator exploded')\n",
        encoding="utf-8",
    )
    (plugins_dir / "validating" / "01_missing_validate.py").write_text("Y = 2\n", encoding="utf-8")

    res = reconcile_data_directory(data_dir, plugins_dir=plugins_dir)
    assert res.has_errors
    assert any("must define a callable 'mutate(manifest, ctx)'" in i.message for i in res.issues)
    assert any("Mutating plugin '02_boom.py' failed: mutator exploded" in i.message for i in res.issues)
    # Surowy plik użytkownika nie może zostać skasowany, gdy wystąpił błąd mutatora
    assert raw_dash.exists()

    # 2. Flaga --no-plugins wyłącza wszystkie wtyczki (nawet uszkodzone)
    exit_no_plugins = cli_main(
        [
            "plan",
            "--repo-root",
            str(repo),
            "--data-dir",
            "grafana",
            "--base-ref",
            "HEAD",
            "--plugins-dir",
            str(plugins_dir),
            "--no-plugins",
            "--skip-gcx",
        ]
    )
    assert exit_no_plugins == 0
    canon = yaml.safe_load((folder / "d-fault-test.yaml").read_text(encoding="utf-8"))
    assert "tags" not in canon["spec"]

    # 3. Błąd w wtyczce walidującej (brak `validate` lub wyjątek) zwraca kod 1
    (plugins_dir / "mutating" / "01_missing_fn.py").unlink()
    (plugins_dir / "mutating" / "02_boom.py").unlink()
    (plugins_dir / "validating" / "02_crash.py").write_text(
        "def validate(manifest, ctx):\n    raise ValueError('validator crashed')\n",
        encoding="utf-8",
    )
    summary_err = tmp_path / "plan_err.md"
    exit_val_err = cli_main(
        [
            "plan",
            "--repo-root",
            str(repo),
            "--data-dir",
            "grafana",
            "--base-ref",
            "HEAD",
            "--plugins-dir",
            str(plugins_dir),
            "--skip-gcx",
            "--summary-file",
            str(summary_err),
        ]
    )
    assert exit_val_err == 1
    err_md = summary_err.read_text(encoding="utf-8")
    assert "must define a callable 'validate(manifest, ctx)'" in err_md
    assert "Validating plugin '02_crash.py' failed: validator crashed" in err_md
    assert all(issue.severity == IssueSeverity.ERROR for issue in res.issues)


def test_skip_diff_offline_on_plain_folder_outside_git(tmp_path: Path) -> None:
    """
    Sprawdza tryb `--skip-diff --skip-gcx` na luźnym katalogu całkowicie poza repozytorium Git:
    - Nie wywołuje żadnego procesu `git` ani `gcx` (w pełni offline).
    - Normalizuje wszystkie zasoby, uruchamia wtyczki `mutating` i `validating` dla 100% plików w ścieżce.
    - Ignoruje ukryte katalogi wewnątrz folderu (np. `.venv`, `.vscode`).
    """
    loose_dir = tmp_path / "loose_grafana_export"
    app_dir = loose_dir / "PRD Applications" / "Frontend"
    app_dir.mkdir(parents=True)
    hidden_dir = loose_dir / ".vscode"
    hidden_dir.mkdir()
    (hidden_dir / "settings.json").write_text('{"editor.tabSize": 2}', encoding="utf-8")

    (app_dir / "raw-dash.json").write_text(
        json.dumps({"title": "Loose Dashboard", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )
    bad_alert = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-alert", "uid": "raw-alert"},
        "spec": {
            "title": "Loose Alert",
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    (app_dir / "raw-alert.yaml").write_text(yaml.safe_dump(bad_alert), encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "mutating").mkdir(parents=True)
    (plugins_dir / "validating").mkdir(parents=True)
    (plugins_dir / "mutating" / "01_tags.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    if ctx.kind == 'Dashboard':\n"
        "        manifest['spec']['tags'] = ['app', 'frontend']\n",
        encoding="utf-8",
    )
    (plugins_dir / "validating" / "01_severity.py").write_text(
        "def validate(manifest, ctx):\n"
        "    if ctx.kind == 'AlertRule' and not manifest.get('spec', {}).get('labels', {}).get('severity'):\n"
        "        return [ctx.error('Missing severity label')]\n"
        "    return []\n",
        encoding="utf-8",
    )

    summary_fail = tmp_path / "loose_fail.md"
    with patch("subprocess.run", side_effect=AssertionError("Neither git nor gcx should be spawned")):
        exit_fail = cli_main(
            [
                "plan",
                "--data-dir",
                str(loose_dir),
                "--plugins-dir",
                str(plugins_dir),
                "--skip-diff",
                "--skip-gcx",
                "--summary-file",
                str(summary_fail),
            ]
        )

    assert exit_fail == 1
    assert "Missing severity label" in summary_fail.read_text(encoding="utf-8")
    # Dashboard został znormalizowany i otagowany, folder.yaml powstał, a .vscode nie zostało ruszone
    dash = yaml.safe_load((app_dir / "d-loose-dashboard.yaml").read_text(encoding="utf-8"))
    assert dash["spec"]["tags"] == ["app", "frontend"]
    assert (app_dir / "folder.yaml").exists()
    assert (hidden_dir / "settings.json").exists()

    # Poprawiamy alert o brakującą etykietę `severity` i ponawiamy pełną walidację offline
    alert_file = app_dir / "a-loose-alert.yaml"
    alert_doc = yaml.safe_load(alert_file.read_text(encoding="utf-8"))
    alert_doc["spec"]["labels"] = {"severity": "warning"}
    alert_file.write_text(yaml.safe_dump(alert_doc), encoding="utf-8")

    with patch("subprocess.run", side_effect=AssertionError("Neither git nor gcx should be spawned")):
        exit_ok = cli_main(
            [
                "plan",
                "--data-dir",
                str(loose_dir),
                "--plugins-dir",
                str(plugins_dir),
                "--skip-diff",
                "--skip-gcx",
            ]
        )

    assert exit_ok == 0


def test_strip_alert_panel_links_plugin_inactive_by_default_and_works_when_enabled(
    tmp_path: Path,
) -> None:
    """
    Sprawdza dołączony szablon `_02_strip_alert_panel_links.py`:
    - Domyślnie (z prefiksem `_`) nie jest uruchamiany i pozostawia `panelRef` / `__dashboardUid__`.
    - Po aktywacji (`02_strip_alert_panel_links.py`) usuwa `spec.panelRef` oraz
      `__dashboardUid__` / `__panelId__`, czyszcząc puste `annotations` i zachowując pozostałe.
    """
    data_dir = tmp_path / "grafana"
    folder = data_dir / "PRD Applications" / "Frontend"
    folder.mkdir(parents=True)

    # Przypadek A: v1beta1 AlertRule z `panelRef` i wyłącznie adnotacjami linku do panelu
    alert_only_link = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-alert-a", "uid": "raw-alert-a"},
        "spec": {
            "title": "Panel Linked Only",
            "panelRef": {"dashboardUID": "old-dash-uid", "panelID": 7},
            "annotations": {
                "__dashboardUid__": "old-dash-uid",
                "__panelId__": "7",
            },
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    # Przypadek B: AlertRule z linkiem do panelu oraz własną adnotacją `summary`
    alert_with_summary = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-alert-b", "uid": "raw-alert-b"},
        "spec": {
            "title": "Panel Linked With Summary",
            "annotations": {
                "__dashboardUid__": "old-dash-uid",
                "__panelId__": "12",
                "summary": "High CPU",
            },
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    (folder / "raw-a.yaml").write_text(yaml.safe_dump(alert_only_link), encoding="utf-8")
    (folder / "raw-b.yaml").write_text(yaml.safe_dump(alert_with_summary), encoding="utf-8")
    (folder / "dash.json").write_text(
        json.dumps({"title": "Sample Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    # 1. Domyślny katalog wtyczek: `_02_strip_alert_panel_links.py` musi zostać pominięty
    res_default = reconcile_data_directory(data_dir)
    assert not res_default.has_errors

    doc_a_before = yaml.safe_load((folder / "a-panel-linked-only.yaml").read_text(encoding="utf-8"))
    assert doc_a_before["spec"]["panelRef"] == {"dashboardUID": "old-dash-uid", "panelID": 7}
    assert doc_a_before["spec"]["annotations"]["__dashboardUid__"] == "old-dash-uid"

    doc_b_before = yaml.safe_load(
        (folder / "a-panel-linked-with-summary.yaml").read_text(encoding="utf-8")
    )
    assert doc_b_before["spec"]["annotations"]["__panelId__"] == "12"

    # 2. Aktywacja wtyczki (usunięcie `_` z początku nazwy) w tymczasowym katalogu wtyczek
    plugins_dir = tmp_path / "plugins"
    mutating_dir = plugins_dir / "mutating"
    mutating_dir.mkdir(parents=True)
    src_plugin = DEFAULT_PLUGINS_DIR / "default" / "mutating" / "_02_strip_alert_panel_links.py"
    assert src_plugin.is_file()
    shutil.copy2(src_plugin, mutating_dir / "02_strip_alert_panel_links.py")

    res_enabled = reconcile_data_directory(data_dir, plugins_dir=plugins_dir)
    assert not res_enabled.has_errors

    doc_a_after = yaml.safe_load((folder / "a-panel-linked-only.yaml").read_text(encoding="utf-8"))
    assert "panelRef" not in doc_a_after["spec"]
    assert "annotations" not in doc_a_after["spec"]

    doc_b_after = yaml.safe_load(
        (folder / "a-panel-linked-with-summary.yaml").read_text(encoding="utf-8")
    )
    assert "panelRef" not in doc_b_after["spec"]
    assert doc_b_after["spec"]["annotations"] == {"summary": "High CPU"}

    # Dashboard nie został w żaden sposób naruszony
    dash_after = yaml.safe_load((folder / "d-sample-dash.yaml").read_text(encoding="utf-8"))
    assert dash_after["kind"] == "Dashboard"

    # Idempotentność po aktywacji
    res_repeat = reconcile_data_directory(data_dir, plugins_dir=plugins_dir)
    assert not res_repeat.has_errors
    assert res_repeat.written_files == []


def test_folder_supported_in_mutating_and_validating_plugins(tmp_path: Path) -> None:
    """Sprawdza, że manifesty `Folder` (`folder.yaml`) przechodzą zarówno przez `mutating/`, jak i `validating/`."""
    data_dir = tmp_path / "grafana"
    app_dir = data_dir / "Applications" / "Checkout"
    app_dir.mkdir(parents=True)
    (app_dir / "dash.json").write_text(
        json.dumps({"title": "Checkout Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "mutating").mkdir(parents=True)
    (plugins_dir / "validating").mkdir(parents=True)

    (plugins_dir / "mutating" / "01_folder_desc.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    if ctx.kind == 'Folder':\n"
        "        manifest['spec']['description'] = f'Managed: {ctx.canonical_folder}'\n",
        encoding="utf-8",
    )
    (plugins_dir / "validating" / "01_require_app_folder_owner.py").write_text(
        "def validate(manifest, ctx):\n"
        "    if ctx.kind == 'Folder' and len(ctx.folder_segments) == 2:\n"
        "        if not manifest.get('metadata', {}).get('ownerReferences'):\n"
        "            return [ctx.warning('Subfolder has no folder_owner.yaml defined')]\n"
        "    return []\n",
        encoding="utf-8",
    )

    summary_file = tmp_path / "plan.md"
    exit_code = cli_main(
        [
            "plan",
            "--data-dir",
            str(data_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(summary_file),
        ]
    )

    assert exit_code == 0
    folder_doc = yaml.safe_load((app_dir / "folder.yaml").read_text(encoding="utf-8"))
    assert folder_doc["spec"]["description"] == "Managed: Applications/Checkout"
    assert "Subfolder has no folder_owner.yaml defined" in summary_file.read_text(encoding="utf-8")


def test_layered_plugins_inherit_override_interleave_disable_and_ctx_env(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """
    Sprawdza wszystkie mechanizmy warstwowych wtyczek (`default/` + `<env>/`):
    1. Dziedziczenie z `default/` + przekazywanie `ctx.env` (nawet gdy katalog `<env>/` nie istnieje, np. `dev`).
    2. Przeplatanie alfabetyczne między warstwami (`01_base` z default -> `05_prd` z prd -> `10_tail` z default).
    3. Nadpisanie pliku o tej samej nazwie (`10_quality.py`: WARNING w `default/` -> ERROR w `prd/`).
    4. Wyłączenie odziedziczonej wtyczki 1-linijkowym `DISABLED = True` (w `tech/validating/10_quality.py`).
    5. Automatyczny odczyt środowiska ze zmiennej `GRAFANA_ENV` przy braku flagi `--env`.
    """
    plugins_dir = tmp_path / "plugins"
    for rel in (
        "default/mutating",
        "default/validating",
        "prd/mutating",
        "prd/validating",
        "tech/validating",
    ):
        (plugins_dir / rel).mkdir(parents=True)

    # Warstwa default: 2 mutatory (01 i 10) + 1 walidator (10 -> WARNING)
    (plugins_dir / "default" / "mutating" / "01_base.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    if ctx.kind == 'Dashboard':\n"
        "        manifest['spec'].setdefault('tags', []).append(f'01-base:{ctx.env}')\n",
        encoding="utf-8",
    )
    (plugins_dir / "default" / "mutating" / "10_tail.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    if ctx.kind == 'Dashboard':\n"
        "        manifest['spec'].setdefault('tags', []).append('10-tail')\n",
        encoding="utf-8",
    )
    (plugins_dir / "default" / "validating" / "10_quality.py").write_text(
        "def validate(manifest, ctx):\n"
        "    if ctx.kind == 'Dashboard':\n"
        "        return [ctx.warning(f'DEFAULT_WARN:{ctx.env}')]\n"
        "    return []\n",
        encoding="utf-8",
    )

    # Nakładka PRD: mutator 05 wpleciony pomiędzy 01 a 10 + nadpisanie 10_quality.py (ERROR!)
    (plugins_dir / "prd" / "mutating" / "05_prd_middle.py").write_text(
        "def mutate(manifest, ctx):\n"
        "    if ctx.kind == 'Dashboard':\n"
        "        manifest['spec'].setdefault('tags', []).append('05-prd')\n",
        encoding="utf-8",
    )
    (plugins_dir / "prd" / "validating" / "10_quality.py").write_text(
        "def validate(manifest, ctx):\n"
        "    if ctx.kind == 'Dashboard':\n"
        "        return [ctx.error(f'PRD_STRICT_ERROR:{ctx.env}')]\n"
        "    return []\n",
        encoding="utf-8",
    )

    # Nakładka TECH: 1-linijkowe wyłączenie domyślnego 10_quality.py bez definiowania funkcji `validate`
    (plugins_dir / "tech" / "validating" / "10_quality.py").write_text(
        "DISABLED = True\n",
        encoding="utf-8",
    )

    def _prepare_data(subdir: str) -> Path:
        root = tmp_path / subdir
        app_dir = root / "Applications" / "Frontend"
        app_dir.mkdir(parents=True)
        (app_dir / "raw.json").write_text(
            json.dumps({"title": "Env Test", "schemaVersion": 39, "panels": []}),
            encoding="utf-8",
        )
        return root

    monkeypatch.delenv("GRAFANA_ENV", raising=False)

    # 1. --env dev (katalog plugins/dev/ nie istnieje -> działa czysty default z ctx.env == "dev")
    dev_dir = _prepare_data("data_dev")
    dev_summary = tmp_path / "dev.md"
    exit_dev = cli_main(
        [
            "plan",
            "--data-dir",
            str(dev_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "dev",
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(dev_summary),
        ]
    )
    assert exit_dev == 0
    dev_dash = yaml.safe_load(
        (dev_dir / "Applications" / "Frontend" / "d-env-test.yaml").read_text(encoding="utf-8")
    )
    assert dev_dash["spec"]["tags"] == ["01-base:dev", "10-tail"]
    dev_md = dev_summary.read_text(encoding="utf-8")
    assert "DEFAULT_WARN:dev" in dev_md
    assert "PRD_STRICT_ERROR" not in dev_md

    # 2. --env prd (przeplatanie 01 -> 05 -> 10 oraz nadpisanie 10_quality.py -> ERROR, kod wyjścia 1)
    prd_dir = _prepare_data("data_prd")
    prd_summary = tmp_path / "prd.md"
    exit_prd = cli_main(
        [
            "plan",
            "--data-dir",
            str(prd_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "PRD",
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(prd_summary),
        ]
    )
    assert exit_prd == 1
    prd_dash = yaml.safe_load(
        (prd_dir / "Applications" / "Frontend" / "d-env-test.yaml").read_text(encoding="utf-8")
    )
    assert prd_dash["spec"]["tags"] == ["01-base:prd", "05-prd", "10-tail"]
    prd_md = prd_summary.read_text(encoding="utf-8")
    assert "PRD_STRICT_ERROR:prd" in prd_md
    assert "DEFAULT_WARN" not in prd_md

    # 3. --env tech (DISABLED = True wyłącza 10_quality.py z default, zero ostrzeżeń i błędów)
    tech_dir = _prepare_data("data_tech")
    tech_summary = tmp_path / "tech.md"
    exit_tech = cli_main(
        [
            "plan",
            "--data-dir",
            str(tech_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "tech",
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(tech_summary),
        ]
    )
    assert exit_tech == 0
    tech_md = tech_summary.read_text(encoding="utf-8")
    assert "DEFAULT_WARN" not in tech_md
    assert "PRD_STRICT_ERROR" not in tech_md

    # 4. Fallback na zmienną środowiskową GRAFANA_ENV=prd bez flagi --env
    monkeypatch.setenv("GRAFANA_ENV", "prd")
    env_var_dir = _prepare_data("data_env_var")
    env_var_summary = tmp_path / "env_var.md"
    exit_env_var = cli_main(
        [
            "plan",
            "--data-dir",
            str(env_var_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(env_var_summary),
        ]
    )
    assert exit_env_var == 1
    assert "PRD_STRICT_ERROR:prd" in env_var_summary.read_text(encoding="utf-8")


def test_invalid_plugin_env_name_rejected(tmp_path: Path) -> None:
    """Sprawdza odrzucenie niebezpiecznych lub zastrzeżonych nazw środowisk w `--env`."""
    data_dir = tmp_path / "grafana"
    app_dir = data_dir / "Applications" / "Frontend"
    app_dir.mkdir(parents=True)
    (app_dir / "dash.json").write_text(
        json.dumps({"title": "Bad Env Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    for bad_env in ("../evil", "mutating", ".hidden"):
        summary_file = tmp_path / f"bad_{bad_env.replace('/', '_').replace('.', '_')}.md"
        exit_code = cli_main(
            [
                "plan",
                "--data-dir",
                str(data_dir),
                "--env",
                bad_env,
                "--skip-diff",
                "--skip-gcx",
                "--summary-file",
                str(summary_file),
            ]
        )
        assert exit_code == 1
        assert "Invalid plugin environment name" in summary_file.read_text(encoding="utf-8")
