"""Dynamiczny loader i silnik warstwowych wtyczek CI (`default/` + `<env>/`, fazy `mutating/` -> `validating/`)."""

import copy
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import yaml

from grafana_normalizer.models import (
    ExecutionPlan,
    IssueSeverity,
    PlanActionType,
    ValidationIssue,
)
from grafana_normalizer.parser import load_yaml

DEFAULT_PLUGINS_DIR = Path(__file__).resolve().parent
RESERVED_ENV_NAMES = frozenset({"mutating", "validating", "__pycache__"})


def normalize_plugin_env(env: str | None) -> str | None:
    """Normalizuje nazwę środowiska/stacka (np. ' PRD ' -> 'prd'); zwraca None dla pustej wartości."""
    if env is None:
        return None
    cleaned = env.strip().lower()
    return cleaned or None


def _validate_plugin_env(cleaned_env: str) -> str | None:
    """Waliduje nazwę środowiska używaną jako katalog nakładki w `plugins/<env>/`."""
    if (
        "/" in cleaned_env
        or "\\" in cleaned_env
        or ".." in cleaned_env
        or cleaned_env.startswith((".", "_"))
        or cleaned_env in RESERVED_ENV_NAMES
    ):
        return (
            f"Invalid plugin environment name {cleaned_env!r}: "
            "must be a simple directory name (e.g. dev, tech, prd)"
        )
    return None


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


MutatorFn = Callable[[dict[str, Any], PluginContext], dict[str, Any] | None]
ValidatorFn = Callable[[dict[str, Any], PluginContext], list[ValidationIssue] | None]


@dataclass(frozen=True)
class LoadedMutator:
    """Załadowana wtyczka mutująca (plik `.py` z warstwy `default/` lub `<env>/`)."""

    name: str
    path: Path
    fn: MutatorFn
    layer: str = "default"


@dataclass(frozen=True)
class LoadedValidator:
    """Załadowana wtyczka walidująca (plik `.py` z warstwy `default/` lub `<env>/`)."""

    name: str
    path: Path
    fn: ValidatorFn
    layer: str = "default"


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


def _discover_layered_plugin_files(
    plugins_dir: Path,
    phase: str,
    env: str | None,
    issues: list[ValidationIssue],
) -> list[tuple[str, Path, str]]:
    """
    Składa warstwy wtyczek dla zadanej fazy (`mutating` lub `validating`):
    1. Warstwa bazowa: `<plugins_dir>/default/<phase>/` (lub płaskie `<plugins_dir>/<phase>/` dla kompatybilności).
    2. Nakładka środowiska (gdy podano `env != 'default'`): `<plugins_dir>/<env>/<phase>/` —
       nowe nazwy dopisują się do puli, a pliki o tej samej nazwie nadpisują wersję z `default/`.
    3. Finalna lista jest sortowana alfabetycznie po nazwie pliku.
    """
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
            return []

    base_dir = (
        plugins_dir / "default" / phase
        if (plugins_dir / "default").is_dir()
        else plugins_dir / phase
    )
    merged: dict[str, tuple[Path, str]] = {
        p.name: (p, "default") for p in _discover_plugin_files(base_dir)
    }

    if cleaned_env is not None and cleaned_env != "default":
        overlay_dir = plugins_dir / cleaned_env / phase
        for p in _discover_plugin_files(overlay_dir):
            merged[p.name] = (p, cleaned_env)

    return [
        (filename, path, layer)
        for filename, (path, layer) in sorted(merged.items(), key=lambda item: item[0])
    ]


def _load_plugin_module(plugin_path: Path, phase: str, layer: str = "default") -> ModuleType:
    """Dynamicznie ładuje pojedynczy moduł Pythona ze wskazanej ścieżki bez zaśmiecania `sys.modules`."""
    module_name = f"grafana_normalizer_plugin_{layer}_{phase}_{plugin_path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, plugin_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create module spec for {plugin_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_mutating_plugins(
    plugins_dir: Path,
    issues: list[ValidationIssue],
    env: str | None = None,
) -> list[LoadedMutator]:
    """Ładuje aktywne wtyczki mutujące (warstwa `default/` + opcjonalna nakładka `<env>/`) w kolejności alfabetycznej."""
    mutators: list[LoadedMutator] = []
    for filename, plugin_path, layer in _discover_layered_plugin_files(
        plugins_dir, phase="mutating", env=env, issues=issues
    ):
        try:
            module = _load_plugin_module(plugin_path, phase="mutating", layer=layer)
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Failed to load mutating plugin '{filename}': {exc}",
                )
            )
            continue

        if bool(getattr(module, "DISABLED", False)):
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

        mutators.append(LoadedMutator(name=filename, path=plugin_path, fn=cast(MutatorFn, fn), layer=layer))
    return mutators


def load_validating_plugins(
    plugins_dir: Path,
    issues: list[ValidationIssue],
    env: str | None = None,
) -> list[LoadedValidator]:
    """Ładuje aktywne wtyczki walidujące (warstwa `default/` + opcjonalna nakładka `<env>/`) w kolejności alfabetycznej."""
    validators: list[LoadedValidator] = []
    for filename, plugin_path, layer in _discover_layered_plugin_files(
        plugins_dir, phase="validating", env=env, issues=issues
    ):
        try:
            module = _load_plugin_module(plugin_path, phase="validating", layer=layer)
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Failed to load validating plugin '{filename}': {exc}",
                )
            )
            continue

        if bool(getattr(module, "DISABLED", False)):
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

        validators.append(LoadedValidator(name=filename, path=plugin_path, fn=cast(ValidatorFn, fn), layer=layer))
    return validators


def apply_mutating_plugins(
    manifest: dict[str, Any],
    ctx: PluginContext,
    plugins: list[LoadedMutator],
    issues: list[ValidationIssue],
) -> tuple[dict[str, Any], bool]:
    """
    Uruchamia kolejno wtyczki mutujące na kopii manifestu.
    W razie błędu zapisuje ValidationIssue (ERROR) i zwraca oryginalny manifest wraz z flagą False.
    """
    working = copy.deepcopy(manifest)
    for plugin in plugins:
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
    """Uruchamia kolejno wtyczki walidujące i dopisuje zgłoszone problemy do listy `issues`."""
    for plugin in plugins:
        try:
            plugin_issues = plugin.fn(manifest, ctx)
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
    Uruchamia wtyczki walidujące (`default/validating/` + `<env>/validating/`) wyłącznie dla zasobów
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
