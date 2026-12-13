"""Handler zasobu `AlertRule` (`rules.alerting.grafana.app/v1beta1`)."""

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


class AlertRuleHandler(ResourceHandler):
    """Obsługa reguł alertowych Grafany (manifesty k8s oraz grupy eksportowane z UI)."""

    kind = "AlertRule"
    api_group = "rules.alerting.grafana.app"
    gcx_plural = "alertrules"
    uid_prefix = "a"
    scope = ResourceScope.FOLDER
    apply_priority = 30
    supports_server_dry_run = False
    canonical_file_kind = FileKind.CANONICAL_ALERTRULE
    raw_file_kind = FileKind.RAW_UI_ALERTRULE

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
            title = spec.get("title")
            if not title or not isinstance(title, str) or not title.strip():
                return ParsedFile(
                    path=file_path,
                    kind=FileKind.INVALID,
                    data=data,
                    error="AlertRule is missing a valid spec.title",
                )
            is_canonical = self.is_canonical_manifest(file_ext, meta_name, has_server_fields)
            return ParsedFile(
                path=file_path,
                kind=FileKind.CANONICAL_ALERTRULE if is_canonical else FileKind.RAW_UI_ALERTRULE,
                data=data,
                title=title.strip(),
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
        return transformer.normalize_alertrule(
            parsed,
            folder_uid=folder_uid or "",
            alert_uid=resource_uid,
        )

    def canonicalize_spec(self, spec: dict[str, Any]) -> dict[str, Any]:
        cleaned = super().canonicalize_spec(spec)
        norm_exprs = canonicalize_alerting_expressions(cleaned.get("expressions"))
        raw_trigger = cleaned.get("trigger")
        trigger: dict[str, Any] = raw_trigger if isinstance(raw_trigger, dict) else {}
        raw_notif = cleaned.get("notificationSettings")
        notif: dict[str, Any] = raw_notif if isinstance(raw_notif, dict) else {}
        norm_notif = strip_empty_and_defaults(notif)
        if isinstance(norm_notif, dict):
            norm_notif.pop("type", None)

        return {
            "title": str(cleaned.get("title", "")).strip(),
            "for": normalize_duration(cleaned.get("for", "0s")),
            "keepFiringFor": normalize_duration(cleaned.get("keepFiringFor", "0s")),
            "noDataState": str(cleaned.get("noDataState", "NoData")),
            "execErrState": str(cleaned.get("execErrState", "Error")),
            "paused": bool(cleaned.get("paused", False)),
            "trigger_interval": normalize_duration(trigger.get("interval", "1m")),
            "expressions": norm_exprs,
            "annotations": strip_empty_and_defaults(cleaned.get("annotations") or {}),
            "labels": strip_empty_and_defaults(cleaned.get("labels") or {}),
            "notificationSettings": norm_notif if isinstance(norm_notif, dict) else {},
        }
