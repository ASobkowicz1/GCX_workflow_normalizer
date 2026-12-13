"""Wtyczka mutująca uzupełniająca bazowe tagi Dashboardu na podstawie ścieżki folderu w repozytorium."""

import re
from typing import Any

from grafana_normalizer.paths import slugify_token
from grafana_normalizer.plugins import PluginContext

# Mapowanie głównej kategorii z nazwy folderu L0 na bazowy tag dashboardu
ROOT_CATEGORY_TAGS: dict[str, str] = {
    "applications": "app",
    "infrastructure": "infra",
}

# Dopasowuje nazwy folderów głównych (bez przedrostka środowiska lub z opcjonalnym `<env>`), np.:
# - "Applications", "PRD Applications", "PRD - Applications", "DEV-Applications"
# - "Infrastructure", "PRD Infrastructure", "PRD - Infrastructure", "TECH_Infrastructure"
ROOT_FOLDER_RE = re.compile(
    r"^(?:(?P<env>[a-zA-Z0-9]+)(?:\s*[-_]\s*|\s+))?(?P<category>applications|infrastructure)$",
    re.IGNORECASE,
)


def mutate(manifest: dict[str, Any], ctx: PluginContext) -> None:
    """
    Dopisuje do `spec.tags` dashboardu tagi wynikające z jego położenia w drzewie folderów:
    - `Applications/<App>` (oraz opcjonalnie `<env> Applications/<App>`) -> np. `app`, `frontend`
    - `Infrastructure/<Cloud>` (oraz opcjonalnie `<env> Infrastructure/<Cloud>`) -> np. `infra`, `azure` / `aws`
    Zachowuje wszystkie istniejące tagi autora i pilnuje braku duplikatów (case-insensitive).
    """
    if ctx.kind != "Dashboard" or not ctx.folder_segments:
        return

    match = ROOT_FOLDER_RE.match(ctx.folder_segments[0].strip())
    if not match:
        return

    category_key = match.group("category").lower()
    derived_tags: list[str] = [ROOT_CATEGORY_TAGS[category_key]]

    if len(ctx.folder_segments) >= 2:
        sub_tag = slugify_token(ctx.folder_segments[1])
        if sub_tag and sub_tag.lower() not in {t.lower() for t in derived_tags}:
            derived_tags.append(sub_tag)

    raw_spec = manifest.get("spec")
    if not isinstance(raw_spec, dict):
        return

    raw_tags = raw_spec.get("tags")
    existing_tags: list[str] = (
        [t for t in raw_tags if isinstance(t, str)] if isinstance(raw_tags, list) else []
    )
    seen_lower = {t.lower() for t in existing_tags}
    merged_tags = list(existing_tags)

    for tag in derived_tags:
        if tag.lower() not in seen_lower:
            merged_tags.append(tag)
            seen_lower.add(tag.lower())

    raw_spec["tags"] = merged_tags
