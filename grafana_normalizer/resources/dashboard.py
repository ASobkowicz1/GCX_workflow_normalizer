"""Handler zasobu `Dashboard` (`dashboard.grafana.app/v1` oraz `v2`)."""

import re
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from grafana_normalizer import config, transformer
from grafana_normalizer.models import FileKind, ParsedFile
from grafana_normalizer.resources.base import ResourceHandler, ResourceScope

GRAFANA_UI_PATH_PREFIXES: tuple[str, ...] = (
    "/d",
    "/d-solo",
    "/dashboards",
    "/explore",
    "/alerting",
    "/a",
    "/goto",
)

MANAGED_DASHBOARD_UID_RE = re.compile(r"^d-[0-9a-f]{20}$")
MANAGED_FOLDER_UID_RE = re.compile(r"^f-[0-9a-f]{20}$")


def is_managed_dashboard_uid(uid: Any) -> bool:
    """Sprawdza, czy podana wartość to deterministyczny UID dashboardu z repozytorium (`d-<20 hex>`)."""
    return isinstance(uid, str) and bool(MANAGED_DASHBOARD_UID_RE.fullmatch(uid.strip()))


def is_managed_folder_uid(uid: Any) -> bool:
    """Sprawdza, czy podana wartość to deterministyczny UID folderu z repozytorium (`f-<20 hex>`)."""
    return isinstance(uid, str) and bool(MANAGED_FOLDER_UID_RE.fullmatch(uid.strip()))


def matches_grafana_host(hostname: str) -> bool:
    """Sprawdza, czy nazwa hosta pasuje do wzorców w `config.GRAFANA_LINK_HOSTS`."""
    lowered = hostname.lower()
    return any(
        fnmatchcase(lowered, pattern.lower())
        for pattern in config.GRAFANA_LINK_HOSTS
        if pattern.strip()
    )


def is_grafana_ui_path(path: str) -> bool:
    """Sprawdza, czy ścieżka URL prowadzi do widoku UI Grafany."""
    return any(
        path == prefix or path.startswith(f"{prefix}/")
        for prefix in GRAFANA_UI_PATH_PREFIXES
    )


