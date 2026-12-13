"""Dynamiczny loader i silnik wtyczek CI (`mutating/` -> `validating/`) z deklaratywnymi nagłówkami filtrów."""

import copy
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import yaml

from grafana_normalizer import config
from grafana_normalizer.models import (
    ExecutionPlan,
    IssueSeverity,
    PlanActionType,
    ValidationIssue,
)
from grafana_normalizer.parser import load_yaml

DEFAULT_PLUGINS_DIR = Path(__file__).resolve().parent
RESERVED_ENV_NAMES = frozenset({"mutating", "validating", "__pycache__", "default"})
TYPO_HEADER_SUGGESTIONS: dict[str, str] = {
    "KIND": "KINDS",
    "ENV": "ENVS",
    "INCLUDE_ENV": "ENVS",
    "INCLUDE_ENVS": "ENVS",
    "EXCLUDE_ENV": "EXCLUDE_ENVS",
    "INCLUDE_FOLDER": "INCLUDE_FOLDERS",
    "EXCLUDE_FOLDER": "EXCLUDE_FOLDERS",
    "SEVERITIES": "SEVERITY",
    "DISABLE": "DISABLED",
}


def normalize_plugin_env(env: str | None) -> str | None:
    """Normalizuje nazwę środowiska/stacka (np. ' PRD ' -> 'prd'); zwraca None dla pustej wartości."""
    if env is None:
        return None
    cleaned = env.strip().lower()
    return cleaned or None


def _validate_plugin_env(cleaned_env: str) -> str | None:
    """Waliduje nazwę środowiska używaną w `--env`, `ENVS`, `EXCLUDE_ENVS` oraz `SEVERITY`."""
    if (
        "/" in cleaned_env
        or "\\" in cleaned_env
        or ".." in cleaned_env
        or cleaned_env.startswith((".", "_"))
        or cleaned_env in RESERVED_ENV_NAMES
    ):
        return (
            f"Invalid plugin environment name {cleaned_env!r}: "
            "must be a simple identifier (e.g. dev, tech, prd)"
        )
    return None


def _matches_folder_pattern(folder_segments: tuple[str, ...], pattern: str) -> bool:
    """
    Dopasowuje wzorzec ścieżki folderu do segmentów zasobu bez ryzyka fałszywych kolizji prefiksów:
    - `**/Sandbox` (lub `**/A/B`): pasuje do danego folderu i jego podfolderów na dowolnym poziomie.
    - `Infrastructure/Lab` (lub `Sandbox`): pasuje od korzenia (L0) wraz ze wszystkimi podfolderami.
    Obsługuje znaki wieloznaczne `*` / `?` wewnątrz pojedynczego segmentu (`fnmatchcase`).
    """
    cleaned = pattern.strip().strip("/")
    if not cleaned:
        return False
    parts = tuple(p for p in cleaned.split("/") if p)
    if not parts:
        return False

    if parts[0] == "**":
        sub = parts[1:]
        if not sub:
            return True
        if len(folder_segments) < len(sub):
            return False
        max_start = len(folder_segments) - len(sub)
        return any(
            all(fnmatchcase(folder_segments[start + idx], sub[idx]) for idx in range(len(sub)))
            for start in range(max_start + 1)
        )

    if len(folder_segments) < len(parts):
        return False
    return all(fnmatchcase(folder_segments[idx], parts[idx]) for idx in range(len(parts)))


