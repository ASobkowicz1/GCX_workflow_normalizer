"""
Szablon wtyczki walidującej jakość AlertRule z deklaratywnym nagłówkiem filtrów i ostrości (`SEVERITY`).

Pliki zaczynające się od znaku `_` są automatycznie pomijane przez loader wtyczek.
- Aby włączyć wtyczkę: zmień nazwę np. na `plugins/validating/10_alertrule_quality.py`.
- Wszystkie stałe konfiguracyjne poniżej (`KINDS`, `ENVS`, `EXCLUDE_ENVS`, `INCLUDE_FOLDERS`,
  `EXCLUDE_FOLDERS`, `SEVERITY`, `DISABLED`) są opcjonalne i oceniane przez loader.
- `ctx.issue(...)` automatycznie dobiera poziom (`WARNING` / `ERROR`) z `SEVERITY` dla bieżącego `--env`.
"""

from typing import Any

from grafana_normalizer.models import ValidationIssue
from grafana_normalizer.plugins import PluginContext

KINDS = ("AlertRule",)
EXCLUDE_ENVS = ("tech",)
EXCLUDE_FOLDERS = ("**/Sandbox",)
SEVERITY = {"default": "warning", "prd": "error"}


def validate(manifest: dict[str, Any], ctx: PluginContext) -> list[ValidationIssue]:
    """Przykładowa walidacja jakości reguły AlertRule."""
    raw_spec = manifest.get("spec")
    spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}

    raw_annotations = spec.get("annotations")
    annotations: dict[str, Any] = raw_annotations if isinstance(raw_annotations, dict) else {}

    raw_labels = spec.get("labels")
    labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}

    issues: list[ValidationIssue] = []

    # Przykład 1: Zawsze ostrzeżenie, gdy alert nie ma opisu w annotations.summary
    if not str(annotations.get("summary", "")).strip():
        issues.append(ctx.warning("AlertRule should define a non-empty spec.annotations.summary"))

    # Przykład 2: Poziom wg SEVERITY (`WARNING` domyślnie, `ERROR` na PRD)
    if not str(labels.get("severity", "")).strip():
        issues.append(ctx.issue("AlertRule must define spec.labels.severity"))

    # Przykład 3: Ostrzeżenie przed flappingiem, gdy `for` wynosi 0s
    if str(spec.get("for", "0s")).strip() in ("", "0", "0s"):
        issues.append(ctx.warning("AlertRule has spec.for set to 0s (risk of alert flapping)"))

    return issues
