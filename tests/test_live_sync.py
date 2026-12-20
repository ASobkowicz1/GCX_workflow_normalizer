"""Zestaw testów jednostkowych i integracyjnych dla zunifikowanego trybu `--live` (Live Drift Auditor & Reconciler)."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from grafana_normalizer.cli import main as cli_main
from grafana_normalizer.live_state import (
    LiveGrafanaResource,
    canonicalize_spec,
    fetch_live_managed_resources,
    is_managed_uid,
)
from grafana_normalizer.models import PlanActionType
from grafana_normalizer.planner import (
    build_gcx_delta_commands,
    build_live_state_plan,
    format_terraform_summary,
)
from grafana_normalizer.reconciler import reconcile_data_directory


def _create_sample_local_repo(repo_dir: Path) -> Path:
    """Tworzy znormalizowaną strukturę repozytorium z folderem PRD i dashboardem d-test."""
    data_dir = repo_dir / "grafana" / "PRD"
    data_dir.mkdir(parents=True)
    raw_dash = data_dir / "dash.json"
    raw_dash.write_text(
        json.dumps(
            {
                "title": "Production Overview",
                "schemaVersion": 39,
                "panels": [{"id": 1, "title": "CPU Rate"}],
            }
        ),
        encoding="utf-8",
    )
    reconcile_data_directory(repo_dir / "grafana")
    return repo_dir


def test_is_managed_uid_protection() -> None:
    """
    Sprawdza filtr `is_managed_uid`:
    Tylko identyfikatory wygenerowane deterministycznie przez nasze repozytorium (f-/d-/a- + 20 znaków hex)
    są uznawane za zarządzane. Wszystkie zasoby utworzone ręcznie w UI Grafany są w 100% chronione!
    """
    assert is_managed_uid("f-1234567890abcdef1234") is True
    assert is_managed_uid("d-abcdef0123456789abcd") is True
    assert is_managed_uid("a-00000000000000000000") is True
    assert is_managed_uid("r-11111111111111111111") is True

    # Ręcznie utworzone w UI Grafany lub o innym formacie:
    assert is_managed_uid("ad-hoc-dashboard") is False
    assert is_managed_uid("manual_folder_prd") is False
    assert is_managed_uid("user-dashboard-12345") is False
    assert is_managed_uid("f-short") is False
    assert is_managed_uid("d-tooooooooooo-loooooong-hex-12345678901234567890") is False


def test_canonicalize_spec_go_durations_and_server_defaults() -> None:
    """
    Sprawdza, czy canonicalize_spec poprawnie ujednolica formaty czasowe Go oraz usuwa domyślne pola omitempty.
    Różnice w formatowaniu czasu (np. '1m' vs '60s' vs '1m0s') nie mogą powodować fałszywych zmian (~ UPDATE).
    """
    spec_from_git = {
        "title": "CPU High",
        "for": "1m",
        "trigger": {"interval": "30s"},
        "expressions": {
            "A": {
                "model": {"expr": "rate(cpu[5m]) > 0.8"},
                "relativeTimeRange": {"from": "600s", "to": "0s"},
            }
        },
    }

    spec_from_grafana_api = {
        "title": "CPU High",
        "for": "60s",  # API zwróciło w sekundach zamiast w minutach
        "trigger": {"interval": "30s"},
        "id": 999,  # Śmieci serwerowe dopisane przez Grafanę
        "uid": "a-12345678901234567890",
        "version": 4,
        "expressions": {
            "A": {
                "model": {
                    "expr": "rate(cpu[5m]) > 0.8",
                    "hide": False,  # Domyślne pole Go omitempty
                    "maxDataPoints": 100,
                },
                "relativeTimeRange": {"from": "10m0s", "to": "0s"},  # 10m0s == 600s
            }
        },
    }

    canon_git = canonicalize_spec("AlertRule", spec_from_git)
    canon_api = canonicalize_spec("AlertRule", spec_from_grafana_api)

    assert canon_git == canon_api  # Pełna zgodność semantyczna, zero fałszywego driftu!


def test_canonicalize_spec_recording_rule() -> None:
    """Sprawdza ujednolicanie specyfikacji dla RecordingRule (czasy trwania i domyślne parametry)."""
    spec_git = {
        "title": "recruletest",
        "metric": "recruletest",
        "targetDatasourceUID": "grafanacloud-prom",
        "trigger": {"interval": "1m"},
        "expressions": {
            "A": {
                "datasourceUID": "grafanacloud-play-prom",
                "model": {"expr": "avg(alloy)"},
                "relativeTimeRange": {"from": "600s", "to": "0s"},
                "source": True,
            }
        },
    }
    spec_api = {
        "title": "recruletest",
        "metric": "recruletest",
        "targetDatasourceUID": "grafanacloud-prom",
        "trigger": {"interval": "60s"},
        "expressions": {
            "A": {
                "datasourceUID": "grafanacloud-play-prom",
                "model": {"expr": "avg(alloy)"},
                "relativeTimeRange": {"from": "10m0s", "to": "0s"},
                "source": True,
            }
        },
    }
    canon_git = canonicalize_spec("RecordingRule", spec_git)
    canon_api = canonicalize_spec("RecordingRule", spec_api)
    assert canon_git == canon_api


def test_live_sync_plan_create_when_missing_in_grafana(tmp_path: Path) -> None:
    """
    Zasób istnieje w repozytorium (grafana/), ale brak go w Grafana Cloud.
    Plan powinien wyznaczyć akcję CREATE dla folderu oraz dashboardu.
    """
    repo = _create_sample_local_repo(tmp_path / "repo")

    # Żywy stan Grafany jest pusty
    live_resources: dict[tuple[str, str], LiveGrafanaResource] = {}

    plan = build_live_state_plan(repo_root=repo, live_resources=live_resources, data_subdir="grafana")

    assert len(plan.to_add) == 2  # Folder PRD + Dashboard Production Overview
    assert len(plan.to_change) == 0
    assert len(plan.to_destroy) == 0
    assert plan.to_add[0].kind == "Folder"
    assert plan.to_add[1].kind == "Dashboard"

    summary = format_terraform_summary(plan, is_apply=False)
    assert "Plan: 2 to add, 0 to change, 0 to destroy." in summary
    assert '+ Folder     "PRD"' in summary
    assert '+ Dashboard  "PRD/Production Overview"' in summary


def test_live_sync_plan_zero_changes_when_matching(tmp_path: Path) -> None:
    """
    Zasób w repozytorium jest identyczny ze stanem w chmurze Grafany.
    Plan powinien zawierać dokładnie 0 zmian (zero zapytań modyfikujących API).
    """
    repo = _create_sample_local_repo(tmp_path / "repo")
    dash_file = repo / "grafana" / "PRD" / "d-production-overview.yaml"
    folder_file = repo / "grafana" / "PRD" / "folder.yaml"

    dash_doc = yaml.safe_load(dash_file.read_text(encoding="utf-8"))
    folder_doc = yaml.safe_load(folder_file.read_text(encoding="utf-8"))

    dash_name = dash_doc["metadata"]["name"]
    folder_name = folder_doc["metadata"]["name"]

    live_resources = {
        ("Folder", folder_name): LiveGrafanaResource(
            kind="Folder",
            name=folder_name,
            title="PRD",
            folder_uid=None,
            spec=canonicalize_spec("Folder", folder_doc["spec"]),
        ),
        ("Dashboard", dash_name): LiveGrafanaResource(
            kind="Dashboard",
            name=dash_name,
            title="Production Overview",
            folder_uid=folder_name,
            spec=canonicalize_spec("Dashboard", dash_doc["spec"]),
        ),
    }

    plan = build_live_state_plan(repo_root=repo, live_resources=live_resources, data_subdir="grafana")
    assert len(plan.items) == 0

    summary = format_terraform_summary(plan, is_apply=False, is_live=True)
    assert "No changes. Grafana state matches repository (0 to add, 0 to change, 0 to destroy)." in summary


def test_live_sync_plan_update_on_drift(tmp_path: Path) -> None:
    """
    Wykrycie driftu: ktoś zmienił w UI Grafany specyfikację dashboardu (np. dodał dodatkowy panel).
    Plan powinien wyznaczyć akcję ~ UPDATE dla tego dashboardu, aby przywrócić stan z repozytorium.
    """
    repo = _create_sample_local_repo(tmp_path / "repo")
    dash_file = repo / "grafana" / "PRD" / "d-production-overview.yaml"
    folder_file = repo / "grafana" / "PRD" / "folder.yaml"

    dash_doc = yaml.safe_load(dash_file.read_text(encoding="utf-8"))
    folder_doc = yaml.safe_load(folder_file.read_text(encoding="utf-8"))

    dash_name = dash_doc["metadata"]["name"]
    folder_name = folder_doc["metadata"]["name"]

    # W Grafanie ktoś w UI dodał drugi panel (Drift!)
    drifted_spec = {
        "title": "Production Overview",
        "panels": [{"id": 1, "title": "CPU Rate"}, {"id": 2, "title": "Drifted Panel in UI"}],
    }

    live_resources = {
        ("Folder", folder_name): LiveGrafanaResource(
            kind="Folder",
            name=folder_name,
            title="PRD",
            folder_uid=None,
            spec=canonicalize_spec("Folder", folder_doc["spec"]),
        ),
        ("Dashboard", dash_name): LiveGrafanaResource(
            kind="Dashboard",
            name=dash_name,
            title="Production Overview",
            folder_uid=folder_name,
            spec=canonicalize_spec("Dashboard", drifted_spec),
        ),
    }

    plan = build_live_state_plan(repo_root=repo, live_resources=live_resources, data_subdir="grafana")
    assert len(plan.to_change) == 1
    assert plan.to_change[0].action == PlanActionType.UPDATE
    assert plan.to_change[0].title == "Production Overview"
    assert len(plan.to_add) == 0
    assert len(plan.to_destroy) == 0

    cmds = build_gcx_delta_commands(plan, gcx_bin="./gcx", dry_run=False)
    # 0) Pre-flight validate, 1) Push dashboardu z Git (naprawa driftu)
    assert len(cmds) == 2
    assert cmds[0][:3] == ["./gcx", "resources", "validate"]
    assert cmds[1][:3] == ["./gcx", "resources", "push"]
    assert "grafana/PRD/d-production-overview.yaml" in cmds[1]


def test_live_sync_plan_destroy_only_for_managed_uids(tmp_path: Path) -> None:
    """
    W Grafanie istnieją zasoby, których nie ma w repozytorium:
    1. Zasób z zarządzanym UID (`d-11111111111111111111`) -> powinien zostać zaplanowany do skasowania (- DESTROY).
    2. Zasób ręczny z UI (`manual-dashboard-uid`) -> filtr is_managed_uid() chroni go w 100%!
    """
    repo = tmp_path / "repo"
    (repo / "grafana").mkdir(parents=True)

    managed_orphan_uid = "d-11111111111111111111"
    live_resources = {
        ("Dashboard", managed_orphan_uid): LiveGrafanaResource(
            kind="Dashboard",
            name=managed_orphan_uid,
            title="Old Managed Dash",
            folder_uid=None,
            spec={"title": "Old Managed Dash"},
        ),
        ("Dashboard", "manual-dashboard-uid"): LiveGrafanaResource(
            kind="Dashboard",
            name="manual-dashboard-uid",
            title="Manual UI Dash",
            folder_uid=None,
            spec={"title": "Manual UI Dash"},
        ),
        ("Folder", "manual-folder-uid"): LiveGrafanaResource(
            kind="Folder",
            name="manual-folder-uid",
            title="Manual UI Folder",
            folder_uid=None,
            spec={"title": "Manual UI Folder"},
        ),
    }

    plan = build_live_state_plan(repo_root=repo, live_resources=live_resources, data_subdir="grafana")

    assert len(plan.to_destroy) == 1
    assert plan.to_destroy[0].name == managed_orphan_uid
    assert plan.to_destroy[0].action == PlanActionType.DESTROY
    assert all(item.name != "manual-dashboard-uid" for item in plan.items)
    assert all(item.name != "manual-folder-uid" for item in plan.items)

    cmds = build_gcx_delta_commands(plan, gcx_bin="./gcx", dry_run=False)
    assert len(cmds) == 1
    assert cmds[0] == ["./gcx", "resources", "delete", f"dashboards/{managed_orphan_uid}", "-y"]


def test_fetch_live_managed_resources_with_mocked_gcx_pull(tmp_path: Path) -> None:
    """
    Sprawdza działanie `fetch_live_managed_resources` z atrapą (mockiem) wywołania `gcx resources pull`.
    Weryfikujemy odczytanie plików JSON i odfiltrowanie zasobów niezarządzanych.
    """
    managed_dash_uid = "d-22222222222222222222"
    unmanaged_dash_uid = "ad-hoc-user-dashboard"

    def fake_subprocess_run(cmd: list[str], *args, **kwargs):
        # Pobieramy ścieżkę katalogu tymczasowego przekazaną po fladze -p
        tmp_idx = cmd.index("-p") + 1
        tmp_dir = Path(cmd[tmp_idx])

        # Tworzymy 1 zasób zarządzany
        (tmp_dir / "managed.json").write_text(
            json.dumps(
                {
                    "kind": "Dashboard",
                    "metadata": {"name": managed_dash_uid},
                    "spec": {"title": "Managed Dash"},
                }
            ),
            encoding="utf-8",
        )
        # Tworzymy 1 zasób ręczny niezarządzany
        (tmp_dir / "unmanaged.json").write_text(
            json.dumps(
                {
                    "kind": "Dashboard",
                    "metadata": {"name": unmanaged_dash_uid},
                    "spec": {"title": "Unmanaged Dash"},
                }
            ),
            encoding="utf-8",
        )
        res = MagicMock()
        res.returncode = 0
        res.stdout = "pulled successfully"
        res.stderr = ""
        return res

    with patch("subprocess.run", side_effect=fake_subprocess_run):
        resources = fetch_live_managed_resources(gcx_bin="gcx")

    assert len(resources) == 1
    assert ("Dashboard", managed_dash_uid) in resources
    assert ("Dashboard", unmanaged_dash_uid) not in resources


def test_live_sync_cli_plan_summary_file(tmp_path: Path) -> None:
    """
    Sprawdza uruchomienie zunifikowanego CLI `grafana_normalizer plan --live --summary-file`:
    - Wykonuje wyłącznie read-only `gcx resources pull` (bez zbędnego końcowego `gcx validate`),
    - Zapisuje kompletny raport driftu do `--summary-file`,
    - Odrzuca sprzeczną kombinację `--live --skip-gcx`.
    """
    repo = _create_sample_local_repo(tmp_path / "repo")
    summary_file = repo / "plan-summary.md"
    called_cmds: list[list[str]] = []

    def fake_subprocess_run(cmd: list[str], *args, **kwargs):
        called_cmds.append(cmd)
        res = MagicMock()
        res.returncode = 0
        res.stdout = ""
        res.stderr = ""
        return res

    with patch("subprocess.run", side_effect=fake_subprocess_run):
        exit_code = cli_main(
            [
                "plan",
                "--live",
                "--repo-root",
                str(repo),
                "--data-dir",
                "grafana",
                "--gcx-bin",
                "gcx",
                "--summary-file",
                str(summary_file),
            ]
        )

    assert exit_code == 0
    assert len(called_cmds) == 1
    assert called_cmds[0][:3] == ["gcx", "resources", "pull"]
    assert summary_file.exists()
    content = summary_file.read_text(encoding="utf-8")
    assert "## Deploy grafana-observability (TF-style)" in content
    assert "Plan: 2 to add" in content

    with pytest.raises(SystemExit) as exc_info:
        cli_main(["plan", "--live", "--skip-gcx"])
    assert exc_info.value.code == 2


def test_live_sync_folder_owner_yaml_and_drift_detection(tmp_path: Path) -> None:
    """
    Sprawdza obsługę `folder_owner.yaml` oraz wykrywanie driftu `metadata.ownerReferences` w trybie `--live`:
    - `reconcile_data_directory` rozwiązuje `owner: L5A2` przez `gcx api` do `folder.yaml`.
    - `fetch_live_managed_resources` odczytuje `owner_team_uid` z żywego folderu.
    - Różnica właściciela między repozytorium a Grafaną planuje `~ UPDATE Folder`, a zgodność daje 0 zmian.
    """
    repo = tmp_path / "repo"
    app_dir = repo / "grafana" / "Applications"
    app_dir.mkdir(parents=True)
    (app_dir / "folder_owner.yaml").write_text("owner: L5A2\n", encoding="utf-8")
    (app_dir / "dash.json").write_text(
        json.dumps({"title": "App Dash", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    def fake_gcx_api(cmd: list[str], *args, **kwargs):
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        res.stdout = json.dumps(
            {
                "totalCount": 1,
                "teams": [{"uid": "dfmgiscb45csgf", "name": "Cloud Operations Team | L5A2"}],
            }
        )
        return res

    with patch("subprocess.run", side_effect=fake_gcx_api):
        rec = reconcile_data_directory(repo / "grafana", gcx_bin="gcx")

    assert not rec.has_errors
    folder_doc = yaml.safe_load((app_dir / "folder.yaml").read_text(encoding="utf-8"))
    dash_doc = yaml.safe_load((app_dir / "d-app-dash.yaml").read_text(encoding="utf-8"))
    folder_uid = folder_doc["metadata"]["name"]
    dash_uid = dash_doc["metadata"]["name"]
    assert folder_doc["metadata"]["ownerReferences"] == [
        {
            "apiVersion": "iam.grafana.app/v0alpha1",
            "kind": "Team",
            "name": "dfmgiscb45csgf",
            "uid": "dfmgiscb45csgf",
        }
    ]

    # 1. W Grafanie ktoś w UI usunął właściciela folderu -> wykryty drift (~ UPDATE Folder)
    live_missing_owner = {
        ("Folder", folder_uid): LiveGrafanaResource(
            kind="Folder",
            name=folder_uid,
            title="Applications",
            folder_uid=None,
            spec=canonicalize_spec("Folder", folder_doc["spec"]),
            owner_team_uid=None,
        ),
        ("Dashboard", dash_uid): LiveGrafanaResource(
            kind="Dashboard",
            name=dash_uid,
            title="App Dash",
            folder_uid=folder_uid,
            spec=canonicalize_spec("Dashboard", dash_doc["spec"]),
        ),
    }
    plan_drift = build_live_state_plan(
        repo_root=repo, live_resources=live_missing_owner, data_subdir="grafana"
    )
    assert len(plan_drift.to_change) == 1
    assert plan_drift.to_change[0].kind == "Folder"
    assert plan_drift.to_change[0].name == folder_uid

    # 2. Stan pobrany przez `gcx resources pull` z pasującym `ownerReferences` -> 0 zmian
    def fake_pull(cmd: list[str], *args, **kwargs):
        tmp_dir = Path(cmd[cmd.index("-p") + 1])
        (tmp_dir / "folder.json").write_text(json.dumps(folder_doc), encoding="utf-8")
        (tmp_dir / "dash.json").write_text(json.dumps(dash_doc), encoding="utf-8")
        res = MagicMock()
        res.returncode = 0
        res.stdout = "pulled"
        res.stderr = ""
        return res

    with patch("subprocess.run", side_effect=fake_pull):
        fetched_live = fetch_live_managed_resources(gcx_bin="gcx")

    assert fetched_live[("Folder", folder_uid)].owner_team_uid == "dfmgiscb45csgf"
    plan_synced = build_live_state_plan(
        repo_root=repo, live_resources=fetched_live, data_subdir="grafana"
    )
    assert plan_synced.items == []


def test_canonicalize_spec_dashboard_ignores_server_defaults_and_detects_real_drift() -> None:
    """
    Sprawdza, że kanonizacja `Dashboard` ignoruje domyślne pola dopisywane przez serwer Grafany
    (wbudowane `Annotations & Alerts`, `schemaVersion`, puste `links`/`tags`, `editable: True`, itp.),
    natomiast nadal wyłapuje realny drift (np. zmianę panelu, tagu lub `editable: False`).
    """
    spec_git = {
        "title": "Checkout Overview",
        "schemaVersion": 39,
        "panels": [{"id": 1, "title": "Latency"}],
    }
    spec_from_grafana = {
        "title": "Checkout Overview",
        "schemaVersion": 41,  # Zmigrowane automatycznie przez backend Grafany
        "iteration": 1734000000000,
        "id": 77,
        "uid": "d-1234567890abcdef1234",
        "version": 5,
        "editable": True,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 0,
        "liveNow": False,
        "preload": False,
        "weekStart": "",
        "description": "",
        "tags": [],
        "links": [],
        "templating": {"list": []},
        "annotations": {
            "list": [
                {
                    "builtIn": 1,
                    "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                    "enable": True,
                    "hide": True,
                    "name": "Annotations & Alerts",
                    "type": "dashboard",
                }
            ]
        },
        "panels": [{"id": 1, "title": "Latency"}],
    }

    assert canonicalize_spec("Dashboard", spec_git) == canonicalize_spec(
        "Dashboard", spec_from_grafana
    )

    # Realny drift v1 (np. wyłączona edycja) musi zostać wykryty
    drifted = {**spec_from_grafana, "editable": False}
    assert canonicalize_spec("Dashboard", spec_git) != canonicalize_spec("Dashboard", drifted)

    # Dashboard v2: `annotations` to lista obiektów AnnotationQuery, a zmienne to `variables: []`
    spec_v2_git = {
        "title": "Active users",
        "elements": {"panel-1": {"kind": "Panel", "spec": {"title": "Users"}}},
    }
    spec_v2_from_grafana = {
        "title": "Active users",
        "editable": True,
        "liveNow": False,
        "preload": False,
        "links": [],
        "tags": [],
        "variables": [],
        "annotations": [
            {
                "kind": "AnnotationQuery",
                "spec": {
                    "builtIn": True,
                    "enable": True,
                    "hide": True,
                    "name": "Annotations & Alerts",
                },
            }
        ],
        "elements": {"panel-1": {"kind": "Panel", "spec": {"title": "Users"}}},
    }
    assert canonicalize_spec("Dashboard", spec_v2_git) == canonicalize_spec(
        "Dashboard", spec_v2_from_grafana
    )

    # Własna adnotacja v2 nie może zostać usunięta i musi wyzwolić drift
    spec_v2_custom_ann = {
        **spec_v2_from_grafana,
        "annotations": [
            *spec_v2_from_grafana["annotations"],
            {"kind": "AnnotationQuery", "spec": {"builtIn": False, "name": "Deployments"}},
        ],
    }
    assert canonicalize_spec("Dashboard", spec_v2_git) != canonicalize_spec(
        "Dashboard", spec_v2_custom_ann
    )


def test_cli_deploy_live_mode_repairs_drift_and_deletes_managed_orphan(tmp_path: Path) -> None:
    """Sprawdza pełne przejście CLI `grafana_normalizer deploy --live`: pull -> plan -> validate -> push -> delete."""
    repo = _create_sample_local_repo(tmp_path / "repo")
    folder_doc = yaml.safe_load((repo / "grafana" / "PRD" / "folder.yaml").read_text(encoding="utf-8"))
    dash_doc = yaml.safe_load(
        (repo / "grafana" / "PRD" / "d-production-overview.yaml").read_text(encoding="utf-8")
    )
    orphan_uid = "d-99999999999999999999"
    drifted_dash = {
        **dash_doc,
        "spec": {**dash_doc["spec"], "panels": [{"id": 99, "title": "Manual Drift"}]},
    }

    executed_cmds: list[list[str]] = []

    def fake_gcx(cmd: list[str], *args, **kwargs):
        executed_cmds.append(cmd)
        res = MagicMock(returncode=0, stdout="✔ ok", stderr="")
        if len(cmd) >= 3 and cmd[1] == "resources" and cmd[2] == "pull":
            tmp_dir = Path(cmd[cmd.index("-p") + 1])
            (tmp_dir / "folder.json").write_text(json.dumps(folder_doc), encoding="utf-8")
            (tmp_dir / "dash.json").write_text(json.dumps(drifted_dash), encoding="utf-8")
            (tmp_dir / "orphan.json").write_text(
                json.dumps(
                    {
                        "kind": "Dashboard",
                        "metadata": {"name": orphan_uid},
                        "spec": {"title": "Orphan Dash"},
                    }
                ),
                encoding="utf-8",
            )
            (tmp_dir / "manual.json").write_text(
                json.dumps(
                    {
                        "kind": "Dashboard",
                        "metadata": {"name": "manual-ui-dash"},
                        "spec": {"title": "Manual Dash"},
                    }
                ),
                encoding="utf-8",
            )
        return res

    summary_file = tmp_path / "live_deploy.md"
    with patch("subprocess.run", side_effect=fake_gcx):
        rc = cli_main(
            [
                "deploy",
                "--live",
                "--repo-root",
                str(repo),
                "--data-dir",
                "grafana",
                "--gcx-bin",
                "gcx",
                "--summary-file",
                str(summary_file),
            ]
        )

    assert rc == 0
    assert executed_cmds[0][:3] == ["gcx", "resources", "pull"]
    assert executed_cmds[1] == [
        "gcx",
        "resources",
        "validate",
        "-p",
        "grafana/PRD/d-production-overview.yaml",
    ]
    assert executed_cmds[2] == [
        "gcx",
        "resources",
        "push",
        "-p",
        "grafana/PRD/d-production-overview.yaml",
    ]
    assert executed_cmds[3] == ["gcx", "resources", "delete", f"dashboards/{orphan_uid}", "-y"]
    summary_text = summary_file.read_text(encoding="utf-8")
    assert "Apply: 0 added, 1 changed, 1 destroyed." in summary_text
    assert "manual-ui-dash" not in summary_text