@dataclass(frozen=True)
class PluginContext:
    """Kontekst przetwarzanego zasobu przekazywany do wtyczek mutujących i walidujących."""

    kind: str  # "Dashboard", "AlertRule", "RecordingRule", "Folder" lub zasób globalny
    name: str  # Deterministyczny UID zasobu (np. d-..., a-..., r-..., f-...)
    title: str  # Tytuł zasobu ze spec.title
    canonical_folder: str  # Ścieżka folderu względem grafana/ lub operations/<kategoria>
    folder_segments: tuple[str, ...]  # Segmenty ścieżki, np. ("Applications", "Frontend")
    file_path: Path  # Ścieżka docelowego pliku YAML na dysku
    env: str | None = None  # Docelowy stack/środowisko (np. "dev", "tech", "prd") lub None
    default_severity: IssueSeverity = IssueSeverity.ERROR

    def issue(self, message: str) -> ValidationIssue:
        """Buduje problem walidacji o poziomie wyznaczonym z deklaracji `SEVERITY` wtyczki dla `ctx.env`."""
        return ValidationIssue(
            path=self.file_path,
            severity=self.default_severity,
            message=message,
        )

    def warning(self, message: str) -> ValidationIssue:
        """Buduje ostrzeżenie walidacji (nie blokuje PR, wyświetlane w komentarzu)."""
        return ValidationIssue(
            path=self.file_path,
            severity=IssueSeverity.WARNING,
            message=message,
        )

    def error(self, message: str) -> ValidationIssue:
        """Buduje błąd walidacji (blokuje PR kodem wyjścia 1)."""
        return ValidationIssue(
            path=self.file_path,
            severity=IssueSeverity.ERROR,
            message=message,
        )


@dataclass(frozen=True)
class PluginMeta:
    """Deklaratywne metadane wtyczki odczytane ze stałych na poziomie modułu."""

    name: str
    path: Path
    phase: str  # "mutating" | "validating"
    disabled: bool = False
    kinds: tuple[str, ...] = ()
    envs: tuple[str, ...] = ()
    exclude_envs: tuple[str, ...] = ()
    include_folders: tuple[str, ...] = ()
    exclude_folders: tuple[str, ...] = ()
    default_severity: IssueSeverity = IssueSeverity.ERROR
    severity_by_env: tuple[tuple[str, IssueSeverity], ...] = ()

    def effective_severity(self, env: str | None) -> IssueSeverity:
        """Zwraca efektywny poziom ostrości (`WARNING` / `ERROR`) dla zadanego stacka."""
        cleaned_env = normalize_plugin_env(env)
        if cleaned_env is not None:
            for env_name, sev in self.severity_by_env:
                if env_name == cleaned_env:
                    return sev
        return self.default_severity

    def check_match(
        self,
        env: str | None = None,
        folder_segments: tuple[str, ...] | None = None,
        kind: str | None = None,
        global_exclude_folders: tuple[str, ...] = (),
    ) -> str | None:
        """
        Sprawdza, czy wtyczka powinna uruchomić się dla podanych filtrów.
        Zwraca `None`, gdy wtyczka jest aktywna, lub czytelny powód pominięcia.
        """
        if self.disabled:
            return "DISABLED = True"

        cleaned_env = normalize_plugin_env(env)
        if self.envs and cleaned_env not in self.envs:
            env_label = f"env {cleaned_env!r}" if cleaned_env else "unset env (--env not specified)"
            return f"{env_label} not in ENVS={self.envs!r}"
        if self.exclude_envs and cleaned_env is not None and cleaned_env in self.exclude_envs:
            return f"env {cleaned_env!r} matched EXCLUDE_ENVS={self.exclude_envs!r}"

        if kind is not None and self.kinds and kind not in self.kinds:
            return f"kind {kind!r} not in KINDS={self.kinds!r}"

        if folder_segments is not None:
            folder_label = "/".join(folder_segments)
            for pattern in global_exclude_folders:
                if _matches_folder_pattern(folder_segments, pattern):
                    return (
                        f"folder '{folder_label}' matched VALIDATING_EXCLUDE_FOLDERS={pattern!r}"
                    )
            for pattern in self.exclude_folders:
                if _matches_folder_pattern(folder_segments, pattern):
                    return f"folder '{folder_label}' matched EXCLUDE_FOLDERS={pattern!r}"
            if self.include_folders and not any(
                _matches_folder_pattern(folder_segments, pattern)
                for pattern in self.include_folders
            ):
                return f"folder '{folder_label}' not in INCLUDE_FOLDERS={self.include_folders!r}"

        return None


MutatorFn = Callable[[dict[str, Any], PluginContext], dict[str, Any] | None]
ValidatorFn = Callable[[dict[str, Any], PluginContext], list[ValidationIssue] | None]


@dataclass(frozen=True)
class LoadedMutator:
    """Załadowana wtyczka mutująca (plik `.py` z katalogu `plugins/mutating/`)."""

    name: str
    path: Path
    fn: MutatorFn
    meta: PluginMeta


