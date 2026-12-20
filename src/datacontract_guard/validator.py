"""DuckDB-backed dataset validator, schema-drift detector, and contract inferrer."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import duckdb

from datacontract_guard.contract import ColumnSpec, DataContract, LogicalType

Severity = Literal["ERROR", "WARN"]


@dataclass(slots=True)
class Violation:
    """Single contract violation detected during dataset validation."""

    severity: Severity
    rule: str
    column: str | None
    message: str
    offending_count: int = 0
    sample_values: list[Any] = field(default_factory=list)


@dataclass(slots=True)
class ValidationReport:
    """Complete result of validating a dataset against a DataContract."""

    contract_name: str
    contract_version: str
    dataset_path: str
    row_count: int
    checked_columns: int
    duration_ms: float
    violations: list[Violation] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for v in self.violations if v.severity == "ERROR")

    @property
    def warn_count(self) -> int:
        return sum(1 for v in self.violations if v.severity == "WARN")

    @property
    def passed(self) -> bool:
        return self.error_count == 0


@dataclass(slots=True)
class ContractDiffItem:
    """Single schema evolution change between two contract versions."""

    severity: Literal["BREAKING", "NON_BREAKING"]
    column: str
    change: str


@dataclass(slots=True)
class SplitResult:
    """Result of single-pass O(1) SQL predicate pushdown splitting valid vs. DLQ rows."""

    valid_rows: list[dict[str, Any]]
    dlq_rows: list[dict[str, Any]]
    duration_ms: float
    duckdb_scans: int = 1


def _quote_ident(name: str) -> str:
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def _duckdb_type_to_logical(raw_type: str) -> LogicalType:
    upper = raw_type.upper()
    if upper in {"BOOLEAN", "BOOL"}:
        return "bool"
    int_tokens = ("INT", "HUGEINT", "UBIGINT", "UINTEGER", "SMALLINT", "TINYINT")
    if any(tok in upper for tok in int_tokens):
        return "int"
    if any(tok in upper for tok in ("DOUBLE", "FLOAT", "DECIMAL", "REAL", "NUMERIC")):
        return "float"
    if "TIMESTAMP" in upper:
        return "timestamp"
    if upper == "DATE":
        return "date"
    return "string"


def _types_compatible(expected: LogicalType, actual: LogicalType) -> bool:
    if expected == actual:
        return True
    # Widening int -> float is lossless and standard in CSV/JSON telemetry payloads
    return expected == "float" and actual == "int"


def _load_dataset_view(con: duckdb.DuckDBPyConnection, dataset_path: Path) -> None:
    if not dataset_path.exists():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")
    suffix = dataset_path.suffix.lower()
    escaped_path = str(dataset_path.resolve()).replace("'", "''")

    if suffix == ".parquet":
        con.execute(f"CREATE OR REPLACE VIEW _ds AS SELECT * FROM read_parquet('{escaped_path}')")
    elif suffix == ".csv":
        con.execute(
            f"CREATE OR REPLACE VIEW _ds AS SELECT * FROM "
            f"read_csv_auto('{escaped_path}', header=true)"
        )
    elif suffix in {".json", ".jsonl", ".ndjson"}:
        con.execute(f"CREATE OR REPLACE VIEW _ds AS SELECT * FROM read_json_auto('{escaped_path}')")
    else:
        raise ValueError(
            f"Unsupported dataset format '{suffix}'. "
            "Supported: .parquet, .csv, .json, .jsonl, .ndjson"
        )


def validate_dataset(contract: DataContract, dataset_path: str | Path) -> ValidationReport:
    """Validate a Parquet, CSV, or JSON/NDJSON file against a DataContract using DuckDB."""
    started = time.perf_counter()
    path = Path(dataset_path)
    con = duckdb.connect(database=":memory:")
    violations: list[Violation] = []

    try:
        _load_dataset_view(con, path)
        row_count_row = con.execute("SELECT COUNT(*) FROM _ds").fetchone()
        row_count = int(row_count_row[0]) if row_count_row else 0

        # Dataset-level row count SLAs
        if contract.quality.min_rows is not None and row_count < contract.quality.min_rows:
            violations.append(
                Violation(
                    severity="ERROR",
                    rule="min_rows",
                    column=None,
                    message=(
                        f"Row count {row_count} is below SLA minimum "
                        f"({contract.quality.min_rows})"
                    ),
                    offending_count=contract.quality.min_rows - row_count,
                )
            )
        if contract.quality.max_rows is not None and row_count > contract.quality.max_rows:
            violations.append(
                Violation(
                    severity="ERROR",
                    rule="max_rows",
                    column=None,
                    message=(
                        f"Row count {row_count} exceeds SLA maximum "
                        f"({contract.quality.max_rows})"
                    ),
                    offending_count=row_count - contract.quality.max_rows,
                )
            )

        # Inspect physical schema
        desc_rows = con.execute("DESCRIBE _ds").fetchall()
        actual_schema: dict[str, tuple[str, LogicalType]] = {
            str(r[0]): (str(r[1]), _duckdb_type_to_logical(str(r[1]))) for r in desc_rows
        }
        expected_names = {c.name for c in contract.columns}

        # Unexpected extra columns (schema drift)
        if contract.strict_schema:
            for extra in sorted(set(actual_schema) - expected_names):
                violations.append(
                    Violation(
                        severity="WARN",
                        rule="unexpected_column",
                        column=extra,
                        message=(
                            f"Unexpected column '{extra}' (type {actual_schema[extra][0]}) "
                            "not declared in contract"
                        ),
                    )
                )

        # Per-column validation
        for col in contract.columns:
            if col.name not in actual_schema:
                violations.append(
                    Violation(
                        severity="ERROR",
                        rule="missing_column",
                        column=col.name,
                        message=f"Required column '{col.name}' is missing from dataset",
                    )
                )
                continue

            raw_type, actual_logical = actual_schema[col.name]
            qcol = _quote_ident(col.name)

            # Logical type check
            if not _types_compatible(col.type, actual_logical):
                violations.append(
                    Violation(
                        severity="ERROR",
                        rule="type_mismatch",
                        column=col.name,
                        message=(
                            f"Expected logical type '{col.type}', got '{actual_logical}' "
                            f"(DuckDB: {raw_type})"
                        ),
                    )
                )
                continue

            # Nullability & null ratio
            null_row = con.execute(f"SELECT COUNT(*) FROM _ds WHERE {qcol} IS NULL").fetchone()
            null_count = int(null_row[0]) if null_row else 0
            if not col.nullable and null_count > 0:
                violations.append(
                    Violation(
                        severity="ERROR",
                        rule="not_null",
                        column=col.name,
                        message=(
                            f"Column '{col.name}' is non-nullable "
                            f"but has {null_count} NULL values"
                        ),
                        offending_count=null_count,
                    )
                )
            if col.max_null_ratio is not None and row_count > 0:
                ratio = null_count / row_count
                if ratio > col.max_null_ratio:
                    violations.append(
                        Violation(
                            severity="ERROR",
                            rule="max_null_ratio",
                            column=col.name,
                            message=(
                                f"NULL ratio {ratio:.2%} exceeds limit {col.max_null_ratio:.2%} "
                                f"({null_count}/{row_count})"
                            ),
                            offending_count=null_count,
                        )
                    )

            # Uniqueness
            if col.unique and row_count > 0:
                dup_row = con.execute(
                    f"SELECT COUNT(*) - COUNT(DISTINCT {qcol}) FROM _ds WHERE {qcol} IS NOT NULL"
                ).fetchone()
                dup_count = int(dup_row[0]) if dup_row else 0
                if dup_count > 0:
                    samples = [
                        r[0]
                        for r in con.execute(
                            f"SELECT {qcol} FROM _ds WHERE {qcol} IS NOT NULL "
                            f"GROUP BY {qcol} HAVING COUNT(*) > 1 LIMIT 5"
                        ).fetchall()
                    ]
                    violations.append(
                        Violation(
                            severity="ERROR",
                            rule="unique",
                            column=col.name,
                            message=f"Column '{col.name}' has {dup_count} duplicate values",
                            offending_count=dup_count,
                            sample_values=samples,
                        )
                    )

            # Numeric bounds
            if col.type in {"int", "float"} and (col.min is not None or col.max is not None):
                conds: list[str] = []
                if col.min is not None:
                    conds.append(f"{qcol} < {col.min}")
                if col.max is not None:
                    conds.append(f"{qcol} > {col.max}")
                where_clause = " OR ".join(conds)
                bad_row = con.execute(
                    f"SELECT COUNT(*) FROM _ds WHERE {qcol} IS NOT NULL AND ({where_clause})"
                ).fetchone()
                bad_count = int(bad_row[0]) if bad_row else 0
                if bad_count > 0:
                    samples = [
                        r[0]
                        for r in con.execute(
                            f"SELECT DISTINCT {qcol} FROM _ds "
                            f"WHERE {qcol} IS NOT NULL AND ({where_clause}) LIMIT 5"
                        ).fetchall()
                    ]
                    violations.append(
                        Violation(
                            severity="ERROR",
                            rule="range",
                            column=col.name,
                            message=(
                                f"{bad_count} values outside allowed range "
                                f"[{col.min}, {col.max}]"
                            ),
                            offending_count=bad_count,
                            sample_values=samples,
                        )
                    )

            # Enum / allowed values
            if col.allowed_values is not None:
                placeholders = ", ".join(["?"] * len(col.allowed_values))
                bad_row = con.execute(
                    f"SELECT COUNT(*) FROM _ds WHERE {qcol} IS NOT NULL "
                    f"AND {qcol} NOT IN ({placeholders})",
                    col.allowed_values,
                ).fetchone()
                bad_count = int(bad_row[0]) if bad_row else 0
                if bad_count > 0:
                    samples = [
                        r[0]
                        for r in con.execute(
                            f"SELECT DISTINCT {qcol} FROM _ds WHERE {qcol} IS NOT NULL "
                            f"AND {qcol} NOT IN ({placeholders}) LIMIT 5",
                            col.allowed_values,
                        ).fetchall()
                    ]
                    violations.append(
                        Violation(
                            severity="ERROR",
                            rule="allowed_values",
                            column=col.name,
                            message=(
                                f"{bad_count} values not in allowed set {col.allowed_values}"
                            ),
                            offending_count=bad_count,
                            sample_values=samples,
                        )
                    )

            # Regex pattern (strings)
            if col.pattern is not None and col.type == "string":
                bad_row = con.execute(
                    f"SELECT COUNT(*) FROM _ds WHERE {qcol} IS NOT NULL "
                    f"AND NOT regexp_full_match(CAST({qcol} AS VARCHAR), ?)",
                    [col.pattern],
                ).fetchone()
                bad_count = int(bad_row[0]) if bad_row else 0
                if bad_count > 0:
                    samples = [
                        r[0]
                        for r in con.execute(
                            f"SELECT DISTINCT {qcol} FROM _ds WHERE {qcol} IS NOT NULL "
                            f"AND NOT regexp_full_match(CAST({qcol} AS VARCHAR), ?) LIMIT 5",
                            [col.pattern],
                        ).fetchall()
                    ]
                    violations.append(
                        Violation(
                            severity="ERROR",
                            rule="pattern",
                            column=col.name,
                            message=f"{bad_count} values failed regex '{col.pattern}'",
                            offending_count=bad_count,
                            sample_values=samples,
                        )
                    )
    finally:
        con.close()

    duration_ms = round((time.perf_counter() - started) * 1000, 2)
    return ValidationReport(
        contract_name=contract.name,
        contract_version=contract.version,
        dataset_path=str(path),
        row_count=row_count,
        checked_columns=len(contract.columns),
        duration_ms=duration_ms,
        violations=violations,
    )


def diff_contracts(old: DataContract, new: DataContract) -> list[ContractDiffItem]:
    """Compare two contract versions and classify schema evolution changes."""
    items: list[ContractDiffItem] = []
    old_map = {c.name: c for c in old.columns}
    new_map = {c.name: c for c in new.columns}

    for name in old_map:
        if name not in new_map:
            items.append(
                ContractDiffItem(
                    severity="BREAKING",
                    column=name,
                    change="Column removed from contract",
                )
            )

    for name, new_col in new_map.items():
        if name not in old_map:
            sev: Literal["BREAKING", "NON_BREAKING"] = (
                "NON_BREAKING" if new_col.nullable else "BREAKING"
            )
            items.append(
                ContractDiffItem(
                    severity=sev,
                    column=name,
                    change=(
                        f"New {'nullable' if new_col.nullable else 'non-nullable'} "
                        f"column added ({new_col.type})"
                    ),
                )
            )
            continue

        old_col = old_map[name]
        if old_col.type != new_col.type:
            sev = "NON_BREAKING" if _types_compatible(new_col.type, old_col.type) else "BREAKING"
            items.append(
                ContractDiffItem(
                    severity=sev,
                    column=name,
                    change=f"Type changed: {old_col.type} -> {new_col.type}",
                )
            )
        if not old_col.nullable and new_col.nullable:
            items.append(
                ContractDiffItem(
                    severity="BREAKING",
                    column=name,
                    change=(
                        "Column relaxed from non-nullable to nullable "
                        "(breaks downstream NOT NULL consumers)"
                    ),
                )
            )
        elif old_col.nullable and not new_col.nullable:
            items.append(
                ContractDiffItem(
                    severity="NON_BREAKING",
                    column=name,
                    change="Column tightened from nullable to non-nullable",
                )
            )
        if old_col.allowed_values is not None and new_col.allowed_values is not None:
            removed_vals = [v for v in old_col.allowed_values if v not in new_col.allowed_values]
            added_vals = [v for v in new_col.allowed_values if v not in old_col.allowed_values]
            if removed_vals:
                items.append(
                    ContractDiffItem(
                        severity="BREAKING",
                        column=name,
                        change=f"Allowed enum values removed: {removed_vals}",
                    )
                )
            if added_vals:
                items.append(
                    ContractDiffItem(
                        severity="NON_BREAKING",
                        column=name,
                        change=f"Allowed enum values added: {added_vals}",
                    )
                )

    return items


def infer_contract(dataset_path: str | Path, name: str | None = None) -> DataContract:
    """Infer a starter YAML DataContract from an existing dataset."""
    path = Path(dataset_path)
    con = duckdb.connect(database=":memory:")
    try:
        _load_dataset_view(con, path)
        row_count = int(con.execute("SELECT COUNT(*) FROM _ds").fetchone()[0])
        desc_rows = con.execute("DESCRIBE _ds").fetchall()
        cols: list[ColumnSpec] = []
        for col_name, raw_type, *_ in desc_rows:
            logical = _duckdb_type_to_logical(str(raw_type))
            qcol = _quote_ident(str(col_name))
            null_row = con.execute(f"SELECT COUNT(*) FROM _ds WHERE {qcol} IS NULL").fetchone()
            null_count = int(null_row[0]) if null_row else 0
            col_min: float | None = None
            col_max: float | None = None
            if logical in {"int", "float"} and row_count > 0:
                mm = con.execute(f"SELECT MIN({qcol}), MAX({qcol}) FROM _ds").fetchone()
                if mm and mm[0] is not None and mm[1] is not None:
                    col_min = float(mm[0])
                    col_max = float(mm[1])
            cols.append(
                ColumnSpec(
                    name=str(col_name),
                    type=logical,
                    nullable=null_count > 0,
                    min=col_min,
                    max=col_max,
                )
            )
    finally:
        con.close()

    return DataContract(
        name=name or path.stem,
        version="1.0.0",
        description=f"Auto-inferred starter contract from {path.name}",
        columns=cols,
    )


def _sql_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    escaped = str(value).replace("'", "''")
    return f"'{escaped}'"


def split_dataset(contract: DataContract, dataset_path: str | Path) -> SplitResult:
    """Split dataset rows into valid and DLQ partitions in a single vectorized DuckDB scan.

    Uses SQL predicate pushdown and window functions (for uniqueness) so even high-chaos
    batches isolate every offending record in O(1) scan rather than O(k log N) retries.
    """
    started = time.perf_counter()
    path = Path(dataset_path)
    con = duckdb.connect(database=":memory:")

    try:
        _load_dataset_view(con, path)
        desc_rows = con.execute("DESCRIBE _ds").fetchall()
        actual_schema: dict[str, tuple[str, LogicalType]] = {
            str(r[0]): (str(r[1]), _duckdb_type_to_logical(str(r[1]))) for r in desc_rows
        }
        col_names = [str(r[0]) for r in desc_rows]

        # Schema-level breaking drift rejects the batch atomically
        schema_errors: list[str] = []
        for col in contract.columns:
            if col.name not in actual_schema:
                schema_errors.append(f"missing_column:{col.name}")
            elif not _types_compatible(col.type, actual_schema[col.name][1]):
                schema_errors.append(
                    f"type_mismatch:{col.name}:"
                    f"expected={col.type},actual={actual_schema[col.name][1]}"
                )

        if schema_errors:
            raw_rows = con.execute("SELECT * FROM _ds").fetchall()
            dlq_all = [
                {
                    "raw_payload": dict(zip(col_names, r, strict=True)),
                    "dlq_reason": list(schema_errors),
                }
                for r in raw_rows
            ]
            return SplitResult(
                valid_rows=[],
                dlq_rows=dlq_all,
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
                duckdb_scans=1,
            )

        # Build single-pass SQL violation array expression per row
        rule_exprs: list[str] = []
        for col in contract.columns:
            qcol = _quote_ident(col.name)
            if not col.nullable:
                rule_exprs.append(
                    f"CASE WHEN {qcol} IS NULL THEN 'not_null:{col.name}' ELSE NULL END"
                )
            if col.unique:
                rule_exprs.append(
                    f"CASE WHEN {qcol} IS NOT NULL AND "
                    f"COUNT(*) OVER (PARTITION BY {qcol}) > 1 "
                    f"THEN 'unique:{col.name}' ELSE NULL END"
                )
            if col.type in {"int", "float"} and (col.min is not None or col.max is not None):
                bounds: list[str] = []
                if col.min is not None:
                    bounds.append(f"{qcol} < {col.min}")
                if col.max is not None:
                    bounds.append(f"{qcol} > {col.max}")
                cond = " OR ".join(bounds)
                rule_exprs.append(
                    f"CASE WHEN {qcol} IS NOT NULL AND ({cond}) "
                    f"THEN 'range:{col.name}' ELSE NULL END"
                )
            if col.allowed_values is not None:
                in_list = ", ".join(_sql_literal(v) for v in col.allowed_values)
                rule_exprs.append(
                    f"CASE WHEN {qcol} IS NOT NULL AND {qcol} NOT IN ({in_list}) "
                    f"THEN 'allowed_values:{col.name}' ELSE NULL END"
                )
            if col.pattern is not None and col.type == "string":
                lit_pat = _sql_literal(col.pattern)
                rule_exprs.append(
                    f"CASE WHEN {qcol} IS NOT NULL AND "
                    f"NOT regexp_full_match(CAST({qcol} AS VARCHAR), {lit_pat}) "
                    f"THEN 'pattern:{col.name}' ELSE NULL END"
                )

        select_cols = ", ".join(_quote_ident(c) for c in col_names)
        if rule_exprs:
            arr_sql = f"list_filter([{', '.join(rule_exprs)}], lambda x: x IS NOT NULL)"
        else:
            arr_sql = "CAST([] AS VARCHAR[])"

        rows = con.execute(f"SELECT {select_cols}, {arr_sql} AS __violations FROM _ds").fetchall()

        valid_rows: list[dict[str, Any]] = []
        dlq_rows: list[dict[str, Any]] = []
        for row in rows:
            payload = dict(zip(col_names, row[:-1], strict=True))
            reasons = list(row[-1] or [])
            if not reasons:
                valid_rows.append(payload)
            else:
                dlq_rows.append({"raw_payload": payload, "dlq_reason": reasons})
    finally:
        con.close()

    return SplitResult(
        valid_rows=valid_rows,
        dlq_rows=dlq_rows,
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
        duckdb_scans=1,
    )
