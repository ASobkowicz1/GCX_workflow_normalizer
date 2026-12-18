"""Budowanie planu w stylu Terraform (Git diff, pełny skan dysku `--skip-diff`, stan żywy `--live`) oraz komend GCX."""

import subprocess
from pathlib import Path
from typing import Any

from grafana_normalizer.config import (
    DEFAULT_DATA_DIR,
    DEFAULT_OPERATIONS_DIR,
    MAX_GRAFANA_FOLDER_DEPTH,
)
from grafana_normalizer.live_state import (
    LiveGrafanaResource,
    canonicalize_metadata,
    canonicalize_spec,
)
from grafana_normalizer.models import (
    ExecutionPlan,
    PlanActionType,
    PlanItem,
    ValidationIssue,
)
from grafana_normalizer.parser import detect_and_parse, load_yaml
from grafana_normalizer.paths import get_canonical_folder_path, get_folder_depth, is_managed_uid
from grafana_normalizer.resources import REGISTRY, ResourceScope, has_server_metadata

# Stały identyfikator pustego drzewa w Git (używany gdy github.event.before to 40 zer lub brak rodzica)
GIT_EMPTY_TREE_HASH = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZERO_COMMIT_SHA = "0" * 40


def _run_git(repo_root: Path, args: list[str]) -> str:
    """
    Uruchamia polecenie git w podanym katalogu repozytorium i zwraca standardowe wyjście.
    Flaga `-c core.quotepath=false` gwarantuje poprawne ścieżki UTF-8 dla polskich znaków i spacji.
    """
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _resolve_effective_base_ref(
    repo_root: Path,
    base_ref: str,
    target_ref: str | None,
) -> str:
    """
    Wyznacza punkt odniesienia do porównania w Git:
    1. Jeśli `base_ref` to 40 zer (nowy branch w GitHub Actions), zwraca `GIT_EMPTY_TREE_HASH`.
    2. W trybie deploy (gdy target_ref jest podany) lub gdy base_ref to HEAD, zwraca bezpośrednio base_ref.
    3. W trybie plan gdy podano branch bazowy (np. origin/prd), wyznacza wspólnego przodka (merge-base).
    """
    if base_ref == ZERO_COMMIT_SHA:
        return GIT_EMPTY_TREE_HASH

    if target_ref is not None or base_ref == "HEAD":
        return base_ref

    try:
        merge_base = _run_git(repo_root, ["merge-base", base_ref, "HEAD"]).strip()
        if merge_base:
            return merge_base
    except subprocess.CalledProcessError:
        pass

    return base_ref


def _extract_resource_metadata(data: dict[str, Any], fallback_path: Path) -> tuple[str, str, str]:
    """Wyciąga trójkę (kind, metadata.name, spec.title) z kanonicznego słownika zasobu."""
    kind = str(data.get("kind", "Unknown"))
    raw_meta = data.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    name = str(meta.get("name", fallback_path.stem))
    raw_spec = data.get("spec")
    spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
    title = str(spec.get("title", fallback_path.stem))
    return kind, name, title


def _extract_local_resource(
    data: dict[str, Any], fallback_path: Path
) -> tuple[str, str, str, str | None, dict[str, Any], dict[str, Any]]:
    """Wyciąga (kind, name, title, folder_uid, canonical_metadata, canonical_spec) z kanonicznego pliku YAML."""
    kind = str(data.get("kind", "Unknown"))
    raw_meta = data.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    name = str(meta.get("name", fallback_path.stem))
    raw_annotations = meta.get("annotations")
    annotations: dict[str, Any] = raw_annotations if isinstance(raw_annotations, dict) else {}
    folder_uid = annotations.get("grafana.app/folder")
    raw_spec = data.get("spec")
    spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
    title = str(spec.get("title", fallback_path.stem))
    return (
        kind,
        name,
        title,
        folder_uid,
        canonicalize_metadata(kind, meta),
        canonicalize_spec(kind, spec),
    )