@dataclass(frozen=True)
class LoadedValidator:
    """Załadowana wtyczka walidująca (plik `.py` z katalogu `plugins/validating/`)."""

    name: str
    path: Path
    fn: ValidatorFn
    meta: PluginMeta


def _discover_plugin_files(directory: Path) -> list[Path]:
    """
    Zwraca listę plików `.py` z podanego katalogu w kolejności alfabetycznej.
    Pliki zaczynające się od `_` lub `.` (np. `__init__.py`, `_example_*.py`) są pomijane.
    """
    if not directory.is_dir():
        return []
    return sorted(
        [
            p
            for p in directory.iterdir()
            if p.is_file() and p.suffix == ".py" and not p.name.startswith(("_", "."))
        ],
        key=lambda p: p.name,
    )


def _load_plugin_module(plugin_path: Path, phase: str) -> ModuleType:
    """Dynamicznie ładuje pojedynczy moduł Pythona ze wskazanej ścieżki bez zaśmiecania `sys.modules`."""
    module_name = f"grafana_normalizer_plugin_{phase}_{plugin_path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, plugin_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create module spec for {plugin_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parse_str_tuple_attr(
    module: ModuleType,
    attr_name: str,
    filename: str,
    plugin_path: Path,
    issues: list[ValidationIssue],
    *,
    normalize_env: bool = False,
) -> tuple[tuple[str, ...], bool]:
    """Parsuje i waliduje opcjonalną krotkę/listę stringów z nagłówka modułu wtyczki."""
    if not hasattr(module, attr_name):
        return (), True
    raw_val = getattr(module, attr_name)
    if raw_val is None:
        return (), True
    if isinstance(raw_val, str):
        issues.append(
            ValidationIssue(
                path=plugin_path,
                severity=IssueSeverity.ERROR,
                message=(
                    f"Plugin '{filename}' attribute '{attr_name}' must be a tuple or list of strings, "
                    "not str (did you forget a trailing comma?)"
                ),
            )
        )
        return (), False
    if not isinstance(raw_val, (tuple, list, set, frozenset)):
        issues.append(
            ValidationIssue(
                path=plugin_path,
                severity=IssueSeverity.ERROR,
                message=(
                    f"Plugin '{filename}' attribute '{attr_name}' must be a tuple or list of strings"
                ),
            )
        )
        return (), False

    parsed: list[str] = []
    for item in raw_val:
        if not isinstance(item, str) or not item.strip():
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Plugin '{filename}' attribute '{attr_name}' entries must be non-empty strings"
                    ),
                )
            )
            return (), False
        if normalize_env:
            cleaned = normalize_plugin_env(item)
            if cleaned is None:
                issues.append(
                    ValidationIssue(
                        path=plugin_path,
                        severity=IssueSeverity.ERROR,
                        message=(
                            f"Plugin '{filename}' attribute '{attr_name}' entries must be non-empty strings"
                        ),
                    )
                )
                return (), False
            env_err = _validate_plugin_env(cleaned)
            if env_err is not None:
                issues.append(
                    ValidationIssue(
                        path=plugin_path,
                        severity=IssueSeverity.ERROR,
                        message=f"Plugin '{filename}' attribute '{attr_name}': {env_err}",
                    )
                )
                return (), False
            parsed.append(cleaned)
        else:
            parsed.append(item.strip())

    return tuple(dict.fromkeys(parsed)), True


def _parse_severity_value(val: Any) -> IssueSeverity | None:
    """Konwertuje wartość tekstową ('warning'/'error') lub `IssueSeverity` na `IssueSeverity`."""
    if isinstance(val, IssueSeverity):
        return val
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if cleaned == "warning":
            return IssueSeverity.WARNING
        if cleaned == "error":
            return IssueSeverity.ERROR
    return None


