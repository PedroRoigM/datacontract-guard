# datacontract-guard

> **Lightweight Data Contract & Schema Drift Gate for CI/CD pipelines** — validate Parquet, CSV, and JSON/NDJSON datasets against versioned YAML contracts in milliseconds using DuckDB, and block breaking schema changes before they reach production.

[![CI](https://img.shields.io/github/actions/workflow/status/PedroRoigM/datacontract-guard/ci.yml?label=CI)](https://github.com/PedroRoigM/datacontract-guard/actions)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-0F766E.svg)](./LICENSE)

[Architecture](#architecture) · [Quickstart](#quickstart) · [Why DuckDB + YAML?](#technical-decisions) · [CI/CD Integration](#github-actions-gate)

---

## Why This Exists

Data pipelines rarely break because of complex SQL — they break silently when an upstream producer drops a column, changes a float to a string, sends negative telemetry values, or breaks enum constraints.

`datacontract-guard` brings **software-engineering CI gates** to data teams:
- Validates **Parquet, CSV, JSON, and NDJSON** against declarative YAML Data Contracts (ODCS-inspired).
- Detects **missing columns, unexpected columns (schema drift), type mismatches, NULL / null-ratio SLA breaches, duplicate keys, numeric range violations, enum drift, regex mismatches, and row-count SLAs**.
- Classifies **BREAKING vs. NON_BREAKING** contract evolution via `datacontract-guard diff`.
- Emits **Rich terminal tables**, **GitHub PR Markdown comments**, or **strict JSON**, returning non-zero exit codes (`1`) on breaking violations.

---

## Architecture

```mermaid
flowchart LR
    YAML["YAML Data Contract<br/>(Pydantic v2 Schema)"] --> VAL["Validation Engine<br/>(In-Memory DuckDB SQL)"]
    DATA["Dataset<br/>(Parquet / CSV / JSON / NDJSON)"] --> VAL
    VAL --> REP["Reporters<br/>(Rich Table · PR Markdown · JSON)"]
    REP -- "Exit 0 (Pass)" --> PIPE["Downstream Pipeline / Merge"]
    REP -- "Exit 1 (Breaking Drift)" --> GATE["CI/CD Gate Blocked / DLQ"]
```

---

## Quickstart

```bash
git clone https://github.com/PedroRoigM/datacontract-guard.git
cd datacontract-guard
uv sync --extra dev

# 1. Validate a clean F1 telemetry batch (exits 0)
uv run datacontract-guard check examples/f1_telemetry_contract.yaml examples/telemetry_valid.jsonl

# 2. Catch schema drift, duplicates, nulls, and out-of-range physics (exits 1)
uv run datacontract-guard check examples/f1_telemetry_contract.yaml examples/telemetry_drifted.jsonl --format markdown

# 3. Auto-infer a starter contract from any existing Parquet/CSV/JSON file
uv run datacontract-guard init examples/telemetry_valid.jsonl --out starter_contract.yaml

# 4. Classify breaking vs. non-breaking schema evolution between two contract versions
uv run datacontract-guard diff old_contract.yaml new_contract.yaml

# 5. Split valid vs. DLQ records in a single O(1) DuckDB SQL predicate-pushdown pass
uv run datacontract-guard split examples/f1_telemetry_contract.yaml examples/telemetry_drifted.jsonl --valid-out valid.jsonl --dlq-out dlq.jsonl
```

---

## Technical Decisions

- **Why DuckDB instead of Pandas?** DuckDB evaluates schema, uniqueness, range, enum, and regex assertions directly over Parquet/CSV/JSON using vectorized C++ SQL execution without loading the entire file into Python objects, keeping memory overhead low and runtime in milliseconds.
- **Why Pydantic v2 for contract loading?** Catching malformed contracts (`min > max`, duplicate column declarations, invalid logical types) fails fast with exit code `2` (distinguishable in CI from dataset quality failures, which return exit code `1`).
- **Why lossless numeric widening (`int -> float`)?** Real-world JSON/CSV telemetry feeds often emit `0` instead of `0.0`; treating `int` as compatible with `float` avoids false-positive alerts while blocking genuine breaking drift (`string -> float`).

---

## GitHub Actions Gate

Drop directly into any data repository to block PRs introducing schema drift:

```yaml
- name: Enforce Data Contract
  run: |
    uvx datacontract-guard check contracts/events.yaml data/sample.parquet --format markdown
```

---

## Testing

```bash
uv run ruff check src tests
uv run pytest --cov=datacontract_guard --cov-report=term-missing
```

---

## License

Released under the [MIT License](./LICENSE).
