"""
Wtyczka walidująca linki w dashboardach Grafany (v1 i v2) w trybie wyłącznie `WARNING`.

Nigdy nie blokuje PR (`SEVERITY = "warning"`), a w raporcie ostrzega przed linkami, które mogą
przestać działać po przeniesieniu dashboardu między stackami (dev/tech/prd):
- zahardkodowanym hostem stacka Grafany Cloud (np. `https://asdevstack.grafana.net/d/...`),
- krótkimi linkami `/goto/<id>` przypisanymi do pojedynczego stacka,
- niezarządzanymi UID-ami dashboardów (`/d/<uid>`, `/d-solo/<uid>`) spoza formatu `d-<20 hex>`,
- niezarządzanymi UID-ami folderów (`/dashboards/f/<uid>`) spoza formatu `f-<20 hex>`.

W komunikatach sugeruje używanie linków opartych na tagach (`type: "dashboards"`) lub
docelowych, zarządzanych ścieżek względnych `/d/d-...` / `/dashboards/f/f-...`.
"""

import re
from typing import Any
from urllib.parse import urlsplit

from grafana_normalizer.models import ValidationIssue
from grafana_normalizer.plugins import PluginContext
from grafana_normalizer.resources.dashboard import (
    is_grafana_ui_path,
    iter_dashboard_link_objects,
    matches_grafana_host,
)

KINDS = ("Dashboard",)
SEVERITY = "warning"

MANAGED_DASHBOARD_UID_RE = re.compile(r"^d-[0-9a-f]{20}$")
MANAGED_FOLDER_UID_RE = re.compile(r"^f-[0-9a-f]{20}$")


def _format_link_label(location: str, link: dict[str, Any]) -> str:
    """Buduje czytelną etykietę lokalizacji linku (z tytułem, jeśli został zdefiniowany)."""
    title = link.get("title")
    if isinstance(title, str) and title.strip():
        return f"{location} ('{title.strip()}')"
    return location


def validate(manifest: dict[str, Any], ctx: PluginContext) -> list[ValidationIssue]:
    """Zgłasza ostrzeżenia dla linków dashboardu zależnych od stacka lub tymczasowych UID-ów."""
    raw_spec = manifest.get("spec")
    if not isinstance(raw_spec, dict):
        return []

    issues: list[ValidationIssue] = []

    for location, link in iter_dashboard_link_objects(raw_spec):
        if link.get("type") == "dashboards":
            continue
        raw_url = link.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            continue

        url = raw_url.strip()
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        label = _format_link_label(location, link)

        if scheme in ("http", "https"):
            if (
                parts.hostname is None
                or "$" in parts.netloc
                or not matches_grafana_host(parts.hostname)
                or not is_grafana_ui_path(parts.path)
            ):
                continue
            issues.append(
                ctx.issue(
                    f"Dashboard link at {label} hardcodes Grafana stack host '{parts.hostname}' "
                    f"('{url}'). Use a relative path (e.g. '/d/...') or tag-based dashboard links "
                    "(type: 'dashboards') so links work across all stacks."
                )
            )
        elif scheme != "" or not parts.path.startswith("/"):
            continue

        segments = [seg for seg in parts.path.split("/") if seg]
        if not segments:
            continue

        if segments[0] == "goto":
            issues.append(
                ctx.issue(
                    f"Dashboard link at {label} uses a stack-specific Grafana short URL ('{url}') "
                    "that will not work on other stacks. Prefer tag-based dashboard links "
                    "(type: 'dashboards') or a relative '/d/<managed-uid>' path."
                )
            )
            continue

        if segments[0] in ("d", "d-solo") and len(segments) >= 2:
            target_uid = segments[1]
            if "$" not in target_uid and not MANAGED_DASHBOARD_UID_RE.fullmatch(target_uid):
                issues.append(
                    ctx.issue(
                        f"Dashboard link at {label} points to unmanaged dashboard UID '{target_uid}' "
                        f"('{url}'), which may break across stacks. Prefer tag-based dashboard links "
                        "(type: 'dashboards') or link to the managed 'd-...' UID after publishing "
                        "the target dashboard."
                    )
                )
            continue

        if len(segments) >= 3 and segments[0] == "dashboards" and segments[1] == "f":
            target_folder_uid = segments[2]
            if "$" not in target_folder_uid and not MANAGED_FOLDER_UID_RE.fullmatch(
                target_folder_uid
            ):
                issues.append(
                    ctx.issue(
                        f"Dashboard link at {label} points to unmanaged folder UID "
                        f"'{target_folder_uid}' ('{url}'), which may break across stacks. Prefer "
                        "tag-based dashboard links (type: 'dashboards') or link to the managed "
                        "'f-...' folder UID."
                    )
                )

    return issues