def _parse_severity_attr(
    module: ModuleType,
    phase: str,
    filename: str,
    plugin_path: Path,
    issues: list[ValidationIssue],
) -> tuple[IssueSeverity, tuple[tuple[str, IssueSeverity], ...], bool]:
    """Parsuje i waliduje opcjonalną deklarację `SEVERITY` dla wtyczki walidującej."""
    if not hasattr(module, "SEVERITY"):
        return IssueSeverity.ERROR, (), True
    if phase != "validating":
        issues.append(
            ValidationIssue(
                path=plugin_path,
                severity=IssueSeverity.ERROR,
                message=(
                    f"Plugin '{filename}' defines 'SEVERITY', which is only supported in validating plugins"
                ),
            )
        )
        return IssueSeverity.ERROR, (), False

    raw_sev = getattr(module, "SEVERITY", None)
    if isinstance(raw_sev, (str, IssueSeverity)):
        parsed = _parse_severity_value(raw_sev)
        if parsed is None:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Plugin '{filename}' has invalid SEVERITY value {raw_sev!r} "
                        "(expected 'warning' or 'error')"
                    ),
                )
            )
            return IssueSeverity.ERROR, (), False
        return parsed, (), True

    if isinstance(raw_sev, dict):
        default_sev: IssueSeverity | None = None
        env_map: dict[str, IssueSeverity] = {}
        for raw_key, raw_val in raw_sev.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                issues.append(
                    ValidationIssue(
                        path=plugin_path,
                        severity=IssueSeverity.ERROR,
                        message=f"Plugin '{filename}' SEVERITY keys must be non-empty strings",
                    )
                )
                return IssueSeverity.ERROR, (), False
            parsed_val = _parse_severity_value(raw_val)
            if parsed_val is None:
                issues.append(
                    ValidationIssue(
                        path=plugin_path,
                        severity=IssueSeverity.ERROR,
                        message=(
                            f"Plugin '{filename}' has invalid SEVERITY value {raw_val!r} for key {raw_key!r} "
                            "(expected 'warning' or 'error')"
                        ),
                    )
                )
                return IssueSeverity.ERROR, (), False
            key_norm = raw_key.strip().lower()
            if key_norm == "default":
                default_sev = parsed_val
            else:
                env_err = _validate_plugin_env(key_norm)
                if env_err is not None:
                    issues.append(
                        ValidationIssue(
                            path=plugin_path,
                            severity=IssueSeverity.ERROR,
                            message=f"Plugin '{filename}' SEVERITY key: {env_err}",
                        )
                    )
                    return IssueSeverity.ERROR, (), False
                env_map[key_norm] = parsed_val

        if default_sev is None:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Plugin '{filename}' SEVERITY mapping must include a 'default' key "
                        "(e.g. {'default': 'warning', 'prd': 'error'})"
                    ),
                )
            )
            return IssueSeverity.ERROR, (), False

        return default_sev, tuple(sorted(env_map.items())), True

    issues.append(
        ValidationIssue(
            path=plugin_path,
            severity=IssueSeverity.ERROR,
            message=(
                f"Plugin '{filename}' attribute 'SEVERITY' must be 'warning', 'error', "
                "or a dict mapping environments to severities"
            ),
        )
    )
    return IssueSeverity.ERROR, (), False


def _parse_plugin_meta(
    module: ModuleType,
    filename: str,
    plugin_path: Path,
    phase: str,
    issues: list[ValidationIssue],
) -> PluginMeta | None:
    """Odczytuje i waliduje wszystkie deklaratywne stałe nagłówkowe z załadowanego modułu wtyczki."""
    ok = True

    for typo_name, correct_name in TYPO_HEADER_SUGGESTIONS.items():
        if hasattr(module, typo_name):
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Plugin '{filename}' defines '{typo_name}', which is not a recognized header; "
                        f"did you mean '{correct_name}'?"
                    ),
                )
            )
            ok = False

    raw_disabled = getattr(module, "DISABLED", False)
    if not isinstance(raw_disabled, bool):
        issues.append(
            ValidationIssue(
                path=plugin_path,
                severity=IssueSeverity.ERROR,
                message=f"Plugin '{filename}' attribute 'DISABLED' must be a bool (True or False)",
            )
        )
        ok = False
        disabled = False
    else:
        disabled = raw_disabled

    kinds, ok_kinds = _parse_str_tuple_attr(module, "KINDS", filename, plugin_path, issues)
    envs, ok_envs = _parse_str_tuple_attr(
        module, "ENVS", filename, plugin_path, issues, normalize_env=True
    )
    exclude_envs, ok_ex_envs = _parse_str_tuple_attr(
        module, "EXCLUDE_ENVS", filename, plugin_path, issues, normalize_env=True
    )
    include_folders, ok_inc_folders = _parse_str_tuple_attr(
        module, "INCLUDE_FOLDERS", filename, plugin_path, issues
    )
    exclude_folders, ok_ex_folders = _parse_str_tuple_attr(
        module, "EXCLUDE_FOLDERS", filename, plugin_path, issues
    )
    default_sev, sev_by_env, ok_sev = _parse_severity_attr(
        module, phase, filename, plugin_path, issues
    )

    if not (ok and ok_kinds and ok_envs and ok_ex_envs and ok_inc_folders and ok_ex_folders and ok_sev):
        return None

    return PluginMeta(
        name=filename,
        path=plugin_path,
        phase=phase,
        disabled=disabled,
        kinds=kinds,
        envs=envs,
        exclude_envs=exclude_envs,
        include_folders=include_folders,
        exclude_folders=exclude_folders,
        default_severity=default_sev,
        severity_by_env=sev_by_env,
    )