def _classify_resource_location(
    abs_path: Path,
    data_root: Path,
    operations_root: Path | None,
) -> tuple[str, int, ResourceScope] | None:
    """
    Określa logiczną lokalizację, głębokość i zakres zasobu (`FOLDER` w `grafana/` lub `GLOBAL` w `operations/`).
    """
    if operations_root is not None and abs_path.is_relative_to(operations_root):
        rel_ops = abs_path.relative_to(operations_root)
        if len(rel_ops.parts) == 2 and not any(part.startswith(".") for part in rel_ops.parts):
            return f"{DEFAULT_OPERATIONS_DIR}/{rel_ops.parts[0]}", 1, ResourceScope.GLOBAL
        return None

    canonical_folder = get_canonical_folder_path(data_root, abs_path)
    if canonical_folder is None:
        return None
    depth = get_folder_depth(canonical_folder)
    if depth > MAX_GRAFANA_FOLDER_DEPTH:
        return None
    return canonical_folder, depth, ResourceScope.FOLDER


def _plan_sort_key(item: PlanItem) -> tuple[int, int, int, str]:
    """Klucz sortowania planu uwzględniający akcję, priorytet topologiczny zasobu i głębokość drzewa."""
    action_order = {
        PlanActionType.CREATE: 1,
        PlanActionType.UPDATE: 2,
        PlanActionType.DESTROY: 3,
    }
    priority = REGISTRY.get_apply_priority(item.kind)
    if item.action == PlanActionType.DESTROY:
        return (action_order[item.action], -priority, -item.depth, str(item.repo_path))
    return (action_order[item.action], priority, item.depth, str(item.repo_path))


def _collect_resources_from_root(
    repo_root: Path,
    scan_root: Path,
    data_root: Path,
    operations_root: Path | None,
    plan: ExecutionPlan,
) -> None:
    """Skanuje wskazany katalog na dysku bez wywoływania `git` i dopisuje kanoniczne zasoby jako `CREATE`."""
    if not scan_root.exists():
        return

    for abs_path in sorted(scan_root.rglob("*")):
        if not abs_path.is_file():
            continue
        loc = _classify_resource_location(abs_path, data_root, operations_root)
        if loc is None:
            continue
        canonical_folder, depth, expected_scope = loc

        parsed = detect_and_parse(abs_path)
        if not parsed.is_canonical_resource or not parsed.data:
            continue
        handler = REGISTRY.get_by_kind(parsed.resource_kind or "")
        if handler is None or handler.scope != expected_scope:
            continue

        kind, name, title = _extract_resource_metadata(parsed.data, abs_path)
        try:
            rel_repo_path = abs_path.relative_to(repo_root)
        except ValueError:
            rel_repo_path = abs_path

        plan.items.append(
            PlanItem(
                action=PlanActionType.CREATE,
                kind=kind,
                name=name,
                title=title,
                canonical_folder=canonical_folder,
                repo_path=rel_repo_path,
                depth=depth,
            )
        )


