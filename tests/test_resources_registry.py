"""Testy modułowego rejestru zasobów (`REGISTRY`), zasobów globalnych w `operations/` oraz rozszerzalności bez zmian w core."""

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import yaml

from grafana_normalizer.cli import main as cli_main
from grafana_normalizer.live_state import fetch_live_managed_resources
from grafana_normalizer.models import FileKind, IssueSeverity, ParsedFile, PlanActionType
from grafana_normalizer.paths import generate_uid, is_managed_uid
from grafana_normalizer.planner import (
    build_delta_plan,
    build_gcx_delta_commands,
    build_live_state_plan,
)
from grafana_normalizer.reconciler import (
    reconcile_data_directory,
    reconcile_operations_directory,
)
from grafana_normalizer.resources import REGISTRY, ResourceHandler, ResourceScope


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


class _DummyContactPointHandler(ResourceHandler):
    """Przykładowy zasób GLOBAL (`operations/contactpoints/`) dodany bez jakiejkolwiek zmiany w core."""

    kind = "ContactPoint"
    api_group = "notifications.alerting.grafana.app"
    gcx_plural = "contactpoints"
    uid_prefix = "cp"
    scope = ResourceScope.GLOBAL
    apply_priority = 15

    def detect(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
        has_server_fields: bool,
    ) -> ParsedFile | None:
        api_version = str(data.get("apiVersion", ""))
        if api_version.startswith(f"{self.api_group}/") and data.get("kind") == self.kind:
            raw_meta = data.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            meta_name = str(meta.get("name", ""))
            raw_spec = data.get("spec")
            spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
            title = spec.get("title")
            if not isinstance(title, str) or not title.strip():
                return ParsedFile(
                    path=file_path,
                    kind=FileKind.INVALID,
                    data=data,
                    error="ContactPoint is missing a valid spec.title",
                )
            is_canonical = self.is_canonical_manifest(file_ext, meta_name, has_server_fields)
            return ParsedFile(
                path=file_path,
                kind=FileKind.CANONICAL_RESOURCE if is_canonical else FileKind.RAW_RESOURCE,
                data=data,
                title=title.strip(),
                resource_kind=self.kind,
                is_raw=not is_canonical,
            )
        return None

    def normalize(
        self,
        parsed: ParsedFile,
        resource_uid: str,
        folder_uid: str | None = None,
    ) -> dict[str, Any]:
        raw_spec = parsed.data.get("spec") if parsed.data else {}
        spec: dict[str, Any] = dict(raw_spec) if isinstance(raw_spec, dict) else {}
        return {
            "apiVersion": f"{self.api_group}/v1beta1",
            "kind": self.kind,
            "metadata": {"name": resource_uid},
            "spec": spec,
        }


class _DummyVariableHandler(ResourceHandler):
    """Przykładowy zasób FOLDER (`grafana/...`) dodany bez jakiejkolwiek zmiany w core."""

    kind = "Variable"
    api_group = "dashboard.grafana.app"
    gcx_plural = "variables"
    uid_prefix = "v"
    scope = ResourceScope.FOLDER
    apply_priority = 20

    def detect(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
        has_server_fields: bool,
    ) -> ParsedFile | None:
        api_version = str(data.get("apiVersion", ""))
        if api_version.startswith(f"{self.api_group}/") and data.get("kind") == self.kind:
            raw_meta = data.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            meta_name = str(meta.get("name", ""))
            raw_spec = data.get("spec")
            spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
            title = spec.get("title")
            if not isinstance(title, str) or not title.strip():
                return ParsedFile(
                    path=file_path,
                    kind=FileKind.INVALID,
                    data=data,
                    error="Variable is missing a valid spec.title",
                )
            is_canonical = self.is_canonical_manifest(file_ext, meta_name, has_server_fields)
            return ParsedFile(
                path=file_path,
                kind=FileKind.CANONICAL_RESOURCE if is_canonical else FileKind.RAW_RESOURCE,
                data=data,
                title=title.strip(),
                resource_kind=self.kind,
                is_raw=not is_canonical,
            )
        return None

    def normalize(
        self,
        parsed: ParsedFile,
        resource_uid: str,
        folder_uid: str | None = None,
    ) -> dict[str, Any]:
        raw_spec = parsed.data.get("spec") if parsed.data else {}
        spec: dict[str, Any] = dict(raw_spec) if isinstance(raw_spec, dict) else {}
        return {
            "apiVersion": f"{self.api_group}/v2beta1",
            "kind": self.kind,
            "metadata": {
                "name": resource_uid,
                "annotations": {"grafana.app/folder": folder_uid or ""},
            },
            "spec": spec,
        }


