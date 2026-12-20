"""Terminal, Markdown (PR comment), and JSON reporters."""

from __future__ import annotations

import json
from dataclasses import asdict

from rich.console import Console
from rich.table import Table

from datacontract_guard.validator import ContractDiffItem, ValidationReport


def render_json(report: ValidationReport) -> str:
    payload = {
        "passed": report.passed,
        "contract_name": report.contract_name,
        "contract_version": report.contract_version,
        "dataset_path": report.dataset_path,
        "row_count": report.row_count,
        "checked_columns": report.checked_columns,
        "duration_ms": report.duration_ms,
        "error_count": report.error_count,
        "warn_count": report.warn_count,
        "violations": [asdict(v) for v in report.violations],
    }
    return json.dumps(payload, indent=2, default=str)


def render_markdown(report: ValidationReport) -> str:
    status = "PASSED" if report.passed else "FAILED"
    lines = [
        f"### Data Contract Check: **{status}**",
        "",
        f"- **Contract:** `{report.contract_name}` (`v{report.contract_version}`)",
        (
            f"- **Dataset:** `{report.dataset_path}` "
            f"({report.row_count:,} rows · {report.checked_columns} columns · "
            f"{report.duration_ms:.1f} ms)"
        ),
        f"- **Summary:** {report.error_count} errors · {report.warn_count} warnings",
        "",
    ]
    if not report.violations:
        lines.append("All contract rules passed with zero schema drift.")
        return "\n".join(lines)

    lines.extend(
        [
            "| Severity | Rule | Column | Offending | Details |",
            "| :--- | :--- | :--- | :---: | :--- |",
        ]
    )
    for v in report.violations:
        col = f"`{v.column}`" if v.column else "*(dataset)*"
        samples = f" (samples: `{v.sample_values}`)" if v.sample_values else ""
        lines.append(
            f"| **{v.severity}** | `{v.rule}` | {col} | "
            f"{v.offending_count} | {v.message}{samples} |"
        )
    return "\n".join(lines)


def print_rich_report(report: ValidationReport, console: Console) -> None:
    color = "green" if report.passed else "red"
    status = "PASSED" if report.passed else "FAILED"
    console.print(
        f"\n[bold {color}]Data Contract {status}[/bold {color}] — "
        f"[cyan]{report.contract_name}[/cyan] v{report.contract_version} "
        f"({report.row_count:,} rows, {report.checked_columns} cols, {report.duration_ms:.1f} ms)"
    )

    if not report.violations:
        console.print("[green]All schema and data quality gates passed.[/green]\n")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("Severity", width=8)
    table.add_column("Rule", width=18)
    table.add_column("Column", width=18)
    table.add_column("Count", justify="right", width=7)
    table.add_column("Details")

    for v in report.violations:
        sev_style = "bold red" if v.severity == "ERROR" else "bold yellow"
        sample_txt = f" | samples={v.sample_values}" if v.sample_values else ""
        table.add_row(
            f"[{sev_style}]{v.severity}[/{sev_style}]",
            v.rule,
            v.column or "(dataset)",
            str(v.offending_count),
            f"{v.message}{sample_txt}",
        )
    console.print(table)
    console.print()


def render_diff_markdown(items: list[ContractDiffItem]) -> str:
    if not items:
        return "No schema changes detected between contracts."
    lines = [
        "| Compatibility | Column | Change |",
        "| :--- | :--- | :--- |",
    ]
    for item in items:
        lines.append(f"| **{item.severity}** | `{item.column}` | {item.change} |")
    return "\n".join(lines)