def _validate_target_env(
    plugins_dir: Path,
    env: str | None,
    issues: list[ValidationIssue],
) -> tuple[str | None, bool]:
    """Normalizuje i waliduje docelową nazwę środowiska z CLI / `GRAFANA_ENV`."""
    cleaned_env = normalize_plugin_env(env)
    if cleaned_env is not None:
        env_err = _validate_plugin_env(cleaned_env)
        if env_err is not None:
            issues.append(
                ValidationIssue(
                    path=plugins_dir,
                    severity=IssueSeverity.ERROR,
                    message=env_err,
                )
            )
            return None, False
    return cleaned_env, True


def load_mutating_plugins(
    plugins_dir: Path,
    issues: list[ValidationIssue],
    env: str | None = None,
) -> list[LoadedMutator]:
    """Ładuje aktywne wtyczki mutujące z `plugins/mutating/` w kolejności alfabetycznej."""
    cleaned_env, env_ok = _validate_target_env(plugins_dir, env, issues)
    if not env_ok:
        return []

    mutators: list[LoadedMutator] = []
    for plugin_path in _discover_plugin_files(plugins_dir / "mutating"):
        filename = plugin_path.name
        try:
            module = _load_plugin_module(plugin_path, phase="mutating")
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Failed to load mutating plugin '{filename}': {exc}",
                )
            )
            continue

        meta = _parse_plugin_meta(module, filename, plugin_path, "mutating", issues)
        if meta is None or meta.disabled:
            continue

        fn = getattr(module, "mutate", None)
        if not callable(fn):
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Mutating plugin '{filename}' must define a callable 'mutate(manifest, ctx)' function"
                    ),
                )
            )
            continue

        if meta.check_match(env=cleaned_env) is not None:
            continue

        mutators.append(
            LoadedMutator(name=filename, path=plugin_path, fn=cast(MutatorFn, fn), meta=meta)
        )
    return mutators


def load_validating_plugins(
    plugins_dir: Path,
    issues: list[ValidationIssue],
    env: str | None = None,
) -> list[LoadedValidator]:
    """Ładuje aktywne wtyczki walidujące z `plugins/validating/` w kolejności alfabetycznej."""
    cleaned_env, env_ok = _validate_target_env(plugins_dir, env, issues)
    if not env_ok:
        return []

    validators: list[LoadedValidator] = []
    for plugin_path in _discover_plugin_files(plugins_dir / "validating"):
        filename = plugin_path.name
        try:
            module = _load_plugin_module(plugin_path, phase="validating")
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Failed to load validating plugin '{filename}': {exc}",
                )
            )
            continue

        meta = _parse_plugin_meta(module, filename, plugin_path, "validating", issues)
        if meta is None or meta.disabled:
            continue

        fn = getattr(module, "validate", None)
        if not callable(fn):
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Validating plugin '{filename}' must define a callable "
                        "'validate(manifest, ctx)' function"
                    ),
                )
            )
            continue

        if meta.check_match(env=cleaned_env) is not None:
            continue

        validators.append(
            LoadedValidator(name=filename, path=plugin_path, fn=cast(ValidatorFn, fn), meta=meta)
        )
    return validators