def build_delta_plan(
    repo_root: Path,
    data_subdir: str = DEFAULT_DATA_DIR,
    base_ref: str = "HEAD",
    target_ref: str | None = None,
    issues: list[ValidationIssue] | None = None,
    skip_diff: bool = False,
    operations_subdir: str | None = None,
) -> ExecutionPlan:
    """
    Buduje plan zmian (Create / Update / Destroy) na podstawie `git diff` lub pełnego skanu dysku
    dla katalogu zasobów folderowych (`data_subdir`) oraz opcjonalnego katalogu globalnego (`operations_subdir`).
    """
    repo_root = repo_root.resolve()
    data_root = (repo_root / data_subdir).resolve()
    operations_root = (repo_root / operations_subdir).resolve() if operations_subdir else None
    plan = ExecutionPlan(issues=list(issues) if issues else [])

    if skip_diff:
        _collect_resources_from_root(repo_root, data_root, data_root, operations_root, plan)
        if operations_root is not None and operations_root.exists():
            _collect_resources_from_root(repo_root, operations_root, data_root, operations_root, plan)
        plan.items.sort(key=_plan_sort_key)
        return plan

    effective_base = _resolve_effective_base_ref(repo_root, base_ref, target_ref)
    pathspecs = [data_subdir]
    if operations_subdir:
        pathspecs.append(operations_subdir)

    # 1. Pobranie zmian śledzonych przez Git względem effective_base
    diff_args = ["diff", "--name-status", "--no-renames", effective_base]
    if target_ref:
        diff_args.append(target_ref)
    diff_args.extend(["--", *pathspecs])

    raw_diff = _run_git(repo_root, diff_args)
    file_statuses: dict[str, str] = {}

    for line in raw_diff.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t", maxsplit=1)
        if len(parts) == 2:
            status, rel_repo_path = parts[0].strip(), parts[1].strip()
            if rel_repo_path.startswith('"') and rel_repo_path.endswith('"'):
                rel_repo_path = rel_repo_path[1:-1]
            file_statuses[rel_repo_path] = status[0]  # 'A', 'M', 'D'

    # 2. Doliczenie nowych, nieśledzonych plików (untracked) w trybie porównania z dyskiem
    if target_ref is None:
        untracked_out = _run_git(
            repo_root,
            ["ls-files", "--others", "--exclude-standard", "--", *pathspecs],
        )
        for line in untracked_out.splitlines():
            rel_repo_path = line.strip()
            if rel_repo_path.startswith('"') and rel_repo_path.endswith('"'):
                rel_repo_path = rel_repo_path[1:-1]
            if rel_repo_path:
                file_statuses[rel_repo_path] = "A"

    # 3. Klasyfikacja każdego zmienionego pliku w `data_subdir` oraz `operations_subdir`
    for rel_repo_path, status in sorted(file_statuses.items()):
        abs_path = (repo_root / rel_repo_path).resolve()
        loc = _classify_resource_location(abs_path, data_root, operations_root)
        if loc is None:
            continue
        canonical_folder, depth, expected_scope = loc

        if status in ("A", "M"):
            if not abs_path.exists():
                continue
            parsed = detect_and_parse(abs_path)
            if not parsed.is_canonical_resource or not parsed.data:
                continue
            handler = REGISTRY.get_by_kind(parsed.resource_kind or "")
            if handler is None or handler.scope != expected_scope:
                continue

            kind, name, title = _extract_resource_metadata(parsed.data, abs_path)
            action = PlanActionType.CREATE if status == "A" else PlanActionType.UPDATE
            plan.items.append(
                PlanItem(
                    action=action,
                    kind=kind,
                    name=name,
                    title=title,
                    canonical_folder=canonical_folder,
                    repo_path=Path(rel_repo_path),
                    depth=depth,
                )
            )

        elif status == "D":
            if abs_path.exists():
                continue
            if abs_path.suffix.lower() not in (".yaml", ".yml"):
                continue
            try:
                old_content = _run_git(repo_root, ["show", f"{effective_base}:{rel_repo_path}"])
                old_data = load_yaml(old_content)
            except Exception:
                continue

            if not isinstance(old_data, dict):
                continue
            api_version = str(old_data.get("apiVersion", ""))
            if not REGISTRY.is_known_api_version(api_version):
                continue

            kind, name, title = _extract_resource_metadata(old_data, abs_path)
            handler = REGISTRY.get_by_kind(kind)
            if handler is None or handler.scope != expected_scope:
                continue
            if not is_managed_uid(name) or has_server_metadata(old_data):
                continue

            plan.items.append(
                PlanItem(
                    action=PlanActionType.DESTROY,
                    kind=kind,
                    name=name,
                    title=title,
                    canonical_folder=canonical_folder,
                    repo_path=Path(rel_repo_path),
                    depth=depth,
                )
            )

    # 4. Ochrona przed jednoczesnym CREATE + DESTROY tego samego UID
    active_keys = {
        (item.kind, item.name) for item in plan.items if item.action in (PlanActionType.CREATE, PlanActionType.UPDATE)
    }
    destroyed_keys = {(item.kind, item.name) for item in plan.items if item.action == PlanActionType.DESTROY}
    overlapping_keys = active_keys & destroyed_keys

    if overlapping_keys:
        deduped_items: list[PlanItem] = []
        for item in plan.items:
            key = (item.kind, item.name)
            if key in overlapping_keys:
                if item.action == PlanActionType.DESTROY:
                    continue
                if item.action == PlanActionType.CREATE:
                    item.action = PlanActionType.UPDATE
            deduped_items.append(item)
        plan.items = deduped_items

    plan.items.sort(key=_plan_sort_key)
    return plan


