"""Handler zasobu `Folder` (`folder.grafana.app/v1`) oraz obsługa `folder_owner.yaml` i katalogu zespołów Grafany."""

import json
import subprocess
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from grafana_normalizer import transformer
from grafana_normalizer.config import MAX_FOLDER_OWNER_LENGTH, OWNER_FILE_NAME
from grafana_normalizer.models import FileKind, IssueSeverity, ParsedFile, ValidationIssue
from grafana_normalizer.resources.base import ResourceHandler, ResourceScope

_YAML_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
TEAM_SEARCH_PER_PAGE = 1000
MAX_TEAM_SEARCH_PAGES = 20


@dataclass
class TeamDirectoryCache:
    """
    Cache listy zespołów Grafany pobierany jednorazowo na cały przebieg normalizera.
    Dzięki temu nawet dziesiątki plików `folder_owner.yaml` w repozytorium wykonują łącznie
    tylko jedno wywołanie `gcx api /api/teams/search` (z automatyczną paginacją powyżej 1000 zespołów).
    """

    loaded: bool = False
    load_error: str | None = None
    teams: list[tuple[str, str]] = field(default_factory=list)
    resolved: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)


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


def read_existing_folder_owner_uid(folder_manifest_path: Path) -> str | None:
    """Odczytuje dotychczasowy UID zespołu z istniejącego pliku `folder.yaml` na dysku."""
    if not folder_manifest_path.is_file():
        return None
    try:
        doc = yaml.load(folder_manifest_path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(doc, dict):
        return None
    raw_meta = doc.get("metadata")
    if not isinstance(raw_meta, dict):
        return None
    return extract_folder_owner_team_uid(raw_meta)


def _fetch_all_teams_via_gcx(
    gcx_bin: str,
) -> tuple[list[tuple[str, str]], str | None]:
    """
    Pobiera pełną listę zespołów z API Grafany (`/api/teams/search?perpage=1000&page=1`),
    z automatyczną paginacją dla instancji mających ponad `TEAM_SEARCH_PER_PAGE` zespołów.
    """
    effective_per_page = TEAM_SEARCH_PER_PAGE
    teams: list[tuple[str, str]] = []
    seen_uids: set[str] = set()
    page = 1

    while page <= MAX_TEAM_SEARCH_PAGES:
        qs = urllib.parse.urlencode({"perpage": str(effective_per_page), "page": str(page)})
        cmd = [gcx_bin, "api", f"/api/teams/search?{qs}", "-o", "json"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            return [], f"gcx binary not found: '{gcx_bin}'"

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
            return [], f"Failed to query Grafana teams via gcx api: {detail}"

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return [], "Unexpected non-JSON response from Grafana teams API"

        raw_teams = payload.get("teams") if isinstance(payload, dict) else None
        if not isinstance(raw_teams, list):
            return [], "Unexpected response structure from Grafana teams API"

        for team in raw_teams:
            if not isinstance(team, dict):
                continue
            team_uid = str(team.get("uid", "")).strip()
            team_name = str(team.get("name", "")).strip()
            if team_uid and team_name and team_uid not in seen_uids:
                seen_uids.add(team_uid)
                teams.append((team_uid, team_name))

        total_count = payload.get("totalCount") if isinstance(payload, dict) else None
        if (
            not isinstance(total_count, int)
            or len(teams) >= total_count
            or not raw_teams
            or len(raw_teams) < effective_per_page
        ):
            break
        page += 1

    return teams, None


def resolve_team_uid_via_gcx(
    owner_ref: str,
    gcx_bin: str,
    cache: TeamDirectoryCache,
) -> tuple[str | None, str | None]:
    """
    Rozwiązuje kod zespołu (np. 'L2B5' z 'IT Division | L2B5' lub 'L2B5I' z 'Cloud Ops | L2B5I')
    albo krótką pełną nazwę zespołu (np. 'DevOps') do UID zespołu na docelowym stacku Grafany.
    Lista zespołów jest pobierana z API jednorazowo i dopasowywana dokładnie (bez kolizji prefiksów).
    """
    query_str = owner_ref.strip()
    needle = query_str.lower()
    if needle in cache.resolved:
        return cache.resolved[needle]

    if not cache.loaded:
        teams, err = _fetch_all_teams_via_gcx(gcx_bin)
        cache.teams = teams
        cache.load_error = err
        cache.loaded = True

    if cache.load_error is not None:
        return None, cache.load_error

    matched_by_uid: dict[str, str] = {}
    for team_uid, team_name in cache.teams:
        is_exact_name = team_name.lower() == needle
        is_code_suffix = "|" in team_name and team_name.rsplit("|", 1)[1].strip().lower() == needle
        if is_exact_name or is_code_suffix:
            matched_by_uid[team_uid] = team_name

    if not matched_by_uid:
        res: tuple[str | None, str | None] = (
            None,
            f"Team matching owner '{query_str}' was not found in Grafana",
        )
    elif len(matched_by_uid) > 1:
        names_str = ", ".join(sorted(repr(name) for name in matched_by_uid.values()))
        res = (
            None,
            f"Ambiguous owner '{query_str}' matched multiple Grafana teams: {names_str}",
        )
    else:
        res = (next(iter(matched_by_uid.keys())), None)

    cache.resolved[needle] = res
    return res


def _detect_folder_owner_file(file_path: Path, data: dict[str, Any]) -> ParsedFile:
    """Waliduje i rozpoznaje plik deklaratywnego właściciela folderu (`folder_owner.yaml`)."""
    raw_owner = data.get("owner")
    if not isinstance(raw_owner, str) or not raw_owner.strip():
        return ParsedFile(
            path=file_path,
            kind=FileKind.INVALID,
            data=data,
            error="Must define a non-empty string field 'owner'",
        )
    owner_val = raw_owner.strip()
    if len(owner_val) > MAX_FOLDER_OWNER_LENGTH:
        return ParsedFile(
            path=file_path,
            kind=FileKind.INVALID,
            data=data,
            error=(
                f"Field 'owner' value '{owner_val}' exceeds maximum length "
                f"of {MAX_FOLDER_OWNER_LENGTH} characters (got {len(owner_val)})"
            ),
        )
    extra_keys = set(data.keys()) - {"owner"}
    if extra_keys:
        unknown_str = ", ".join(sorted(str(k) for k in extra_keys))
        return ParsedFile(
            path=file_path,
            kind=FileKind.INVALID,
            data=data,
            error=f"Unsupported field(s): {unknown_str} (only 'owner' is allowed)",
        )
    return ParsedFile(
        path=file_path,
        kind=FileKind.FOLDER_OWNER,
        data=data,
        title=owner_val,
    )


class FolderHandler(ResourceHandler):
    """Obsługa manifestów folderów Grafany (`folder.yaml`) oraz powiązanego sidecara `folder_owner.yaml`."""

    kind = "Folder"
    api_group = "folder.grafana.app"
    gcx_plural = "folders"
    uid_prefix = "f"
    scope = ResourceScope.FOLDER
    apply_priority = 10

    def detect(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
        has_server_fields: bool,
    ) -> ParsedFile | None:
        if file_path.name == OWNER_FILE_NAME:
            return _detect_folder_owner_file(file_path, data)

        api_version = str(data.get("apiVersion", ""))
        if api_version.startswith(f"{self.api_group}/") and data.get("kind") == self.kind:
            raw_spec = data.get("spec")
            spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
            title = spec.get("title")
            return ParsedFile(
                path=file_path,
                kind=FileKind.CANONICAL_FOLDER,
                data=data,
                title=title if isinstance(title, str) else None,
                resource_kind=self.kind,
                is_raw=False,
            )
        return None

    def normalize(
        self,
        parsed: ParsedFile,
        resource_uid: str,
        folder_uid: str | None = None,
    ) -> dict[str, Any]:
        return transformer.build_folder_manifest(
            title=(parsed.title or "").strip(),
            folder_uid=resource_uid,
            parent_uid=folder_uid,
        )

    def build_manifest_with_owner(
        self,
        *,
        title: str,
        folder_uid: str,
        parent_uid: str | None,
        folder_manifest_path: Path,
        owner_entry: tuple[Path, str] | None,
        has_invalid_owner_file: bool,
        gcx_bin: str | None,
        team_cache: TeamDirectoryCache,
        issues: list[ValidationIssue],
    ) -> dict[str, Any]:
        """
        Buduje kanoniczny manifest `folder.yaml`, rozwiązując opcjonalny `folder_owner.yaml`
        do `metadata.ownerReferences` (lub zachowując dotychczasowego właściciela w trybie offline).
        """
        owner_team_uid: str | None = None
        if owner_entry is not None:
            owner_file, owner_ref = owner_entry
            if gcx_bin:
                resolved_uid, owner_err = resolve_team_uid_via_gcx(
                    owner_ref, gcx_bin, team_cache
                )
                if owner_err:
                    issues.append(
                        ValidationIssue(
                            path=owner_file,
                            severity=IssueSeverity.ERROR,
                            message=owner_err,
                        )
                    )
                    owner_team_uid = read_existing_folder_owner_uid(folder_manifest_path)
                else:
                    owner_team_uid = resolved_uid
            else:
                owner_team_uid = read_existing_folder_owner_uid(folder_manifest_path)
        elif has_invalid_owner_file:
            owner_team_uid = read_existing_folder_owner_uid(folder_manifest_path)

        return transformer.build_folder_manifest(
            title=title,
            folder_uid=folder_uid,
            parent_uid=parent_uid,
            owner_team_uid=owner_team_uid,
        )

    def canonicalize_spec(self, spec: dict[str, Any]) -> dict[str, Any]:
        return {
            "title": str(spec.get("title", "")).strip(),
        }

    def canonicalize_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        owner_uid = extract_folder_owner_team_uid(metadata)
        return {"owner_team_uid": owner_uid} if owner_uid else {}
