"""
Wtyczka mutująca usuwająca powiązania AlertRule z panelami dashboardów (panelRef oraz __dashboardUid__/__panelId__).

Pliki zaczynające się od znaku `_` są automatycznie pomijane przez loader wtyczek.
Aby aktywować tę wtyczkę globalnie (dla wszystkich stacków), usuń `_` w `plugins/default/mutating/`.
Aby aktywować ją tylko dla jednego stacka (np. PRD), skopiuj plik jako
`plugins/prd/mutating/02_strip_alert_panel_links.py`.
"""

from typing import Any

from grafana_normalizer.plugins import PluginContext


def mutate(manifest: dict[str, Any], ctx: PluginContext) -> None:
    """Usuwa referencje do dashboardu i panelu z manifestu AlertRule przed zapisem na dysk."""
    if ctx.kind != "AlertRule":
        return

    raw_spec = manifest.get("spec")
    if not isinstance(raw_spec, dict):
        return

    # 1. Natywne pole CRD (rules.alerting.grafana.app/v1beta1, np. po `gcx resources pull`)
    raw_spec.pop("panelRef", None)

    # 2. Adnotacje z eksportu UI (apiVersion: 1 -> spec.annotations)
    raw_annotations = raw_spec.get("annotations")
    if isinstance(raw_annotations, dict):
        raw_annotations.pop("__dashboardUid__", None)
        raw_annotations.pop("__panelId__", None)
        if not raw_annotations:
            raw_spec.pop("annotations", None)
