"""
Szablon wtyczki walidującej jakość AlertRule (wspierający warstwy `default/` + `<env>/` oraz `ctx.env`).

Pliki zaczynające się od znaku `_` są automatycznie pomijane przez loader wtyczek.
- Aby włączyć wtyczkę globalnie: zmień nazwę np. na `plugins/default/validating/10_alertrule_quality.py`.
- Aby nadpisać ją na konkretnym stacku: utwórz plik o tej samej nazwie w `plugins/prd/validating/10_alertrule_quality.py`.
- Aby wyłączyć wtyczkę z `default/` na wybranym stacku (np. `tech`): utwórz plik
  `plugins/tech/validating/10_alertrule_quality.py` zawierający pojedynczą linię `DISABLED = True`.
"""

from typing import Any

from grafana_normalizer.models import ValidationIssue
from grafana_normalizer.plugins import PluginContext


def validate(manifest: dict[str, Any], ctx: PluginContext) -> list[ValidationIssue]:
    """Przykładowa walidacja jakości reguły AlertRule z rozróżnieniem ostrości przez `ctx.env`."""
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

    # Przykład 2: Brak etykiety severity -> twardy ERROR na PRD, ostrzeżenie na DEV/TECH
    if not str(labels.get("severity", "")).strip():
        if ctx.env == "prd":
            issues.append(ctx.error("AlertRule must define spec.labels.severity on PRD"))
        else:
            issues.append(ctx.warning("AlertRule should define spec.labels.severity"))

    # Przykład 3: Ostrzeżenie przed flappingiem, gdy `for` wynosi 0s
    if str(spec.get("for", "0s")).strip() in ("", "0", "0s"):
        issues.append(ctx.warning("AlertRule has spec.for set to 0s (risk of alert flapping)"))

    return issues
