"""M6: Scale-invariant RRF/quantile fusion, temperature calibration, and OOD rejection."""

from .contracts import (
    CalibratedReagentRank,
    CalibrationConfig,
    CalibrationOutcome,
)
from .service import (
    GradeCalibratorService,
    compute_expected_calibration_error,
    fit_temperature_scalar,
)

__all__ = [
    "CalibratedReagentRank",
    "CalibrationConfig",
    "CalibrationOutcome",
    "GradeCalibratorService",
    "compute_expected_calibration_error",
    "fit_temperature_scalar",
]
