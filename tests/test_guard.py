"""Comprehensive unit and CLI test suite for datacontract-guard."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from datacontract_guard.cli import app
from datacontract_guard.contract import ColumnSpec, DataContract, QualitySLA, load_contract
from datacontract_guard.reporters import render_json, render_markdown
from datacontract_guard.validator import (
    diff_contracts,
    infer_contract,
    split_dataset,
    validate_dataset,
)

runner = CliRunner()
EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"


def test_valid_f1_telemetry_example_passes() -> None:
    contract = load_contract(EXAMPLES_DIR / "f1_telemetry_contract.yaml")
    report = validate_dataset(contract, EXAMPLES_DIR / "telemetry_valid.jsonl")
    assert report.passed is True
    assert report.row_count == 3
    assert report.error_count == 0
    assert report.warn_count == 0


def test_drifted_f1_telemetry_catches_all_violations() -> None:
    contract = load_contract(EXAMPLES_DIR / "f1_telemetry_contract.yaml")
    report = validate_dataset(contract, EXAMPLES_DIR / "telemetry_drifted.jsonl")
    assert report.passed is False
    rules = {(v.rule, v.column) for v in report.violations}
    assert ("unexpected_column", "unexpected_sensor_flag") in rules
    assert ("unique", "event_id") in rules
    assert ("not_null", "driver_code") in rules
    assert ("pattern", "driver_code") in rules
    assert ("range", "speed_kmh") in rules
    assert ("allowed_values", "tire_compound") in rules
    assert ("range", "tire_wear") in rules


def test_parquet_validation_and_inference(tmp_path: Path) -> None:
    parquet_path = tmp_path / "orders.parquet"
    con = duckdb.connect()
    con.execute(
        f"""
        COPY (
            SELECT 1 AS order_id, 49.90 AS amount_eur, 'EUR' AS currency
            UNION ALL
            SELECT 2 AS order_id, 120.00 AS amount_eur, 'EUR' AS currency
        ) TO '{parquet_path}' (FORMAT PARQUET)
        """
    )
    con.close()

    inferred = infer_contract(parquet_path, name="orders")
    assert inferred.name == "orders"
    assert [c.name for c in inferred.columns] == ["order_id", "amount_eur", "currency"]

    report = validate_dataset(inferred, parquet_path)
    assert report.passed is True
    assert report.row_count == 2


def test_missing_column_and_type_mismatch(tmp_path: Path) -> None:
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text("id,amount\n1,not_a_number\n2,oops\n", encoding="utf-8")

    contract = DataContract(
        name="payments",
        columns=[
            ColumnSpec(name="id", type="int", nullable=False, unique=True),
            ColumnSpec(name="amount", type="float", nullable=False),
            ColumnSpec(name="currency", type="string", nullable=False),
        ],
    )
    report = validate_dataset(contract, csv_path)
    assert report.passed is False
    rules = {(v.rule, v.column) for v in report.violations}
    assert ("type_mismatch", "amount") in rules
    assert ("missing_column", "currency") in rules


def test_row_count_sla_and_null_ratio(tmp_path: Path) -> None:
    csv_path = tmp_path / "sparse.csv"
    csv_path.write_text("id,note\n1,\n2,\n3,ok\n", encoding="utf-8")

    contract = DataContract(
        name="notes",
        quality=QualitySLA(min_rows=5),
        columns=[
            ColumnSpec(name="id", type="int", nullable=False),
            ColumnSpec(name="note", type="string", nullable=True, max_null_ratio=0.5),
        ],
    )
    report = validate_dataset(contract, csv_path)
    rules = {v.rule for v in report.violations}
    assert "min_rows" in rules
    assert "max_null_ratio" in rules


def test_contract_diff_classifies_breaking_vs_non_breaking() -> None:
    v1 = DataContract(
        name="events",
        version="1.0.0",
        columns=[
            ColumnSpec(name="id", type="int", nullable=False),
            ColumnSpec(name="status", type="string", nullable=False, allowed_values=["OK", "ERR"]),
            ColumnSpec(name="legacy", type="string", nullable=True),
        ],
    )
    v2 = DataContract(
        name="events",
        version="2.0.0",
        columns=[
            ColumnSpec(name="id", type="float", nullable=False),  # widening int -> float
            ColumnSpec(name="status", type="string", nullable=True, allowed_values=["OK", "WARN"]),
            ColumnSpec(name="source", type="string", nullable=True),  # new nullable col
        ],
    )
    changes = diff_contracts(v1, v2)
    by_col = {(c.column, c.severity) for c in changes}
    assert ("legacy", "BREAKING") in by_col
    assert ("id", "NON_BREAKING") in by_col
    assert ("source", "NON_BREAKING") in by_col
    assert ("status", "BREAKING") in by_col


def test_reporters_output_valid_json_and_markdown() -> None:
    contract = load_contract(EXAMPLES_DIR / "f1_telemetry_contract.yaml")
    report = validate_dataset(contract, EXAMPLES_DIR / "telemetry_drifted.jsonl")

    parsed = json.loads(render_json(report))
    assert parsed["passed"] is False
    assert parsed["error_count"] >= 5

    md = render_markdown(report)
    assert "Data Contract Check: **FAILED**" in md
    assert "| **ERROR** |" in md


def test_cli_check_exit_codes() -> None:
    ok_res = runner.invoke(
        app,
        [
            "check",
            str(EXAMPLES_DIR / "f1_telemetry_contract.yaml"),
            str(EXAMPLES_DIR / "telemetry_valid.jsonl"),
            "--format",
            "json",
        ],
    )
    assert ok_res.exit_code == 0

    fail_res = runner.invoke(
        app,
        [
            "check",
            str(EXAMPLES_DIR / "f1_telemetry_contract.yaml"),
            str(EXAMPLES_DIR / "telemetry_drifted.jsonl"),
            "--format",
            "markdown",
        ],
    )
    assert fail_res.exit_code == 1
    assert "FAILED" in fail_res.stdout

    missing_res = runner.invoke(app, ["check", "nope.yaml", "nope.csv"])
    assert missing_res.exit_code == 2


def test_cli_init_generates_valid_contract(tmp_path: Path) -> None:
    out_yaml = tmp_path / "generated.yaml"
    res = runner.invoke(
        app,
        ["init", str(EXAMPLES_DIR / "telemetry_valid.jsonl"), "--out", str(out_yaml)],
    )
    assert res.exit_code == 0
    spec = load_contract(out_yaml)
    assert len(spec.columns) == 6


def test_invalid_column_bounds_rejected() -> None:
    with pytest.raises(ValueError, match="cannot exceed"):
        ColumnSpec(name="speed", type="float", min=100.0, max=50.0)


def test_split_dataset_single_pass_pushdown() -> None:
    contract = load_contract(EXAMPLES_DIR / "f1_telemetry_contract.yaml")

    ok = split_dataset(contract, EXAMPLES_DIR / "telemetry_valid.jsonl")
    assert len(ok.valid_rows) == 3
    assert len(ok.dlq_rows) == 0
    assert ok.duckdb_scans == 1

    drifted = split_dataset(contract, EXAMPLES_DIR / "telemetry_drifted.jsonl")
    assert drifted.duckdb_scans == 1
    assert len(drifted.valid_rows) == 0
    # Row 1 & 2 share duplicate EVT-000001; row 2 also has bad driver/speed/compound/wear;
    # row 3 has null driver & speed > 380
    assert len(drifted.dlq_rows) == 3
    all_reasons = {r for item in drifted.dlq_rows for r in item["dlq_reason"]}
    assert "unique:event_id" in all_reasons
    assert "not_null:driver_code" in all_reasons
    assert "range:speed_kmh" in all_reasons
    assert "allowed_values:tire_compound" in all_reasons
    assert "range:tire_wear" in all_reasons


def test_cli_split_writes_valid_and_dlq_files(tmp_path: Path) -> None:
    valid_out = tmp_path / "valid.jsonl"
    dlq_out = tmp_path / "dlq.jsonl"
    res = runner.invoke(
        app,
        [
            "split",
            str(EXAMPLES_DIR / "f1_telemetry_contract.yaml"),
            str(EXAMPLES_DIR / "telemetry_valid.jsonl"),
            "--valid-out",
            str(valid_out),
            "--dlq-out",
            str(dlq_out),
        ],
    )
    assert res.exit_code == 0
    assert len(valid_out.read_text(encoding="utf-8").strip().splitlines()) == 3
    assert dlq_out.read_text(encoding="utf-8") == ""
