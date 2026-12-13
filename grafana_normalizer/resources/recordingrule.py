"""Handler zasobu `RecordingRule` (`rules.alerting.grafana.app/v1beta1`)."""

from pathlib import Path
from typing import Any

from grafana_normalizer import transformer
from grafana_normalizer.models import FileKind, ParsedFile, ValidationIssue
from grafana_normalizer.resources.base import (
    CandidateResource,
    ResourceHandler,
    ResourceRegistry,
    ResourceScope,
    canonicalize_alerting_expressions,
    expand_ui_rule_group_candidates,
    normalize_duration,
    strip_empty_and_defaults,
)


class RecordingRuleHandler(ResourceHandler):
    """Obsługa reguł zapisujących Grafany (manifesty k8s oraz grupy eksportowane z UI)."""

    kind = "RecordingRule"
    api_group = "rules.alerting.grafana.app"
    gcx_plural = "recordingrules"
    uid_prefix = "r"
    scope = ResourceScope.FOLDER
    apply_priority = 30
    supports_server_dry_run = False
    canonical_file_kind = FileKind.CANONICAL_RECORDINGRULE
    raw_file_kind = FileKind.RAW_UI_RECORDINGRULE

    def detect(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
        has_server_fields: bool,
    ) -> ParsedFile | None:
        api_version = str(data.get("apiVersion", ""))
        if api_version.startswith(f"{self.api_group}/") and data.get("kind") == self.kind:
            raw_metadata = data.get("metadata")
            metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
            meta_name = str(metadata.get("name", ""))
            raw_spec = data.get("spec")
            spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}

            metric_val = spec.get("metric")
            title = spec.get("title")
            if not title or not isinstance(title, str):
                if isinstance(metric_val, str):
                    title = metric_val
                elif isinstance(metric_val, dict):
                    title = metric_val.get("metric") or metric_val.get("name") or "recording-rule"
                else:
                    title = "recording-rule"

            is_canonical = (
                self.is_canonical_manifest(file_ext, meta_name, has_server_fields)
                and isinstance(metric_val, str)
                and bool(metric_val.strip())
                and bool(spec.get("targetDatasourceUID"))
            )
            return ParsedFile(
                path=file_path,
                kind=(
                    FileKind.CANONICAL_RECORDINGRULE
                    if is_canonical
                    else FileKind.RAW_UI_RECORDINGRULE
                ),
                data=data,
                title=str(title).strip(),
                resource_kind=self.kind,
                is_raw=not is_canonical,
            )
        return None

    def expand_candidates(
        self,
        parsed: ParsedFile,
        issues: list[ValidationIssue],
        registry: ResourceRegistry | None = None,
    ) -> list[CandidateResource]:
        if (
            parsed.data
            and str(parsed.data.get("apiVersion", "")) == "1"
            and registry is not None
        ):
            return expand_ui_rule_group_candidates(parsed, issues, registry)
        return super().expand_candidates(parsed, issues, registry)

    def normalize(
        self,
        parsed: ParsedFile,
        resource_uid: str,
        folder_uid: str | None = None,
    ) -> dict[str, Any]:
        return transformer.normalize_recordingrule(
            parsed,
            folder_uid=folder_uid or "",
            recordingrule_uid=resource_uid,
        )

    def canonicalize_spec(self, spec: dict[str, Any]) -> dict[str, Any]:
        cleaned = super().canonicalize_spec(spec)
        norm_exprs = canonicalize_alerting_expressions(cleaned.get("expressions"))
        raw_trigger = cleaned.get("trigger")
        trigger: dict[str, Any] = raw_trigger if isinstance(raw_trigger, dict) else {}
        raw_metric = cleaned.get("metric")
        if isinstance(raw_metric, dict):
            metric_str = str(raw_metric.get("metric") or raw_metric.get("name") or "").strip()
            target_ds_val = str(
                cleaned.get("targetDatasourceUID")
                or cleaned.get("target_datasource_uid")
                or raw_metric.get("targetDatasourceUid")
                or raw_metric.get("targetDatasourceUID")
                or ""
            ).strip()
        else:
            metric_str = str(raw_metric or "").strip()
            target_ds_val = str(
                cleaned.get("targetDatasourceUID")
                or cleaned.get("target_datasource_uid")
                or ""
            ).strip()

        return {
            "title": str(cleaned.get("title", "")).strip(),
            "metric": metric_str,
            "targetDatasourceUID": target_ds_val,
            "paused": bool(cleaned.get("paused", False)),
            "trigger_interval": normalize_duration(trigger.get("interval", "1m")),
            "expressions": norm_exprs,
            "labels": strip_empty_and_defaults(cleaned.get("labels") or {}),
        }
