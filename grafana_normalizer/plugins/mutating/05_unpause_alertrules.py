"""
Wtyczka mutująca automatycznie odpauzowująca reguły `AlertRule` (`spec.paused` / `spec.isPaused`).

Domyślnie aktywna wyłącznie dla `AlertRule` na wszystkich stackach — chroni przed przypadkowym
wdrożeniem reguł wyeksportowanych z folderu roboczego w stanie wstrzymanym (`isPaused: true`).
- Aby włączyć odpauzowywanie również dla `RecordingRule`, zamień deklarację `KINDS` poniżej na:
  `KINDS = ("AlertRule", "RecordingRule")`
- Aby wyłączyć wtyczkę globalnie: ustaw `DISABLED = True` lub dodaj prefiks `_` w nazwie pliku.
- Aby zawęzić ją do wybranych środowisk lub folderów, dopisz w nagłówku np.:
  `ENVS = ("prd",)` lub `EXCLUDE_FOLDERS = ("**/Sandbox",)`.
"""

from typing import Any

from grafana_normalizer.plugins import PluginContext

KINDS = ("AlertRule",)
# Aby włączyć odpauzowywanie również dla RecordingRule, zamień linię powyżej na:
# KINDS = ("AlertRule", "RecordingRule")


def mutate(manifest: dict[str, Any], ctx: PluginContext) -> None:
    """Usuwa flagi pauzy (`paused`, `isPaused`) ze `spec` reguły przed zapisem na dysk."""
    raw_spec = manifest.get("spec")
    if not isinstance(raw_spec, dict):
        return

    raw_spec.pop("paused", None)
    raw_spec.pop("isPaused", None)
