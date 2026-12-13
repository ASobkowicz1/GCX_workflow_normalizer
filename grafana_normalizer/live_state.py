"""Pobieranie aktualnego stanu zasobów z żywej Grafany za pomocą `gcx resources pull` (obsługuje OAuth Keychain oraz Tokeny SA)."""

import copy
import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from grafana_normalizer.paths import MANAGED_UID_PATTERN, is_managed_uid
from grafana_normalizer.resources import (
    DURATION_PART_RE,
    REGISTRY,
    extract_folder_owner_team_uid,
)


@dataclass
class LiveGrafanaResource:
    """Zasób pobrany bezpośrednio z żywego API Grafany."""

    kind: str  # np. "Folder", "Dashboard", "AlertRule", "RecordingRule" lub dowolny zasób z REGISTRY
    name: str  # metadata.name (deterministyczny UID zasobu)
    title: str
    folder_uid: str | None
    spec: dict[str, Any]
    owner_team_uid: str | None = None


def canonicalize_spec(kind: str, spec: dict[str, Any]) -> dict[str, Any]:
    """
    Oczyszcza słownik `spec` z pól dynamicznie dopisywanych lub pomijanych przez serwer Grafany,
    delegując kanonizację do odpowiedniego `ResourceHandler` z centralnego rejestru `REGISTRY`.
    """
    handler = REGISTRY.get_by_kind(kind)
    if handler is not None:
        return handler.canonicalize_spec(spec)
    return copy.deepcopy(spec)


def fetch_live_managed_resources(
    gcx_bin: str = "./gcx",
) -> dict[tuple[str, str], LiveGrafanaResource]:
    """
    Używa `gcx resources pull <plurals...>` do tymczasowego katalogu,
    dzięki czemu działa zarówno z lokalnym logowaniem OAuth (macOS Keychain), jak i tokenami w CI/CD.
    Zwraca słownik `{(kind, uid): LiveGrafanaResource}` dla zasobów posiadających nasz deterministyczny UID.
    """
    resources: dict[tuple[str, str], LiveGrafanaResource] = {}
    pull_plurals = REGISTRY.gcx_pull_plurals()
    if not pull_plurals:
        return resources

    with tempfile.TemporaryDirectory(prefix="gcx-live-state-") as tmp_dir:
        cmd = [
            gcx_bin,
            "resources",
            "pull",
            *pull_plurals,
            "-p",
            tmp_dir,
            "-o",
            "json",
            "--include-managed",
            "--on-error",
            "ignore",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"gcx binary not found: '{gcx_bin}'. Please specify it explicitly via --gcx-bin (e.g. --gcx-bin gcx)."
            ) from exc

        pulled_files = list(Path(tmp_dir).rglob("*.json"))
        combined_err = f"{proc.stdout}\n{proc.stderr}".lower()
        fatal_error_keywords = (
            "unauthorized",
            "401",
            "forbidden",
            "403",
            "invalid configuration",
            "connection refused",
            "no such host",
            "dial tcp",
            "timeout",
            "context deadline exceeded",
            "bad gateway",
            "service unavailable",
        )
        if proc.returncode != 0 and (
            any(err in combined_err for err in fatal_error_keywords)
            or (
                not pulled_files
                and "0 resources pulled" not in combined_err
                and "no resources" not in combined_err
            )
        ):
            raise RuntimeError(
                f"GCX connection or authorization error while fetching Grafana state:\n{proc.stderr or proc.stdout}"
            )

        for json_file in pulled_files:
            try:
                item = json.loads(json_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(item, dict):
                continue

            kind = str(item.get("kind", ""))
            if REGISTRY.get_by_kind(kind) is None:
                continue

            raw_meta = item.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            name = str(meta.get("name", ""))
            if not is_managed_uid(name):
                continue

            raw_annotations = meta.get("annotations")
            annotations: dict[str, Any] = (
                raw_annotations if isinstance(raw_annotations, dict) else {}
            )
            folder_uid = annotations.get("grafana.app/folder")
            raw_spec = item.get("spec")
            spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
            title = str(spec.get("title", name))

            resources[(kind, name)] = LiveGrafanaResource(
                kind=kind,
                name=name,
                title=title,
                folder_uid=folder_uid,
                spec=canonicalize_spec(kind, spec),
                owner_team_uid=extract_folder_owner_team_uid(meta) if kind == "Folder" else None,
            )

    return resources


__all__ = [
    "DURATION_PART_RE",
    "MANAGED_UID_PATTERN",
    "LiveGrafanaResource",
    "canonicalize_spec",
    "extract_folder_owner_team_uid",
    "fetch_live_managed_resources",
    "is_managed_uid",
]
