"""Runtime settings and JSON configuration loader for lab_reagent_synonym."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ReagentRuntimeSettings:
    """Immutable runtime settings resolved from configs and environment variables."""

    http_host: str
    http_port: int
    data_dir: Path
    db_path: Path
    config_dir: Path
    sample_data_dir: Path
    lexicon_policy: dict[str, Any] = field(default_factory=dict)
    calibration_rules: dict[str, Any] = field(default_factory=dict)

    def policy_digest(self) -> str:
        """Compute deterministic SHA-256 digest of active policy configuration."""
        payload = json.dumps(self.lexicon_policy, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def calibration_digest(self) -> str:
        """Compute deterministic SHA-256 digest of calibration and fusion rules."""
        payload = json.dumps(self.calibration_rules, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def combined_config_digest(self) -> str:
        """Combined fingerprint used for cache invalidation across downstream stages."""
        raw = f"{self.policy_digest()}:{self.calibration_digest()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Required configuration file missing: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Configuration root must be a JSON object: {path}")
    return data


def load_runtime_settings(
    config_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> ReagentRuntimeSettings:
    """Load runtime configuration with environment and explicit parameter overrides."""
    project_root = _default_project_root()
    resolved_config = Path(
        config_dir or os.environ.get("REAGENT_CONFIG_DIR") or (project_root / "configs")
    ).resolve()
    resolved_data = Path(
        data_dir or os.environ.get("REAGENT_DATA_DIR") or (project_root / "data")
    ).resolve()
    resolved_db = Path(
        db_path or os.environ.get("REAGENT_DB_PATH") or (resolved_data / "reagent_synonym.sqlite")
    ).resolve()
    resolved_sample = (project_root / "sample_data").resolve()

    http_host = os.environ.get("REAGENT_HTTP_HOST", "0.0.0.0")
    http_port = int(os.environ.get("REAGENT_HTTP_PORT", "18322"))

    lexicon_policy = _read_json_file(resolved_config / "lexicon_policy.json")
    calibration_rules = _read_json_file(resolved_config / "calibration_rules.json")

    return ReagentRuntimeSettings(
        http_host=http_host,
        http_port=http_port,
        data_dir=resolved_data,
        db_path=resolved_db,
        config_dir=resolved_config,
        sample_data_dir=resolved_sample,
        lexicon_policy=lexicon_policy,
        calibration_rules=calibration_rules,
    )
