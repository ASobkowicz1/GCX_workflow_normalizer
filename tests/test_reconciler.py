import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml

from grafana_normalizer.models import IssueSeverity
from grafana_normalizer.reconciler import reconcile_data_directory

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_reconcile_example_repo_copy(tmp_path: Path) -> None:
    """Kopiuje brudne pliki z example_repo/grafana_dirty do tmp_path i sprawdza pełną normalizację + idempotentność."""
    test_data = tmp_path / "data"
    shutil.copytree(REPO_ROOT / "example_repo/grafana_dirty", test_data)

    # 1. Pierwsze uruchomienie: normalizacja surowych plików
    res1 = reconcile_data_directory(test_data)
    assert not res1.has_errors
    assert len(res1.issues) == 0

    # Surowe pliki .json i modify-export-*.yaml powinny zostać usunięte
    assert not (test_data / "PRD - Applications" / "Series active-1793109192093.json").exists()
    assert not (test_data / "PRD - Infrastructure" / "Usage" / "Active users-1793109129935.json").exists()
    assert not (
        test_data / "PRD - Infrastructure" / "Usage" / "modify-export-Usage alerts-cg2hxgz5619fkd-1793109505220.yaml"
    ).exists()

    # Pliki readme.md powinny pozostać nietknięte
    assert (test_data / "readme.md").exists()
    assert (test_data / "PRD - Infrastructure" / "Usage" / "readme.md").exists()

    # Kanoniczne pliki zasobów (d-* / a-*) oraz folder.yaml muszą istnieć
    assert (test_data / "PRD - Applications" / "folder.yaml").exists()
    assert (test_data / "PRD - Applications" / "d-series-active.yaml").exists()
    assert (test_data / "PRD - Infrastructure" / "folder.yaml").exists()
    assert (test_data / "PRD - Infrastructure" / "Usage" / "folder.yaml").exists()
    assert (test_data / "PRD - Infrastructure" / "Usage" / "d-active-users.yaml").exists()
    assert (test_data / "PRD - Infrastructure" / "Usage" / "a-usage-alert.yaml").exists()

    # Sprawdźmy relację rodzic-dziecko pomiędzy folderami PRD - Infrastructure -> Usage
    parent_folder = yaml.safe_load((test_data / "PRD - Infrastructure" / "folder.yaml").read_text(encoding="utf-8"))
    child_folder = yaml.safe_load(
        (test_data / "PRD - Infrastructure" / "Usage" / "folder.yaml").read_text(encoding="utf-8")
    )
    assert "annotations" not in parent_folder["metadata"]
    assert child_folder["metadata"]["annotations"]["grafana.app/folder"] == parent_folder["metadata"]["name"]

    # 2. Drugie uruchomienie na tym samym katalogu: 100% IDEMPOTENTNOŚĆ (zero zapisanych/usuniętych plików)
    res2 = reconcile_data_directory(test_data)
    assert not res2.has_errors
    assert res2.written_files == []
    assert res2.deleted_raw_files == []
    assert res2.deleted_empty_folders == []


