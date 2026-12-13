"""Moduł uzgadniający stan katalogów `grafana/` (zasoby folderowe) oraz `operations/` (zasoby globalne) z dwufazowym atomowym zapisem."""

import contextlib
import json
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from grafana_normalizer import transformer
from grafana_normalizer.config import (
    DEFAULT_OPERATIONS_DIR,
    FOLDER_MANIFEST_NAME,
    MAX_GRAFANA_FOLDER_DEPTH,
    OWNER_FILE_NAME,
)
from grafana_normalizer.models import (
    FileKind,
    IssueSeverity,
    ReconcileResult,
    ValidationIssue,
)
from grafana_normalizer.parser import detect_and_parse, dump_yaml, load_yaml
from grafana_normalizer.paths import (
    generate_uid,
    get_canonical_folder_path,
    get_folder_depth,
)
from grafana_normalizer.plugins import (
    DEFAULT_PLUGINS_DIR,
    PluginContext,
    apply_mutating_plugins,
    load_mutating_plugins,
    normalize_plugin_env,
)
from grafana_normalizer.resources import (
    REGISTRY,
    CandidateResource,
    ResourceScope,
    extract_folder_owner_team_uid,
)


def _write_yaml_if_changed(target_path: Path, manifest: dict[str, Any], dry_run: bool) -> bool:
    """
    Zapisuje plik YAML na dysk wyłącznie wtedy, gdy jego treść uległa zmianie (gwarancja idempotentności).
    Używa atomowej podmiany przez plik tymczasowy (`replace`), aby uniknąć urwanych plików przy przerwaniu procesu.
    """
    rendered = dump_yaml(manifest)
    if target_path.exists():
        existing = target_path.read_text(encoding="utf-8")
        if existing == rendered:
            return False
    if not dry_run:
        tmp_path = target_path.with_name(f".{target_path.name}.tmp")
        try:
            tmp_path.write_text(rendered, encoding="utf-8")
            tmp_path.replace(target_path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
    return True


def _read_existing_folder_owner_uid(folder_manifest_path: Path) -> str | None:
    """Odczytuje dotychczasowy UID zespołu z istniejącego pliku `folder.yaml` na dysku."""
    if not folder_manifest_path.is_file():
        return None
    try:
        doc = load_yaml(folder_manifest_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(doc, dict):
        return None
    raw_meta = doc.get("metadata")
    if not isinstance(raw_meta, dict):
        return None
    return extract_folder_owner_team_uid(raw_meta)


def resolve_team_uid_via_gcx(
    owner_ref: str,
    gcx_bin: str,
    cache: dict[str, tuple[str | None, str | None]],
) -> tuple[str | None, str | None]:
    """
    Rozwiązuje kod zespołu (np. 'L5A2' z 'Cloud Operations Team | L5A2') lub krótką nazwę
    zespołu (np. 'DevOps') do UID zespołu na docelowym stacku Grafany poprzez `gcx api`.
    """
    query_str = owner_ref.strip()
    needle = query_str.lower()
    if needle in cache:
        return cache[needle]

    qs = urllib.parse.urlencode({"query": query_str, "perpage": "1000"})
    cmd = [gcx_bin, "api", f"/api/teams/search?{qs}", "-o", "json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        res: tuple[str | None, str | None] = (None, f"gcx binary not found: '{gcx_bin}'")
        cache[needle] = res
        return res

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        res = (
            None,
            f"Failed to query Grafana teams via gcx api for owner '{query_str}': {detail}",
        )
        cache[needle] = res
        return res

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        res = (None, f"Unexpected non-JSON response from Grafana teams API for owner '{query_str}'")
        cache[needle] = res
        return res

    raw_teams = payload.get("teams") if isinstance(payload, dict) else None
    if not isinstance(raw_teams, list):
        res = (None, f"Unexpected response structure from Grafana teams API for owner '{query_str}'")
        cache[needle] = res
        return res

    matched_by_uid: dict[str, str] = {}
    for team in raw_teams:
        if not isinstance(team, dict):
            continue
        team_uid = str(team.get("uid", "")).strip()
        team_name = str(team.get("name", "")).strip()
        if not team_uid or not team_name:
            continue
        is_exact_name = team_name.lower() == needle
        is_code_suffix = "|" in team_name and team_name.rsplit("|", 1)[1].strip().lower() == needle
        if is_exact_name or is_code_suffix:
            matched_by_uid[team_uid] = team_name

    if not matched_by_uid:
        res = (None, f"Team matching owner '{query_str}' was not found in Grafana")
    elif len(matched_by_uid) > 1:
        names_str = ", ".join(sorted(repr(name) for name in matched_by_uid.values()))
        res = (
            None,
            f"Ambiguous owner '{query_str}' matched multiple Grafana teams: {names_str}",
        )
    else:
        res = (next(iter(matched_by_uid.keys())), None)

    cache[needle] = res
    return res


def _resolve_target_collisions(
    folder_dir: Path,
    canonical_path: str,
    by_target_name: dict[str, list[CandidateResource]],
    raw_files_to_delete: set[Path],
    issues: list[ValidationIssue],
) -> list[CandidateResource]:
    """Rozstrzyga kolizje nazw plików docelowych: pojedynczy zasób, aktualizacja (1 canonical + 1 raw) lub błąd."""
    winners: list[CandidateResource] = []
    for target_filename, group in by_target_name.items():
        if len(group) == 1:
            winner = group[0]
            winners.append(winner)
            if (folder_dir / target_filename) != winner.source_file.path:
                raw_files_to_delete.add(winner.source_file.path)
        else:
            raw_candidates = [c for c in group if c.is_raw]
            canonical_candidates = [c for c in group if not c.is_raw]
            same_type = len({c.handler.kind for c in group}) == 1

            if len(raw_candidates) == 1 and len(canonical_candidates) == 1 and same_type:
                winner = raw_candidates[0]
                winners.append(winner)
                for c in group:
                    if (folder_dir / target_filename) != c.source_file.path:
                        raw_files_to_delete.add(c.source_file.path)
            else:
                sources_str = ", ".join(c.source_file.path.name for c in group)
                issues.append(
                    ValidationIssue(
                        path=folder_dir / target_filename,
                        severity=IssueSeverity.ERROR,
                        message=(
                            f"Name collision for target '{target_filename}' in '{canonical_path}' "
                            f"from files: [{sources_str}]"
                        ),
                    )
                )
    return winners


def reconcile_data_directory(
    data_root: Path,
    max_depth: int = MAX_GRAFANA_FOLDER_DEPTH,
    dry_run: bool = False,
    plugins_dir: Path | None = DEFAULT_PLUGINS_DIR,
    gcx_bin: str | None = None,
    env: str | None = None,
) -> ReconcileResult:
    """
    Przeprowadza dwufazową, atomową normalizację i walidację katalogu zasobów folderowych (`grafana/`):
    - Faza 1 (w pamięci): walidacja, transformacje przez `REGISTRY`, wtyczki `mutating`, rozwiązywanie `folder_owner.yaml`
      oraz budowa manifestów `folder.yaml`.
    - Faza 2 (zapis na dysk): atomowy zapis zmian i usuwanie surowych/pustych plików wyłącznie gdy `not result.has_errors`.
    """
    data_root = data_root.resolve()
    result = ReconcileResult()
    if not data_root.exists():
        return result

    effective_env = normalize_plugin_env(env)
    mutating_plugins = (
        load_mutating_plugins(plugins_dir, result.issues, env=env)
        if plugins_dir is not None
        else []
    )

    # KROK 0: Sprawdzenie czy użytkownik nie wrzucił zasobu bezpośrednio do głównego `grafana/`
    for root_file in sorted([f for f in data_root.iterdir() if f.is_file()]):
        parsed_root = detect_and_parse(root_file)
        if parsed_root.kind not in (FileKind.IGNORED,):
            result.issues.append(
                ValidationIssue(
                    path=root_file,
                    severity=IssueSeverity.WARNING,
                    message=(
                        f"Resource file '{root_file.name}' is placed directly in root '{data_root.name}/' "
                        "outside any Grafana folder. Move it into a root subfolder."
                    ),
                )
            )

    dir_entries: list[tuple[Path, str, int]] = []
    for p in data_root.rglob("*"):
        if p.is_dir():
            c_path = get_canonical_folder_path(data_root, p)
            if c_path is not None:
                dir_entries.append((p, c_path, get_folder_depth(c_path)))
    dir_entries.sort(key=lambda item: (item[2], item[1]))

    valid_dirs: list[tuple[Path, str, int]] = []
    dirs_with_resources: set[Path] = set()
    folder_owners: dict[Path, tuple[Path, str]] = {}
    invalid_owner_dirs: set[Path] = set()
    team_cache: dict[str, tuple[str | None, str | None]] = {}

    planned_writes: list[tuple[Path, dict[str, Any]]] = []
    planned_raw_deletes: list[Path] = []
    planned_empty_file_deletes: list[Path] = []
    planned_empty_dirs: list[Path] = []

    # FAZA 1 / KROK 1: Przetwarzanie zasobów folderowych w pamięci
    for folder_dir, canonical_path, depth in dir_entries:
        files_in_dir = sorted([f for f in folder_dir.iterdir() if f.is_file()])

        if depth > max_depth:
            user_depth = depth - 1
            user_max_depth = max_depth - 1
            for f in files_in_dir:
                parsed = detect_and_parse(f)
                if parsed.kind not in (FileKind.IGNORED,):
                    result.issues.append(
                        ValidationIssue(
                            path=f,
                            severity=IssueSeverity.WARNING,
                            message=(
                                f"Folder '{canonical_path}' is at depth {user_depth} "
                                f"(max is {user_max_depth}). File is ignored."
                            ),
                        )
                    )
            continue

        valid_dirs.append((folder_dir, canonical_path, depth))
        folder_uid = generate_uid("f", canonical_path)

        raw_files_to_delete: set[Path] = set()
        by_target_name: dict[str, list[CandidateResource]] = {}
        for f in files_in_dir:
            if f.name == FOLDER_MANIFEST_NAME:
                continue
            parsed = detect_and_parse(f)
            if parsed.kind == FileKind.IGNORED:
                continue
            if parsed.kind == FileKind.INVALID:
                if f.name == OWNER_FILE_NAME:
                    invalid_owner_dirs.add(folder_dir)
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=parsed.error or "Invalid resource file",
                    )
                )
                continue
            if parsed.kind == FileKind.FOLDER_OWNER:
                # Plik deklaratywny `folder_owner.yaml` pozostaje nietknięty w aktywnych folderach.
                folder_owners[folder_dir] = (f, parsed.title or "")
                continue
            if parsed.kind == FileKind.CANONICAL_FOLDER:
                # W folderze może istnieć wyłącznie jeden plik folderu: `folder.yaml`.
                raw_files_to_delete.add(f)
                continue

            handler = REGISTRY.get_by_kind(parsed.resource_kind or "")
            if handler is None:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=f"Unsupported resource kind '{parsed.resource_kind}'",
                    )
                )
                continue

            if handler.scope == ResourceScope.GLOBAL:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=(
                            f"Global resource '{handler.kind}' cannot be placed inside folder directory "
                            f"'{data_root.name}/'; move it to '{DEFAULT_OPERATIONS_DIR}/{handler.effective_operations_subdir}/'."
                        ),
                    )
                )
                continue

            raw_err = handler.validate_raw(parsed)
            if raw_err:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=raw_err,
                    )
                )
                continue

            for candidate in handler.expand_candidates(parsed, result.issues, registry=REGISTRY):
                by_target_name.setdefault(candidate.target_filename, []).append(candidate)

        winners = _resolve_target_collisions(
            folder_dir, canonical_path, by_target_name, raw_files_to_delete, result.issues
        )

        folder_segments = tuple(canonical_path.split("/"))
        for winner in winners:
            target_path = folder_dir / winner.target_filename
            res_kind = winner.handler.kind
            res_uid = generate_uid(winner.handler.uid_prefix, canonical_path, winner.title)
            manifest = winner.handler.normalize(winner.source_file, res_uid, folder_uid=folder_uid)

            if mutating_plugins:
                ctx = PluginContext(
                    kind=res_kind,
                    name=res_uid,
                    title=winner.title,
                    canonical_folder=canonical_path,
                    folder_segments=folder_segments,
                    file_path=target_path,
                    env=effective_env,
                )
                manifest, mutated_ok = apply_mutating_plugins(
                    manifest, ctx, mutating_plugins, result.issues
                )
                if not mutated_ok:
                    if target_path.exists():
                        dirs_with_resources.add(folder_dir)
                    continue

            planned_writes.append((target_path, manifest))
            dirs_with_resources.add(folder_dir)

        planned_raw_deletes.extend(sorted(raw_files_to_delete))

    # FAZA 1 / KROK 2: Planowanie manifestów `folder.yaml` od najgłębszego poziomu w górę (L4 -> L1)
    active_dirs: set[Path] = set(dirs_with_resources)

    for folder_dir, canonical_path, depth in reversed(valid_dirs):
        folder_manifest_path = folder_dir / FOLDER_MANIFEST_NAME
        has_active_child = any(child.parent == folder_dir for child in active_dirs)
        is_active = (folder_dir in dirs_with_resources) or has_active_child

        if is_active:
            active_dirs.add(folder_dir)
            folder_uid = generate_uid("f", canonical_path)
            parent_uid: str | None = None
            if depth > 1:
                parent_canonical = canonical_path.rsplit("/", 1)[0]
                parent_uid = generate_uid("f", parent_canonical)

            owner_team_uid: str | None = None
            if folder_dir in folder_owners:
                owner_file, owner_ref = folder_owners[folder_dir]
                if gcx_bin:
                    resolved_uid, owner_err = resolve_team_uid_via_gcx(
                        owner_ref, gcx_bin, team_cache
                    )
                    if owner_err:
                        result.issues.append(
                            ValidationIssue(
                                path=owner_file,
                                severity=IssueSeverity.ERROR,
                                message=owner_err,
                            )
                        )
                        owner_team_uid = _read_existing_folder_owner_uid(folder_manifest_path)
                    else:
                        owner_team_uid = resolved_uid
                else:
                    owner_team_uid = _read_existing_folder_owner_uid(folder_manifest_path)
            elif folder_dir in invalid_owner_dirs:
                owner_team_uid = _read_existing_folder_owner_uid(folder_manifest_path)

            folder_manifest = transformer.build_folder_manifest(
                title=folder_dir.name,
                folder_uid=folder_uid,
                parent_uid=parent_uid,
                owner_team_uid=owner_team_uid,
            )
            if mutating_plugins:
                folder_ctx = PluginContext(
                    kind="Folder",
                    name=folder_uid,
                    title=folder_dir.name,
                    canonical_folder=canonical_path,
                    folder_segments=tuple(canonical_path.split("/")),
                    file_path=folder_manifest_path,
                    env=effective_env,
                )
                folder_manifest, mutated_ok = apply_mutating_plugins(
                    folder_manifest, folder_ctx, mutating_plugins, result.issues
                )
                if not mutated_ok:
                    continue

            planned_writes.append((folder_manifest_path, folder_manifest))
        else:
            if folder_manifest_path.exists():
                planned_empty_file_deletes.append(folder_manifest_path)
            owner_manifest_path = folder_dir / OWNER_FILE_NAME
            if owner_manifest_path.exists():
                planned_empty_file_deletes.append(owner_manifest_path)
            planned_empty_dirs.append(folder_dir)

    # FAZA 2: Atomowy commit na dysk wyłącznie gdy w całym drzewie nie było żadnego błędu walidacji
    if result.has_errors:
        return result

    for target_path, manifest in planned_writes:
        if _write_yaml_if_changed(target_path, manifest, dry_run=dry_run):
            result.written_files.append(target_path)

    for raw_path in planned_raw_deletes:
        if not dry_run and raw_path.exists():
            raw_path.unlink()
        result.deleted_raw_files.append(raw_path)

    for empty_file in planned_empty_file_deletes:
        if not dry_run and empty_file.exists():
            empty_file.unlink()
        result.deleted_empty_folders.append(empty_file)

    if not dry_run:
        for empty_dir in planned_empty_dirs:
            if empty_dir.exists():
                with contextlib.suppress(OSError):
                    empty_dir.rmdir()

    return result


