import json
from pathlib import Path

import pytest
import yaml

from grafana_normalizer.models import FileKind
from grafana_normalizer.parser import detect_and_parse, dump_yaml, load_yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_ignored_non_yaml_json_files(tmp_path: Path) -> None:
    readme = tmp_path / "readme.md"
    readme.write_text("# Hello", encoding="utf-8")

    parsed = detect_and_parse(readme)
    assert parsed.kind == FileKind.IGNORED
    assert parsed.data is None


def test_invalid_corrupted_json_or_non_dict(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")
    parsed_broken = detect_and_parse(broken)
    assert parsed_broken.kind == FileKind.INVALID
    assert parsed_broken.error is not None

    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- item1\n- item2\n", encoding="utf-8")
    parsed_list = detect_and_parse(list_yaml)
    assert parsed_list.kind == FileKind.INVALID


def test_detect_raw_ui_dashboard_v2_from_example_repo() -> None:
    path = REPO_ROOT / "example_repo/grafana_dirty/PRD - Applications/Series active-1793109192093.json"
    parsed = detect_and_parse(path)

    assert parsed.kind == FileKind.RAW_UI_DASHBOARD
    assert parsed.title == "Series active"
    assert parsed.data is not None


def test_detect_raw_ui_dashboard_classic_v1(tmp_path: Path) -> None:
    classic_dash = tmp_path / "classic.json"
    classic_dash.write_text(
        json.dumps({"title": "Classic VM Dashboard", "schemaVersion": 39, "panels": []}),
        encoding="utf-8",
    )

    parsed = detect_and_parse(classic_dash)
    assert parsed.kind == FileKind.RAW_UI_DASHBOARD
    assert parsed.title == "Classic VM Dashboard"


def test_detect_canonical_dashboard(tmp_path: Path) -> None:
    canonical_dash = tmp_path / "series-active.yaml"
    manifest = {
        "apiVersion": "dashboard.grafana.app/v2",
        "kind": "Dashboard",
        "metadata": {
            "name": "d-1234567890abcdef1234",
            "annotations": {"grafana.app/folder": "f-abcdef1234567890abcd"},
        },
        "spec": {"title": "Series active", "elements": {}},
    }
    canonical_dash.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    parsed = detect_and_parse(canonical_dash)
    assert parsed.kind == FileKind.CANONICAL_DASHBOARD
    assert parsed.title == "Series active"


def test_detect_canonical_folder(tmp_path: Path) -> None:
    folder_file = tmp_path / "folder.yaml"
    manifest = {
        "apiVersion": "folder.grafana.app/v1",
        "kind": "Folder",
        "metadata": {"name": "f-abcdef1234567890abcd"},
        "spec": {"title": "PRD - Applications", "description": ""},
    }
    folder_file.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    parsed = detect_and_parse(folder_file)
    assert parsed.kind == FileKind.CANONICAL_FOLDER
    assert parsed.title == "PRD - Applications"


def test_detect_raw_ui_alertrule_from_example_repo() -> None:
    path = (
        REPO_ROOT
        / "example_repo/grafana_dirty/PRD - Infrastructure/Usage/"
        "modify-export-Usage alerts-cg2hxgz5619fkd-1793109505220.yaml"
    )
    parsed = detect_and_parse(path)

    assert parsed.kind == FileKind.RAW_UI_ALERTRULE
    assert parsed.title == "Usage alert"
    assert parsed.data is not None


def test_detect_canonical_alertrule(tmp_path: Path) -> None:
    alert_file = tmp_path / "usage-alert.yaml"
    manifest = {
        "apiVersion": "rules.alerting.grafana.app/v0alpha1",
        "kind": "AlertRule",
        "metadata": {
            "name": "a-1234567890abcdef1234",
            "annotations": {"grafana.app/folder": "f-abcdef1234567890abcd"},
        },
        "spec": {"title": "Usage alert"},
    }
    alert_file.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    parsed = detect_and_parse(alert_file)
    assert parsed.kind == FileKind.CANONICAL_ALERTRULE
    assert parsed.title == "Usage alert"


def test_detect_canonical_and_raw_recordingrule(tmp_path: Path) -> None:
    canonical_file = tmp_path / "r-recruletest.yaml"
    manifest = {
        "apiVersion": "rules.alerting.grafana.app/v0alpha1",
        "kind": "RecordingRule",
        "metadata": {
            "name": "r-1234567890abcdef1234",
            "annotations": {"grafana.app/folder": "f-abcdef1234567890abcd"},
        },
        "spec": {
            "title": "recruletest",
            "metric": "recruletest",
            "targetDatasourceUID": "grafanacloud-prom",
            "expressions": {"A": {}},
        },
    }
    canonical_file.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    parsed = detect_and_parse(canonical_file)
    assert parsed.kind == FileKind.CANONICAL_RECORDINGRULE
    assert parsed.title == "recruletest"

    # Jeśli spec.metric jest dictem lub brak targetDatasourceUID, plik nie jest kanoniczny (wymaga normalizacji)
    raw_file = tmp_path / "r-with-dict-metric.yaml"
    raw_manifest = {
        "apiVersion": "rules.alerting.grafana.app/v0alpha1",
        "kind": "RecordingRule",
        "metadata": {
            "name": "r-1234567890abcdef1234",
            "annotations": {"grafana.app/folder": "f-abcdef1234567890abcd"},
        },
        "spec": {
            "title": "recruletest",
            "metric": {"metric": "recruletest", "from": "A"},
            "targetDatasourceUID": "",
        },
    }
    raw_file.write_text(yaml.safe_dump(raw_manifest), encoding="utf-8")
    parsed_raw = detect_and_parse(raw_file)
    assert parsed_raw.kind == FileKind.RAW_UI_RECORDINGRULE


def test_fast_yaml_roundtrip_preserves_order_unicode_and_blocks_unsafe_tags() -> None:
    """
    Sprawdza `load_yaml` i `dump_yaml` (CSafeLoader / CSafeDumper):
    1. Zachowanie kolejności kluczy (sort_keys=False) i znaków Unicode (polskie znaki, CO₂e).
    2. Odrzucanie niebezpiecznych tagów Pythona (`!!python/...`) tak samo jak `yaml.safe_load`.
    """
    original = {
        "apiVersion": "dashboard.grafana.app/v2",
        "kind": "Dashboard",
        "metadata": {"name": "d-1234567890abcdef1234"},
        "spec": {"title": "Emisja CO₂e — Łódź", "tags": ["infra", "azure"]},
    }
    rendered = dump_yaml(original)
    assert "Emisja CO₂e — Łódź" in rendered
    assert rendered.index("apiVersion:") < rendered.index("kind:") < rendered.index("metadata:")

    reloaded = load_yaml(rendered)
    assert reloaded == original

    with pytest.raises(yaml.YAMLError):
        load_yaml("!!python/object/apply:os.system ['echo pwned']")
