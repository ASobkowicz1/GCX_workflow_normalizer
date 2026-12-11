"""Moduł uzgadniający stan katalogu `data/`: normalizacja plików do `d-*.yaml` / `a-*.yaml` / `r-*.yaml` oraz budowa `folder.yaml`."""

import contextlib
import json
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from grafana_normalizer.models import (
    FileKind,
    IssueSeverity,
    ParsedFile,
    ReconcileResult,
    ValidationIssue,
)
from grafana_normalizer.parser import OWNER_FILE_NAME, detect_and_parse, dump_yaml, load_yaml
from grafana_normalizer.paths import (
    generate_uid,
    get_canonical_folder_path,
    get_folder_depth,
    slugify_filename,
)
from grafana_normalizer.plugins import (
    DEFAULT_PLUGINS_DIR,
    PluginContext,
    apply_mutating_plugins,
    load_mutating_plugins,
)
from grafana_normalizer.transformer import (
    build_folder_manifest,
    normalize_alertrule,
    normalize_dashboard,
    normalize_recordingrule,
)

FOLDER_MANIFEST_NAME = "folder.yaml"
# 1 poziom folderu głównego (L0) + maks. 4 poziomy zagnieżdżeń podfolderów w Grafanie (L1..L4) = 5 poziomów względem katalogu `grafana/`
MAX_GRAFANA_FOLDER_DEPTH = 5


@dataclass
class _CandidateResource:
    """Wewnętrzna reprezentacja pojedynczego zasobu wykrytego w folderze przed zapisem na dysk."""

    source_file: ParsedFile
    title: str
    target_filename: str
    is_raw: bool
    is_alert: bool
    is_recording: bool = False


def _expand_parsed_file_to_candidates(
    parsed: ParsedFile,
    issues: list[ValidationIssue],
) -> list[_CandidateResource]:
    """
    Przekształca wczytany plik w listę zasobów-kandydatów.
    Dla eksportu grupy alertów z UI (apiVersion: 1) wypakowuje każdą regułę jako osobny plik `a-<slug>.yaml`.
    Dla dashboardów nadaje docelową nazwę pliku z prefiksem `d-<slug>.yaml`.
    """
    if (
        parsed.kind in (FileKind.RAW_UI_ALERTRULE, FileKind.RAW_UI_RECORDINGRULE)
        and parsed.data
        and str(parsed.data.get("apiVersion", "")) == "1"
    ):
        candidates: list[_CandidateResource] = []
        for group in parsed.data.get("groups", []):
            if not isinstance(group, dict):
                continue
            for rule in group.get("rules", []):
                if not isinstance(rule, dict):
                    continue
                is_rec = "record" in rule or "metric" in rule
                rule_title = rule.get("title")
                if not rule_title or not isinstance(rule_title, str):
                    if is_rec:
                        rec_val = rule.get("record") if "record" in rule else rule.get("metric")
                        if isinstance(rec_val, dict):
                            rule_title = rec_val.get("metric") or rec_val.get("name") or "recording-rule"
                        elif isinstance(rec_val, str) and rec_val:
                            rule_title = rec_val
                        else:
                            rule_title = "recording-rule"
                    else:
                        rule_title = "alert-rule"
                rule_title = str(rule_title).strip()
                if not rule_title:
                    issues.append(
                        ValidationIssue(
                            path=parsed.path,
                            severity=IssueSeverity.ERROR,
                            message="Rule in exported group is missing a title/record name",
                        )
                    )
                    continue
                single_rule_data = {
                    "apiVersion": 1,
                    "groups": [
                        {
                            "name": group.get("name", "default"),
                            "interval": group.get("interval", "1m"),
                            "rules": [rule],
                        }
                    ],
                }
                single_parsed = ParsedFile(
                    path=parsed.path,
                    kind=FileKind.RAW_UI_RECORDINGRULE if is_rec else FileKind.RAW_UI_ALERTRULE,
                    data=single_rule_data,
                    title=rule_title,
                )
                prefix = "r" if is_rec else "a"
                try:
                    target_name = slugify_filename(rule_title, ".yaml", prefix=prefix)
                except ValueError as err:
                    issues.append(
                        ValidationIssue(
                            path=parsed.path,
                            severity=IssueSeverity.ERROR,
                            message=f"Rule title {rule_title!r} cannot be converted to filename: {err}",
                        )
                    )
                    continue
                candidates.append(
                    _CandidateResource(
                        source_file=single_parsed,
                        title=rule_title,
                        target_filename=target_name,
                        is_raw=True,
                        is_alert=not is_rec,
                        is_recording=is_rec,
                    )
                )
        return candidates

    title = (parsed.title or "").strip()
    if not title:
        issues.append(
            ValidationIssue(
                path=parsed.path,
                severity=IssueSeverity.ERROR,
                message="Resource is missing a title",
            )
        )
        return []

    is_alert = parsed.kind in (FileKind.RAW_UI_ALERTRULE, FileKind.CANONICAL_ALERTRULE)
    is_recording = parsed.kind in (
        FileKind.RAW_UI_RECORDINGRULE,
        FileKind.CANONICAL_RECORDINGRULE,
    )
    if is_alert:
        file_prefix = "a"
    elif is_recording:
        file_prefix = "r"
    else:
        file_prefix = "d"
    try:
        target_name = slugify_filename(title, ".yaml", prefix=file_prefix)
    except ValueError as err:
        issues.append(
            ValidationIssue(
                path=parsed.path,
                severity=IssueSeverity.ERROR,
                message=f"Resource title {title!r} cannot be converted to filename: {err}",
            )
        )
        return []
    is_raw = parsed.kind in (
        FileKind.RAW_UI_DASHBOARD,
        FileKind.RAW_UI_ALERTRULE,
        FileKind.RAW_UI_RECORDINGRULE,
    )

    return [
        _CandidateResource(
            source_file=parsed,
            title=title,
            target_filename=target_name,
            is_raw=is_raw,
            is_alert=is_alert,
            is_recording=is_recording,
        )
    ]


