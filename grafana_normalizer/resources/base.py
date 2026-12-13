"""Bazowy kontrakt `ResourceHandler`, rejestr zasobów `ResourceRegistry` oraz wspólne helpery kanonizacji."""

from __future__ import annotations

import copy
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from grafana_normalizer.models import FileKind, IssueSeverity, ParsedFile, ValidationIssue
from grafana_normalizer.paths import slugify_filename

DURATION_PART_RE = re.compile(r"(\d+)(ns|us|µs|ms|s|m|h|d|w)")
COMMON_SERVER_SPEC_FIELDS = (
    "id",
    "uid",
    "version",
    "gnetId",
    "folderUid",
    "__inputs",
    "__elements",
    "__requires",
)
SERVER_METADATA_KEYS = (
    "uid",
    "resourceVersion",
    "namespace",
    "creationTimestamp",
    "generation",
    "managedFields",
)


class ResourceScope(StrEnum):
    """Zakres istnienia zasobu w Grafanie: wewnątrz drzewa folderów lub globalnie w `operations/`."""

    FOLDER = "folder"
    GLOBAL = "global"


@dataclass
class CandidateResource:
    """Pojedynczy zasób-kandydat wyekstrahowany z pliku źródłowego przed zapisem na dysk."""

    handler: ResourceHandler
    source_file: ParsedFile
    title: str
    target_filename: str
    is_raw: bool


def has_server_metadata(data: dict[str, Any]) -> bool:
    """Sprawdza, czy manifest zawiera pola serwerowe dopisywane przez API Grafany przy eksporcie."""
    raw_metadata = data.get("metadata")
    metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
    return any(key in metadata for key in SERVER_METADATA_KEYS) or "status" in data


def extract_folder_owner_team_uid(metadata: dict[str, Any]) -> str | None:
    """Wyciąga UID zespołu-właściciela folderu z `metadata.ownerReferences` (jeśli ustawiono)."""
    raw_refs = metadata.get("ownerReferences")
    if not isinstance(raw_refs, list):
        return None
    for ref in raw_refs:
        if isinstance(ref, dict) and ref.get("kind") == "Team":
            uid = ref.get("uid") or ref.get("name")
            if isinstance(uid, str) and uid.strip():
                return uid.strip()
    return None


def normalize_duration(val: Any) -> str:
    """
    Normalizuje czas trwania (np. '1m', '1m0s', '60s', '10m0s', '600s', '0s', 600) do kanonicznej liczby sekund,
    aby różnice w formatowaniu Go `time.Duration` po stronie serwera Grafany nie powodowały fałszywych zmian (~ UPDATE).
    """
    if val is None:
        return "0s"
    if isinstance(val, (int, float)):
        return f"{int(val)}s"
    s = str(val).strip()
    if not s or s in ("0", "0s", "0m", "0h"):
        return "0s"
    if s.isdigit():
        return f"{int(s)}s"

    multipliers = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
    }
    total_seconds = 0
    matched = False
    for amount_str, unit in DURATION_PART_RE.findall(s):
        if unit in multipliers:
            total_seconds += int(amount_str) * multipliers[unit]
            matched = True
    if matched:
        return f"{total_seconds}s"
    return s


def strip_empty_and_defaults(obj: Any) -> Any:
    """
    Rekurencyjnie usuwa puste słowniki `{}`, puste listy `[]`, `None`, puste stringi `""`, wartości `False`
    oraz domyślne pola Go (`hide`, `intervalMs`, `maxDataPoints`),
    które backend Grafany pomija lub dopisuje przy zapisie.
    """
    if isinstance(obj, dict):
        cleaned_dict: dict[str, Any] = {}
        for k, v in obj.items():
            if k in ("hide", "intervalMs", "maxDataPoints"):
                continue
            if v is False:
                continue
            cleaned_v = strip_empty_and_defaults(v)
            if cleaned_v in (None, "", [], {}) or cleaned_v is False:
                continue
            cleaned_dict[k] = cleaned_v
        return cleaned_dict
    if isinstance(obj, list):
        cleaned_list = [strip_empty_and_defaults(item) for item in obj]
        return [
            item
            for item in cleaned_list
            if item not in (None, "", [], {}) and item is not False
        ]
    return obj