def _iter_field_config_links(
    field_config: Any,
    prefix: str,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Iteruje po linkach danych (`defaults.links` oraz `overrides[].properties[id=links]`)."""
    if not isinstance(field_config, dict):
        return

    defaults = field_config.get("defaults")
    if isinstance(defaults, dict):
        default_links = defaults.get("links")
        if isinstance(default_links, list):
            for idx, link in enumerate(default_links):
                if isinstance(link, dict):
                    yield f"{prefix}.defaults.links[{idx}]", link

    overrides = field_config.get("overrides")
    if isinstance(overrides, list):
        for o_idx, override in enumerate(overrides):
            if not isinstance(override, dict):
                continue
            properties = override.get("properties")
            if not isinstance(properties, list):
                continue
            for p_idx, prop in enumerate(properties):
                if not isinstance(prop, dict) or prop.get("id") != "links":
                    continue
                prop_value = prop.get("value")
                if isinstance(prop_value, list):
                    for l_idx, link in enumerate(prop_value):
                        if isinstance(link, dict):
                            yield (
                                f"{prefix}.overrides[{o_idx}].properties[{p_idx}].value[{l_idx}]",
                                link,
                            )


def _iter_v1_panel_links(
    panels: Any,
    path_prefix: str,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Rekurencyjnie iteruje po linkach paneli i zagnieżdżonych wierszy (`row`) w dashboardzie v1."""
    if not isinstance(panels, list):
        return

    for idx, panel in enumerate(panels):
        if not isinstance(panel, dict):
            continue
        panel_label = f"{path_prefix}[{idx}]"
        panel_links = panel.get("links")
        if isinstance(panel_links, list):
            for l_idx, link in enumerate(panel_links):
                if isinstance(link, dict):
                    yield f"{panel_label}.links[{l_idx}]", link

        yield from _iter_field_config_links(
            panel.get("fieldConfig"),
            f"{panel_label}.fieldConfig",
        )

        nested_panels = panel.get("panels")
        if isinstance(nested_panels, list):
            yield from _iter_v1_panel_links(nested_panels, f"{panel_label}.panels")


def iter_dashboard_link_objects(spec: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """
    Iteruje po wszystkich obiektach linków w `spec` dashboardu v1 oraz v2:
    - `spec.links` (linki na pasku dashboardu),
    - dashboard v1: `spec.panels` (łącznie ze zwiniętymi wierszami `row`) oraz `fieldConfig`,
    - dashboard v2: `spec.elements.<id>.spec.links` oraz `vizConfig.spec.fieldConfig`.
    """
    top_links = spec.get("links")
    if isinstance(top_links, list):
        for idx, link in enumerate(top_links):
            if isinstance(link, dict):
                yield f"spec.links[{idx}]", link

    yield from _iter_v1_panel_links(spec.get("panels"), "spec.panels")

    elements = spec.get("elements")
    if isinstance(elements, dict):
        for elem_id, elem_obj in elements.items():
            if not isinstance(elem_obj, dict):
                continue
            elem_spec = elem_obj.get("spec")
            if not isinstance(elem_spec, dict):
                continue
            elem_label = f"spec.elements.{elem_id}.spec"
            elem_links = elem_spec.get("links")
            if isinstance(elem_links, list):
                for l_idx, link in enumerate(elem_links):
                    if isinstance(link, dict):
                        yield f"{elem_label}.links[{l_idx}]", link

            viz_config = elem_spec.get("vizConfig")
            if isinstance(viz_config, dict):
                viz_spec = viz_config.get("spec")
                if isinstance(viz_spec, dict):
                    yield from _iter_field_config_links(
                        viz_spec.get("fieldConfig"),
                        f"{elem_label}.vizConfig.spec.fieldConfig",
                    )


def _is_builtin_v2_annotation(item: Any) -> bool:
    """Sprawdza, czy element listy `spec.annotations` w Dashboard v2 to wbudowane `Annotations & Alerts`."""
    if not isinstance(item, dict):
        return False
    raw_spec = item.get("spec")
    if not isinstance(raw_spec, dict):
        return False
    return raw_spec.get("builtIn") in (1, True) or raw_spec.get("name") == "Annotations & Alerts"


class DashboardHandler(ResourceHandler):
    """Obsługa dashboardów Grafany (eksporty v2/v1 k8s oraz klasyczny JSON z UI)."""

    kind = "Dashboard"
    api_group = "dashboard.grafana.app"
    gcx_plural = "dashboards"
    uid_prefix = "d"
    scope = ResourceScope.FOLDER
    apply_priority = 30

    def detect(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
        has_server_fields: bool,
    ) -> ParsedFile | None:
        api_version = str(data.get("apiVersion", ""))
        raw_metadata = data.get("metadata")
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        meta_name = str(metadata.get("name", ""))
        raw_spec = data.get("spec")
        spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}

        if api_version.startswith(f"{self.api_group}/") and data.get("kind") == self.kind:
            title = spec.get("title")
            if not title or not isinstance(title, str) or not title.strip():
                return ParsedFile(
                    path=file_path,
                    kind=FileKind.INVALID,
                    data=data,
                    error="Dashboard is missing a valid spec.title",
                )
            is_canonical = self.is_canonical_manifest(file_ext, meta_name, has_server_fields)
            return ParsedFile(
                path=file_path,
                kind=FileKind.CANONICAL_DASHBOARD if is_canonical else FileKind.RAW_UI_DASHBOARD,
                data=data,
                title=title.strip(),
                resource_kind=self.kind,
                is_raw=not is_canonical,
            )

        if "panels" in data and "schemaVersion" in data:
            title = data.get("title")
            if not title or not isinstance(title, str) or not title.strip():
                return ParsedFile(
                    path=file_path,
                    kind=FileKind.INVALID,
                    data=data,
                    error="Classic JSON Dashboard is missing a valid title",
                )
            return ParsedFile(
                path=file_path,
                kind=FileKind.RAW_UI_DASHBOARD,
                data=data,
                title=title.strip(),
                resource_kind=self.kind,
                is_raw=True,
            )

        return None

    def validate_raw(self, parsed: ParsedFile) -> str | None:
        if not parsed.data:
            return None
        raw_spec_val = parsed.data.get("spec")
        raw_spec: dict[str, Any] = raw_spec_val if isinstance(raw_spec_val, dict) else {}
        if "__inputs" in parsed.data or "__inputs" in raw_spec:
            return (
                "Dashboard was exported with 'Export for sharing externally' enabled "
                "('__inputs' / ${DS_*} placeholders found). Export it without external sharing."
            )
        return None

    def normalize(
        self,
        parsed: ParsedFile,
        resource_uid: str,
        folder_uid: str | None = None,
    ) -> dict[str, Any]:
        return transformer.normalize_dashboard(
            parsed,
            folder_uid=folder_uid or "",
            dashboard_uid=resource_uid,
        )

    def canonicalize_spec(self, spec: dict[str, Any]) -> dict[str, Any]:
        """
        Oczyszcza `spec` dashboardu z dynamicznych pól i wartości domyślnych dopisywanych przez backend Grafany
        (m.in. `schemaVersion`, `iteration`, wbudowane `Annotations & Alerts`, puste `links`/`tags`/`templating`),
        aby tryb `--live` nie zgłaszał fałszywych zmian (~ UPDATE).
        """
        cleaned = super().canonicalize_spec(spec)
        cleaned.pop("iteration", None)
        cleaned.pop("schemaVersion", None)

        if cleaned.get("editable") is True:
            cleaned.pop("editable", None)
        if cleaned.get("fiscalYearStartMonth") == 0:
            cleaned.pop("fiscalYearStartMonth", None)
        if cleaned.get("graphTooltip") == 0:
            cleaned.pop("graphTooltip", None)
        if cleaned.get("liveNow") is False:
            cleaned.pop("liveNow", None)
        if cleaned.get("preload") is False:
            cleaned.pop("preload", None)
        if cleaned.get("weekStart") == "":
            cleaned.pop("weekStart", None)
        if cleaned.get("description") == "":
            cleaned.pop("description", None)

        if cleaned.get("tags") == []:
            cleaned.pop("tags", None)
        if cleaned.get("links") == []:
            cleaned.pop("links", None)
        if cleaned.get("variables") == []:
            cleaned.pop("variables", None)

        raw_templating = cleaned.get("templating")
        if isinstance(raw_templating, dict) and not raw_templating.get("list"):
            cleaned.pop("templating", None)

        raw_annotations = cleaned.get("annotations")
        if isinstance(raw_annotations, dict):
            raw_list = raw_annotations.get("list")
            if isinstance(raw_list, list):
                custom_annotations = [
                    item
                    for item in raw_list
                    if not (
                        isinstance(item, dict)
                        and (
                            item.get("builtIn") in (1, True)
                            or item.get("name") == "Annotations & Alerts"
                        )
                    )
                ]
                if custom_annotations:
                    raw_annotations["list"] = custom_annotations
                else:
                    raw_annotations.pop("list", None)
            if not raw_annotations:
                cleaned.pop("annotations", None)
        elif isinstance(raw_annotations, list):
            custom_v2_annotations = [
                item for item in raw_annotations if not _is_builtin_v2_annotation(item)
            ]
            if custom_v2_annotations:
                cleaned["annotations"] = custom_v2_annotations
            else:
                cleaned.pop("annotations", None)

        return cleaned