def test_custom_global_and_folder_resources_end_to_end_without_core_changes(tmp_path: Path) -> None:
    """
    Dowodzi modułowości architektury `ResourceHandler`:
    Rejestracja nowych zasobów `ContactPoint` (GLOBAL -> `operations/contactpoints/`) oraz
    `Variable` (FOLDER -> `grafana/...`) automatycznie działa w całym cyklu:
    1. Normalizacja, deterministyczne UID z pełnej ścieżki, brak `folder.yaml` w `operations/`.
    2. Pluginy `mutating/` i `validating/`.
    3. Git diff (`CREATE` / `UPDATE` / `DESTROY`) + topologiczna kolejność `push` i `delete` wg `apply_priority`.
    4. Zunifikowany tryb `--live` (`fetch_live_managed_resources` + `build_live_state_plan`).
    """
    cp_handler = _DummyContactPointHandler()
    var_handler = _DummyVariableHandler()
    REGISTRY.register(cp_handler)
    REGISTRY.register(var_handler)

    try:
        assert is_managed_uid("cp-1234567890abcdef1234") is True
        assert is_managed_uid("v-1234567890abcdef1234") is True
        assert "contactpoints" in REGISTRY.gcx_pull_plurals()
        assert "variables" in REGISTRY.gcx_pull_plurals()

        repo = tmp_path / "repo"
        app_dir = repo / "grafana" / "Applications" / "Checkout"
        cp_dir = repo / "operations" / "contactpoints"
        app_dir.mkdir(parents=True)
        cp_dir.mkdir(parents=True)

        _git(repo, "init")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test User")
        (repo / ".gitignore").write_text("*.md\n", encoding="utf-8")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-m", "Empty init")

        # Dodajemy ContactPoint (GLOBAL), Variable (FOLDER) oraz AlertRule (FOLDER)
        raw_cp = {
            "apiVersion": "notifications.alerting.grafana.app/v1beta1",
            "kind": "ContactPoint",
            "metadata": {"name": "raw-cp", "uid": "server-uid"},
            "spec": {"title": "Slack Oncall", "type": "slack"},
        }
        raw_var = {
            "apiVersion": "dashboard.grafana.app/v2beta1",
            "kind": "Variable",
            "metadata": {"name": "raw-var", "uid": "server-var"},
            "spec": {"title": "Cluster Env", "query": "label_values(env)"},
        }
        raw_alert = {
            "apiVersion": "rules.alerting.grafana.app/v1beta1",
            "kind": "AlertRule",
            "metadata": {"name": "raw-alert", "uid": "server-alert"},
            "spec": {
                "title": "Checkout Errors",
                "trigger": {"interval": "1m"},
                "expressions": {"A": {"source": True, "model": {"expr": "up == 0"}}},
            },
        }
        (cp_dir / "raw-cp.json").write_text(json.dumps(raw_cp), encoding="utf-8")
        (app_dir / "raw-var.yaml").write_text(yaml.safe_dump(raw_var), encoding="utf-8")
        (app_dir / "raw-alert.yaml").write_text(yaml.safe_dump(raw_alert), encoding="utf-8")

        # Pluginy testowe (mutating + validating dla ContactPoint w `operations/`)
        plugins_dir = tmp_path / "plugins"
        (plugins_dir / "mutating").mkdir(parents=True)
        (plugins_dir / "validating").mkdir(parents=True)
        (plugins_dir / "mutating" / "01_mark_cp.py").write_text(
            "def mutate(manifest, ctx):\n"
            "    if ctx.kind == 'ContactPoint':\n"
            "        manifest['spec']['managedBy'] = ctx.canonical_folder\n",
            encoding="utf-8",
        )
        (plugins_dir / "validating" / "01_check_cp.py").write_text(
            "def validate(manifest, ctx):\n"
            "    if ctx.kind == 'ContactPoint' and manifest['spec'].get('type') != 'slack':\n"
            "        return [ctx.error('Only slack contact points allowed')]\n"
            "    return []\n",
            encoding="utf-8",
        )

        # 1. Tryb `plan` (Git diff) przez zunifikowane CLI
        summary_file = repo / "plan.md"
        exit_plan = cli_main(
            [
                "plan",
                "--repo-root",
                str(repo),
                "--data-dir",
                "grafana",
                "--operations-dir",
                "operations",
                "--base-ref",
                "HEAD",
                "--plugins-dir",
                str(plugins_dir),
                "--skip-gcx",
                "--summary-file",
                str(summary_file),
            ]
        )
        assert exit_plan == 0

        # Weryfikacja plików i deterministycznego UID z pełnej ścieżki
        cp_file = cp_dir / "cp-slack-oncall.yaml"
        var_file = app_dir / "v-cluster-env.yaml"
        alert_file = app_dir / "a-checkout-errors.yaml"
        assert cp_file.exists()
        assert var_file.exists()
        assert alert_file.exists()
        # W `operations/` nie powstaje `folder.yaml`!
        assert not (cp_dir / "folder.yaml").exists()
        assert not (repo / "operations" / "folder.yaml").exists()

        cp_doc = yaml.safe_load(cp_file.read_text(encoding="utf-8"))
        expected_cp_uid = generate_uid("cp", "operations/contactpoints", "Slack Oncall")
        assert cp_doc["metadata"]["name"] == expected_cp_uid
        assert "annotations" not in cp_doc["metadata"]
        assert cp_doc["spec"]["managedBy"] == "operations/contactpoints"

        # 2. Kolejność topologiczna komend `push`: Folder(10) -> ContactPoint(15) -> Variable(20) -> AlertRule(30)
        plan_create = build_delta_plan(
            repo,
            data_subdir="grafana",
            operations_subdir="operations",
            base_ref="HEAD",
        )
        cmds_create = build_gcx_delta_commands(plan_create, gcx_bin="./gcx", dry_run=False)
        push_cmd = cmds_create[1]
        assert push_cmd[:3] == ["./gcx", "resources", "push"]
        pushed_files = [push_cmd[i + 1] for i in range(len(push_cmd) - 1) if push_cmd[i] == "-p"]
        assert pushed_files.index("grafana/Applications/folder.yaml") < pushed_files.index(
            "grafana/Applications/Checkout/folder.yaml"
        )
        assert pushed_files.index("grafana/Applications/Checkout/folder.yaml") < pushed_files.index(
            "operations/contactpoints/cp-slack-oncall.yaml"
        )
        assert pushed_files.index("operations/contactpoints/cp-slack-oncall.yaml") < pushed_files.index(
            "grafana/Applications/Checkout/v-cluster-env.yaml"
        )
        assert pushed_files.index("grafana/Applications/Checkout/v-cluster-env.yaml") < pushed_files.index(
            "grafana/Applications/Checkout/a-checkout-errors.yaml"
        )

        # 3. Commit i usunięcie wszystkich zasobów -> odwrotna kolejność `delete`!
        _git(repo, "add", "grafana", "operations")
        _git(repo, "commit", "-m", "Add all resources")

        cp_file.unlink()
        var_file.unlink()
        alert_file.unlink()
        reconcile_data_directory(repo / "grafana", plugins_dir=plugins_dir)
        reconcile_operations_directory(repo / "operations", plugins_dir=plugins_dir)

        plan_destroy = build_delta_plan(
            repo,
            data_subdir="grafana",
            operations_subdir="operations",
            base_ref="HEAD",
        )
        cmds_destroy = build_gcx_delta_commands(plan_destroy, gcx_bin="./gcx", dry_run=False)
        # Kolejność delete: AlertRule(30) -> Variable(20) -> ContactPoint(15) -> Folder L2 (Checkout) -> Folder L1 (Applications)
        expected_l2_uid = generate_uid("f", "Applications/Checkout")
        expected_l1_uid = generate_uid("f", "Applications")
        assert cmds_destroy[0][3].startswith("alertrules/a-")
        assert cmds_destroy[1][3].startswith("variables/v-")
        assert cmds_destroy[2][3] == f"contactpoints/{expected_cp_uid}"
        assert cmds_destroy[3] == ["./gcx", "resources", "delete", f"folders/{expected_l2_uid}", "-y"]
        assert cmds_destroy[4] == ["./gcx", "resources", "delete", f"folders/{expected_l1_uid}", "-y"]

        # 4. Tryb `--live`: odtwarzamy ContactPoint w repo i sprawdzamy wykrywanie driftu
        cp_dir.mkdir(parents=True, exist_ok=True)
        cp_file.write_text(yaml.safe_dump(cp_doc), encoding="utf-8")

        drifted_cp = {
            **cp_doc,
            "spec": {"title": "Slack Oncall", "type": "email", "managedBy": "operations/contactpoints"},
        }

        def fake_pull(cmd: list[str], *args, **kwargs):
            assert "contactpoints" in cmd
            assert "variables" in cmd
            tmp_dir = Path(cmd[cmd.index("-p") + 1])
            (tmp_dir / "cp.json").write_text(json.dumps(drifted_cp), encoding="utf-8")
            res = MagicMock()
            res.returncode = 0
            res.stdout = "pulled"
            res.stderr = ""
            return res

        with patch("subprocess.run", side_effect=fake_pull):
            live_resources = fetch_live_managed_resources(gcx_bin="gcx")

        assert ("ContactPoint", expected_cp_uid) in live_resources
        live_plan = build_live_state_plan(
            repo_root=repo,
            live_resources=live_resources,
            data_subdir="grafana",
            operations_subdir="operations",
        )
        assert len(live_plan.to_change) == 1
        assert live_plan.to_change[0].kind == "ContactPoint"
        assert live_plan.to_change[0].action == PlanActionType.UPDATE
    finally:
        REGISTRY.unregister("ContactPoint")
        REGISTRY.unregister("Variable")


