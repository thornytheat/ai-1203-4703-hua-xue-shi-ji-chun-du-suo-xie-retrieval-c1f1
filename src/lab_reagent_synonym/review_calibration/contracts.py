"""Data contracts for warehouse review samples and versioned confidence calibration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Warehouse verdict vocabulary. CONFIRMED means the candidate SKU was verified to
# be the bottle actually picked for the requisition; REJECTED means the warehouse
# established the candidate was the wrong SKU.
VERDICT_CONFIRMED = "CONFIRMED"
VERDICT_REJECTED = "REJECTED"
VALID_REVIEW_VERDICTS = {VERDICT_CONFIRMED, VERDICT_REJECTED}

SAMPLE_STATUS_ACTIVE = "ACTIVE"
SAMPLE_STATUS_WITHDRAWN = "WITHDRAWN"

# Scope levels ordered from narrowest to broadest. Adjudication always consumes
# the narrowest level that still has enough remaining samples.
SCOPE_LEVELS = ("sku", "cas", "hazmat_tier", "global")
SCOPE_LEVEL_BORROW_DEPTH = {"sku": 0, "cas": 1, "hazmat_tier": 2, "global": 3}


class ReviewCalibrationError(RuntimeError):
    """Base class for warehouse review and calibration failures."""


class ReviewConflictError(ReviewCalibrationError):
    """Raised when a different verdict collides with an active review for the same candidate."""

    def __init__(self, journal_id: str, sku_code: str, active_verdict: str, new_verdict: str) -> None:
        self.journal_id = journal_id
        self.sku_code = sku_code
        self.active_verdict = active_verdict
        self.new_verdict = new_verdict
        super().__init__(
            f"Conflicting warehouse review for {journal_id}/{sku_code}: "
            f"active={active_verdict}, incoming={new_verdict}; withdraw first"
        )


class ReviewNotFoundError(ReviewCalibrationError):
    """Raised when a withdrawal or lookup references an unknown review id."""

    def __init__(self, review_id: str) -> None:
        self.review_id = review_id
        super().__init__(f"Unknown warehouse review id: {review_id}")


class ConcurrentCalibrationError(ReviewCalibrationError):
    """Raised when a fit snapshot is obsolete because the sample ledger moved."""

    def __init__(self, expected_sample_revision: int, actual_sample_revision: int) -> None:
        self.expected_sample_revision = expected_sample_revision
        self.actual_sample_revision = actual_sample_revision
        super().__init__(
            "Calibration fit snapshot is stale: "
            f"expected sample_revision={expected_sample_revision}, "
            f"actual sample_revision={actual_sample_revision}"
        )


class CalibrationVersionConflictError(ReviewCalibrationError):
    """Raised when another fit published a newer calibration version first."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            "Concurrent calibration publish rejected: "
            f"expected active version={expected_version}, actual={actual_version}"
        )


@dataclass(frozen=True)
class ReviewSubmission:
    """Warehouse verification of one candidate SKU for one journaled requisition query."""

    review_id: str
    journal_id: str
    sku_code: str
    cas_number: str
    hazmat_tier: str
    purity_grade: str
    raw_logit: float
    verdict: str
    reviewer: str
    note: str = ""
    reviewed_at: str = ""


@dataclass(frozen=True)
class ReviewSampleRecord:
    """Persisted review sample with the score snapshot observed when the review was filed."""

    review_id: str
    journal_id: str
    sku_code: str
    cas_number: str
    hazmat_tier: str
    purity_grade: str
    raw_logit: float
    verdict: str
    reviewer: str
    note: str
    status: str
    sample_revision: int
    created_at: str
    withdrawn_at: str = ""
    withdrawn_revision: int = 0
    withdraw_reason: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ReviewSampleRecord":
        return cls(
            review_id=str(raw["review_id"]),
            journal_id=str(raw["journal_id"]),
            sku_code=str(raw["sku_code"]),
            cas_number=str(raw["cas_number"]),
            hazmat_tier=str(raw["hazmat_tier"]),
            purity_grade=str(raw["purity_grade"]),
            raw_logit=float(raw["raw_logit"]),
            verdict=str(raw["verdict"]),
            reviewer=str(raw["reviewer"]),
            note=str(raw.get("note", "")),
            status=str(raw["status"]),
            sample_revision=int(raw["sample_revision"]),
            created_at=str(raw["created_at"]),
            withdrawn_at=str(raw.get("withdrawn_at") or ""),
            withdrawn_revision=int(raw.get("withdrawn_revision") or 0),
            withdraw_reason=str(raw.get("withdraw_reason") or ""),
        )

    @property
    def active(self) -> bool:
        return self.status == SAMPLE_STATUS_ACTIVE

    @property
    def label(self) -> int:
        return 1 if self.verdict == VERDICT_CONFIRMED else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "journal_id": self.journal_id,
            "sku_code": self.sku_code,
            "cas_number": self.cas_number,
            "hazmat_tier": self.hazmat_tier,
            "purity_grade": self.purity_grade,
            "raw_logit": round(self.raw_logit, 6),
            "verdict": self.verdict,
            "reviewer": self.reviewer,
            "note": self.note,
            "status": self.status,
            "sample_revision": self.sample_revision,
            "created_at": self.created_at,
            "withdrawn_at": self.withdrawn_at,
            "withdrawn_revision": self.withdrawn_revision,
            "withdraw_reason": self.withdraw_reason,
        }


