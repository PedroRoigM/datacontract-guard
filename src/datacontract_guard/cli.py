"""Typer CLI entrypoint for datacontract-guard."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import typer
import yaml
from rich.console import Console

from datacontract_guard.contract import load_contract
from datacontract_guard.reporters import (
    print_rich_report,
    render_diff_markdown,
    render_json,
    render_markdown,
)
from datacontract_guard.validator import diff_contracts, infer_contract, validate_dataset

app = typer.Typer(
    name="datacontract-guard",
    help=(
        "Validate YAML Data Contracts, catch schema drift, "
        "and enforce CI/CD data quality gates."
    ),
    add_completion=False,
)
console = Console()


@app.command()
def check(
    contract: Annotated[Path, typer.Argument(help="Path to YAML data contract.")],
    dataset: Annotated[
        Path, typer.Argument(help="Path to dataset (.parquet, .csv, .json, .ndjson).")
    ],
    format: Annotated[
        Literal["table", "markdown", "json"],
        typer.Option("--format", "-f", help="Output format."),
    ] = "table",
    fail_on_warn: Annotated[
        bool,
        typer.Option(
            "--fail-on-warn",
            help="Exit with code 1 on warnings (e.g. unexpected columns).",
        ),
    ] = False,
) -> None:
    """Validate a dataset against a YAML Data Contract."""
    try:
        spec = load_contract(contract)
        report = validate_dataset(spec, dataset)
    except Exception as exc:
        console.print(f"[bold red]Configuration / IO error:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    if format == "json":
        typer.echo(render_json(report))
    elif format == "markdown":
        typer.echo(render_markdown(report))
    else:
        print_rich_report(report, console)

    failed = (not report.passed) or (fail_on_warn and report.warn_count > 0)
    raise typer.Exit(code=1 if failed else 0)


@app.command()
def diff(
    old_contract: Annotated[Path, typer.Argument(help="Baseline YAML contract.")],
    new_contract: Annotated[Path, typer.Argument(help="Proposed YAML contract.")],
    fail_on_breaking: Annotated[
        bool,
        typer.Option(
            "--fail-on-breaking/--no-fail-on-breaking",
            help="Exit 1 if breaking changes exist.",
        ),
    ] = True,
) -> None:
    """Detect breaking vs. non-breaking schema evolution between two contract versions."""
    try:
        old_spec = load_contract(old_contract)
        new_spec = load_contract(new_contract)
    except Exception as exc:
        console.print(f"[bold red]Error loading contracts:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    items = diff_contracts(old_spec, new_spec)
    typer.echo(render_diff_markdown(items))
    has_breaking = any(i.severity == "BREAKING" for i in items)
    raise typer.Exit(code=1 if (fail_on_breaking and has_breaking) else 0)


@app.command()
def init(
    dataset: Annotated[
        Path, typer.Argument(help="Sample dataset to infer a starter contract from.")
    ],
    out: Annotated[
        Path, typer.Option("--out", "-o", help="Output YAML path.")
    ] = Path("contract.yaml"),
    name: Annotated[str | None, typer.Option("--name", help="Logical contract name.")] = None,
) -> None:
    """Infer a starter YAML Data Contract from an existing Parquet/CSV/JSON file."""
    try:
        spec = infer_contract(dataset, name=name)
    except Exception as exc:
        console.print(f"[bold red]Error inferring contract:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    payload = spec.model_dump(exclude_none=True)
    out.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    console.print(f"[green]Wrote inferred contract to {out}[/green]")