def _resolve_live_folder_path_and_depth(
    folder_uid: str | None,
    live_resources: dict[tuple[str, str], LiveGrafanaResource],
    local_folder_by_uid: dict[str, str],
) -> tuple[str, int]:
    """Odtwarza ścieżkę kanoniczną i głębokość dla zasobu znajdującego się w Grafanie."""
    if not folder_uid:
        return "General", 1

    if folder_uid in local_folder_by_uid:
        c_path = local_folder_by_uid[folder_uid]
        return c_path, get_folder_depth(c_path)

    titles: list[str] = []
    curr_uid: str | None = folder_uid
    visited: set[str] = set()
    while curr_uid and curr_uid not in visited:
        visited.add(curr_uid)
        if curr_uid in local_folder_by_uid:
            prefix_path = local_folder_by_uid[curr_uid]
            full_path = "/".join([prefix_path, *reversed(titles)]) if titles else prefix_path
            return full_path, get_folder_depth(full_path)
        folder_res = live_resources.get(("Folder", curr_uid))
        if folder_res is None:
            break
        titles.append(folder_res.title)
        curr_uid = folder_res.folder_uid

    if titles:
        reconstructed = "/".join(reversed(titles))
        return reconstructed, get_folder_depth(reconstructed)
    return folder_uid, 1


