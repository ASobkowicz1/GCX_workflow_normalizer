"""Wtyczka mutująca uzupełniająca bazowe etykiety (`spec.labels`) AlertRule na podstawie ścieżki folderu."""

import re
from typing import Any

from grafana_normalizer.paths import slugify_token
from grafana_normalizer.plugins import PluginContext

KINDS = ("AlertRule",)

# Mapowanie głównej kategorii z nazwy folderu L0 na (wartość `domain`, klucz dla podfolderu L1)
ROOT_CATEGORY_LABELS: dict[str, tuple[str, str]] = {
    "applications": ("app", "application"),
    "infrastructure": ("infra", "platform"),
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
    Dopisuje brakujące etykiety do `spec.labels` reguły AlertRule na podstawie położenia w drzewie folderów:
    - `Applications/<App>` (oraz opcjonalnie `<env> Applications/<App>`) -> `domain: app`, `application: <slug>`
    - `Infrastructure/<Platform>` (oraz opcjonalnie `<env> Infrastructure/<Platform>`) -> `domain: infra`, `platform: <slug>`
    Szanuje ręczne etykiety autora (nie nadpisuje już ustawionych, niepustych wartości).
    """
    if not ctx.folder_segments:
        return

    match = ROOT_FOLDER_RE.match(ctx.folder_segments[0].strip())
    if not match:
        return

    category_key = match.group("category").lower()
    domain_val, sub_label_key = ROOT_CATEGORY_LABELS[category_key]
    derived_labels: dict[str, str] = {"domain": domain_val}

    if len(ctx.folder_segments) >= 2:
        sub_val = slugify_token(ctx.folder_segments[1])
        if sub_val:
            derived_labels[sub_label_key] = sub_val

    raw_spec = manifest.get("spec")
    if not isinstance(raw_spec, dict):
        return

    raw_labels = raw_spec.get("labels")
    labels: dict[str, Any] = dict(raw_labels) if isinstance(raw_labels, dict) else {}

    for key, value in derived_labels.items():
        existing = labels.get(key)
        if existing is None or not str(existing).strip():
            labels[key] = value

    raw_spec["labels"] = labels
