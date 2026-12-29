from pathlib import Path

import pytest

from grafana_normalizer.models import FileKind, ParsedFile
from grafana_normalizer.parser import detect_and_parse
from grafana_normalizer.transformer import (
    CANONICAL_ALERT_API_VERSION,
    build_folder_manifest,
    normalize_alertrule,
    normalize_dashboard,
    normalize_recordingrule,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_build_folder_manifest_root_and_nested() -> None:
    root_folder = build_folder_manifest("PRD - Infrastructure", "f-11111111111111111111")
    assert root_folder["apiVersion"] == "folder.grafana.app/v1"
    assert root_folder["kind"] == "Folder"
    assert root_folder["metadata"] == {"name": "f-11111111111111111111"}
    assert root_folder["spec"]["title"] == "PRD - Infrastructure"

    nested_folder = build_folder_manifest(
        "Usage",
        "f-22222222222222222222",
        parent_uid="f-11111111111111111111",
    )
    assert nested_folder["metadata"]["name"] == "f-22222222222222222222"
    assert nested_folder["metadata"]["annotations"] == {
        "grafana.app/folder": "f-11111111111111111111"
    }


def test_normalize_dashboard_v2_from_example_repo() -> None:
    path = REPO_ROOT / "example_repo/grafana_dirty/PRD - Applications/Series active-1793109192093.json"
    parsed = detect_and_parse(path)

    result = normalize_dashboard(
        parsed,
        folder_uid="f-aaaaaaaaaaaaaaaaaaaa",
        dashboard_uid="d-bbbbbbbbbbbbbbbbbbbb",
    )

    assert result["apiVersion"] == "dashboard.grafana.app/v2"
    assert result["kind"] == "Dashboard"
    # Sprawdzamy czy śmieci serwerowe (uid, resourceVersion, namespace) zniknęły z metadata
    assert result["metadata"] == {
        "name": "d-bbbbbbbbbbbbbbbbbbbb",
        "annotations": {"grafana.app/folder": "f-aaaaaaaaaaaaaaaaaaaa"},
    }
    assert result["spec"]["title"] == "Series active"


def test_normalize_dashboard_classic_v1(tmp_path: Path) -> None:
    parsed = ParsedFile(
        path=tmp_path / "raw.json",
        kind=FileKind.RAW_UI_DASHBOARD,
        title="Classic Dash",
        data={
            "id": 42,
            "uid": "old-uid",
            "version": 7,
            "folderUid": "old-folder",
            "__inputs": [{"name": "DS_PROM"}],
            "title": "Classic Dash",
            "schemaVersion": 39,
            "panels": [],
        },
    )

    result = normalize_dashboard(
        parsed,
        folder_uid="f-12345678901234567890",
        dashboard_uid="d-09876543210987654321",
    )

    assert result["apiVersion"] == "dashboard.grafana.app/v1"
    assert result["metadata"]["name"] == "d-09876543210987654321"
    for stripped in ("id", "uid", "version", "folderUid", "__inputs"):
        assert stripped not in result["spec"]
    assert result["spec"]["title"] == "Classic Dash"


def test_normalize_dashboard_v1beta1_migrates_to_v1(tmp_path: Path) -> None:
    parsed = ParsedFile(
        path=tmp_path / "v1beta1.yaml",
        kind=FileKind.CANONICAL_DASHBOARD,
        title="GreenKube Dash",
        data={
            "apiVersion": "dashboard.grafana.app/v1beta1",
            "kind": "Dashboard",
            "metadata": {"name": "d-74f0077a206555d2f470"},
            "spec": {"title": "GreenKube Dash", "panels": []},
        },
    )
    result = normalize_dashboard(
        parsed,
        folder_uid="f-11111111111111111111",
        dashboard_uid="d-74f0077a206555d2f470",
    )
    assert result["apiVersion"] == "dashboard.grafana.app/v1"
    assert result["spec"]["title"] == "GreenKube Dash"



def test_normalize_alertrule_from_example_repo() -> None:
    path = (
        REPO_ROOT
        / "example_repo/grafana_dirty/PRD - Infrastructure/Usage/"
        "modify-export-Usage alerts-cg2hxgz5619fkd-1793109505220.yaml"
    )
    parsed = detect_and_parse(path)

    result = normalize_alertrule(
        parsed,
        folder_uid="f-cccccccccccccccccccc",
        alert_uid="a-dddddddddddddddddddd",
    )

    assert result["apiVersion"] == CANONICAL_ALERT_API_VERSION
    assert result["kind"] == "AlertRule"
    assert result["metadata"] == {
        "name": "a-dddddddddddddddddddd",
        "annotations": {"grafana.app/folder": "f-cccccccccccccccccccc"},
    }
    spec = result["spec"]
    assert spec["title"] == "Usage alert"
    assert spec["trigger"] == {"interval": "1m"}
    assert spec["expressions"]["A"]["datasourceUID"] == "grafanacloud-usage"
    assert spec["expressions"]["A"]["relativeTimeRange"] == {"from": "600s", "to": "0s"}
    assert spec["expressions"]["C"]["source"] is True
    assert spec["notificationSettings"] == {
        "receiver": "empty",
        "type": "SimplifiedRouting",
    }


def test_normalize_alertrule_enforces_canonical_api_version() -> None:
    parsed = ParsedFile(
        path=Path("alert.yaml"),
        kind=FileKind.RAW_UI_ALERTRULE,
        data={
            "apiVersion": "rules.alerting.grafana.app/legacy-version",
            "kind": "AlertRule",
            "metadata": {"name": "raw-name", "uid": "123"},
            "spec": {"title": "Test Alert", "for": "5m"},
        },
    )
    result = normalize_alertrule(
        parsed,
        folder_uid="f-11111111111111111111",
        alert_uid="a-22222222222222222222",
    )
    assert result["apiVersion"] == CANONICAL_ALERT_API_VERSION
    assert result["metadata"]["name"] == "a-22222222222222222222"
    assert result["metadata"]["annotations"] == {"grafana.app/folder": "f-11111111111111111111"}
    assert result["spec"]["title"] == "Test Alert"


def test_normalize_alertrule_notification_settings_simplified_routing() -> None:
    parsed = ParsedFile(
        path=Path("alert.yaml"),
        kind=FileKind.RAW_UI_ALERTRULE,
        data={
            "apiVersion": 1,
            "groups": [
                {
                    "name": "g1",
                    "interval": "1m",
                    "rules": [
                        {
                            "title": "Slack Alert",
                            "notification_settings": {"receiver": "slack-channel"},
                        }
                    ],
                }
            ],
        },
    )
    result = normalize_alertrule(parsed, "f-11111111111111111111", "a-22222222222222222222")
    assert result["spec"]["notificationSettings"] == {
        "receiver": "slack-channel",
        "type": "SimplifiedRouting",
    }


def test_normalize_recordingrule_k8s_and_raw(tmp_path: Path) -> None:
    """Sprawdza normalizację reguły RecordingRule z formatu k8s (GCX) z oczyszczeniem metadanych."""
    raw_k8s = {
        "apiVersion": "rules.alerting.grafana.app/v0alpha1",
        "kind": "RecordingRule",
        "metadata": {
            "annotations": {
                "grafana.app/folder": "ftjc75",
                "grafana.app/updatedBy": "efeq716xkuy2oe",
                "grafana.app/updatedTimestamp": "2026-11-02T19:37:12Z",
            },
            "name": "eg346hevv6m0wf",
            "namespace": "stacks-1542617",
            "resourceVersion": "1",
            "uid": "4954dac3-74d5-4187-8866-286ee667140a",
        },
        "spec": {
            "title": "recruletest",
            "metric": "recruletest",
            "targetDatasourceUID": "grafanacloud-prom",
            "trigger": {"interval": "1m"},
            "expressions": {
                "A": {
                    "datasourceUID": "grafanacloud-play-prom",
                    "model": {"expr": "avg(rate(http_requests[5m]))"},
                }
            },
        },
    }
    file_path = tmp_path / "raw-recrule.yaml"
    import yaml

    file_path.write_text(yaml.safe_dump(raw_k8s), encoding="utf-8")
    parsed = detect_and_parse(file_path)
    assert parsed.kind == FileKind.RAW_UI_RECORDINGRULE

    res = normalize_recordingrule(
        parsed,
        folder_uid="f-11111111111111111111",
        recordingrule_uid="r-22222222222222222222",
    )
    assert res["apiVersion"] == CANONICAL_ALERT_API_VERSION
    assert res["kind"] == "RecordingRule"
    assert res["metadata"] == {
        "name": "r-22222222222222222222",
        "annotations": {"grafana.app/folder": "f-11111111111111111111"},
    }
    assert res["spec"]["title"] == "recruletest"
    assert res["spec"]["metric"] == "recruletest"
    assert res["spec"]["targetDatasourceUID"] == "grafanacloud-prom"
    assert res["spec"]["expressions"]["A"]["source"] is True
    assert "uid" not in res["metadata"]
    assert "resourceVersion" not in res["metadata"]


def test_normalize_recordingrule_nested_metric_dict(tmp_path: Path) -> None:
    """Sprawdza normalizację reguły RecordingRule ze słownikiem `metric` w `spec` (format eksportu z UI)."""
    raw_ui = {
        "apiVersion": "rules.alerting.grafana.app/v0alpha1",
        "kind": "RecordingRule",
        "metadata": {
            "name": "raw-recording-rule",
            "uid": "raw-recording-rule",
            "resourceVersion": "2",
        },
        "spec": {
            "title": "recruletest",
            "metric": {
                "metric": "recruletest",
                "from": "A",
                "targetDatasourceUid": "grafanacloud-prom",
            },
            "expressions": {
                "A": {
                    "datasourceUID": "grafanacloud-play-prom",
                    "model": {"expr": "rate(http_requests[5m])"},
                }
            },
            "trigger": {"interval": "1m"},
        },
    }
    file_path = tmp_path / "raw-recrule-dict.yaml"
    import yaml

    file_path.write_text(yaml.safe_dump(raw_ui), encoding="utf-8")
    parsed = detect_and_parse(file_path)
    assert parsed.kind == FileKind.RAW_UI_RECORDINGRULE

    res = normalize_recordingrule(
        parsed,
        folder_uid="f-11111111111111111111",
        recordingrule_uid="r-22222222222222222222",
    )
    assert res["apiVersion"] == CANONICAL_ALERT_API_VERSION
    assert res["kind"] == "RecordingRule"
    assert res["metadata"]["name"] == "r-22222222222222222222"
    assert res["metadata"]["annotations"] == {"grafana.app/folder": "f-11111111111111111111"}
    assert res["spec"]["title"] == "recruletest"
    assert res["spec"]["metric"] == "recruletest"
    assert isinstance(res["spec"]["metric"], str)
    assert res["spec"]["targetDatasourceUID"] == "grafanacloud-prom"
    assert res["spec"]["expressions"]["A"]["source"] is True


def test_normalize_alertrule_skips_empty_first_group_and_omits_expr_zero_rtr() -> None:
    """
    Sprawdza bezpośrednie wywołanie `normalize_alertrule` i `normalize_recordingrule`:
    1. Pierwsza grupa z pustą tablicą `rules: []` nie powoduje `IndexError`.
    2. Węzły `__expr__` oraz zakresy `0 -> 0` nie dopisują zbędnego `relativeTimeRange`.
    3. Eksport ze wszystkimi pustymi grupami zgłasza czytelny `ValueError`.
    """
    parsed = ParsedFile(
        path=Path("multi-group.yaml"),
        kind=FileKind.RAW_UI_ALERTRULE,
        data={
            "apiVersion": 1,
            "groups": [
                {"name": "empty", "interval": "1m", "rules": []},
                {
                    "name": "active",
                    "interval": "30s",
                    "rules": [
                        {
                            "title": "High Load",
                            "condition": "B",
                            "data": [
                                {
                                    "refId": "A",
                                    "datasourceUid": "prom-1",
                                    "relativeTimeRange": {"from": 600, "to": 0},
                                    "model": {"expr": "node_load1 > 4"},
                                },
                                {
                                    "refId": "B",
                                    "datasourceUid": "__expr__",
                                    "relativeTimeRange": {"from": 0, "to": 0},
                                    "model": {"type": "threshold"},
                                },
                                {
                                    "refId": "C",
                                    "datasourceUid": "prom-1",
                                    "relativeTimeRange": {"from": 0, "to": 0},
                                    "model": {"expr": "up"},
                                },
                            ],
                        }
                    ],
                },
            ],
        },
    )
    res = normalize_alertrule(parsed, "f-11111111111111111111", "a-22222222222222222222")
    assert res["spec"]["title"] == "High Load"
    assert res["spec"]["trigger"] == {"interval": "30s"}
    assert res["spec"]["expressions"]["A"]["relativeTimeRange"] == {"from": "600s", "to": "0s"}
    assert "relativeTimeRange" not in res["spec"]["expressions"]["B"]
    assert "relativeTimeRange" not in res["spec"]["expressions"]["C"]

    empty_parsed = ParsedFile(
        path=Path("empty-groups.yaml"),
        kind=FileKind.RAW_UI_ALERTRULE,
        data={"apiVersion": 1, "groups": [{"name": "empty", "rules": []}]},
    )
    with pytest.raises(ValueError, match="contains no valid rules"):
        normalize_alertrule(empty_parsed, "f-11111111111111111111", "a-22222222222222222222")
    with pytest.raises(ValueError, match="contains no valid rules"):
        normalize_recordingrule(empty_parsed, "f-11111111111111111111", "r-22222222222222222222")


def test_normalize_alertrule_normalizes_ok_states_to_v1beta1_camel_case() -> None:
    """Sprawdza normalizację `OK` -> `Ok` dla `noDataState` i `execErrState` (eksport UI oraz manifest k8s)."""
    ui_parsed = ParsedFile(
        path=Path("ui-ok-state.yaml"),
        kind=FileKind.RAW_UI_ALERTRULE,
        data={
            "apiVersion": 1,
            "groups": [
                {
                    "name": "g1",
                    "interval": "1m",
                    "rules": [
                        {
                            "title": "OK States UI",
                            "condition": "A",
                            "noDataState": "OK",
                            "execErrState": "OK",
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
        },
    )
    ui_res = normalize_alertrule(ui_parsed, "f-11111111111111111111", "a-22222222222222222222")
    assert ui_res["spec"]["noDataState"] == "Ok"
    assert ui_res["spec"]["execErrState"] == "Ok"

    k8s_parsed = ParsedFile(
        path=Path("k8s-ok-state.yaml"),
        kind=FileKind.RAW_UI_ALERTRULE,
        data={
            "apiVersion": "rules.alerting.grafana.app/v1beta1",
            "kind": "AlertRule",
            "metadata": {"name": "raw-k8s-ok"},
            "spec": {
                "title": "OK State K8s",
                "noDataState": "OK",
                "execErrState": "Error",
                "trigger": {"interval": "1m"},
                "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
            },
        },
    )
    k8s_res = normalize_alertrule(k8s_parsed, "f-11111111111111111111", "a-33333333333333333333")
    assert k8s_res["spec"]["noDataState"] == "Ok"
    assert k8s_res["spec"]["execErrState"] == "Error"
