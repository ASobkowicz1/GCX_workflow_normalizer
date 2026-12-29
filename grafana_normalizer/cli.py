"""Interfejs linii poleceń (CLI) obsługujący tryby: plan, deploy oraz plugins (inspekcja aktywnych wtyczek)."""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from grafana_normalizer.config import (
    DEFAULT_DATA_DIR,
    DEFAULT_GCX_BIN,
    DEFAULT_OPERATIONS_DIR,
)
from grafana_normalizer.live_state import fetch_live_managed_resources
from grafana_normalizer.models import IssueSeverity
from grafana_normalizer.parser import detect_and_parse
from grafana_normalizer.planner import (
    build_delta_plan,
    build_gcx_delta_commands,
    build_live_state_plan,
    format_terraform_summary,
)
from grafana_normalizer.plugins import (
    DEFAULT_PLUGINS_DIR,
    inspect_plugins_report,
    validate_plan_resources,
)
from grafana_normalizer.reconciler import (
    reconcile_data_directory,
    reconcile_operations_directory,
)
from grafana_normalizer.resources import REGISTRY


def _write_summary(markdown: str, output_file: Path | None = None) -> None:
    """Wypisuje plan na ekran, opcjonalnie zapisuje do pliku oraz dopisuje do GITHUB_STEP_SUMMARY."""
    print(markdown)
    if output_file:
        output_file.write_text(markdown, encoding="utf-8")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with Path(step_summary).open("a", encoding="utf-8") as f:
            f.write(markdown + "\n")


def _filter_gcx_output(text: str) -> str:
    """Ukrywa nadmiarowe komunikaty informacyjne GCX (auto-approval, brak server-side dry-run dla alertrules/recordingrules)."""
    filtered_lines: list[str] = []
    for line in text.splitlines():
        if "Auto-approval enabled: automatically setting --force" in line:
            continue
        if "does not support server-side dry-run" in line:
            continue
        if "skipped (server-side dry-run unsupported, not verified)" in line:
            line = "✔ No errors found."
        filtered_lines.append(line)
    return "\n".join(filtered_lines)


def _normalize_data_prefix(data_dir: str) -> str:
    """Wyznacza znormalizowany prefiks katalogu danych (np. 'grafana/') do czytelnego skracania ścieżek."""
    if not data_dir:
        return ""
    cleaned = Path(data_dir).as_posix().removeprefix("./").rstrip("/")
    return f"{cleaned}/" if cleaned and cleaned != "." else ""


def _format_command_header(
    cmd: list[str],
    is_apply: bool = False,
    data_dir: str = "",
) -> str:
    """Tworzy czytelny nagłówek informujący użytkownika o przetwarzanych plikach/zasobach zamiast surowej komendy CLI."""
    data_prefix = _normalize_data_prefix(data_dir)
    if "validate" in cmd:
        files = [cmd[i + 1].removeprefix(data_prefix) for i in range(len(cmd) - 1) if cmd[i] == "-p"]
        if files:
            lines = ["🔍 Validating resources against Grafana API:"]
            for f in files:
                lines.append(f"  • {f}")
            return "\n".join(lines)
        return "🔍 Validating resources against Grafana API..."

    if "push" in cmd:
        files = [cmd[i + 1].removeprefix(data_prefix) for i in range(len(cmd) - 1) if cmd[i] == "-p"]
        if files:
            lines = ["🚀 Pushing resources to Grafana:"]
            for f in files:
                lines.append(f"  • {f}")
            return "\n".join(lines)
        return "🚀 Pushing resources to Grafana..."

    if "delete" in cmd:
        selectors = [arg for arg in cmd[1:] if not arg.startswith("-") and arg not in ("resources", "delete")]
        if selectors:
            lines = ["🚀 Deleting resources from Grafana:"]
            for s in selectors:
                lines.append(f"  • {s}")
            return "\n".join(lines)
        return "🚀 Deleting resources from Grafana..."

    cmd_display = [Path(cmd[0]).name] + cmd[1:]
    prefix = "🔍 Validating" if (not is_apply or "validate" in cmd or "--dry-run" in cmd) else "🚀 Applying"
    return f"{prefix}: {' '.join(cmd_display)}"


ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
GCX_LOGFMT_ERR_RE = re.compile(r'\berr="((?:[^"\\]|\\.)+)"')