def _write_yaml_if_changed(target_path: Path, manifest: dict[str, Any], dry_run: bool) -> bool:
    """Zapisuje plik YAML na dysk wyłącznie wtedy, gdy jego treść uległa zmianie (gwarancja idempotentności)."""
    rendered = dump_yaml(manifest)
    if target_path.exists():
        existing = target_path.read_text(encoding="utf-8")
        if existing == rendered:
            return False
    if not dry_run:
        target_path.write_text(rendered, encoding="utf-8")
    return True


def extract_folder_owner_team_uid(metadata: dict[str, Any]) -> str | None:
    """Wyciąga UID zespołu-właściciela folderu z `metadata.ownerReferences` (jeśli ustawiono)."""
    raw_refs = metadata.get("ownerReferences")
    if not isinstance(raw_refs, list):
        return None
    for ref in raw_refs:
        if isinstance(ref, dict) and ref.get("kind") == "Team":
            uid = ref.get("uid") or ref.get("name")
            if isinstance(uid, str) and uid.strip():
                return uid.strip()
    return None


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


def reconcile_data_directory(
    data_root: Path,
    max_depth: int = MAX_GRAFANA_FOLDER_DEPTH,
    dry_run: bool = False,
    plugins_dir: Path | None = DEFAULT_PLUGINS_DIR,
    gcx_bin: str | None = None,
) -> ReconcileResult:
    """
    Przeprowadza pełną normalizację i walidację katalogu `data/`:
    1. Sprawdza limit zagnieżdżeń folderów Grafany (max 4 poziomy) i ignoruje głębsze katalogi z ostrzeżeniem.
    2. Wykrywa kolizje nazw zasobów w tym samym folderze (odróżniając aktualizację od kolizji).
    3. Transformuje i uruchamia wtyczki mutujące (`mutating/*.py` w kolejności alfabetycznej), zapisuje
       kanoniczne manifesty `d-<slug>.yaml` / `a-<slug>.yaml` / `r-<slug>.yaml` i usuwa surowe eksporty.
    4. Tworzy brakujące `folder.yaml` (idąc od dołu do góry: L4 -> L1) oraz kasuje puste `folder.yaml`.
    """
    data_root = data_root.resolve()
    result = ReconcileResult()
    if not data_root.exists():
        return result

    mutating_plugins = (
        load_mutating_plugins(plugins_dir, result.issues) if plugins_dir is not None else []
    )

    # KROK 0: Sprawdzenie czy użytkownik nie wrzucił przez pomyłkę dashboardu/alertu bezpośrednio do głównego `data/`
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

    # Wyliczamy (folder_dir, canonical_path, depth) jednokrotnie dla każdego podkatalogu (bez powtarzania .resolve())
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

    # KROK 1: Przetwarzanie zasobów (Dashboard / AlertRule) w katalogach o głębokości 1..max_depth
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
        # Grupowanie zasobów w katalogu po ich docelowej nazwie pliku (np. d-active-users.yaml)
        by_target_name: dict[str, list[_CandidateResource]] = {}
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
                # Jeśli plik ma strukturę manifestu folderu, ale inną nazwę (np. został przemianowany),
                # usuwamy go, aby nie duplikować zasobu.
                raw_files_to_delete.add(f)
                continue

            # Sprawdzenie czy użytkownik nie wyeksportował dashboardu z opcją "Export for sharing externally" (__inputs)
            raw_spec_val = parsed.data.get("spec") if parsed.data else None
            raw_spec: dict[str, Any] = raw_spec_val if isinstance(raw_spec_val, dict) else {}
            if parsed.data and ("__inputs" in parsed.data or "__inputs" in raw_spec):
                result.issues.append(
                    ValidationIssue(
                        path=f,
                        severity=IssueSeverity.ERROR,
                        message=(
                            "Dashboard was exported with 'Export for sharing externally' enabled "
                            "('__inputs' / ${DS_*} placeholders found). Export it without external sharing."
                        ),
                    )
                )
                continue

            for candidate in _expand_parsed_file_to_candidates(parsed, result.issues):
                by_target_name.setdefault(candidate.target_filename, []).append(candidate)

        # Rozstrzyganie: pojedynczy zasób, aktualizacja istniejącego zasobu czy kolizja nazw
        winners: list[_CandidateResource] = []

        for target_filename, group in by_target_name.items():
            if len(group) == 1:
                winner = group[0]
                winners.append(winner)
                if (folder_dir / target_filename) != winner.source_file.path:
                    raw_files_to_delete.add(winner.source_file.path)
            else:
                # Aktualizacja: 1 istniejący plik kanoniczny + 1 nowy surowy eksport o tym samym tytule
                raw_candidates = [c for c in group if c.is_raw]
                canonical_candidates = [c for c in group if not c.is_raw]
                same_type = len({(c.is_alert, c.is_recording) for c in group}) == 1

                if len(raw_candidates) == 1 and len(canonical_candidates) == 1 and same_type:
                    winner = raw_candidates[0]
                    winners.append(winner)
                    for c in group:
                        if (folder_dir / target_filename) != c.source_file.path:
                            raw_files_to_delete.add(c.source_file.path)
                else:
                    sources_str = ", ".join(c.source_file.path.name for c in group)
                    result.issues.append(
                        ValidationIssue(
                            path=folder_dir / target_filename,
                            severity=IssueSeverity.ERROR,
                            message=(
                                f"Name collision for target '{target_filename}' in '{canonical_path}' "
                                f"from files: [{sources_str}]"
                            ),
                        )
                    )

        # Transformacja zwycięskich zasobów do formatu GCX oraz uruchomienie wtyczek mutujących
        normalized_to_write: list[tuple[Path, dict[str, Any], _CandidateResource]] = []
        folder_segments = tuple(canonical_path.split("/"))

        for winner in winners:
            target_path = folder_dir / winner.target_filename
            if winner.is_alert:
                res_kind = "AlertRule"
                res_uid = generate_uid("a", canonical_path, winner.title)
                manifest = normalize_alertrule(winner.source_file, folder_uid, res_uid)
            elif winner.is_recording:
                res_kind = "RecordingRule"
                res_uid = generate_uid("r", canonical_path, winner.title)
                manifest = normalize_recordingrule(winner.source_file, folder_uid, res_uid)
            else:
                res_kind = "Dashboard"
                res_uid = generate_uid("d", canonical_path, winner.title)
                manifest = normalize_dashboard(winner.source_file, folder_uid, res_uid)

            if mutating_plugins:
                ctx = PluginContext(
                    kind=res_kind,
                    name=res_uid,
                    title=winner.title,
                    canonical_folder=canonical_path,
                    folder_segments=folder_segments,
                    file_path=target_path,
                )
                manifest, mutated_ok = apply_mutating_plugins(
                    manifest, ctx, mutating_plugins, result.issues
                )
                if not mutated_ok:
                    if target_path.exists():
                        dirs_with_resources.add(folder_dir)
                    continue

            normalized_to_write.append((target_path, manifest, winner))

        # Zapis kanonicznych plików YAML oraz usunięcie starych surowych plików
        for target_path, manifest, _winner in normalized_to_write:
            if _write_yaml_if_changed(target_path, manifest, dry_run=dry_run):
                result.written_files.append(target_path)
            dirs_with_resources.add(folder_dir)

        for raw_path in sorted(raw_files_to_delete):
            if not result.has_errors:
                if not dry_run and raw_path.exists():
                    raw_path.unlink()
                result.deleted_raw_files.append(raw_path)

    # KROK 2: Zarządzanie manifestami folder.yaml od najgłębszego poziomu w górę (L4 -> L1)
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
                    # Tryb offline (np. --skip-gcx): zachowujemy dotychczasowego ownera z folder.yaml
                    owner_team_uid = _read_existing_folder_owner_uid(folder_manifest_path)
            elif folder_dir in invalid_owner_dirs:
                owner_team_uid = _read_existing_folder_owner_uid(folder_manifest_path)

            folder_manifest = build_folder_manifest(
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
                )
                folder_manifest, mutated_ok = apply_mutating_plugins(
                    folder_manifest, folder_ctx, mutating_plugins, result.issues
                )
                if not mutated_ok:
                    continue

            if _write_yaml_if_changed(folder_manifest_path, folder_manifest, dry_run=dry_run):
                result.written_files.append(folder_manifest_path)
        else:
            # Jeśli folder (ani żaden jego podfolder) nie ma już zasobów -> usuwamy sierocy folder.yaml, folder_owner.yaml i pusty katalog
            if folder_manifest_path.exists():
                if not dry_run:
                    folder_manifest_path.unlink()
                result.deleted_empty_folders.append(folder_manifest_path)
            owner_manifest_path = folder_dir / OWNER_FILE_NAME
            if owner_manifest_path.exists() and not result.has_errors:
                if not dry_run:
                    owner_manifest_path.unlink()
                result.deleted_empty_folders.append(owner_manifest_path)
            if not dry_run and folder_dir.exists():
                with contextlib.suppress(OSError):
                    folder_dir.rmdir()

    return result
