"""Testy systemu dynamicznych wtyczek CI (`mutating/` -> `validating/`) oraz auto-tagowania dashboardów."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from grafana_normalizer import config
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


def test_builtin_alertrule_folder_labels_applications_and_infrastructure(tmp_path: Path) -> None:
    """
    Sprawdza wbudowaną wtyczkę `03_alertrule_folder_labels.py`:
    - `Applications/<App>` -> `domain: app`, `application: <slug>`
    - `Infrastructure/<Platform>` -> `domain: infra`, `platform: <slug>`
    - Zachowanie ręcznych wartości autora (`setdefault` — brak nadpisywania niepustych kluczy).
    - Brak wpływu na `RecordingRule`, `Dashboard` oraz foldery spoza `Applications`/`Infrastructure`.
    - 100% idempotentność kolejnego przebiegu.
    """
    data_dir = tmp_path / "grafana"

    def _make_alert(title: str, labels: dict[str, str] | None = None) -> dict[str, object]:
        spec: dict[str, object] = {
            "title": title,
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        }
        if labels is not None:
            spec["labels"] = labels
        return {
            "apiVersion": "rules.alerting.grafana.app/v1beta1",
            "kind": "AlertRule",
            "metadata": {"name": "raw-alert", "uid": "raw-alert"},
            "spec": spec,
        }

    cases: list[tuple[Path, dict[str, object], str, dict[str, str] | None]] = [
        (
            data_dir / "Applications" / "Backend",
            _make_alert("Orders Errors", {"severity": "critical"}),
            "a-orders-errors.yaml",
            {"severity": "critical", "domain": "app", "application": "backend"},
        ),
        (
            data_dir / "Applications",
            _make_alert("Root App Alert"),
            "a-root-app-alert.yaml",
            {"domain": "app"},
        ),
        (
            data_dir / "Infrastructure" / "Azure",
            _make_alert("VM Disk Full"),
            "a-vm-disk-full.yaml",
            {"domain": "infra", "platform": "azure"},
        ),
        (
            data_dir / "PRD - Infrastructure" / "AWS" / "Networking",
            _make_alert("NAT Gateway Drop", {"team": "netops"}),
            "a-nat-gateway-drop.yaml",
            {"team": "netops", "domain": "infra", "platform": "aws"},
        ),
        (
            data_dir / "Infrastructure" / "Azure",
            _make_alert(
                "Custom Override Alert",
                {"domain": "shared", "platform": "multi-cloud", "severity": "warning"},
            ),
            "a-custom-override-alert.yaml",
            {"domain": "shared", "platform": "multi-cloud", "severity": "warning"},
        ),
        (
            data_dir / "Sandbox" / "Experiments",
            _make_alert("Lab Alert"),
            "a-lab-alert.yaml",
            None,
        ),
    ]

    for idx, (folder, payload, _expected_name, _expected_labels) in enumerate(cases):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"raw-{idx}.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")

    # RecordingRule w Applications/Backend nie powinno dostać labeli z wtyczki AlertRule
    rec_raw = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "RecordingRule",
        "metadata": {"name": "raw-rec", "uid": "raw-rec"},
        "spec": {
            "title": "orders_req_rate",
            "metric": "orders_req_rate",
            "targetDatasourceUID": "prom-1",
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "rate(http[5m])"}}},
        },
    }
    (data_dir / "Applications" / "Backend" / "raw-rec.yaml").write_text(
        yaml.safe_dump(rec_raw), encoding="utf-8"
    )

    res1 = reconcile_data_directory(data_dir)
    assert not res1.has_errors

    for folder, _payload, expected_name, expected_labels in cases:
        manifest = yaml.safe_load((folder / expected_name).read_text(encoding="utf-8"))
        if expected_labels is None:
            assert "labels" not in manifest["spec"]
        else:
            assert manifest["spec"]["labels"] == expected_labels

    rec_manifest = yaml.safe_load(
        (data_dir / "Applications" / "Backend" / "r-orders-req-rate.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert "labels" not in rec_manifest["spec"]

    # Idempotentność w drugim przebiegu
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
    Sprawdza wbudowaną wtyczkę `02_strip_alert_panel_links.py`:
    - W wersji z prefiksem `_` nie jest uruchamiana i pozostawia `panelRef` / `__dashboardUid__`.
    - Po aktywacji (`02_strip_alert_panel_links.py`) usuwa niezarządzane `spec.panelRef` oraz
      `__dashboardUid__` / `__panelId__` (i osierocone `__panelId__`), czyszcząc puste `annotations`
      i zachowując pozostałe.
    - Zachowuje powiązania wskazujące na zarządzane dashboardy z repozytorium (`d-<20 hex>`).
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
    # Przypadek C: zarządzany dashboard `d-<20 hex>` — referencje muszą zostać zachowane
    managed_dash_uid = "d-0123456789abcdef0123"
    alert_managed_link = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-alert-c", "uid": "raw-alert-c"},
        "spec": {
            "title": "Panel Linked Managed",
            "panelRef": {"dashboardUID": managed_dash_uid, "panelID": 5},
            "annotations": {
                "__dashboardUid__": managed_dash_uid,
                "__panelId__": "5",
                "summary": "Managed link",
            },
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    # Przypadek D: osierocone `__panelId__` bez `__dashboardUid__` — musi zostać usunięte
    alert_orphaned_panel = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-alert-d", "uid": "raw-alert-d"},
        "spec": {
            "title": "Orphaned Panel Only",
            "annotations": {
                "__panelId__": "9",
            },
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    (folder / "raw-a.yaml").write_text(yaml.safe_dump(alert_only_link), encoding="utf-8")
    (folder / "raw-b.yaml").write_text(yaml.safe_dump(alert_with_summary), encoding="utf-8")
    (folder / "raw-c.yaml").write_text(yaml.safe_dump(alert_managed_link), encoding="utf-8")
    (folder / "raw-d.yaml").write_text(yaml.safe_dump(alert_orphaned_panel), encoding="utf-8")
    (folder / "dash.json").write_text(
        json.dumps({"title": "Sample Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    src_candidates = (
        DEFAULT_PLUGINS_DIR / "mutating" / "_02_strip_alert_panel_links.py",
        DEFAULT_PLUGINS_DIR / "mutating" / "02_strip_alert_panel_links.py",
    )
    src_plugin = next((p for p in src_candidates if p.is_file()), None)
    assert src_plugin is not None

    # 1. Wersja z prefiksem `_` musi zostać pominięta (niezależnie od lokalnego stanu pliku w repo)
    plugins_inactive = tmp_path / "plugins_inactive"
    (plugins_inactive / "mutating").mkdir(parents=True)
    shutil.copy2(src_plugin, plugins_inactive / "mutating" / "_02_strip_alert_panel_links.py")

    res_default = reconcile_data_directory(data_dir, plugins_dir=plugins_inactive)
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

    doc_c_after = yaml.safe_load(
        (folder / "a-panel-linked-managed.yaml").read_text(encoding="utf-8")
    )
    assert doc_c_after["spec"]["panelRef"] == {"dashboardUID": managed_dash_uid, "panelID": 5}
    assert doc_c_after["spec"]["annotations"] == {
        "__dashboardUid__": managed_dash_uid,
        "__panelId__": "5",
        "summary": "Managed link",
    }

    doc_d_after = yaml.safe_load(
        (folder / "a-orphaned-panel-only.yaml").read_text(encoding="utf-8")
    )
    assert "annotations" not in doc_d_after["spec"]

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


def test_declarative_plugin_filters_severity_and_global_folder_excludes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Sprawdza płaski, deklaratywny model wtyczek (`plugins/mutating/` i `plugins/validating/`):
    1. `KINDS`, `ENVS`, `EXCLUDE_ENVS`, `DISABLED = True` oraz fallback na zmienną `GRAFANA_ENV`.
    2. `INCLUDE_FOLDERS` i `EXCLUDE_FOLDERS` (prefiks od roota bez kolizji `Lab` vs `Lab2` oraz `**/Sandbox`).
    3. `SEVERITY = {"default": "warning", "prd": "error"}` z `ctx.issue(...)`.
    4. Globalne wykluczenie folderów `config.VALIDATING_EXCLUDE_FOLDERS`.
    """
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "mutating").mkdir(parents=True)
    (plugins_dir / "validating").mkdir(parents=True)

    # Mutator 01: tylko dla Dashboardów, wszędzie, dopisuje `base:<env>`
    (plugins_dir / "mutating" / "01_base_tag.py").write_text(
        "KINDS = ('Dashboard',)\n"
        "def mutate(manifest, ctx):\n"
        "    manifest['spec'].setdefault('tags', []).append(f'base:{ctx.env}')\n",
        encoding="utf-8",
    )
    # Mutator 05: wyłącznie na PRD, wyklucza `Infrastructure/Lab` (ale NIE `Infrastructure/Lab2`)
    (plugins_dir / "mutating" / "05_prd_only.py").write_text(
        "KINDS = ('Dashboard',)\n"
        "ENVS = ('prd',)\n"
        "EXCLUDE_FOLDERS = ('Infrastructure/Lab',)\n"
        "def mutate(manifest, ctx):\n"
        "    manifest['spec'].setdefault('tags', []).append('prd-tag')\n",
        encoding="utf-8",
    )
    # Mutator 09: wyłączony 1-linijkowo przez DISABLED = True (bez funkcji mutate)
    (plugins_dir / "mutating" / "09_disabled.py").write_text(
        "DISABLED = True\n",
        encoding="utf-8",
    )

    # Walidator 10: AlertRule, pomijany na `tech` oraz w `**/Sandbox`, SEVERITY: warning domyślnie, error na PRD
    (plugins_dir / "validating" / "10_runbook.py").write_text(
        "KINDS = ('AlertRule',)\n"
        "EXCLUDE_ENVS = ('tech',)\n"
        "EXCLUDE_FOLDERS = ('**/Sandbox',)\n"
        "SEVERITY = {'default': 'warning', 'prd': 'error'}\n"
        "def validate(manifest, ctx):\n"
        "    if not manifest.get('spec', {}).get('annotations', {}).get('runbook_url'):\n"
        "        return [ctx.issue(f'RUNBOOK_MISSING:{ctx.canonical_folder}')]\n"
        "    return []\n",
        encoding="utf-8",
    )
    # Walidator 20: wyłącznie w `Applications/*` (INCLUDE_FOLDERS), zawsze WARNING
    (plugins_dir / "validating" / "20_apps_only.py").write_text(
        "KINDS = ('Dashboard',)\n"
        "INCLUDE_FOLDERS = ('Applications',)\n"
        "SEVERITY = 'warning'\n"
        "def validate(manifest, ctx):\n"
        "    return [ctx.issue(f'APP_CHECK:{ctx.canonical_folder}')]\n",
        encoding="utf-8",
    )

    def _prepare_tree(name: str) -> Path:
        root = tmp_path / name
        for rel in (
            "Applications/Frontend",
            "Applications/Sandbox",
            "Infrastructure/Lab/Sub",
            "Infrastructure/Lab2",
        ):
            folder = root / rel
            folder.mkdir(parents=True)
            (folder / "dash.json").write_text(
                json.dumps({"title": f"Dash {folder.name}", "schemaVersion": 39, "panels": []}),
                encoding="utf-8",
            )
            alert = {
                "apiVersion": "rules.alerting.grafana.app/v1beta1",
                "kind": "AlertRule",
                "metadata": {"name": f"raw-{folder.name.lower()}", "uid": f"uid-{folder.name.lower()}"},
                "spec": {
                    "title": f"Alert {folder.name}",
                    "trigger": {"interval": "1m"},
                    "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
                },
            }
            (folder / "alert.yaml").write_text(yaml.safe_dump(alert), encoding="utf-8")
        return root

    monkeypatch.delenv("GRAFANA_ENV", raising=False)
    monkeypatch.setattr(config, "VALIDATING_EXCLUDE_FOLDERS", ())

    # 1. --env dev: 10_runbook daje tylko WARNING (exit 0), 05_prd_only nie uruchamia się, Sandbox wykluczony
    dev_dir = _prepare_tree("data_dev")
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
        (dev_dir / "Applications" / "Frontend" / "d-dash-frontend.yaml").read_text(encoding="utf-8")
    )
    assert dev_dash["spec"]["tags"] == ["base:dev"]
    dev_md = dev_summary.read_text(encoding="utf-8")
    assert "RUNBOOK_MISSING:Applications/Frontend" in dev_md
    assert "RUNBOOK_MISSING:Applications/Sandbox" not in dev_md
    assert "APP_CHECK:Applications/Frontend" in dev_md
    assert "APP_CHECK:Infrastructure/Lab2" not in dev_md

    # 2. --env PRD: 10_runbook daje ERROR (exit 1); 05_prd_only pomija Infrastructure/Lab/Sub, ale NIE Infrastructure/Lab2!
    prd_dir = _prepare_tree("data_prd")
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
    lab_sub_dash = yaml.safe_load(
        (prd_dir / "Infrastructure" / "Lab" / "Sub" / "d-dash-sub.yaml").read_text(encoding="utf-8")
    )
    lab2_dash = yaml.safe_load(
        (prd_dir / "Infrastructure" / "Lab2" / "d-dash-lab2.yaml").read_text(encoding="utf-8")
    )
    assert lab_sub_dash["spec"]["tags"] == ["base:prd"]
    assert lab2_dash["spec"]["tags"] == ["base:prd", "prd-tag"]
    prd_md = prd_summary.read_text(encoding="utf-8")
    assert "❌" in prd_md
    assert "RUNBOOK_MISSING:Applications/Frontend" in prd_md
    assert "RUNBOOK_MISSING:Applications/Sandbox" not in prd_md

    # 3. --env tech: EXCLUDE_ENVS=('tech',) całkowicie wyłącza 10_runbook
    tech_dir = _prepare_tree("data_tech")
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
    assert "RUNBOOK_MISSING" not in tech_summary.read_text(encoding="utf-8")

    # 4. Globalne config.VALIDATING_EXCLUDE_FOLDERS + GRAFANA_ENV=prd
    monkeypatch.setenv("GRAFANA_ENV", "prd")
    monkeypatch.setattr(config, "VALIDATING_EXCLUDE_FOLDERS", ("Applications", "Infrastructure"))
    global_dir = _prepare_tree("data_global_excl")
    global_summary = tmp_path / "global_excl.md"
    exit_global = cli_main(
        [
            "plan",
            "--data-dir",
            str(global_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(global_summary),
        ]
    )
    assert exit_global == 0
    global_md = global_summary.read_text(encoding="utf-8")
    assert "RUNBOOK_MISSING" not in global_md
    assert "APP_CHECK" not in global_md


def test_declarative_plugin_header_validation_errors(tmp_path: Path) -> None:
    """Sprawdza walidację błędów i literówek w nagłówkach deklaratywnych wtyczek."""
    plugins_dir = tmp_path / "bad_headers"
    (plugins_dir / "mutating").mkdir(parents=True)
    (plugins_dir / "validating").mkdir(parents=True)

    # Brak przecinka -> bare str zamiast krotki
    (plugins_dir / "mutating" / "01_bare_str.py").write_text(
        "KINDS = ('Dashboard')\n"
        "def mutate(manifest, ctx):\n"
        "    return manifest\n",
        encoding="utf-8",
    )
    # SEVERITY w mutating (dozwolone tylko w validating)
    (plugins_dir / "mutating" / "02_sev_in_mutator.py").write_text(
        "SEVERITY = 'warning'\n"
        "def mutate(manifest, ctx):\n"
        "    return manifest\n",
        encoding="utf-8",
    )
    # Literówka ENV zamiast ENVS + nie-bool DISABLED
    (plugins_dir / "validating" / "01_typo_and_disabled.py").write_text(
        "ENV = ('prd',)\n"
        "DISABLED = 'false'\n"
        "def validate(manifest, ctx):\n"
        "    return []\n",
        encoding="utf-8",
    )
    # Słownik SEVERITY bez wymaganego klucza 'default'
    (plugins_dir / "validating" / "02_missing_default_sev.py").write_text(
        "SEVERITY = {'prd': 'error'}\n"
        "def validate(manifest, ctx):\n"
        "    return []\n",
        encoding="utf-8",
    )

    summary_file = tmp_path / "plugins_err.md"
    exit_code = cli_main(
        [
            "plugins",
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "prd",
            "--summary-file",
            str(summary_file),
        ]
    )
    assert exit_code == 1
    report = summary_file.read_text(encoding="utf-8")
    assert "did you forget a trailing comma?" in report
    assert "only supported in validating plugins" in report
    assert "did you mean 'ENVS'?" in report
    assert "attribute 'DISABLED' must be a bool" in report
    assert "must include a 'default' key" in report


def test_cli_plugins_inspection_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Sprawdza nowy tryb CLI `grafana_normalizer plugins` (filtry --env, --folder, --kind, SEVERITY i powody pominięcia)."""
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "mutating").mkdir(parents=True)
    (plugins_dir / "validating").mkdir(parents=True)

    (plugins_dir / "mutating" / "01_dash_tags.py").write_text(
        "KINDS = ('Dashboard',)\n"
        "def mutate(manifest, ctx):\n"
        "    return manifest\n",
        encoding="utf-8",
    )
    (plugins_dir / "mutating" / "05_dev_only.py").write_text(
        "ENVS = ('dev',)\n"
        "def mutate(manifest, ctx):\n"
        "    return manifest\n",
        encoding="utf-8",
    )
    (plugins_dir / "validating" / "10_runbook.py").write_text(
        "KINDS = ('AlertRule',)\n"
        "EXCLUDE_ENVS = ('tech',)\n"
        "EXCLUDE_FOLDERS = ('**/Sandbox',)\n"
        "SEVERITY = {'default': 'warning', 'prd': 'error'}\n"
        "def validate(manifest, ctx):\n"
        "    return []\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(config, "VALIDATING_EXCLUDE_FOLDERS", ("Infrastructure/Lab",))

    # 1. --env prd --folder grafana/Applications/Checkout/ (testuje też odcięcie prefiksu data-dir!)
    rc1 = cli_main(
        [
            "plugins",
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "prd",
            "--folder",
            "grafana/Applications/Checkout/",
        ]
    )
    assert rc1 == 0
    out1 = capsys.readouterr().out
    assert "env: prd | folder: Applications/Checkout | kind: all" in out1
    assert "✔ 01_dash_tags.py" in out1
    assert "⏭ 05_dev_only.py  [skipped: env 'prd' not in ENVS=('dev',)]" in out1
    assert "✔ 10_runbook.py  [kinds: AlertRule | severity: ERROR" in out1

    # 2. --env dev --folder Applications/Sandbox -> 10_runbook pominięty przez EXCLUDE_FOLDERS
    rc2 = cli_main(
        [
            "plugins",
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "dev",
            "--folder",
            "Applications/Sandbox",
        ]
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "✔ 05_dev_only.py" in out2
    assert "⏭ 10_runbook.py  [skipped: folder 'Applications/Sandbox' matched EXCLUDE_FOLDERS='**/Sandbox']" in out2

    # 3. --env dev --folder Infrastructure/Lab/Sub -> 10_runbook pominięty przez VALIDATING_EXCLUDE_FOLDERS
    rc3 = cli_main(
        [
            "plugins",
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "dev",
            "--folder",
            "Infrastructure/Lab/Sub",
        ]
    )
    assert rc3 == 0
    out3 = capsys.readouterr().out
    assert "matched VALIDATING_EXCLUDE_FOLDERS='Infrastructure/Lab'" in out3

    # 4. --env dev --kind Dashboard -> 10_runbook pominięty po KINDS, a --no-plugins zwraca 0
    rc4 = cli_main(
        [
            "plugins",
            "--plugins-dir",
            str(plugins_dir),
            "--env",
            "dev",
            "--kind",
            "Dashboard",
        ]
    )
    assert rc4 == 0
    out4 = capsys.readouterr().out
    assert "⏭ 10_runbook.py  [skipped: kind 'Dashboard' not in KINDS=('AlertRule',)]" in out4

    rc5 = cli_main(["plugins", "--no-plugins"])
    assert rc5 == 0
    assert "Plugins are disabled" in capsys.readouterr().out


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


def test_builtin_relative_grafana_links_mutator_v1_and_v2(tmp_path: Path) -> None:
    """
    Sprawdza wbudowaną wtyczkę `04_relative_grafana_links.py` dla dashboardów v1 oraz v2:
    - Zamienia pełne adresy `*.grafana.net` prowadzące do UI Grafany na ścieżki względne `/...`
      z zachowaniem query string, zmiennych `${...}` i fragmentu `#top`.
    - Obejmuje `spec.links`, linki paneli, `fieldConfig.defaults.links`, `overrides` oraz zagnieżdżone wiersze `row`.
    - Nie rusza linków zewnętrznych, linków po tagach, dynamicznych hostów `${stack}` ani ścieżek poza UI Grafany.
    """
    data_dir = tmp_path / "grafana"
    folder = data_dir / "Applications" / "Payments"
    folder.mkdir(parents=True)

    managed_dash_uid = "d-0123456789abcdef0123"
    managed_folder_uid = "f-0123456789abcdef0123"

    raw_v1 = {
        "title": "Payments V1",
        "schemaVersion": 39,
        "links": [
            {
                "title": "Details",
                "type": "link",
                "url": f"https://asdevstack.grafana.net/d/{managed_dash_uid}/details?var-env=$env&${{__url_time_range}}#top",
            },
            {
                "title": "Related",
                "type": "dashboards",
                "tags": ["payments"],
            },
            {
                "title": "Jira",
                "type": "link",
                "url": "https://jira.company.com/browse/PAY-1",
            },
            {
                "title": "Dynamic host",
                "type": "link",
                "url": f"https://${{stack}}.grafana.net/d/{managed_dash_uid}",
            },
            {
                "title": "Non UI path",
                "type": "link",
                "url": "https://prometheus-01.grafana.net/api/prom",
            },
        ],
        "panels": [
            {
                "id": 1,
                "type": "timeseries",
                "title": "Latency",
                "links": [
                    {
                        "title": "Solo",
                        "url": f"https://dev.grafana.net/d-solo/{managed_dash_uid}?panelId=2",
                    }
                ],
                "fieldConfig": {
                    "defaults": {
                        "links": [
                            {
                                "title": "Explore",
                                "url": "https://dev.grafana.net/explore?left=%5B%5D",
                            }
                        ]
                    },
                    "overrides": [
                        {
                            "matcher": {"id": "byName", "options": "p99"},
                            "properties": [
                                {
                                    "id": "links",
                                    "value": [
                                        {
                                            "title": "Folder",
                                            "url": f"https://dev.grafana.net/dashboards/f/{managed_folder_uid}/payments",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            },
            {
                "id": 2,
                "type": "row",
                "collapsed": True,
                "title": "Collapsed",
                "panels": [
                    {
                        "id": 3,
                        "type": "stat",
                        "title": "Errors",
                        "links": [
                            {
                                "title": "Alerts",
                                "url": "https://dev.grafana.net/alerting/list",
                            }
                        ],
                    }
                ],
            },
        ],
    }

    raw_v2 = {
        "apiVersion": "dashboard.grafana.app/v2",
        "kind": "Dashboard",
        "metadata": {"name": "raw-v2", "uid": "raw-v2"},
        "spec": {
            "title": "Payments V2",
            "links": [
                {
                    "title": "Overview",
                    "type": "link",
                    "url": f"https://techstack.grafana.net/d/{managed_dash_uid}/overview?var-host=${{__value.raw}}",
                }
            ],
            "elements": {
                "panel-1": {
                    "kind": "Panel",
                    "spec": {
                        "id": 1,
                        "title": "SLO",
                        "links": [
                            {
                                "title": "SLO App",
                                "url": "https://techstack.grafana.net/a/grafana-slo-app/slo",
                            }
                        ],
                        "vizConfig": {
                            "kind": "VizConfig",
                            "group": "timeseries",
                            "spec": {
                                "fieldConfig": {
                                    "defaults": {
                                        "links": [
                                            {
                                                "title": "Drilldown",
                                                "url": f"https://techstack.grafana.net/d/{managed_dash_uid}",
                                            }
                                        ]
                                    },
                                    "overrides": [
                                        {
                                            "matcher": {"id": "byName", "options": "errors"},
                                            "properties": [
                                                {
                                                    "id": "links",
                                                    "value": [
                                                        {
                                                            "title": "Explore override",
                                                            "url": "https://techstack.grafana.net/explore",
                                                        }
                                                    ],
                                                }
                                            ],
                                        }
                                    ],
                                }
                            },
                        },
                    },
                }
            },
        },
    }

    (folder / "raw-v1.json").write_text(json.dumps(raw_v1), encoding="utf-8")
    (folder / "raw-v2.yaml").write_text(yaml.safe_dump(raw_v2), encoding="utf-8")

    res1 = reconcile_data_directory(data_dir)
    assert not res1.has_errors

    v1_doc = yaml.safe_load((folder / "d-payments-v1.yaml").read_text(encoding="utf-8"))
    v1_links = v1_doc["spec"]["links"]
    assert (
        v1_links[0]["url"]
        == f"/d/{managed_dash_uid}/details?var-env=$env&${{__url_time_range}}#top"
    )
    assert v1_links[1] == {"title": "Related", "type": "dashboards", "tags": ["payments"]}
    assert v1_links[2]["url"] == "https://jira.company.com/browse/PAY-1"
    assert v1_links[3]["url"] == f"https://${{stack}}.grafana.net/d/{managed_dash_uid}"
    assert v1_links[4]["url"] == "https://prometheus-01.grafana.net/api/prom"

    panel_0 = v1_doc["spec"]["panels"][0]
    assert panel_0["links"][0]["url"] == f"/d-solo/{managed_dash_uid}?panelId=2"
    assert panel_0["fieldConfig"]["defaults"]["links"][0]["url"] == "/explore?left=%5B%5D"
    assert (
        panel_0["fieldConfig"]["overrides"][0]["properties"][0]["value"][0]["url"]
        == f"/dashboards/f/{managed_folder_uid}/payments"
    )
    assert v1_doc["spec"]["panels"][1]["panels"][0]["links"][0]["url"] == "/alerting/list"

    v2_doc = yaml.safe_load((folder / "d-payments-v2.yaml").read_text(encoding="utf-8"))
    assert (
        v2_doc["spec"]["links"][0]["url"]
        == f"/d/{managed_dash_uid}/overview?var-host=${{__value.raw}}"
    )
    v2_panel_spec = v2_doc["spec"]["elements"]["panel-1"]["spec"]
    assert v2_panel_spec["links"][0]["url"] == "/a/grafana-slo-app/slo"
    v2_fc = v2_panel_spec["vizConfig"]["spec"]["fieldConfig"]
    assert v2_fc["defaults"]["links"][0]["url"] == f"/d/{managed_dash_uid}"
    assert v2_fc["overrides"][0]["properties"][0]["value"][0]["url"] == "/explore"

    # Idempotentność po konwersji
    res2 = reconcile_data_directory(data_dir)
    assert not res2.has_errors
    assert res2.written_files == []


def test_builtin_validate_dashboard_links_warnings_only(tmp_path: Path) -> None:
    """
    Sprawdza wbudowaną wtyczkę `01_validate_dashboard_links.py`:
    - Działa wyłącznie jako `WARNING` (kod wyjścia 0 nawet dla `--env prd`).
    - Nie zgłasza ostrzeżeń dla zarządzanych UID (`d-...`/`f-...`), linków po tagach, dynamicznych `${...}` i URL-i zewnętrznych.
    - Ostrzega przed prototypowymi UID dashboardów/folderów, krótkimi linkami `/goto/...` oraz zahardkodowanym hostem stacka,
      sugerując używanie linków opartych na tagach (`type: 'dashboards'`).
    """
    managed_dash_uid = "d-0123456789abcdef0123"
    managed_folder_uid = "f-0123456789abcdef0123"

    # Część A: pełny przebieg z domyślnymi wtyczkami (mutator + validator)
    data_dir = tmp_path / "grafana"
    folder = data_dir / "Applications" / "Orders"
    folder.mkdir(parents=True)

    good_dash = {
        "title": "Good Links",
        "schemaVersion": 39,
        "panels": [],
        "links": [
            {"title": "Managed Dash", "url": f"/d/{managed_dash_uid}/details"},
            {"title": "Managed Folder", "url": f"/dashboards/f/{managed_folder_uid}/orders"},
            {"title": "Dynamic UID", "url": "/d/${target_uid}"},
            {"title": "Tags", "type": "dashboards", "tags": ["orders"]},
            {"title": "Explore", "url": "/explore"},
            {"title": "Runbook", "url": "https://wiki.company.com/runbook"},
            {"title": "External /d path", "url": "https://jira.company.com/d/123"},
        ],
    }
    bad_dash = {
        "title": "Bad Links",
        "schemaVersion": 39,
        "panels": [],
        "links": [
            {"title": "Proto Dash", "url": "https://asdevstack.grafana.net/d/ad38x9k21/details"},
            {"title": "Proto Solo", "url": "/d-solo/proto99"},
            {"title": "Proto Folder", "url": "/dashboards/f/fe8abc123/team-folder"},
            {"title": "Short URL", "url": "/goto/short123"},
        ],
    }
    (folder / "good.json").write_text(json.dumps(good_dash), encoding="utf-8")
    (folder / "bad.json").write_text(json.dumps(bad_dash), encoding="utf-8")

    summary_a = tmp_path / "plan_a.md"
    exit_a = cli_main(
        [
            "plan",
            "--data-dir",
            str(data_dir),
            "--env",
            "prd",
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(summary_a),
        ]
    )
    assert exit_a == 0
    report_a = summary_a.read_text(encoding="utf-8")
    assert "❌" not in report_a
    assert "d-good-links.yaml" not in report_a
    assert "unmanaged dashboard UID 'ad38x9k21'" in report_a
    assert "unmanaged dashboard UID 'proto99'" in report_a
    assert "unmanaged folder UID 'fe8abc123'" in report_a
    assert "stack-specific Grafana short URL ('/goto/short123')" in report_a
    assert "type: 'dashboards'" in report_a

    # Mutator 04_relative_grafana_links.py równocześnie skrócił host na dysku
    bad_doc = yaml.safe_load((folder / "d-bad-links.yaml").read_text(encoding="utf-8"))
    assert bad_doc["spec"]["links"][0]["url"] == "/d/ad38x9k21/details"

    # Część B: sam walidator bez mutatora — wychwytuje zahardkodowany host nawet dla poprawnego UID
    only_val_plugins = tmp_path / "plugins_only_val"
    (only_val_plugins / "validating").mkdir(parents=True)
    shutil.copy2(
        DEFAULT_PLUGINS_DIR / "validating" / "01_validate_dashboard_links.py",
        only_val_plugins / "validating" / "01_validate_dashboard_links.py",
    )

    data_dir_b = tmp_path / "grafana_b"
    folder_b = data_dir_b / "Applications" / "Orders"
    folder_b.mkdir(parents=True)
    hardcoded_dash = {
        "title": "Hardcoded Host",
        "schemaVersion": 39,
        "panels": [],
        "links": [
            {
                "title": "Prod Managed",
                "url": f"https://asdevstack.grafana.net/d/{managed_dash_uid}",
            }
        ],
    }
    (folder_b / "hardcoded.json").write_text(json.dumps(hardcoded_dash), encoding="utf-8")

    summary_b = tmp_path / "plan_b.md"
    exit_b = cli_main(
        [
            "plan",
            "--data-dir",
            str(data_dir_b),
            "--plugins-dir",
            str(only_val_plugins),
            "--env",
            "prd",
            "--skip-diff",
            "--skip-gcx",
            "--summary-file",
            str(summary_b),
        ]
    )
    assert exit_b == 0
    report_b = summary_b.read_text(encoding="utf-8")
    assert "❌" not in report_b
    assert "hardcodes Grafana stack host 'asdevstack.grafana.net'" in report_b
    assert "type: 'dashboards'" in report_b


def test_builtin_unpause_alertrules_plugin(tmp_path: Path) -> None:
    """
    Sprawdza wbudowaną wtyczkę `05_unpause_alertrules.py`:
    - Usuwa `paused` / `isPaused` z `AlertRule` (zarówno z eksportu UI, jak i manifestu k8s).
    - Domyślnie nie dotyka `RecordingRule` (`spec.paused: True` pozostaje zachowane).
    - Jest w 100% idempotentna przy kolejnym przebiegu.
    """
    data_dir = tmp_path / "grafana"
    folder = data_dir / "Applications" / "Checkout"
    folder.mkdir(parents=True)

    raw_ui_alert = {
        "apiVersion": 1,
        "groups": [
            {
                "name": "checkout-alerts",
                "folder": "Checkout",
                "interval": "1m",
                "rules": [
                    {
                        "uid": "ui-paused-alert",
                        "title": "UI Paused Alert",
                        "condition": "A",
                        "isPaused": True,
                        "data": [
                            {
                                "refId": "A",
                                "datasourceUid": "prom-1",
                                "model": {"expr": "up == 0"},
                            }
                        ],
                    }
                ],
            }
        ],
    }
    raw_k8s_alert = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {"name": "raw-k8s-paused", "uid": "raw-k8s-paused"},
        "spec": {
            "title": "K8s Paused Alert",
            "paused": True,
            "isPaused": True,
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
        },
    }
    raw_k8s_recording = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "RecordingRule",
        "metadata": {"name": "raw-rec-paused", "uid": "raw-rec-paused"},
        "spec": {
            "title": "Checkout Rate",
            "metric": "checkout:req:rate5m",
            "targetDatasourceUID": "prom-1",
            "paused": True,
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True, "model": {"expr": "rate(http_requests_total[5m])"}}},
        },
    }

    (folder / "ui-alert.yaml").write_text(yaml.safe_dump(raw_ui_alert), encoding="utf-8")
    (folder / "k8s-alert.yaml").write_text(yaml.safe_dump(raw_k8s_alert), encoding="utf-8")
    (folder / "k8s-rec.yaml").write_text(yaml.safe_dump(raw_k8s_recording), encoding="utf-8")

    res1 = reconcile_data_directory(data_dir)
    assert not res1.has_errors

    ui_doc = yaml.safe_load((folder / "a-ui-paused-alert.yaml").read_text(encoding="utf-8"))
    assert "paused" not in ui_doc["spec"]
    assert "isPaused" not in ui_doc["spec"]

    k8s_doc = yaml.safe_load((folder / "a-k8s-paused-alert.yaml").read_text(encoding="utf-8"))
    assert "paused" not in k8s_doc["spec"]
    assert "isPaused" not in k8s_doc["spec"]

    rec_doc = yaml.safe_load((folder / "r-checkout-rate.yaml").read_text(encoding="utf-8"))
    assert rec_doc["spec"]["paused"] is True

    # Idempotentność po odpauzowaniu
    res2 = reconcile_data_directory(data_dir)
    assert not res2.has_errors
    assert res2.written_files == []