def reconcile_operations_directory(
    operations_root: Path,
    dry_run: bool = False,
    plugins_dir: Path | None = DEFAULT_PLUGINS_DIR,
    env: str | None = None,
) -> ReconcileResult:
    """
    Przeprowadza dwufazową, atomową normalizację i walidację katalogu zasobów globalnych (`operations/`):
    - Zasoby globalne mieszkają w płaskich podkatalogach `operations/<kategoria>/` (np. `operations/contactpoints/`).
    - Nie generuje manifestów `folder.yaml` i odrzuca zasoby folderowe (np. Dashboard, Folder, folder_owner.yaml).
    - Wylicza deterministyczny UID zawsze z pełnej ścieżki kanonicznej `operations/<kategoria>::<title>`.
    """
    operations_root = operations_root.resolve()
    result = ReconcileResult()
    if not operations_root.exists():
        return result

    effective_env = normalize_plugin_env(env)
    mutating_plugins = (
        load_mutating_plugins(plugins_dir, result.issues, env=env)
        if plugins_dir is not None
        else []
    )

    for root_file in sorted([f for f in operations_root.iterdir() if f.is_file()]):
        parsed_root = detect_and_parse(root_file)
        if parsed_root.kind not in (FileKind.IGNORED,):
            result.issues.append(
                ValidationIssue(
                    path=root_file,
                    severity=IssueSeverity.WARNING,
                    message=(
                        f"Resource file '{root_file.name}' is placed directly in root '{operations_root.name}/' "
                        "outside a category subdirectory (e.g. 'contactpoints/')."
                    ),
                )
            )

    dir_entries: list[tuple[Path, str, int]] = []
    for p in operations_root.rglob("*"):
        if p.is_dir():
            c_path = get_canonical_folder_path(operations_root, p)
            if c_path is not None:
                dir_entries.append((p, c_path, get_folder_depth(c_path)))
    dir_entries.sort(key=lambda item: (item[2], item[1]))

    planned_writes: list[tuple[Path, dict[str, Any]]] = []
    planned_raw_deletes: list[Path] = []
    planned_category_dirs: list[Path] = []

    # FAZA 1: Przetwarzanie zasobów globalnych w pamięci
    for category_dir, rel_category, depth in dir_entries:
        files_in_dir = sorted([f for f in category_dir.iterdir() if f.is_file()])
        if depth > 1:
            for f in files_in_dir:
                parsed = detect_and_parse(f)
                if parsed.kind not in (FileKind.IGNORED,):
                    result.issues.append(
                        ValidationIssue(
                            path=f,
                            severity=IssueSeverity.ERROR,
                            message=(
                                f"Nested subdirectory '{rel_category}' is not allowed inside "
                                f"'{operations_root.name}/'; global resources must reside directly in "
                                f"'{operations_root.name}/<category>/'."
                            ),
                        )
                    )
            continue

        canonical_ops_path = f"{DEFAULT_OPERATIONS_DIR}/{category_dir.name}"
        raw_files_to_delete: set[Path] = set()
        by_target_name: dict[str, list[CandidateResource]] = {}

        for f in files_in_dir:
            parsed = detect_and_parse(f)
            if parsed.kind == FileKind.IGNORED:
                continue
            if parsed.kind == FileKind.INVALID:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=parsed.error or "Invalid resource file",
                    )
                )
                continue
            if parsed.kind in (FileKind.FOLDER_OWNER, FileKind.CANONICAL_FOLDER):
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=(
                            f"Folder-scoped file '{f.name}' is not allowed in '{operations_root.name}/'; "
                            "move it to the folder tree ('grafana/')."
                        ),
                    )
                )
                continue

            handler = REGISTRY.get_by_kind(parsed.resource_kind or "")
            if handler is None:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=f"Unsupported resource kind '{parsed.resource_kind}'",
                    )
                )
                continue

            if handler.scope != ResourceScope.GLOBAL:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=(
                            f"Folder-scoped resource '{handler.kind}' belongs in 'grafana/', "
                            f"not in '{operations_root.name}/'."
                        ),
                    )
                )
                continue

            expected_subdir = handler.effective_operations_subdir
            if expected_subdir != category_dir.name:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=(
                            f"Global resource '{handler.kind}' must be placed in "
                            f"'{operations_root.name}/{expected_subdir}/', not '{category_dir.name}/'."
                        ),
                    )
                )
                continue

            raw_err = handler.validate_raw(parsed)
            if raw_err:
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=raw_err,
                    )
                )
                continue

            for candidate in handler.expand_candidates(parsed, result.issues, registry=REGISTRY):
                by_target_name.setdefault(candidate.target_filename, []).append(candidate)

        winners = _resolve_target_collisions(
            category_dir, canonical_ops_path, by_target_name, raw_files_to_delete, result.issues
        )

        folder_segments = (DEFAULT_OPERATIONS_DIR, category_dir.name)
        for winner in winners:
            target_path = category_dir / winner.target_filename
            res_uid = generate_uid(winner.handler.uid_prefix, canonical_ops_path, winner.title)
            manifest = winner.handler.normalize(winner.source_file, res_uid, folder_uid=None)

            if mutating_plugins:
                ctx = PluginContext(
                    kind=winner.handler.kind,
                    name=res_uid,
                    title=winner.title,
                    canonical_folder=canonical_ops_path,
                    folder_segments=folder_segments,
                    file_path=target_path,
                    env=effective_env,
                )
                manifest, mutated_ok = apply_mutating_plugins(
                    manifest, ctx, mutating_plugins, result.issues
                )
                if not mutated_ok:
                    continue

            planned_writes.append((target_path, manifest))

        planned_raw_deletes.extend(sorted(raw_files_to_delete))
        planned_category_dirs.append(category_dir)

    # FAZA 2: Atomowy commit na dysk wyłącznie gdy nie wystąpił żaden błąd walidacji
    if result.has_errors:
        return result

    for target_path, manifest in planned_writes:
        if _write_yaml_if_changed(target_path, manifest, dry_run=dry_run):
            result.written_files.append(target_path)

    for raw_path in planned_raw_deletes:
        if not dry_run and raw_path.exists():
            raw_path.unlink()
        result.deleted_raw_files.append(raw_path)

    if not dry_run:
        for category_dir in planned_category_dirs:
            if category_dir.exists():
                with contextlib.suppress(OSError):
                    category_dir.rmdir()

    return result