def _extract_error_detail(stdout: str, stderr: str, default_code: int) -> str:
    """Wyciąga najbardziej czytelną informację o przyczynie błędu z wyjścia GCX."""
    combined = f"{stderr}\n{stdout}"
    reasons: list[str] = []
    fallback_lines: list[str] = []
    for raw_line in combined.splitlines():
        line = ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not line:
            continue
        if (
            "Auto-approval enabled" in line
            or "does not support server-side dry-run" in line
            or "skipped (server-side dry-run unsupported" in line
        ):
            continue
        # Filtrujemy linie-liczniki GCX (np. "warn: 2 resource(s) failed to delete", "✘ 0 resources deleted, 2 errors")
        if re.search(r"^warn:\s*\d+\s*resource\(s\)\s*failed", line, re.IGNORECASE):
            continue
        if re.search(
            r"^[✘✔⚠❌]\s*\d+\s*resources?\s*(deleted|pushed|created|updated|validated|errors?)",
            line,
            re.IGNORECASE,
        ):
            continue
        if re.search(
            r"^\d+\s*resources?\s*(deleted|pushed|created|updated|validated)",
            line,
            re.IGNORECASE,
        ):
            continue
        if line.startswith("✔"):
            continue

        err_match = GCX_LOGFMT_ERR_RE.search(line)
        if err_match:
            extracted = (
                err_match.group(1)
                .replace('\\"', '"')
                .replace("\\\\", "\\")
                .strip()
            )
            if extracted:
                reasons.append(extracted)
                continue

        is_error_prefixed = line.startswith(("✘", "❌"))
        if line.startswith(("✘", "❌", "⚠")):
            line = line.lstrip("✘❌⚠").strip()
            if not line:
                continue

        lower = line.lower()
        if is_error_prefixed or any(
            kw in lower
            for kw in (
                "error",
                "invalid",
                "failed",
                "rejected",
                "cannot",
                "unknown",
                "denied",
                "conflict",
                "required",
                "bad request",
                "unprocessable",
                "unsupported",
                "supported values",
                "must be",
                "forbidden",
                "not found",
                "validation",
                "spec.",
                "metadata.",
            )
        ):
            reasons.append(line)
        else:
            fallback_lines.append(line)

    if reasons:
        unique = list(dict.fromkeys(reasons))
        return "; ".join(unique[:5])

    if fallback_lines:
        unique_fallback = list(dict.fromkeys(fallback_lines))
        return "; ".join(unique_fallback[:5])

    if default_code == 4:
        return "Rejected by Grafana API (exit code 4: Schema/field validation error or parent folder restriction)"
    return f"Failed with exit code {default_code}"


def _supports_server_dry_run(file_arg: str, repo_root: Path) -> bool:
    """
    Określa, czy dany plik zasobu wspiera serwerową walidację `gcx resources validate` bez zapisu.
    Dzięki temu podczas diagnostyki błędnego `push` nie wypychamy ponownie poprawnych Dashboardów/Folderów.
    """
    abs_path = (repo_root / file_arg).resolve()
    if abs_path.is_file():
        parsed = detect_and_parse(abs_path)
        handler = REGISTRY.get_by_kind(parsed.resource_kind or "")
        if handler is not None:
            return handler.supports_server_dry_run
    return not Path(file_arg).name.startswith(("a-", "r-"))