def test_depth_limit_exceeded_ignored_with_warning(tmp_path: Path) -> None:
    # Folder główny (L0) + 4 poziomy zagnieżdżenia (L1/L2/L3/L4) -> DOZWOLONE w Grafanie (razem 5 katalogów od data/)
    allowed_l4_dir = tmp_path / "Root" / "L1" / "L2" / "L3" / "L4"
    # 5 poziom zagnieżdżenia (L5) -> PRZEKRACZA limit 4 zagnieżdżeń w Grafanie (razem 6 katalogów od data/)
    deep_dir = allowed_l4_dir / "L5"
    deep_dir.mkdir(parents=True)

    valid_dash = allowed_l4_dir / "valid-l4.json"
    valid_dash.write_text(
        json.dumps({"title": "Valid L4 Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )
    raw_dash = deep_dir / "too-deep.json"
    raw_dash.write_text(
        json.dumps({"title": "Too Deep Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    res = reconcile_data_directory(tmp_path)
    assert not res.has_errors
    # Zasób na 4. poziomie zagnieżdżenia (5. od data/) został poprawnie znormalizowany
    assert (allowed_l4_dir / "d-valid-l4-dash.yaml").exists()
    assert (allowed_l4_dir / "folder.yaml").exists()
    # Zasób na 5. poziomie zagnieżdżenia (6. od data/) został zignorowany z ostrzeżeniem (depth 5, max is 4)
    assert len(res.issues) == 1
    assert res.issues[0].severity == IssueSeverity.WARNING
    assert "is at depth 5 (max is 4)" in res.issues[0].message
    assert raw_dash.exists()
    assert not (deep_dir / "folder.yaml").exists()


def test_update_existing_canonical_dashboard_from_new_raw_export(tmp_path: Path) -> None:
    folder = tmp_path / "PRD - Applications"
    folder.mkdir()

    # Najpierw tworzymy pierwszy eksport
    raw1 = folder / "export-1.json"
    raw1.write_text(
        json.dumps({"title": "My App", "schemaVersion": 39, "panels": [{"id": 1}]}),
        encoding="utf-8",
    )
    reconcile_data_directory(tmp_path)
    assert (folder / "d-my-app.yaml").exists()

    # Teraz user wrzuca nowy surowy eksport z tym samym tytułem ("My App"), ale nowym panelem
    raw2 = folder / "My App-999999.json"
    raw2.write_text(
        json.dumps({"title": "My App", "schemaVersion": 39, "panels": [{"id": 1}, {"id": 2}]}),
        encoding="utf-8",
    )
    res_update = reconcile_data_directory(tmp_path)
    assert not res_update.has_errors
    assert not raw2.exists()
    updated = yaml.safe_load((folder / "d-my-app.yaml").read_text(encoding="utf-8"))
    assert len(updated["spec"]["panels"]) == 2


def test_collision_two_raw_exports_with_same_title_fails(tmp_path: Path) -> None:
    folder = tmp_path / "PRD - Applications"
    folder.mkdir()

    for idx in (1, 2):
        (folder / f"export-{idx}.json").write_text(
            json.dumps({"title": "Duplicate Title", "schemaVersion": 39, "panels": []}),
            encoding="utf-8",
        )

    res = reconcile_data_directory(tmp_path)
    assert res.has_errors
    assert any("Name collision" in issue.message for issue in res.issues)


def test_empty_folder_manifest_is_cleaned_up(tmp_path: Path) -> None:
    folder = tmp_path / "PRD - Applications" / "Subfolder"
    folder.mkdir(parents=True)
    raw = folder / "dash.json"
    raw.write_text(
        json.dumps({"title": "Temp Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    reconcile_data_directory(tmp_path)
    assert (folder / "folder.yaml").exists()
    assert (folder.parent / "folder.yaml").exists()

    # Teraz user usuwa dashboard
    (folder / "d-temp-dash.yaml").unlink()

    res_cleanup = reconcile_data_directory(tmp_path)
    assert not (folder / "folder.yaml").exists()
    assert not (folder.parent / "folder.yaml").exists()
    assert len(res_cleanup.deleted_empty_folders) == 2


def test_external_sharing_export_with_inputs_rejected(tmp_path: Path) -> None:
    """Sprawdza odrzucenie eksportu z zaznaczoną opcją 'Export for sharing externally' (__inputs)."""
    folder = tmp_path / "PRD - Applications"
    folder.mkdir()
    raw = folder / "external.json"
    raw.write_text(
        json.dumps(
            {
                "__inputs": [{"name": "DS_PROM", "type": "datasource"}],
                "title": "External Dash",
                "schemaVersion": 39,
                "panels": [],
            }
        ),
        encoding="utf-8",
    )

    res = reconcile_data_directory(tmp_path)
    assert res.has_errors
    assert any("Export for sharing externally" in issue.message for issue in res.issues)


def test_resource_directly_in_data_root_warns(tmp_path: Path) -> None:
    """Sprawdza ostrzeżenie, gdy użytkownik wrzuci dashboard bezpośrednio do głównego folderu data/."""
    raw = tmp_path / "loose-dash.json"
    raw.write_text(
        json.dumps({"title": "Loose Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    res = reconcile_data_directory(tmp_path)
    assert not res.has_errors
    assert any("outside any Grafana folder" in issue.message for issue in res.issues)


def test_raw_ui_recording_rule_group_with_dict_metric_names_correctly(tmp_path: Path) -> None:
    """
    Sprawdza, czy eksport z UI z apiVersion: 1 gdzie pole `record` lub `metric` jest słownikiem:
    - Za pierwszym razem tworzy czysty plik `r-recruletest.yaml` (a NIE `r-metric-recruletest-...yaml`).
    - Za drugim razem jest w 100% idempotentny (zero zmian).
    """
    metrics_dir = tmp_path / "PRD" / "Metrics"
    metrics_dir.mkdir(parents=True)

    raw_rule_group = {
        "apiVersion": 1,
        "groups": [
            {
                "name": "1minute",
                "interval": "1m",
                "rules": [
                    {
                        "uid": "eg346hevv6m0wf",
                        "title": "recruletest",
                        "data": [
                            {
                                "refId": "A",
                                "datasourceUid": "grafanacloud-play-prom",
                                "model": {"expr": "rate(http[5m])"},
                            }
                        ],
                        "record": {
                            "metric": "recruletest",
                            "from": "A",
                            "targetDatasourceUid": "grafanacloud-prom",
                        },
                    }
                ],
            }
        ],
    }
    (metrics_dir / "export.yaml").write_text(yaml.safe_dump(raw_rule_group), encoding="utf-8")

    # 1. Pierwsze uruchomienie
    res1 = reconcile_data_directory(tmp_path)
    assert not res1.has_errors
    assert not (metrics_dir / "export.yaml").exists()

    canonical_file = metrics_dir / "r-recruletest.yaml"
    assert canonical_file.exists(), "Plik powinien mieć czytelną nazwę r-recruletest.yaml już przy pierwszym przebiegu!"
    # Upewniamy się, że nie powstał potworek ze stringified dictem
    assert not (metrics_dir / "r-metric-recruletest-from-a-targetdatasourceuid-grafanacloud-prom.yaml").exists()

    content = yaml.safe_load(canonical_file.read_text(encoding="utf-8"))
    assert content["kind"] == "RecordingRule"
    assert content["spec"]["title"] == "recruletest"
    assert content["spec"]["metric"] == "recruletest"
    assert content["spec"]["targetDatasourceUID"] == "grafanacloud-prom"
    assert content["spec"]["expressions"]["A"]["source"] is True

    # 2. Drugie uruchomienie (idempotentność)
    res2 = reconcile_data_directory(tmp_path)
    assert not res2.has_errors
    assert res2.written_files == []
    assert canonical_file.exists()


def test_mixed_alert_and_recording_rules_group_export_split_into_individual_files(
    tmp_path: Path,
) -> None:
    """
    Sprawdza, czy eksport grupy zawierającej MIESZANE reguły (alert rules oraz recording rules)
    zostaje prawidłowo rozbity na osobne kanoniczne pliki (a-*.yaml oraz r-*.yaml).
    """
    app_dir = tmp_path / "PRD" / "Applications"
    app_dir.mkdir(parents=True)

    mixed_group = {
        "apiVersion": 1,
        "groups": [
            {
                "name": "services_1m",
                "interval": "1m",
                "rules": [
                    {
                        "uid": "alert-1",
                        "title": "High CPU Usage",
                        "data": [{"refId": "A", "model": {"expr": "cpu > 80"}}],
                        "for": "5m",
                    },
                    {
                        "uid": "rec-1",
                        "title": "request_rate_5m",
                        "data": [
                            {
                                "refId": "A",
                                "datasourceUid": "prom-ds",
                                "model": {"expr": "rate(http[5m])"},
                            }
                        ],
                        "record": {
                            "metric": "request_rate_5m",
                            "from": "A",
                            "targetDatasourceUid": "prom-ds",
                        },
                    },
                    {
                        "uid": "rec-2",
                        "title": "error_rate_5m",
                        "data": [
                            {
                                "refId": "A",
                                "datasourceUid": "prom-ds",
                                "model": {"expr": "rate(http_errors[5m])"},
                            }
                        ],
                        "record": {
                            "metric": "error_rate_5m",
                            "from": "A",
                            "targetDatasourceUid": "prom-ds",
                        },
                    },
                ],
            }
        ],
    }
    (app_dir / "mixed_export.yaml").write_text(yaml.safe_dump(mixed_group), encoding="utf-8")

    res = reconcile_data_directory(tmp_path)
    assert not res.has_errors
    # Surowy plik grupy został usunięty
    assert not (app_dir / "mixed_export.yaml").exists()

    # Sprawdzamy wygenerowane pliki kanoniczne
    alert_file = app_dir / "a-high-cpu-usage.yaml"
    rec1_file = app_dir / "r-request-rate-5m.yaml"
    rec2_file = app_dir / "r-error-rate-5m.yaml"

    assert alert_file.exists()
    assert rec1_file.exists()
    assert rec2_file.exists()

    # Weryfikacja rodzajów i prefiksów UID
    alert_data = yaml.safe_load(alert_file.read_text(encoding="utf-8"))
    assert alert_data["kind"] == "AlertRule"
    assert alert_data["metadata"]["name"].startswith("a-")

    rec1_data = yaml.safe_load(rec1_file.read_text(encoding="utf-8"))
    assert rec1_data["kind"] == "RecordingRule"
    assert rec1_data["metadata"]["name"].startswith("r-")
    assert rec1_data["spec"]["metric"] == "request_rate_5m"

    rec2_data = yaml.safe_load(rec2_file.read_text(encoding="utf-8"))
    assert rec2_data["kind"] == "RecordingRule"
    assert rec2_data["metadata"]["name"].startswith("r-")
    assert rec2_data["spec"]["metric"] == "error_rate_5m"


def test_reconcile_migrates_alert_and_recording_rules_to_new_api_version(tmp_path: Path) -> None:
    """Sprawdza, czy po zmianie CANONICAL_ALERT_API_VERSION (v1beta1 -> v1) istniejące pliki są automatycznie migrowane."""
    from grafana_normalizer.paths import generate_uid

    folder = tmp_path / "PRD - Applications"
    folder.mkdir()

    expected_alert_uid = generate_uid("a", "PRD - Applications", "CPU Alert")
    expected_rec_uid = generate_uid("r", "PRD - Applications", "cpu_metric")

    alert_path = folder / "a-cpu-alert.yaml"
    alert_manifest = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "AlertRule",
        "metadata": {
            "name": expected_alert_uid,
            "annotations": {"grafana.app/folder": "f-22222222222222222222"},
        },
        "spec": {
            "title": "CPU Alert",
            "trigger": {"interval": "1m"},
            "expressions": {"A": {"source": True}},
        },
    }
    alert_path.write_text(yaml.safe_dump(alert_manifest), encoding="utf-8")

    rec_path = folder / "r-cpu-metric.yaml"
    rec_manifest = {
        "apiVersion": "rules.alerting.grafana.app/v1beta1",
        "kind": "RecordingRule",
        "metadata": {
            "name": expected_rec_uid,
            "annotations": {"grafana.app/folder": "f-22222222222222222222"},
        },
        "spec": {
            "title": "cpu_metric",
            "metric": "cpu_metric",
            "targetDatasourceUID": "prom-ds",
            "expressions": {"A": {"source": True}},
            "trigger": {"interval": "1m"},
        },
    }
    rec_path.write_text(yaml.safe_dump(rec_manifest), encoding="utf-8")

    # Symulujemy przyszłe podbicie wersji kanonicznej z v1beta1 na nową wersję v1
    with patch("grafana_normalizer.transformer.CANONICAL_ALERT_API_VERSION", "rules.alerting.grafana.app/v1"):
        res = reconcile_data_directory(tmp_path)

    assert not res.has_errors
    assert alert_path in res.written_files
    assert rec_path in res.written_files

    # Weryfikacja zaktualizowanych plików na dysku
    updated_alert = yaml.safe_load(alert_path.read_text(encoding="utf-8"))
    assert updated_alert["apiVersion"] == "rules.alerting.grafana.app/v1"
    assert updated_alert["metadata"]["name"] == expected_alert_uid

    updated_rec = yaml.safe_load(rec_path.read_text(encoding="utf-8"))
    assert updated_rec["apiVersion"] == "rules.alerting.grafana.app/v1"
    assert updated_rec["metadata"]["name"] == expected_rec_uid


def test_folder_owner_yaml_resolves_code_and_exact_name_via_gcx_api_with_cache(
    tmp_path: Path,
) -> None:
    """
    Sprawdza pełny cykl obsługi pliku `folder_owner.yaml` w `resources/folder.py`:
    - Jednorazowe pobranie katalogu zespołów przez `/api/teams/search?perpage=1000&page=1` na cały przebieg.
    - Dokładne dopasowanie kodów ze wspólnym prefiksem (`L2B5` vs `L2B5I`, `L5A2` vs `L5A20`) bez kolizji.
    - Rozwiązywanie krótkiej pełnej nazwy zespołu na granicy 6 znaków (`DevOps`).
    - Zachowanie `folder_owner.yaml` bez zmian oraz zachowanie `ownerReferences` w trybie offline (`gcx_bin=None`).
    - Automatyczną migrację `ownerReferences[].apiVersion` po zmianie `CANONICAL_IAM_API_VERSION`.
    - Usunięcie `ownerReferences` z `folder.yaml` po usunięciu `folder_owner.yaml`.
    """
    checkout_dir = tmp_path / "Applications" / "Checkout"
    billing_dir = tmp_path / "Applications" / "Billing"
    cloud_dir = tmp_path / "Infrastructure" / "Cloud"
    division_dir = tmp_path / "Infrastructure" / "Division"
    subteam_dir = tmp_path / "Infrastructure" / "Subteam"
    for folder, title in (
        (checkout_dir, "Checkout Overview"),
        (billing_dir, "Billing Overview"),
        (cloud_dir, "Cloud Overview"),
        (division_dir, "Division Overview"),
        (subteam_dir, "Subteam Overview"),
    ):
        folder.mkdir(parents=True)
        (folder / "dash.json").write_text(
            json.dumps({"title": title, "schemaVersion": 39, "panels": []}),
            encoding="utf-8",
        )

    (checkout_dir / "folder_owner.yaml").write_text("owner: L5A2\n", encoding="utf-8")
    (billing_dir / "folder_owner.yaml").write_text("owner: l5a2\n", encoding="utf-8")
    (cloud_dir / "folder_owner.yaml").write_text("owner: DevOps\n", encoding="utf-8")
    (division_dir / "folder_owner.yaml").write_text("owner: L2B5\n", encoding="utf-8")
    (subteam_dir / "folder_owner.yaml").write_text("owner: L2B5I\n", encoding="utf-8")

    called_paths: list[str] = []
    all_teams_payload = {
        "totalCount": 5,
        "teams": [
            {"uid": "uid-l5a20-other", "name": "Other Team | L5A20"},
            {"uid": "dfmgiscb45csgf", "name": "Cloud Operations Team | L5A2"},
            {"uid": "uid-devops-1", "name": "DevOps"},
            {"uid": "uid-l2b5-div", "name": "IT Infrastructure Division | L2B5"},
            {"uid": "uid-l2b5i-sub", "name": "Cloud Engineering Team | L2B5I"},
        ],
    }

    def fake_gcx_api(cmd: list[str], *args, **kwargs):
        called_paths.append(cmd[2])
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        res.stdout = json.dumps(all_teams_payload)
        return res

    with patch("subprocess.run", side_effect=fake_gcx_api):
        res1 = reconcile_data_directory(tmp_path, gcx_bin="gcx")

    assert not res1.has_errors
    # 5 folderów z 4 różnymi kodami (L5A2, DevOps, L2B5, L2B5I) -> dokładnie 1 zbiorcze zapytanie do API!
    assert called_paths == ["/api/teams/search?perpage=1000&page=1"]

    # Pliki `folder_owner.yaml` pozostają w 100% nietknięte
    assert (checkout_dir / "folder_owner.yaml").read_text(encoding="utf-8") == "owner: L5A2\n"
    assert (cloud_dir / "folder_owner.yaml").read_text(encoding="utf-8") == "owner: DevOps\n"
    assert (division_dir / "folder_owner.yaml").read_text(encoding="utf-8") == "owner: L2B5\n"
    assert (subteam_dir / "folder_owner.yaml").read_text(encoding="utf-8") == "owner: L2B5I\n"

    checkout_folder = yaml.safe_load((checkout_dir / "folder.yaml").read_text(encoding="utf-8"))
    billing_folder = yaml.safe_load((billing_dir / "folder.yaml").read_text(encoding="utf-8"))
    cloud_folder = yaml.safe_load((cloud_dir / "folder.yaml").read_text(encoding="utf-8"))
    division_folder = yaml.safe_load((division_dir / "folder.yaml").read_text(encoding="utf-8"))
    subteam_folder = yaml.safe_load((subteam_dir / "folder.yaml").read_text(encoding="utf-8"))
    root_apps_folder = yaml.safe_load(
        (tmp_path / "Applications" / "folder.yaml").read_text(encoding="utf-8")
    )

    expected_l5a2_ref = [
        {
            "apiVersion": "iam.grafana.app/v0alpha1",
            "kind": "Team",
            "name": "dfmgiscb45csgf",
            "uid": "dfmgiscb45csgf",
        }
    ]
    assert checkout_folder["metadata"]["ownerReferences"] == expected_l5a2_ref
    assert billing_folder["metadata"]["ownerReferences"] == expected_l5a2_ref
    assert cloud_folder["metadata"]["ownerReferences"] == [
        {
            "apiVersion": "iam.grafana.app/v0alpha1",
            "kind": "Team",
            "name": "uid-devops-1",
            "uid": "uid-devops-1",
        }
    ]
    assert division_folder["metadata"]["ownerReferences"][0]["uid"] == "uid-l2b5-div"
    assert subteam_folder["metadata"]["ownerReferences"][0]["uid"] == "uid-l2b5i-sub"
    assert "ownerReferences" not in root_apps_folder["metadata"]

    # Idempotentność w kolejnym przebiegu online
    with patch("subprocess.run", side_effect=fake_gcx_api):
        res2 = reconcile_data_directory(tmp_path, gcx_bin="gcx")
    assert not res2.has_errors
    assert res2.written_files == []

    # Tryb offline (gcx_bin=None) zachowuje dotychczasowe ownerReferences i nie wywołuje subprocess.run
    with patch("subprocess.run", side_effect=AssertionError("gcx must not be called offline")):
        res_offline = reconcile_data_directory(tmp_path, gcx_bin=None)
    assert not res_offline.has_errors
    assert res_offline.written_files == []
    checkout_after_offline = yaml.safe_load(
        (checkout_dir / "folder.yaml").read_text(encoding="utf-8")
    )
    assert checkout_after_offline["metadata"]["ownerReferences"] == expected_l5a2_ref

    # Podbicie CANONICAL_IAM_API_VERSION automatycznie migruje ownerReferences w folder.yaml
    with (
        patch("grafana_normalizer.transformer.CANONICAL_IAM_API_VERSION", "iam.grafana.app/v1"),
        patch("subprocess.run", side_effect=fake_gcx_api),
    ):
        res_migrated = reconcile_data_directory(tmp_path, gcx_bin="gcx")
    assert not res_migrated.has_errors
    assert (checkout_dir / "folder.yaml") in res_migrated.written_files
    checkout_migrated = yaml.safe_load((checkout_dir / "folder.yaml").read_text(encoding="utf-8"))
    assert checkout_migrated["metadata"]["ownerReferences"][0]["apiVersion"] == "iam.grafana.app/v1"

    # Usunięcie `folder_owner.yaml` czyści `ownerReferences` z `folder.yaml` (nawet w trybie offline)
    (checkout_dir / "folder_owner.yaml").unlink()
    with patch("subprocess.run", side_effect=AssertionError("gcx must not be called offline")):
        res_removed = reconcile_data_directory(tmp_path, gcx_bin=None)
    assert not res_removed.has_errors
    assert (checkout_dir / "folder.yaml") in res_removed.written_files
    checkout_without_owner = yaml.safe_load(
        (checkout_dir / "folder.yaml").read_text(encoding="utf-8")
    )
    assert "ownerReferences" not in checkout_without_owner["metadata"]


def test_folder_owner_yaml_validation_errors_and_empty_folder_cleanup(tmp_path: Path) -> None:
    """Sprawdza błędy walidacji `folder_owner.yaml` (zła składnia, >6 znaków, brak zespołu, niejednoznaczność) oraz sprzątanie pustych folderów."""
    errors_data = tmp_path / "errors_data"
    bad_syntax_dir = errors_data / "Applications" / "BadSyntax"
    too_long_dir = errors_data / "Applications" / "TooLongOwner"
    missing_team_dir = errors_data / "Applications" / "MissingTeam"
    ambiguous_dir = errors_data / "Applications" / "Ambiguous"
    for d in (bad_syntax_dir, too_long_dir, missing_team_dir, ambiguous_dir):
        d.mkdir(parents=True)
        (d / "dash.json").write_text(
            json.dumps({"title": f"Dash {d.name}", "schemaVersion": 39, "panels": []}),
            encoding="utf-8",
        )

    (bad_syntax_dir / "folder_owner.yaml").write_text("team: L5A2\n", encoding="utf-8")
    (too_long_dir / "folder_owner.yaml").write_text("owner: CloudOps\n", encoding="utf-8")
    (missing_team_dir / "folder_owner.yaml").write_text("owner: L9Z9\n", encoding="utf-8")
    (ambiguous_dir / "folder_owner.yaml").write_text("owner: DUP1\n", encoding="utf-8")

    called_err_paths: list[str] = []

    def fake_gcx_api(cmd: list[str], *args, **kwargs):
        called_err_paths.append(cmd[2])
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        res.stdout = json.dumps(
            {
                "totalCount": 2,
                "teams": [
                    {"uid": "u1", "name": "Alpha | DUP1"},
                    {"uid": "u2", "name": "Beta | DUP1"},
                ],
            }
        )
        return res

    with patch("subprocess.run", side_effect=fake_gcx_api):
        res = reconcile_data_directory(errors_data, gcx_bin="gcx")

    assert res.has_errors
    assert len(called_err_paths) == 1
    messages = [(i.severity, i.path.parent.name, i.message) for i in res.issues]
    assert any(
        sev == IssueSeverity.ERROR
        and folder == "BadSyntax"
        and "Must define a non-empty string field 'owner'" in msg
        for sev, folder, msg in messages
    )
    assert any(
        sev == IssueSeverity.ERROR
        and folder == "TooLongOwner"
        and "exceeds maximum length of 6 characters" in msg
        for sev, folder, msg in messages
    )
    assert any(
        sev == IssueSeverity.ERROR
        and folder == "MissingTeam"
        and "was not found in Grafana" in msg
        for sev, folder, msg in messages
    )
    assert any(
        sev == IssueSeverity.ERROR and folder == "Ambiguous" and "Ambiguous owner" in msg
        for sev, folder, msg in messages
    )

    # Sprzątanie pustych katalogów, w których został wyłącznie `folder_owner.yaml` (bez ostrzeżeń)
    clean_data = tmp_path / "clean_data"
    only_owner_dir = clean_data / "Applications" / "OnlyOwner"
    only_owner_dir.mkdir(parents=True)
    (only_owner_dir / "folder_owner.yaml").write_text("owner: L5A2\n", encoding="utf-8")

    active_dir = clean_data / "Applications" / "OldApp"
    active_dir.mkdir(parents=True)
    (active_dir / "folder_owner.yaml").write_text("owner: L5A2\n", encoding="utf-8")
    (active_dir / "dash.json").write_text(
        json.dumps({"title": "Old App Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    res_step1 = reconcile_data_directory(clean_data)
    assert not res_step1.has_errors
    assert res_step1.issues == []
    # Katalog z samym folder_owner.yaml został całkowicie usunięty
    assert not only_owner_dir.exists()
    # Katalog z dashboardem pozostał aktywny
    assert (active_dir / "folder.yaml").exists()
    assert (active_dir / "folder_owner.yaml").exists()

    # Usunięcie ostatniego dashboardu z OldApp sprząta folder.yaml, folder_owner.yaml i cały pusty katalog
    (active_dir / "d-old-app-dash.yaml").unlink()
    res_step2 = reconcile_data_directory(clean_data)
    assert not res_step2.has_errors
    assert res_step2.issues == []
    assert not active_dir.exists()
    assert not (clean_data / "Applications").exists()


def test_two_phase_atomic_reconcile_leaves_disk_untouched_on_error(tmp_path: Path) -> None:
    """
    Sprawdza dwufazowy atomowy zapis w `reconcile_data_directory`:
    Gdy folder B zawiera błąd walidacji (np. kolizję nazw lub uszkodzony plik), poprawny folder A
    NIE może zostać częściowo zmodyfikowany ani pozbawiony surowego pliku źródłowego.
    """
    valid_dir = tmp_path / "Applications" / "ValidApp"
    broken_dir = tmp_path / "Applications" / "BrokenApp"
    valid_dir.mkdir(parents=True)
    broken_dir.mkdir(parents=True)

    valid_raw = valid_dir / "raw-valid.json"
    valid_raw.write_text(
        json.dumps({"title": "Valid Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )
    (broken_dir / "broken.json").write_text("{corrupted json", encoding="utf-8")

    res = reconcile_data_directory(tmp_path)
    assert res.has_errors
    # Zero zapisów i zero skasowanych plików na dysku (pełna atomowość!)
    assert res.written_files == []
    assert res.deleted_raw_files == []
    assert res.deleted_empty_folders == []
    assert valid_raw.exists()
    assert not (valid_dir / "d-valid-dash.yaml").exists()
    assert not (valid_dir / "folder.yaml").exists()


def test_folder_owner_team_directory_paginates_across_multiple_pages() -> None:
    """Sprawdza automatyczną paginację katalogu zespołów (`/api/teams/search`), gdy liczba zespołów przekracza rozmiar strony."""
    from grafana_normalizer.resources import TeamDirectoryCache, resolve_team_uid_via_gcx

    pages_requested: list[str] = []

    def fake_paginated_api(cmd: list[str], *args, **kwargs):
        pages_requested.append(cmd[2])
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        if "page=1" in cmd[2]:
            res.stdout = json.dumps(
                {
                    "totalCount": 3,
                    "teams": [
                        {"uid": "uid-1", "name": "Team One | L2B5"},
                        {"uid": "uid-2", "name": "Team Two | L2B5A"},
                    ],
                }
            )
        else:
            res.stdout = json.dumps(
                {
                    "totalCount": 3,
                    "teams": [
                        {"uid": "uid-3", "name": "Team Three | L2B5I"},
                    ],
                }
            )
        return res

    cache = TeamDirectoryCache()
    with (
        patch("grafana_normalizer.resources.folder.TEAM_SEARCH_PER_PAGE", 2),
        patch("subprocess.run", side_effect=fake_paginated_api),
    ):
        uid_parent, err1 = resolve_team_uid_via_gcx("L2B5", "gcx", cache)
        uid_child, err2 = resolve_team_uid_via_gcx("L2B5I", "gcx", cache)

    assert err1 is None
    assert err2 is None
    assert uid_parent == "uid-1"
    assert uid_child == "uid-3"
    assert pages_requested == [
        "/api/teams/search?perpage=2&page=1",
        "/api/teams/search?perpage=2&page=2",
    ]


def test_folder_owner_team_directory_caches_api_errors_across_folders(tmp_path: Path) -> None:
    """
    Sprawdza odporność na błędy sieciowe/autoryzacji i uszkodzony JSON z `/api/teams/search`:
    - Błąd z pierwszego wywołania `gcx api` jest zapamiętywany w `TeamDirectoryCache` (brak N ponownych wywołań),
    - Zgłaszany jest czysty błąd walidacji i atomowy reconciler nie modyfikuje dysku.
    """
    for app_name, owner_code in (("AppA", "L2B5"), ("AppB", "L2B5I"), ("AppC", "L5A2")):
        folder = tmp_path / "Applications" / app_name
        folder.mkdir(parents=True)
        (folder / "folder_owner.yaml").write_text(f"owner: {owner_code}\n", encoding="utf-8")
        (folder / "dash.json").write_text(
            json.dumps({"title": f"{app_name} Dash", "schemaVersion": 39, "panels": []}),
            encoding="utf-8",
        )

    # 1. Błąd autoryzacji (exit code 1)
    call_count = 0

    def fake_auth_error(cmd: list[str], *args, **kwargs):
        nonlocal call_count
        call_count += 1
        return MagicMock(returncode=1, stdout="", stderr="401 Unauthorized")

    with patch("subprocess.run", side_effect=fake_auth_error):
        res_auth = reconcile_data_directory(tmp_path, gcx_bin="gcx")

    assert res_auth.has_errors
    assert call_count == 1  # mimo 3 folderów z różnymi kodami: tylko 1 próba połączenia!
    assert res_auth.written_files == []
    assert any("401 Unauthorized" in i.message for i in res_auth.issues)

    # 2. Uszkodzony nie-JSON z API
    json_calls = 0

    def fake_bad_json(cmd: list[str], *args, **kwargs):
        nonlocal json_calls
        json_calls += 1
        return MagicMock(returncode=0, stdout="<html>502 Bad Gateway</html>", stderr="")

    with patch("subprocess.run", side_effect=fake_bad_json):
        res_json = reconcile_data_directory(tmp_path, gcx_bin="gcx")

    assert res_json.has_errors
    assert json_calls == 1
    assert any("Unexpected non-JSON response" in i.message for i in res_json.issues)