def build_live_state_plan(
    repo_root: Path,
    live_resources: dict[tuple[str, str], LiveGrafanaResource],
    data_subdir: str = "grafana",
    issues: list[ValidationIssue] | None = None,
    operations_subdir: str | None = DEFAULT_OPERATIONS_DIR,
) -> ExecutionPlan:
    """
    Buduje plan zmian (Create / Update / Destroy) poprzez bezpośrednie porównanie plików
    w `data_subdir` (`grafana/`) oraz `operations_subdir` (`operations/`) ze stanem pobranym z API Grafany:
    1. Jest w repo, brak w Grafanie -> `+ CREATE`.
    2. Jest w obu miejscach, ale różni się `spec`, folder nadrzędny lub właściciel -> `~ UPDATE`.
    3. Jest identyczny -> pomijamy.
    4. Brak w repo, jest w Grafanie (z deterministycznym UID) -> `- DESTROY`.
    """
    repo_root = repo_root.resolve()
    data_root = (repo_root / data_subdir).resolve()
    operations_root = (repo_root / operations_subdir).resolve() if operations_subdir else None
    plan = ExecutionPlan(issues=list(issues) if issues else [])

    desired_keys: set[tuple[str, str]] = set()
    local_folder_by_uid: dict[str, str] = {}

    scan_roots: list[Path] = []
    if data_root.exists():
        scan_roots.append(data_root)
    if operations_root is not None and operations_root.exists():
        scan_roots.append(operations_root)

    for scan_root in scan_roots:
        for abs_path in sorted(scan_root.rglob("*")):
            if not abs_path.is_file():
                continue
            loc = _classify_resource_location(abs_path, data_root, operations_root)
            if loc is None:
                continue
            canonical_folder, depth, expected_scope = loc

            parsed = detect_and_parse(abs_path)
            if not parsed.is_canonical_resource or not parsed.data:
                continue
            handler = REGISTRY.get_by_kind(parsed.resource_kind or "")
            if handler is None or handler.scope != expected_scope:
                continue

            kind, name, title, folder_uid, local_meta, local_spec = _extract_local_resource(parsed.data, abs_path)
            key = (kind, name)
            desired_keys.add(key)
            if kind == "Folder":
                local_folder_by_uid[name] = canonical_folder

            try:
                rel_repo_path = abs_path.relative_to(repo_root)
            except ValueError:
                rel_repo_path = abs_path
            live_res = live_resources.get(key)

            if live_res is None:
                plan.items.append(
                    PlanItem(
                        action=PlanActionType.CREATE,
                        kind=kind,
                        name=name,
                        title=title,
                        canonical_folder=canonical_folder,
                        repo_path=rel_repo_path,
                        depth=depth,
                    )
                )
            elif live_res.folder_uid != folder_uid or live_res.metadata != local_meta or live_res.spec != local_spec:
                plan.items.append(
                    PlanItem(
                        action=PlanActionType.UPDATE,
                        kind=kind,
                        name=name,
                        title=title,
                        canonical_folder=canonical_folder,
                        repo_path=rel_repo_path,
                        depth=depth,
                    )
                )

    for key, live_res in sorted(live_resources.items()):
        if key in desired_keys or not is_managed_uid(live_res.name):
            continue

        handler = REGISTRY.get_by_kind(live_res.kind)
        if handler is not None and handler.scope == ResourceScope.GLOBAL:
            ops_prefix = operations_subdir or DEFAULT_OPERATIONS_DIR
            canonical_folder = f"{DEFAULT_OPERATIONS_DIR}/{handler.effective_operations_subdir}"
            depth = 1
            repo_path = Path(ops_prefix) / handler.effective_operations_subdir / f"{live_res.name}.yaml"
        elif live_res.kind == "Folder":
            parent_path, parent_depth = _resolve_live_folder_path_and_depth(
                live_res.folder_uid, live_resources, local_folder_by_uid
            )
            if live_res.folder_uid is None:
                canonical_folder = live_res.title
                depth = 1
            else:
                canonical_folder = f"{parent_path}/{live_res.title}"
                depth = parent_depth + 1
            repo_path = Path(data_subdir) / canonical_folder / "folder.yaml"
        else:
            canonical_folder, depth = _resolve_live_folder_path_and_depth(
                live_res.folder_uid, live_resources, local_folder_by_uid
            )
            repo_path = Path(data_subdir) / canonical_folder / f"{live_res.name}.yaml"

        plan.items.append(
            PlanItem(
                action=PlanActionType.DESTROY,
                kind=live_res.kind,
                name=live_res.name,
                title=live_res.title,
                canonical_folder=canonical_folder,
                repo_path=repo_path,
                depth=depth,
            )
        )

    plan.items.sort(key=_plan_sort_key)
    return plan