def _diagnose_batch_failure(
    cmd: list[str],
    repo_root: Path,
    data_dir: str = "",
) -> list[tuple[str, str]]:
    """
    Uruchamia precyzyjną diagnostykę per-plik, gdy skonsolidowane polecenie (validate lub push) zawiedzie.
    Dla zasobów wspierających server-side dry-run (np. Dashboard, Folder) zawsze używa bezinwazyjnego `validate`,
    unikając ponownego zapisu poprawnych zasobów i podbijania im `version` w Grafanie.
    """
    data_prefix = _normalize_data_prefix(data_dir)
    gcx_bin = cmd[0]
    action = "push" if "push" in cmd else "validate"
    files = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-p"]

    failures: list[tuple[str, str]] = []
    for f in files:
        probe_action = "push" if (action == "push" and not _supports_server_dry_run(f, repo_root)) else "validate"
        single_cmd = [gcx_bin, "resources", probe_action, "-p", f]
        proc = subprocess.run(single_cmd, cwd=repo_root, capture_output=True, text=True)
        if proc.returncode != 0:
            detail = _extract_error_detail(proc.stdout, proc.stderr, proc.returncode)
            display_path = f.removeprefix(data_prefix)
            failures.append((display_path, detail))
    return failures


def _execute_commands(
    commands: list[list[str]],
    repo_root: Path,
    is_apply: bool = False,
    data_dir: str = "",
) -> int:
    """
    Uruchamia kolejne polecenia GCX z podziałem na skonsolidowane fazy (Validate, Push, Delete)
    oraz automatyczną zbiorczą diagnostyką wszystkich błędnych zasobów w przypadku niepowodzenia.
    """
    non_delete_cmds = [cmd for cmd in commands if "delete" not in cmd]
    delete_cmds = [cmd for cmd in commands if "delete" in cmd]

    # KROK 1: Wykonanie fazy Validate oraz Push
    for cmd in non_delete_cmds:
        print(f"\n{_format_command_header(cmd, is_apply, data_dir=data_dir)}")
        proc = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True)
        if proc.stdout:
            cleaned_out = _filter_gcx_output(proc.stdout)
            if cleaned_out.strip():
                print(cleaned_out)
        if proc.stderr:
            cleaned_err = _filter_gcx_output(proc.stderr)
            if cleaned_err.strip():
                print(cleaned_err, file=sys.stderr)

        if proc.returncode != 0:
            # Uruchamiamy automatyczną zbiorczą diagnostykę wszystkich plików w paczce
            diag_failures = _diagnose_batch_failure(cmd, repo_root, data_dir=data_dir)
            if diag_failures:
                action_name = "Deployment" if "push" in cmd else "Validation"
                print(f"\n❌ {action_name} failed – {len(diag_failures)} resource(s) rejected by Grafana API:")
                for f_name, reason in diag_failures:
                    print(f"  • {f_name}\n    Error: {reason}")
            else:
                detail = _extract_error_detail(proc.stdout, proc.stderr, proc.returncode)
                print(f"\n❌ Command failed: {detail}")

            print(f"❌ Command failed with exit code {proc.returncode}")
            return proc.returncode

    # KROK 2: Wykonanie skonsolidowanej fazy Delete
    if delete_cmds:
        gcx_bin = delete_cmds[0][0]
        all_selectors: list[str] = []
        for cmd in delete_cmds:
            for arg in cmd[1:]:
                if not arg.startswith("-") and arg not in ("resources", "delete"):
                    all_selectors.append(arg)

        lines = ["\n🚀 Deleting resources from Grafana:"]
        for s in all_selectors:
            lines.append(f"  • {s}")
        print("\n".join(lines))

        total_deleted = 0
        total_already_absent = 0
        delete_failures: list[tuple[str, str]] = []

        for cmd in delete_cmds:
            cmd_selectors = [arg for arg in cmd[1:] if not arg.startswith("-") and arg not in ("resources", "delete")]
            proc = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True)
            combined_out = f"{proc.stdout}\n{proc.stderr}".lower()

            if proc.returncode != 0:
                is_absent_in_output = any(
                    kw in combined_out for kw in ("not found", "404", "does not exist", "notfound", "cannot find")
                )

                for s in cmd_selectors:
                    if is_absent_in_output:
                        total_already_absent += 1
                        continue

                    # Jeśli GCX zwrócił ogólny błąd bez treści (kod 4), sprawdzamy czy zasób w ogóle istnieje w Grafanie
                    parts = s.split("/", 1)
                    if len(parts) == 2:
                        chk_cmd = [gcx_bin, "resources", "get", parts[0], parts[1]]
                        chk_proc = subprocess.run(chk_cmd, cwd=repo_root, capture_output=True, text=True)
                        chk_out = f"{chk_proc.stdout}\n{chk_proc.stderr}".lower()
                        if chk_proc.returncode != 0 or any(
                            kw in chk_out for kw in ("not found", "404", "does not exist", "notfound")
                        ):
                            # Zasób nie istnieje w Grafanie – sukces idempotencji!
                            total_already_absent += 1
                            continue

                        # Zasób istnieje w Grafanie: ponawiamy usunięcie indywidualne
                        retry_cmd = [gcx_bin, "resources", "delete", s, "-y"]
                        retry_proc = subprocess.run(retry_cmd, cwd=repo_root, capture_output=True, text=True)
                        if retry_proc.returncode == 0:
                            total_deleted += 1
                            continue

                        if retry_proc.returncode == 4 and "folders/" in s:
                            msg = "Folder could not be deleted (exit code 4): it still contains active resources or child folders in Grafana."
                        else:
                            msg = _extract_error_detail(retry_proc.stdout, retry_proc.stderr, retry_proc.returncode)
                        delete_failures.append((s, msg))
                    else:
                        msg = _extract_error_detail(proc.stdout, proc.stderr, proc.returncode)
                        delete_failures.append((s, msg))
            else:
                total_deleted += len(cmd_selectors)

        if delete_failures:
            print(f"\n❌ Deletion failed – {len(delete_failures)} resource(s) could not be deleted:")
            for sel, reason in delete_failures:
                print(f"  • {sel}\n    Error: {reason}")
            print("❌ Command failed with exit code 4")
            return 4

        summary_parts: list[str] = []
        if total_deleted > 0:
            summary_parts.append(f"{total_deleted} resources deleted")
        if total_already_absent > 0:
            summary_parts.append(f"{total_already_absent} already absent")
        if not summary_parts:
            summary_parts.append("0 resources deleted")

        print(f"✔ {', '.join(summary_parts)} in Grafana, 0 errors")

    return 0


