"""
Wtyczka mutująca usuwająca niezarządzane powiązania AlertRule z panelami dashboardów
(`panelRef` oraz `__dashboardUid__`/`__panelId__`).

Powiązania wskazujące na zarządzane dashboardy z repozytorium (`d-<20 hex>`) są zachowywane.
Niezarządzane referencje (np. do prototypów z folderów roboczych) oraz osierocone `__panelId__`
są usuwane przed zapisem na dysk.

Wtyczka jest domyślnie aktywna dla wszystkich stacków.
- Aby ją wyłączyć globalnie: ustaw `DISABLED = True` lub dodaj prefiks `_` w nazwie pliku.
- Aby zawęzić ją do wybranych środowisk lub folderów, dopisz w nagłówku np.:
  `ENVS = ("prd",)` lub `EXCLUDE_FOLDERS = ("**/Sandbox",)`.
"""

from typing import Any

from grafana_normalizer.plugins import PluginContext
from grafana_normalizer.resources.dashboard import is_managed_dashboard_uid

KINDS = ("AlertRule",)


def mutate(manifest: dict[str, Any], ctx: PluginContext) -> None:
    """Usuwa niezarządzane referencje do dashboardu i panelu z manifestu AlertRule przed zapisem na dysk."""
    raw_spec = manifest.get("spec")
    if not isinstance(raw_spec, dict):
        return

    # 1. Natywne pole CRD (rules.alerting.grafana.app/v1beta1, np. po `gcx resources pull`)
    if "panelRef" in raw_spec:
        raw_panel_ref = raw_spec.get("panelRef")
        panel_dash_uid = (
            raw_panel_ref.get("dashboardUID") or raw_panel_ref.get("dashboardUid")
            if isinstance(raw_panel_ref, dict)
            else None
        )
        if not is_managed_dashboard_uid(panel_dash_uid):
            raw_spec.pop("panelRef", None)

    # 2. Adnotacje z eksportu UI (apiVersion: 1 -> spec.annotations)
    raw_annotations = raw_spec.get("annotations")
    if isinstance(raw_annotations, dict) and not is_managed_dashboard_uid(
        raw_annotations.get("__dashboardUid__")
    ):
        raw_annotations.pop("__dashboardUid__", None)
        raw_annotations.pop("__panelId__", None)
        if not raw_annotations:
            raw_spec.pop("annotations", None)