def canonicalize_alerting_expressions(raw_exprs: Any) -> dict[str, Any]:
    """Normalizuje słownik `expressions` dla reguł AlertRule i RecordingRule do porównania stanu."""
    norm_exprs: dict[str, Any] = {}
    if not isinstance(raw_exprs, dict):
        return norm_exprs

    for ref_id, expr_obj in sorted(raw_exprs.items()):
        if not isinstance(expr_obj, dict):
            continue
        model = strip_empty_and_defaults(expr_obj.get("model", {}))
        entry: dict[str, Any] = {
            "model": model,
            "source": bool(expr_obj.get("source", False)),
        }
        ds_uid = expr_obj.get("datasourceUID")
        if ds_uid and ds_uid != "__expr__":
            entry["datasourceUID"] = str(ds_uid)
        q_type = expr_obj.get("queryType")
        if q_type:
            entry["queryType"] = str(q_type)
        rtr = expr_obj.get("relativeTimeRange")
        if isinstance(rtr, dict):
            rtr_from = normalize_duration(rtr.get("from", 0))
            rtr_to = normalize_duration(rtr.get("to", 0))
            if not (rtr_from == "0s" and rtr_to == "0s"):
                entry["relativeTimeRange"] = {
                    "from": rtr_from,
                    "to": rtr_to,
                }
        norm_exprs[str(ref_id)] = entry
    return norm_exprs


def expand_ui_rule_group_candidates(
    parsed: ParsedFile,
    issues: list[ValidationIssue],
    registry: ResourceRegistry,
) -> list[CandidateResource]:
    """
    Rozbija eksport grupy reguł z UI Grafany (`apiVersion: 1`, `groups -> rules`)
    na osobne kandydaty `AlertRule` (`a-*.yaml`) oraz `RecordingRule` (`r-*.yaml`).
    """
    if not parsed.data:
        return []
    alert_handler = registry.get_by_kind("AlertRule")
    recording_handler = registry.get_by_kind("RecordingRule")
    candidates: list[CandidateResource] = []

    raw_groups = parsed.data.get("groups")
    if not isinstance(raw_groups, list):
        return candidates

    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        raw_rules = group.get("rules")
        if not isinstance(raw_rules, list):
            continue
        for rule in raw_rules:
            if not isinstance(rule, dict):
                continue
            is_rec = "record" in rule or "metric" in rule
            rule_title = rule.get("title")
            if not rule_title or not isinstance(rule_title, str):
                if is_rec:
                    rec_val = rule.get("record") if "record" in rule else rule.get("metric")
                    if isinstance(rec_val, dict):
                        rule_title = rec_val.get("metric") or rec_val.get("name") or "recording-rule"
                    elif isinstance(rec_val, str) and rec_val:
                        rule_title = rec_val
                    else:
                        rule_title = "recording-rule"
                else:
                    rule_title = "alert-rule"
            rule_title = str(rule_title).strip()
            if not rule_title:
                issues.append(
                    ValidationIssue(
                        path=parsed.path,
                        severity=IssueSeverity.ERROR,
                        message="Rule in exported group is missing a title/record name",
                    )
                )
                continue

            handler = recording_handler if is_rec else alert_handler
            if handler is None:
                continue

            single_rule_data = {
                "apiVersion": 1,
                "groups": [
                    {
                        "name": group.get("name", "default"),
                        "interval": group.get("interval", "1m"),
                        "rules": [rule],
                    }
                ],
            }
            single_parsed = ParsedFile(
                path=parsed.path,
                kind=FileKind.RAW_UI_RECORDINGRULE if is_rec else FileKind.RAW_UI_ALERTRULE,
                data=single_rule_data,
                title=rule_title,
                resource_kind=handler.kind,
                is_raw=True,
            )
            try:
                target_name = slugify_filename(rule_title, ".yaml", prefix=handler.uid_prefix)
            except ValueError as err:
                issues.append(
                    ValidationIssue(
                        path=parsed.path,
                        severity=IssueSeverity.ERROR,
                        message=f"Rule title {rule_title!r} cannot be converted to filename: {err}",
                    )
                )
                continue
            candidates.append(
                CandidateResource(
                    handler=handler,
                    source_file=single_parsed,
                    title=rule_title,
                    target_filename=target_name,
                    is_raw=True,
                )
            )
    return candidates


