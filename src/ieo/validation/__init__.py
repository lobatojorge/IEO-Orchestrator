"""Validación / contrato de datos para radiales (perfil + serie mensual) y genérico."""

from .generic_series_contract import (
    GenericContractThresholds,
    run_generic_contract,
)
from .radial_contract import (
    Violation,
    ViolationSeverity,
    format_violations_markdown,
    infer_variable_kind,
    validate_canonical_ctd_polars,
    validate_monthly_radial_series,
    validate_profile_dataframe,
)

__all__ = [
    # Contrato genérico (transferible a otros dominios)
    "GenericContractThresholds",
    # Tipos comunes
    "Violation",
    "ViolationSeverity",
    # Contrato radial (dominio CTD)
    "format_violations_markdown",
    "infer_variable_kind",
    "run_generic_contract",
    "validate_canonical_ctd_polars",
    "validate_monthly_radial_series",
    "validate_profile_dataframe",
]
