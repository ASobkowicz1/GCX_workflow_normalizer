"""
Wtyczka mutująca zamieniająca pełne adresy URL Grafany Cloud (`*.grafana.net`) w linkach dashboardów
na bezpieczne ścieżki względne (`/d/...`, `/d-solo/...`, `/dashboards/...`, `/explore`, itd.).

Obsługuje dashboardy v1 oraz v2 (`spec.links`, linki paneli, `fieldConfig.defaults.links`,
`fieldConfig.overrides` oraz zagnieżdżone panele wewnątrz zwiniętych wierszy `row` w v1).
Linki zewnętrzne (np. Jira, Wiki), linki oparte na tagach (`type: "dashboards"`), dynamiczne hosty
(np. `https://${stack}.grafana.net/...`) oraz ścieżki inne niż UI Grafany pozostają nietknięte.

Wzorce hostów pochodzą ze stałej `GRAFANA_LINK_HOSTS` w `grafana_normalizer/config.py`.
- Aby wyłączyć wtyczkę globalnie: ustaw `DISABLED = True` lub dodaj prefiks `_` w nazwie pliku.
- Aby zawęzić ją do wybranych środowisk lub folderów, dopisz w nagłówku np.:
  `ENVS = ("prd",)` lub `EXCLUDE_FOLDERS = ("**/Sandbox",)`.
"""

from typing import Any
from urllib.parse import urlsplit, urlunsplit

from grafana_normalizer.plugins import PluginContext
from grafana_normalizer.resources.dashboard import (
    is_grafana_ui_path,
    iter_dashboard_link_objects,
    matches_grafana_host,
)

KINDS = ("Dashboard",)


def _to_relative_grafana_url(raw_url: str) -> str | None:
    """
    Zwraca ścieżkę względną `/...` (z zachowaniem query string, zmiennych `${...}` i fragmentu),
    jeśli `raw_url` wskazuje na host dopasowany do `config.GRAFANA_LINK_HOSTS` i ścieżkę UI Grafany.
    W przeciwnym razie zwraca `None`.
    """
    cleaned = raw_url.strip()
    if not cleaned:
        return None

    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if parts.hostname is None or "$" in parts.netloc:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if not matches_grafana_host(parts.hostname):
        return None
    if not is_grafana_ui_path(parts.path):
        return None

    return urlunsplit(("", "", parts.path, parts.query, parts.fragment))


def mutate(manifest: dict[str, Any], ctx: PluginContext) -> None:
    """Konwertuje pełne adresy URL Grafany Cloud w linkach dashboardu na ścieżki względne."""
    raw_spec = manifest.get("spec")
    if not isinstance(raw_spec, dict):
        return

    for _location, link in iter_dashboard_link_objects(raw_spec):
        if link.get("type") == "dashboards":
            continue
        raw_url = link.get("url")
        if not isinstance(raw_url, str):
            continue
        relative_url = _to_relative_grafana_url(raw_url)
        if relative_url is not None:
            link["url"] = relative_url