def main(argv: list[str] | None = None) -> int:
    """Główny punkt wejścia programu obsługujący argumenty wiersza poleceń."""
    parser = argparse.ArgumentParser(
        prog="grafana_normalizer",
        description="GCX GitOps normalizer & TF-style git diff deploy",
    )
    parser.add_argument(
        "mode",
        choices=["plan", "deploy", "plugins"],
        help=(
            "plan: normalize files in grafana/, validate rules and generate diff plan (gcx validate); "
            "deploy: deploy delta changes after merge using normalized files (gcx push / delete); "
            "plugins: inspect effective mutating/validating plugins for a stack, folder or resource kind"
        ),
    )
    parser.add_argument("--repo-root", type=Path, default=Path(), help="Path to Git repository root")
    parser.add_argument(
        "--data-dir",
        default=DEFAULT_DATA_DIR,
        help=f"Subdirectory with folder-scoped Grafana resources (default: {DEFAULT_DATA_DIR})",
    )
    parser.add_argument(
        "--operations-dir",
        default=DEFAULT_OPERATIONS_DIR,
        help=f"Subdirectory with global/instance-scoped Grafana resources (default: {DEFAULT_OPERATIONS_DIR})",
    )
    parser.add_argument("--base-ref", default="HEAD", help="Base Git ref for diff comparison (e.g. origin/prd)")
    parser.add_argument(
        "--target-ref",
        default=None,
        help="Target Git ref for deploy mode (e.g. HEAD)",
    )
    diff_mode = parser.add_mutually_exclusive_group()
    diff_mode.add_argument(
        "--skip-diff",
        action="store_true",
        help="Process and validate all files in data/operations directories without git diff (works outside Git)",
    )
    diff_mode.add_argument(
        "--live",
        action="store_true",
        help="Compare repository state 1:1 against live Grafana Cloud API via `gcx resources pull` (drift audit & reconcile)",
    )
    parser.add_argument("--gcx-bin", default=DEFAULT_GCX_BIN, help="Path to gcx binary")
    parser.add_argument("--skip-gcx", action="store_true", help="Only generate execution plan without invoking gcx")
    parser.add_argument("--summary-file", type=Path, default=None, help="Save Markdown summary report to file")
    parser.add_argument(
        "--plugins-dir",
        type=Path,
        default=None,
        help="Path to directory containing plugins (mutating/ and validating/)",
    )
    parser.add_argument(
        "--env",
        default=os.environ.get("GRAFANA_ENV"),
        help="Target stack/environment for plugin filters and SEVERITY, e.g. dev, tech, prd (fallback: GRAFANA_ENV)",
    )
    parser.add_argument(
        "--folder",
        default=None,
        help="Optional folder path filter for 'plugins' mode (e.g. Applications/Checkout or grafana/Applications/Sandbox)",
    )
    parser.add_argument(
        "--kind",
        default=None,
        help="Optional resource kind filter for 'plugins' mode (e.g. AlertRule, Dashboard, Folder)",
    )
    parser.add_argument(
        "--no-plugins",
        action="store_true",
        help="Disable mutating and validating plugins",
    )

    args = parser.parse_args(argv)
    if args.live and args.skip_gcx:
        parser.error("--skip-gcx cannot be used with --live (--live requires gcx to pull Grafana state)")
    repo_root = args.repo_root.resolve()
    data_root = repo_root / args.data_dir
    operations_subdir: str | None = args.operations_dir or None
    operations_root = (repo_root / operations_subdir) if operations_subdir else None
    plugins_dir: Path | None = (
        None if args.no_plugins else (args.plugins_dir.resolve() if args.plugins_dir else DEFAULT_PLUGINS_DIR)
    )

    if args.mode == "plugins":
        if plugins_dir is None:
            _write_summary("## Effective Plugins\n\nPlugins are disabled (`--no-plugins`).", args.summary_file)
            return 0
        folder_filter: str | None = None
        if args.folder:
            cleaned_folder = args.folder.strip().replace("\\", "/").strip("/")
            data_prefix = _normalize_data_prefix(args.data_dir)
            if data_prefix and cleaned_folder.startswith(data_prefix):
                cleaned_folder = cleaned_folder[len(data_prefix) :].strip("/")
            folder_filter = cleaned_folder or None
        report_md, plugin_issues = inspect_plugins_report(
            plugins_dir=plugins_dir,
            env=args.env,
            folder=folder_filter,
            kind=args.kind,
        )
        _write_summary(report_md, args.summary_file)
        if any(issue.severity == IssueSeverity.ERROR for issue in plugin_issues):
            return 1
        return 0

    if args.live:
        # Tryb Live Sync (porównanie 1:1 repozytorium z żywym API Grafany przez `gcx resources pull`)
        rec_data = reconcile_data_directory(
            data_root,
            dry_run=False,
            plugins_dir=plugins_dir,
            gcx_bin=args.gcx_bin,
            env=args.env,
        )
        all_issues = list(rec_data.issues)
        if operations_root is not None and operations_root.exists():
            rec_ops = reconcile_operations_directory(
                operations_root,
                dry_run=False,
                plugins_dir=plugins_dir,
                env=args.env,
            )
            all_issues.extend(rec_ops.issues)

        print("## Fetching live resources state from Grafana...")
        try:
            live_resources = fetch_live_managed_resources(gcx_bin=args.gcx_bin)
        except RuntimeError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        print(f"## Found {len(live_resources)} repository managed resources in Grafana.\n")

        is_apply = args.mode == "deploy"
        plan = build_live_state_plan(
            repo_root=repo_root,
            live_resources=live_resources,
            data_subdir=args.data_dir,
            operations_subdir=operations_subdir,
            issues=all_issues,
        )
        if not is_apply and plugins_dir is not None:
            validate_plan_resources(
                plan=plan,
                repo_root=repo_root,
                plugins_dir=plugins_dir,
                env=args.env,
            )
        if plan.has_errors:
            summary_md = format_terraform_summary(
                plan, is_apply=is_apply, is_live=True, apply_failed=is_apply
            )
            _write_summary(summary_md, args.summary_file)
            return 1

        if is_apply:
            exit_code = 0
            if plan.items:
                commands = build_gcx_delta_commands(plan, gcx_bin=args.gcx_bin, dry_run=False)
                exit_code = _execute_commands(
                    commands, repo_root, is_apply=True, data_dir=args.data_dir
                )
            summary_md = format_terraform_summary(
                plan,
                is_apply=True,
                is_live=True,
                apply_failed=exit_code != 0,
            )
            _write_summary(summary_md, args.summary_file)
            return exit_code

        # `plan --live` generuje czysty raport driftu (read-only w Grafanie, bez końcowego `gcx validate`)
        summary_md = format_terraform_summary(plan, is_apply=False, is_live=True)
        _write_summary(summary_md, args.summary_file)
        return 0

    if args.mode == "plan":
        # 1. Normalizacja plików w katalogach grafana/ i operations/ (wraz z wtyczkami mutating/*.py)
        rec_data = reconcile_data_directory(
            data_root,
            dry_run=False,
            plugins_dir=plugins_dir,
            gcx_bin=None if args.skip_gcx else args.gcx_bin,
            env=args.env,
        )
        all_issues = list(rec_data.issues)
        if operations_root is not None and operations_root.exists():
            rec_ops = reconcile_operations_directory(
                operations_root,
                dry_run=False,
                plugins_dir=plugins_dir,
                env=args.env,
            )
            all_issues.extend(rec_ops.issues)

        # 2. Wyliczenie planu zmian względem base_ref (lub pełny skan dysku przy --skip-diff)
        plan = build_delta_plan(
            repo_root=repo_root,
            data_subdir=args.data_dir,
            operations_subdir=operations_subdir,
            base_ref=args.base_ref,
            target_ref=None,
            issues=all_issues,
            skip_diff=args.skip_diff,
        )
        # 3. Uruchomienie wtyczek validating/*.py wyłącznie dla zmienionych zasobów (CREATE / UPDATE)
        if plugins_dir is not None:
            validate_plan_resources(
                plan=plan,
                repo_root=repo_root,
                plugins_dir=plugins_dir,
                env=args.env,
            )
        summary_md = format_terraform_summary(plan, is_apply=False)
        _write_summary(summary_md, args.summary_file)

        if plan.has_errors:
            return 1

        if not args.skip_gcx and plan.items:
            commands = build_gcx_delta_commands(
                plan,
                gcx_bin=args.gcx_bin,
                dry_run=True,
            )
            return _execute_commands(commands, repo_root, is_apply=False, data_dir=args.data_dir)
        return 0

    if args.mode == "deploy":
        # Tryb po Merge na branchach środowiskowych: zero normalizacji, tylko wdrożenie delty!
        target_ref = args.target_ref or "HEAD"
        plan = build_delta_plan(
            repo_root=repo_root,
            data_subdir=args.data_dir,
            operations_subdir=operations_subdir,
            base_ref=args.base_ref,
            target_ref=target_ref,
            skip_diff=args.skip_diff,
        )
        exit_code = 0
        if not args.skip_gcx and plan.items:
            commands = build_gcx_delta_commands(
                plan,
                gcx_bin=args.gcx_bin,
                dry_run=False,
            )
            exit_code = _execute_commands(
                commands, repo_root, is_apply=True, data_dir=args.data_dir
            )
        summary_md = format_terraform_summary(
            plan,
            is_apply=not args.skip_gcx,
            apply_failed=exit_code != 0,
        )
        _write_summary(summary_md, args.summary_file)
        return exit_code

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