class ResourceHandler(ABC):
    """
    Bazowy kontrakt dla pojedynczego typu zasobu Grafany (1 zasób = 1 moduł w `resources/`).
    Dodanie nowego typu zasobu (np. Variable, ContactPoint, TimeInterval) wymaga wyłącznie
    utworzenia podklasy `ResourceHandler` i zarejestrowania jej w `REGISTRY`.
    """

    kind: str
    api_group: str
    gcx_plural: str
    uid_prefix: str
    scope: ResourceScope = ResourceScope.FOLDER
    apply_priority: int = 30
    supports_server_dry_run: bool = True
    canonical_file_kind: FileKind = FileKind.CANONICAL_RESOURCE
    raw_file_kind: FileKind = FileKind.RAW_RESOURCE
    operations_subdir: str = ""

    @property
    def effective_operations_subdir(self) -> str:
        """Nazwa podkatalogu w `operations/` dla zasobów globalnych (domyślnie `gcx_plural`)."""
        return self.operations_subdir or self.gcx_plural

    def is_canonical_manifest(
        self,
        file_ext: str,
        meta_name: str,
        has_server_fields: bool,
    ) -> bool:
        """Sprawdza, czy plik ma kanoniczny format YAML, deterministyczny UID i brak pól serwerowych."""
        return (
            file_ext in (".yaml", ".yml")
            and bool(re.fullmatch(rf"{re.escape(self.uid_prefix)}-[0-9a-f]{{20}}", meta_name))
            and not has_server_fields
        )

    @abstractmethod
    def detect(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
        has_server_fields: bool,
    ) -> ParsedFile | None:
        """Rozpoznaje, czy słownik `data` należy do tego typu zasobu; zwraca `None`, jeśli nie pasuje."""

    def validate_raw(self, parsed: ParsedFile) -> str | None:
        """Opcjonalna walidacja przed normalizacją (zwraca komunikat błędu lub `None`)."""
        return None

    def expand_candidates(
        self,
        parsed: ParsedFile,
        issues: list[ValidationIssue],
        registry: ResourceRegistry | None = None,
    ) -> list[CandidateResource]:
        """Domyślna ekspansja 1:1 pliku źródłowego do pojedynczego kandydata z nazwą `<prefix>-<slug>.yaml`."""
        title = (parsed.title or "").strip()
        if not title:
            issues.append(
                ValidationIssue(
                    path=parsed.path,
                    severity=IssueSeverity.ERROR,
                    message="Resource is missing a title",
                )
            )
            return []
        try:
            target_name = slugify_filename(title, ".yaml", prefix=self.uid_prefix)
        except ValueError as err:
            issues.append(
                ValidationIssue(
                    path=parsed.path,
                    severity=IssueSeverity.ERROR,
                    message=f"Resource title {title!r} cannot be converted to filename: {err}",
                )
            )
            return []
        return [
            CandidateResource(
                handler=self,
                source_file=parsed,
                title=title,
                target_filename=target_name,
                is_raw=parsed.is_raw,
            )
        ]

    @abstractmethod
    def normalize(
        self,
        parsed: ParsedFile,
        resource_uid: str,
        folder_uid: str | None = None,
    ) -> dict[str, Any]:
        """Przekształca wczytany plik zasobu do czystego, kanonicznego manifestu GCX."""

    def canonicalize_spec(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Oczyszcza `spec` z pól serwerowych do wiarygodnego porównania z żywym stanem Grafany."""
        cleaned = copy.deepcopy(spec)
        for field_name in COMMON_SERVER_SPEC_FIELDS:
            cleaned.pop(field_name, None)
        return cleaned


class ResourceRegistry:
    """Centralny rejestr obsługiwanych typów zasobów Grafany."""

    def __init__(self) -> None:
        self._handlers: dict[str, ResourceHandler] = {}
        self._uid_pattern: re.Pattern[str] = re.compile(r"^(?!)$")

    def _rebuild_uid_pattern(self) -> None:
        prefixes = sorted(
            {re.escape(h.uid_prefix) for h in self._handlers.values() if h.uid_prefix},
            key=len,
            reverse=True,
        )
        if prefixes:
            self._uid_pattern = re.compile(rf"^({'|'.join(prefixes)})-[0-9a-f]{{20}}$")
        else:
            self._uid_pattern = re.compile(r"^(?!)$")

    def register(self, handler: ResourceHandler) -> None:
        """Rejestruje handler zasobu w rejestrze."""
        self._handlers[handler.kind] = handler
        self._rebuild_uid_pattern()

    def unregister(self, kind: str) -> None:
        """Wyrejestrowuje handler zasobu (przydatne w izolowanych testach jednostkowych)."""
        if kind in self._handlers:
            del self._handlers[kind]
            self._rebuild_uid_pattern()

    @property
    def handlers(self) -> list[ResourceHandler]:
        """Zwraca wszystkie zarejestrowane handlery w kolejności rejestracji."""
        return list(self._handlers.values())

    def get_by_kind(self, kind: str) -> ResourceHandler | None:
        """Zwraca handler dla zadanego `kind` (np. 'Dashboard', 'AlertRule') lub `None`."""
        return self._handlers.get(kind)

    def get_global_by_subdir(self, subdir: str) -> ResourceHandler | None:
        """Zwraca handler zasobu globalnego odpowiadający podkatalogowi w `operations/<subdir>/`."""
        for handler in self._handlers.values():
            if handler.scope == ResourceScope.GLOBAL and handler.effective_operations_subdir == subdir:
                return handler
        return None

    def is_managed_uid(self, name: str) -> bool:
        """Sprawdza, czy UID pasuje do któregokolwiek zarejestrowanego prefiksu deterministycznego."""
        return bool(self._uid_pattern.match(name))

    def is_known_api_version(self, api_version: str) -> bool:
        """Sprawdza, czy `apiVersion` należy do grupy API jednego z zarejestrowanych zasobów."""
        return any(api_version.startswith(f"{h.api_group}/") for h in self._handlers.values())

    def get_plural(self, kind: str) -> str:
        """Zwraca nazwę mnogą zasobu dla komend `gcx resources` (np. 'dashboards', 'contactpoints')."""
        handler = self._handlers.get(kind)
        if handler is not None:
            return handler.gcx_plural
        return f"{kind.lower()}s"

    def get_apply_priority(self, kind: str) -> int:
        """Zwraca priorytet topologiczny wdrożenia (mniejszy = wdrażany wcześniej, usuwany później)."""
        handler = self._handlers.get(kind)
        return handler.apply_priority if handler is not None else 30

    def gcx_pull_plurals(self) -> list[str]:
        """Zwraca uporządkowaną, unikalną listę typów zasobów do pobrania przez `gcx resources pull`."""
        ordered = sorted(
            enumerate(self._handlers.values()),
            key=lambda pair: (pair[1].apply_priority, pair[0]),
        )
        plurals: list[str] = []
        seen: set[str] = set()
        for _, handler in ordered:
            if handler.gcx_plural and handler.gcx_plural not in seen:
                plurals.append(handler.gcx_plural)
                seen.add(handler.gcx_plural)
        return plurals

    def detect_manifest(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
    ) -> ParsedFile | None:
        """Rozpoznaje wczytany obiekt JSON/YAML przy użyciu zarejestrowanych handlerów zasobów."""
        has_server_fields = has_server_metadata(data)

        for handler in self._handlers.values():
            detected = handler.detect(file_path, data, file_ext, has_server_fields)
            if detected is not None:
                return detected

        # Specjalny przypadek eksportu grupy reguł z UI Grafany (`apiVersion: 1`, `groups: [...]`)
        api_version = str(data.get("apiVersion", ""))
        raw_groups = data.get("groups")
        if api_version == "1" and isinstance(raw_groups, list):
            first_rule: dict[str, Any] | None = None
            for grp in raw_groups:
                if isinstance(grp, dict) and isinstance(grp.get("rules"), list):
                    for r in grp["rules"]:
                        if isinstance(r, dict):
                            first_rule = r
                            break
                if first_rule is not None:
                    break

            if first_rule is not None:
                is_rec = "record" in first_rule or "metric" in first_rule
                title = first_rule.get("title")
                if not title or not isinstance(title, str):
                    if is_rec:
                        rec_val = (
                            first_rule.get("record")
                            if "record" in first_rule
                            else first_rule.get("metric")
                        )
                        if isinstance(rec_val, dict):
                            title = rec_val.get("metric") or rec_val.get("name") or "recording-rule"
                        else:
                            title = rec_val or "recording-rule"
                    else:
                        title = "alert-rule"
                target_kind = "RecordingRule" if is_rec else "AlertRule"
                rec_kind = FileKind.RAW_UI_RECORDINGRULE if is_rec else FileKind.RAW_UI_ALERTRULE
                return ParsedFile(
                    path=file_path,
                    kind=rec_kind,
                    data=data,
                    title=str(title).strip() if title else None,
                    resource_kind=target_kind,
                    is_raw=True,
                )

        return None