def apply_mutating_plugins(
    manifest: dict[str, Any],
    ctx: PluginContext,
    plugins: list[LoadedMutator],
    issues: list[ValidationIssue],
) -> tuple[dict[str, Any], bool]:
    """
    Uruchamia kolejno pasujące wtyczki mutujące na kopii manifestu.
    W razie błędu zapisuje ValidationIssue (ERROR) i zwraca oryginalny manifest wraz z flagą False.
    """
    working = copy.deepcopy(manifest)
    for plugin in plugins:
        if (
            plugin.meta.check_match(
                env=ctx.env,
                folder_segments=ctx.folder_segments,
                kind=ctx.kind,
            )
            is not None
        ):
            continue
        try:
            updated = plugin.fn(working, ctx)
            if isinstance(updated, dict):
                working = updated
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=ctx.file_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Mutating plugin '{plugin.name}' failed: {exc}",
                )
            )
            return manifest, False
    return working, True


def apply_validating_plugins(
    manifest: dict[str, Any],
    ctx: PluginContext,
    plugins: list[LoadedValidator],
    issues: list[ValidationIssue],
) -> None:
    """Uruchamia kolejno pasujące wtyczki walidujące i dopisuje zgłoszone problemy do listy `issues`."""
    global_excludes = config.VALIDATING_EXCLUDE_FOLDERS
    for plugin in plugins:
        if (
            plugin.meta.check_match(
                env=ctx.env,
                folder_segments=ctx.folder_segments,
                kind=ctx.kind,
                global_exclude_folders=global_excludes,
            )
            is not None
        ):
            continue
        plugin_ctx = replace(ctx, default_severity=plugin.meta.effective_severity(ctx.env))
        try:
            plugin_issues = plugin.fn(manifest, plugin_ctx)
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=ctx.file_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Validating plugin '{plugin.name}' failed: {exc}",
                )
            )
            continue

        if not plugin_issues:
            continue

        if not isinstance(plugin_issues, list):
            issues.append(
                ValidationIssue(
                    path=ctx.file_path,
                    severity=IssueSeverity.ERROR,
                    message=(f"Validating plugin '{plugin.name}' must return list[ValidationIssue] or None"),
                )
            )
            continue

        for item in plugin_issues:
            if isinstance(item, ValidationIssue):
                issues.append(item)
            else:
                issues.append(
                    ValidationIssue(
                        path=ctx.file_path,
                        severity=IssueSeverity.ERROR,
                        message=(f"Validating plugin '{plugin.name}' returned invalid issue object: {item!r}"),
                    )
                )


