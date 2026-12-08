"""
Szablon wtyczki walidującej jakość AlertRule.

Pliki zaczynające się od znaku `_` są automatycznie pomijane przez loader wtyczek.
Aby aktywować tę wtyczkę w pipeline CI (uruchamianą w kolejności alfabetycznej dla zasobów
dodanych lub zmodyfikowanych w PR), zmień nazwę pliku np. na `01_alertrule_quality.py`
i dostosuj wybrane reguły poniżej.
"""

from typing import Any

from grafana_normalizer.models import ValidationIssue
from grafana_normalizer.plugins import PluginContext


def validate(manifest: dict[str, Any], ctx: PluginContext) -> list[ValidationIssue]:
    """Przykładowa walidacja jakości reguły AlertRule (szablon do rozbudowy)."""
    if ctx.kind != "AlertRule":
        return []

    raw_spec = manifest.get("spec")
    spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}

    raw_annotations = spec.get("annotations")
    annotations: dict[str, Any] = raw_annotations if isinstance(raw_annotations, dict) else {}

    raw_labels = spec.get("labels")
    labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}

    issues: list[ValidationIssue] = []

    # Przykład 1: Ostrzeżenie, gdy alert nie ma opisu w annotations.summary
    if not str(annotations.get("summary", "")).strip():
        issues.append(ctx.warning("AlertRule should define a non-empty spec.annotations.summary"))

    # Przykład 2: Błąd blokujący PR, gdy alert nie ma etykiety severity
    if not str(labels.get("severity", "")).strip():
        issues.append(ctx.error("AlertRule must define spec.labels.severity"))

    # Przykład 3: Ostrzeżenie przed flappingiem, gdy `for` wynosi 0s
    if str(spec.get("for", "0s")).strip() in ("", "0", "0s"):
        issues.append(ctx.warning("AlertRule has spec.for set to 0s (risk of alert flapping)"))

    return issues