def test_scope_boundaries_reject_misplaced_global_and_folder_resources(tmp_path: Path) -> None:
    """Sprawdza twardy rozdział zakresów: GLOBAL nie może leżeć w `grafana/`, a FOLDER nie może leżeć w `operations/`."""
    REGISTRY.register(_DummyContactPointHandler())
    try:
        data_dir = tmp_path / "grafana"
        ops_dir = tmp_path / "operations"

        # 1. Zasób GLOBAL (ContactPoint) wrzucony przez pomyłkę do `grafana/Applications/` -> ERROR
        app_dir = data_dir / "Applications"
        app_dir.mkdir(parents=True)
        (app_dir / "cp.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "notifications.alerting.grafana.app/v1beta1",
                    "kind": "ContactPoint",
                    "metadata": {"name": "raw-cp"},
                    "spec": {"title": "Wrong Place"},
                }
            ),
            encoding="utf-8",
        )
        res_data = reconcile_data_directory(data_dir)
        assert res_data.has_errors
        assert any(
            i.severity == IssueSeverity.ERROR and "cannot be placed inside folder directory" in i.message
            for i in res_data.issues
        )

        # 2. Zasób FOLDER (Dashboard), zły podkatalog i zagnieżdżenie w `operations/` -> ERROR
        cp_ops_dir = ops_dir / "contactpoints"
        wrong_cat_dir = ops_dir / "wrongcat"
        nested_ops_dir = cp_ops_dir / "nested"
        cp_ops_dir.mkdir(parents=True)
        wrong_cat_dir.mkdir(parents=True)
        nested_ops_dir.mkdir(parents=True)

        (cp_ops_dir / "dash.json").write_text(
            json.dumps({"title": "Misplaced Dash", "schemaVersion": 39, "panels": []}),
            encoding="utf-8",
        )
        (wrong_cat_dir / "cp.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "notifications.alerting.grafana.app/v1beta1",
                    "kind": "ContactPoint",
                    "metadata": {"name": "raw-cp"},
                    "spec": {"title": "Wrong Category"},
                }
            ),
            encoding="utf-8",
        )
        (nested_ops_dir / "nested-cp.yaml").write_text(
            yaml.safe_dump(
                {
                    "apiVersion": "notifications.alerting.grafana.app/v1beta1",
                    "kind": "ContactPoint",
                    "metadata": {"name": "raw-cp-2"},
                    "spec": {"title": "Nested CP"},
                }
            ),
            encoding="utf-8",
        )

        res_ops = reconcile_operations_directory(ops_dir)
        assert res_ops.has_errors
        assert any("Folder-scoped resource 'Dashboard' belongs in 'grafana/'" in i.message for i in res_ops.issues)
        assert any("must be placed in 'operations/contactpoints/'" in i.message for i in res_ops.issues)
        assert any("Nested subdirectory" in i.message for i in res_ops.issues)
    finally:
        REGISTRY.unregister("ContactPoint")