def validate_plan_resources(
    plan: ExecutionPlan,
    repo_root: Path,
    plugins_dir: Path = DEFAULT_PLUGINS_DIR,
    env: str | None = None,
) -> None:
    """
    Uruchamia wtyczki walidujące (`plugins/validating/`) wyłącznie dla zasobów
    dodanych lub zmodyfikowanych w bieżącym planie (CREATE / UPDATE), pomijając nietknięte oraz DESTROY.
    """
    effective_env = normalize_plugin_env(env)
    validators = load_validating_plugins(plugins_dir, plan.issues, env=env)
    if not validators:
        return

    for item in plan.items:
        if item.action not in (PlanActionType.CREATE, PlanActionType.UPDATE):
            continue

        abs_path = (repo_root / item.repo_path).resolve()
        if not abs_path.is_file():
            continue

        try:
            raw_data = load_yaml(abs_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue

        if not isinstance(raw_data, dict):
            continue

        ctx = PluginContext(
            kind=item.kind,
            name=item.name,
            title=item.title,
            canonical_folder=item.canonical_folder,
            folder_segments=tuple(item.canonical_folder.split("/")),
            file_path=abs_path,
            env=effective_env,
        )
        apply_validating_plugins(raw_data, ctx, validators, plan.issues)


def _format_active_plugin_details(meta: PluginMeta, env: str | None) -> str:
    """Formatuje skrócony opis aktywnej wtyczki do raportu CLI `plugins`."""
    parts: list[str] = [
        f"kinds: {', '.join(meta.kinds)}" if meta.kinds else "kinds: all",
    ]
    if meta.phase == "validating":
        parts.append(f"severity: {meta.effective_severity(env).value}")
    if meta.envs:
        parts.append(f"envs: {', '.join(meta.envs)}")
    else:
        parts.append("envs: all")
    if meta.exclude_envs:
        parts.append(f"exclude_envs: {', '.join(meta.exclude_envs)}")
    if meta.include_folders:
        parts.append(f"include_folders: {', '.join(meta.include_folders)}")
    if meta.exclude_folders:
        parts.append(f"exclude_folders: {', '.join(meta.exclude_folders)}")
    return " | ".join(parts)


def inspect_plugins_report(
    plugins_dir: Path = DEFAULT_PLUGINS_DIR,
    env: str | None = None,
    folder: str | None = None,
    kind: str | None = None,
) -> tuple[str, list[ValidationIssue]]:
    """
    Analizuje wszystkie wtyczki (`mutating/` i `validating/`) i generuje czytelny raport efektywnych
    wtyczek oraz powodów pominięcia dla zadanego stacka (`--env`), folderu (`--folder`) i typu (`--kind`).
    """
    issues: list[ValidationIssue] = []
    cleaned_env, env_ok = _validate_target_env(plugins_dir, env, issues)

    folder_segments: tuple[str, ...] | None = None
    folder_label = "all"
    if folder is not None and folder.strip().strip("/"):
        folder_segments = tuple(p for p in folder.strip().strip("/").split("/") if p)
        if folder_segments:
            folder_label = "/".join(folder_segments)

    kind_filter = kind.strip() if kind and kind.strip() else None
    env_label = cleaned_env if cleaned_env else "default (unset)"
    kind_label = kind_filter if kind_filter else "all"

    lines: list[str] = [
        f"## Effective Plugins (env: {env_label} | folder: {folder_label} | kind: {kind_label})",
        "",
    ]

    if not env_ok:
        lines.append("### Errors")
        for issue in issues:
            lines.append(f"- ❌ `{issue.path.name}`: {issue.message}")
        return "\n".join(lines), issues

    for phase, fn_name, heading in (
        ("mutating", "mutate", "Mutating"),
        ("validating", "validate", "Validating"),
    ):
        phase_entries: list[tuple[str, bool, str]] = []
        global_excludes = config.VALIDATING_EXCLUDE_FOLDERS if phase == "validating" else ()

        for plugin_path in _discover_plugin_files(plugins_dir / phase):
            filename = plugin_path.name
            try:
                module = _load_plugin_module(plugin_path, phase=phase)
            except Exception as exc:
                issues.append(
                    ValidationIssue(
                        path=plugin_path,
                        severity=IssueSeverity.ERROR,
                        message=f"Failed to load {phase} plugin '{filename}': {exc}",
                    )
                )
                continue

            meta = _parse_plugin_meta(module, filename, plugin_path, phase, issues)
            if meta is None:
                continue

            if not meta.disabled:
                fn = getattr(module, fn_name, None)
                if not callable(fn):
                    issues.append(
                        ValidationIssue(
                            path=plugin_path,
                            severity=IssueSeverity.ERROR,
                            message=(
                                f"{heading} plugin '{filename}' must define a callable "
                                f"'{fn_name}(manifest, ctx)' function"
                            ),
                        )
                    )
                    continue

            skip_reason = meta.check_match(
                env=cleaned_env,
                folder_segments=folder_segments,
                kind=kind_filter,
                global_exclude_folders=global_excludes,
            )
            if skip_reason is None:
                phase_entries.append((filename, True, _format_active_plugin_details(meta, cleaned_env)))
            else:
                phase_entries.append((filename, False, f"skipped: {skip_reason}"))

        active_count = sum(1 for _, active, _ in phase_entries if active)
        skipped_count = len(phase_entries) - active_count
        lines.append(f"### {heading} ({active_count} active, {skipped_count} skipped)")
        if not phase_entries:
            lines.append("  (none)")
        else:
            for filename, active, detail in phase_entries:
                icon = "✔" if active else "⏭"
                lines.append(f"  {icon} {filename}  [{detail}]")
        lines.append("")

    if issues:
        lines.append("### Errors")
        for issue in issues:
            lines.append(f"- ❌ `{issue.path.name}`: {issue.message}")
        lines.append("")

    return "\n".join(lines).rstrip(), issues
