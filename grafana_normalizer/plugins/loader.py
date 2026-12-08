"""Dynamiczny loader i silnik uruchamiania wtyczek CI (`mutating/` -> `validating/`) w kolejności alfabetycznej, na wzór Kubernetes Admission Controllers."""

import copy
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

from grafana_normalizer.models import (
    ExecutionPlan,
    IssueSeverity,
    PlanActionType,
    ValidationIssue,
)
from grafana_normalizer.parser import load_yaml

DEFAULT_PLUGINS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class PluginContext:
    """Kontekst przetwarzanego zasobu przekazywany do wtyczek mutujących i walidujących."""

    kind: str  # "Dashboard", "AlertRule", "RecordingRule", "Folder"
    name: str  # Deterministyczny UID zasobu (np. d-..., a-..., r-..., f-...)
    title: str  # Tytuł zasobu ze spec.title
    canonical_folder: str  # Ścieżka folderu względem katalogu grafana/, np. "PRD Applications/Frontend"
    folder_segments: tuple[str, ...]  # Segmenty ścieżki, np. ("PRD Applications", "Frontend")
    file_path: Path  # Ścieżka docelowego pliku YAML na dysku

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
class LoadedMutator:
    """Załadowana wtyczka mutująca (plik `.py` z katalogu `mutating/`)."""

    name: str
    path: Path
    fn: Callable[[dict[str, Any], PluginContext], dict[str, Any] | None]


@dataclass(frozen=True)
class LoadedValidator:
    """Załadowana wtyczka walidująca (plik `.py` z katalogu `validating/`)."""

    name: str
    path: Path
    fn: Callable[[dict[str, Any], PluginContext], list[ValidationIssue] | None]


def _discover_plugin_files(directory: Path) -> list[Path]:
    """
    Zwraca listę plików `.py` z podanego katalogu w kolejności alfabetycznej.
    Pliki zaczynające się od `_` lub `.` (np. `__init__.py`, `_example_*.py`) są pomijane.
    """
    if not directory.is_dir():
        return []
    return sorted(
        [p for p in directory.iterdir() if p.is_file() and p.suffix == ".py" and not p.name.startswith(("_", "."))],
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


def load_mutating_plugins(
    plugins_dir: Path,
    issues: list[ValidationIssue],
) -> list[LoadedMutator]:
    """Ładuje wszystkie aktywne wtyczki z `plugins_dir/mutating/*.py` w kolejności alfabetycznej."""
    mutators: list[LoadedMutator] = []
    for plugin_path in _discover_plugin_files(plugins_dir / "mutating"):
        try:
            module = _load_plugin_module(plugin_path, phase="mutating")
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Failed to load mutating plugin '{plugin_path.name}': {exc}",
                )
            )
            continue

        fn = getattr(module, "mutate", None)
        if not callable(fn):
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Mutating plugin '{plugin_path.name}' must define a callable 'mutate(manifest, ctx)' function"
                    ),
                )
            )
            continue

        mutators.append(LoadedMutator(name=plugin_path.name, path=plugin_path, fn=fn))
    return mutators


def load_validating_plugins(
    plugins_dir: Path,
    issues: list[ValidationIssue],
) -> list[LoadedValidator]:
    """Ładuje wszystkie aktywne wtyczki z `plugins_dir/validating/*.py` w kolejności alfabetycznej."""
    validators: list[LoadedValidator] = []
    for plugin_path in _discover_plugin_files(plugins_dir / "validating"):
        try:
            module = _load_plugin_module(plugin_path, phase="validating")
        except Exception as exc:
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=f"Failed to load validating plugin '{plugin_path.name}': {exc}",
                )
            )
            continue

        fn = getattr(module, "validate", None)
        if not callable(fn):
            issues.append(
                ValidationIssue(
                    path=plugin_path,
                    severity=IssueSeverity.ERROR,
                    message=(
                        f"Validating plugin '{plugin_path.name}' must define a callable "
                        "'validate(manifest, ctx)' function"
                    ),
                )
            )
            continue

        validators.append(LoadedValidator(name=plugin_path.name, path=plugin_path, fn=fn))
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
) -> None:
    """
    Uruchamia wtyczki walidujące (`validating/*.py`) wyłącznie dla zasobów dodanych lub zmodyfikowanych
    w bieżącym planie PR (CREATE / UPDATE), pomijając nietknięte pliki oraz zasoby usuwane (DESTROY).
    """
    validators = load_validating_plugins(plugins_dir, plan.issues)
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
        )
        apply_validating_plugins(raw_data, ctx, validators, plan.issues)
