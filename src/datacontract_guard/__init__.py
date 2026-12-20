"""datacontract-guard: Lightweight Data Contract & Schema Drift Gate for CI/CD."""

from datacontract_guard.contract import ColumnSpec, DataContract, load_contract
from datacontract_guard.validator import (
    ContractDiffItem,
    SplitResult,
    ValidationReport,
    Violation,
    diff_contracts,
    infer_contract,
    split_dataset,
    validate_dataset,
)

__all__ = [
    "ColumnSpec",
    "ContractDiffItem",
    "DataContract",
    "SplitResult",
    "ValidationReport",
    "Violation",
    "diff_contracts",
    "infer_contract",
    "load_contract",
    "split_dataset",
    "validate_dataset",
]

__version__ = "0.2.0"