def format_terraform_summary(
    plan: ExecutionPlan,
    is_apply: bool = False,
    is_live: bool = False,
    apply_failed: bool = False,
) -> str:
    """
    Generuje zwięzłe i czytelne podsumowanie w stylu Terraform Plan (blok diff)
    zatytułowane `Deploy grafana-observability (TF-style)`.
    """
    lines: list[str] = ["## Deploy grafana-observability (TF-style)", ""]

    if plan.issues:
        lines.append("## Validation Issues ⚠️")
        for issue in plan.issues:
            icon = "❌" if issue.severity == "ERROR" else "⚠️"
            lines.append(f"{icon} `{issue.path.name}`: {issue.message}")
        lines.append("")

    if not plan.items:
        counts = "0 added, 0 changed, 0 destroyed" if is_apply else "0 to add, 0 to change, 0 to destroy"
        if is_live:
            prefix = "## No changes applied" if is_apply else "## No changes"
            lines.append(f"{prefix}. Grafana state matches repository ({counts}).")
        else:
            prefix = "No changes applied" if is_apply else "No changes"
            lines.append(f"{prefix}. Resources are up-to-date ({counts}).")
        return "\n".join(lines)

    symbols = {
        PlanActionType.CREATE: "+",
        PlanActionType.UPDATE: "~",
        PlanActionType.DESTROY: "-",
    }

    lines.append("```diff")
    for item in plan.items:
        sym = symbols[item.action]
        location = item.canonical_folder if item.kind == "Folder" else f"{item.canonical_folder}/{item.title}"
        lines.append(f'{sym} {item.kind:<10} "{location}" ({item.name})')
    lines.append("```")
    lines.append("")
    if is_apply and not apply_failed:
        lines.append(
            f"## Apply: {len(plan.to_add)} added, {len(plan.to_change)} changed, {len(plan.to_destroy)} destroyed."
        )
    elif is_apply and apply_failed:
        lines.append(
            f"## Apply failed: {len(plan.to_add)} to add, {len(plan.to_change)} to change, {len(plan.to_destroy)} to destroy."
        )
    else:
        lines.append(
            f"## Plan: {len(plan.to_add)} to add, {len(plan.to_change)} to change, {len(plan.to_destroy)} to destroy."
        )
    return "\n".join(lines)


def build_gcx_delta_commands(
    plan: ExecutionPlan,
    gcx_bin: str = "./gcx",
    dry_run: bool = False,
) -> list[list[str]]:
    """
    Generuje bezpieczną listę komend dla GCX w porządku topologicznym wg priorytetów z `REGISTRY`:
    - W trybie `dry_run=True` (plan): `gcx resources validate`.
    - W trybie `dry_run=False` (deploy):
      1. Pre-flight `validate` wszystkich wypychanych plików.
      2. Skonsolidowany `push` (Folder L0..L4 -> zasoby o niższym priorytecie -> Dashboard/AlertRule/RecordingRule).
      3. `delete` zasobów nie-folderowych w odwrotnej kolejności priorytetów.
      4. `delete` usuniętych Folderów od najgłębszego do najpłytszego (L4 -> L0).
    """
    commands: list[list[str]] = []

    push_items = [i for i in plan.items if i.action in (PlanActionType.CREATE, PlanActionType.UPDATE)]
    destroy_items = [i for i in plan.items if i.action == PlanActionType.DESTROY]

    if dry_run:
        if push_items:
            cmd = [gcx_bin, "resources", "validate"]
            for item in push_items:
                cmd.extend(["-p", str(item.repo_path)])
            commands.append(cmd)
        return commands

    if push_items:
        validate_cmd = [gcx_bin, "resources", "validate"]
        for item in push_items:
            validate_cmd.extend(["-p", str(item.repo_path)])
        commands.append(validate_cmd)

        sorted_pushes = sorted(
            push_items,
            key=lambda i: (REGISTRY.get_apply_priority(i.kind), i.depth, str(i.repo_path)),
        )
        push_cmd = [gcx_bin, "resources", "push"]
        for item in sorted_pushes:
            push_cmd.extend(["-p", str(item.repo_path)])
        commands.append(push_cmd)

    resource_destroys = [i for i in destroy_items if i.kind != "Folder"]
    for prio in sorted({REGISTRY.get_apply_priority(i.kind) for i in resource_destroys}, reverse=True):
        level_items = [i for i in resource_destroys if REGISTRY.get_apply_priority(i.kind) == prio]
        selectors = [f"{REGISTRY.get_plural(i.kind)}/{i.name}" for i in level_items]
        commands.append([gcx_bin, "resources", "delete", *selectors, "-y"])

    folder_destroys = [i for i in destroy_items if i.kind == "Folder"]
    for depth in sorted({i.depth for i in folder_destroys}, reverse=True):
        level_folders = [i for i in folder_destroys if i.depth == depth]
        selectors = [f"folders/{i.name}" for i in level_folders]
        commands.append([gcx_bin, "resources", "delete", *selectors, "-y"])

    return commands