def test_two_phase_atomic_reconcile_operations_leaves_disk_untouched_on_error(tmp_path: Path) -> None:
    """
    Sprawdza dwufazowy atomowy zapis w `reconcile_operations_directory`:
    Gdy jeden plik w `operations/` ma błąd walidacji (np. uszkodzony JSON), poprawny plik
    globalnego zasobu nie może zostać częściowo zapisany ani skasowany z dysku.
    """
    REGISTRY.register(_DummyContactPointHandler())
    try:
        ops_dir = tmp_path / "operations"
        cp_dir = ops_dir / "contactpoints"
        cp_dir.mkdir(parents=True)

        valid_raw = cp_dir / "raw-valid.json"
        valid_raw.write_text(
            json.dumps(
                {
                    "apiVersion": "notifications.alerting.grafana.app/v1beta1",
                    "kind": "ContactPoint",
                    "metadata": {"name": "raw-cp"},
                    "spec": {"title": "PagerDuty Primary", "type": "pagerduty"},
                }
            ),
            encoding="utf-8",
        )
        broken_raw = cp_dir / "broken.json"
        broken_raw.write_text("{corrupted json", encoding="utf-8")

        res = reconcile_operations_directory(ops_dir)
        assert res.has_errors
        assert res.written_files == []
        assert res.deleted_raw_files == []
        assert valid_raw.exists()
        assert broken_raw.exists()
        assert not (cp_dir / "cp-pagerduty-primary.yaml").exists()
    finally:
        REGISTRY.unregister("ContactPoint")