@dataclass(frozen=True)
class ReviewRecordResult:
    """Outcome of an idempotent review submission."""

    sample: ReviewSampleRecord
    duplicate: bool

    def to_dict(self) -> dict[str, Any]:
        return {"duplicate": self.duplicate, "sample": self.sample.to_dict()}


@dataclass(frozen=True)
class CalibrationScope:
    """One fitted scope node: a temperature plus the sample composition backing it."""

    level: str
    key: str
    temperature: float
    sample_count: int
    positive_count: int
    negative_count: int
    cas_counts: tuple[tuple[str, int], ...] = field(default_factory=tuple)
    tier_counts: tuple[tuple[str, int], ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CalibrationScope":
        return cls(
            level=str(raw["level"]),
            key=str(raw["key"]),
            temperature=float(raw["temperature"]),
            sample_count=int(raw["sample_count"]),
            positive_count=int(raw["positive_count"]),
            negative_count=int(raw["negative_count"]),
            cas_counts=tuple(
                (str(k), int(v)) for k, v in (raw.get("cas_counts") or {}).items()
            ),
            tier_counts=tuple(
                (str(k), int(v)) for k, v in (raw.get("tier_counts") or {}).items()
            ),
        )

    def domain_share(self, cas_number: str) -> float:
        """Fraction of this scope's samples that belong to the target CAS."""
        if self.sample_count <= 0:
            return 0.0
        for cas, count in self.cas_counts:
            if cas == cas_number:
                return count / self.sample_count
        return 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "key": self.key,
            "temperature": round(self.temperature, 6),
            "sample_count": self.sample_count,
            "positive_count": self.positive_count,
            "negative_count": self.negative_count,
            "cas_counts": {k: v for k, v in self.cas_counts},
            "tier_counts": {k: v for k, v in self.tier_counts},
        }


@dataclass(frozen=True)
class CalibrationVersion:
    """Immutable published calibration snapshot bound to one sample ledger revision."""

    version: int
    sample_revision: int
    sample_count: int
    author: str
    note: str
    created_at: str
    scopes: tuple[CalibrationScope, ...] = field(default_factory=tuple)
    digest: str = ""

    def scope_entry(self, level: str, key: str) -> CalibrationScope | None:
        for entry in self.scopes:
            if entry.level == level and entry.key == key:
                return entry
        return None

    @property
    def scope_levels(self) -> tuple[str, ...]:
        return tuple(sorted({entry.level for entry in self.scopes}))

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CalibrationVersion":
        return cls(
            version=int(raw["version"]),
            sample_revision=int(raw["sample_revision"]),
            sample_count=int(raw["sample_count"]),
            author=str(raw["author"]),
            note=str(raw["note"]),
            created_at=str(raw["created_at"]),
            scopes=tuple(CalibrationScope.from_dict(item) for item in raw.get("scopes", [])),
            digest=str(raw.get("digest", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "sample_revision": self.sample_revision,
            "sample_count": self.sample_count,
            "author": self.author,
            "note": self.note,
            "created_at": self.created_at,
            "digest": self.digest,
            "scopes": [entry.to_dict() for entry in self.scopes],
        }


@dataclass(frozen=True)
class PendingCalibrationFit:
    """Unpublished fit computed from a sample snapshot; safe to discard at any time."""

    base_sample_revision: int
    base_active_version: int
    sample_count: int
    author: str
    note: str
    scopes: tuple[CalibrationScope, ...]


@dataclass(frozen=True)
class ScopeCalibrationDecision:
    """Whether and how a candidate's raw logit can be calibrated by the active version."""

    calibrated: bool
    version: int
    scope_level: str = ""
    scope_key: str = ""
    temperature: float = 1.0
    confidence_cap: float = 1.0
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibrated": self.calibrated,
            "version": self.version,
            "scope_level": self.scope_level,
            "scope_key": self.scope_key,
            "temperature": round(self.temperature, 6),
            "confidence_cap": round(self.confidence_cap, 6),
            "reason_codes": list(self.reason_codes),
        }
