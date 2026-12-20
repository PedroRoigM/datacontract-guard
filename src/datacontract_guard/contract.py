"""Pydantic models and YAML loader for Data Contract definitions."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

LogicalType = Literal["string", "int", "float", "bool", "timestamp", "date"]


class ColumnSpec(BaseModel):
    """Schema and quality rules for a single dataset column."""

    name: str = Field(..., min_length=1)
    type: LogicalType
    nullable: bool = True
    unique: bool = False
    min: float | None = None
    max: float | None = None
    allowed_values: list[Any] | None = None
    pattern: str | None = None
    max_null_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    description: str | None = None

    @model_validator(mode="after")
    def _check_bounds(self) -> ColumnSpec:
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(
                f"Column '{self.name}': min ({self.min}) cannot exceed max ({self.max})"
            )
        return self


class QualitySLA(BaseModel):
    """Dataset-level row count SLAs."""

    min_rows: int | None = Field(default=None, ge=0)
    max_rows: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check_row_bounds(self) -> QualitySLA:
        if (
            self.min_rows is not None
            and self.max_rows is not None
            and self.min_rows > self.max_rows
        ):
            raise ValueError("quality.min_rows cannot exceed quality.max_rows")
        return self


class DataContract(BaseModel):
    """Top-level Data Contract model (ODCS-inspired YAML structure)."""

    name: str = Field(..., min_length=1)
    version: str = Field(default="1.0.0")
    owner: str | None = None
    description: str | None = None
    strict_schema: bool = Field(
        default=True,
        description="If true, unexpected columns in the dataset trigger a warning or error.",
    )
    quality: QualitySLA = Field(default_factory=QualitySLA)
    columns: list[ColumnSpec] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _unique_column_names(self) -> DataContract:
        seen: set[str] = set()
        for col in self.columns:
            if col.name in seen:
                raise ValueError(f"Duplicate column definition in contract: '{col.name}'")
            seen.add(col.name)
        return self


def load_contract(path: str | Path) -> DataContract:
    """Load and validate a YAML data contract from disk."""
    contract_path = Path(path)
    if not contract_path.exists():
        raise FileNotFoundError(f"Contract file not found: {contract_path}")
    raw = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Contract YAML must be a mapping at top level: {contract_path}")
    return DataContract.model_validate(raw)
