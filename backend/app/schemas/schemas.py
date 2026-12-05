"""Pydantic v2 Schemas and Contracts for Sortify API."""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from backend.app.services.photo_quality import RetakeReason

# Canonical 5 waste categories and corresponding color associations
ALLOWED_CATEGORIES: set[str] = {"compost", "glass", "landfill", "paper", "plastic"}

BIN_COLORS: dict[str, str] = {
    "compost": "Green",
    "glass": "Teal",
    "landfill": "Gray",
    "paper": "Brown",
    "plastic": "Blue",
}


class ClassificationAlternative(BaseModel):
    """Secondary classification prediction candidate."""

    category: str
    confidence: float = Field(..., ge=0.0, le=1.0)

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise TypeError("Category must be a string")
        normalized = value.strip().lower()
        if normalized not in ALLOWED_CATEGORIES:
            raise ValueError(
                f"Invalid category '{value}'. Must be one of {sorted(ALLOWED_CATEGORIES)}"
            )
        return normalized

    @field_validator("confidence")
    @classmethod
    def validate_confidence(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"Confidence must be between 0.0 and 1.0, got {value}")
        return round(float(value), 4)


class DisposalTip(BaseModel):
    """Specific disposal instructions for a waste item."""

    action: str
    bin_type: str
    notes: str | None = None


class ClassifyRetake(BaseModel):
    """Capture quality prevented a classification."""

    outcome: Literal["retake"]
    reason: RetakeReason


class ClassifyResponse(BaseModel):
    """API response model for item classification."""

    item_name: str
    category: str
    confidence: float = Field(..., ge=0.0, le=1.0)
    outcome: Literal["accepted", "uncertain"] = "accepted"
    disposal_tip: str = ""
    bin_color: str = ""
    bin: str | None = None
    disposal_tips: DisposalTip | None = None
    alternatives: list[ClassificationAlternative] = Field(default_factory=list)
    location: str = "berkeley"

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise TypeError("Category must be a string")
        normalized = value.strip().lower()
        if normalized not in ALLOWED_CATEGORIES:
            raise ValueError(
                f"Invalid category '{value}'. Must be one of {sorted(ALLOWED_CATEGORIES)}"
            )
        return normalized

    @field_validator("confidence")
    @classmethod
    def validate_confidence(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"Confidence must be between 0.0 and 1.0, got {value}")
        return round(float(value), 4)

    @model_validator(mode="after")
    def populate_defaults_and_helpers(self) -> "ClassifyResponse":
        category_norm = self.category.lower()
        canonical_color = BIN_COLORS.get(category_norm, "Green")

        if not self.bin_color:
            self.bin_color = canonical_color

        if not self.disposal_tip:
            self.disposal_tip = f"Place in the {self.bin_color} bin."

        if not self.bin:
            self.bin = f"{self.bin_color} {self.category.capitalize()} Bin"

        if self.disposal_tips is None:
            self.disposal_tips = DisposalTip(
                action=self.disposal_tip,
                bin_type=self.bin_color.lower(),
                notes=f"Accepted under {self.location} municipal recycling guidelines.",
            )

        return self


class RuleResponse(BaseModel):
    """API response model for city-specific disposal rules."""

    city: str
    rules: dict[str, str]
    source_url: str

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise TypeError("City must be a string")
        if not value.strip():
            raise ValueError("City must be a non-empty string")
        return value.strip().lower()


class ScanRecord(BaseModel):
    """User scan history record model."""

    scan_id: str
    user_id: str
    timestamp: str
    category: str
    item_name: str
    confidence: float = Field(..., ge=0.0, le=1.0)
    location: str | None = "berkeley"
    bin_color: str | None = None

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise TypeError("Category must be a string")
        normalized = value.strip().lower()
        if normalized not in ALLOWED_CATEGORIES:
            raise ValueError(
                f"Invalid category '{value}'. Must be one of {sorted(ALLOWED_CATEGORIES)}"
            )
        return normalized

    @field_validator("confidence")
    @classmethod
    def validate_confidence(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"Confidence must be between 0.0 and 1.0, got {value}")
        return round(float(value), 4)

    @model_validator(mode="after")
    def set_default_bin_color(self) -> "ScanRecord":
        if not self.bin_color:
            self.bin_color = BIN_COLORS.get(self.category.lower(), "Green")
        return self


class GuestScanRecord(ScanRecord):
    """History contract for a guest device UUID; identifiers are safe document IDs."""

    scan_id: UUID = Field(default_factory=uuid4)
    user_id: UUID
    timestamp: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    item_name: str = Field(min_length=1, max_length=200)
    bin: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, value: Any) -> str:
        if (
            not isinstance(value, str)
            or value.strip().lower() not in ALLOWED_CATEGORIES
        ):
            raise ValueError("Category must be one of the canonical five bins")
        return value.strip().lower()

    @field_validator("timestamp")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def populate_bin(self) -> "GuestScanRecord":
        if not self.bin:
            self.bin = f"{self.bin_color} {self.category.capitalize()} Bin"
        return self


class HistoryPage(BaseModel):
    scans: list[GuestScanRecord]
    limit: int
    next_cursor: str | None


class SavedGuestScan(BaseModel):
    status: str = "created"
    scan_id: UUID
    scan: GuestScanRecord


def _normalize_category_value(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("Category must be a string")
    normalized = value.strip().lower()
    if normalized not in ALLOWED_CATEGORIES:
        raise ValueError(
            f"Invalid category '{value}'. Must be one of {sorted(ALLOWED_CATEGORIES)}"
        )
    return normalized


class ScanFeedbackRequest(BaseModel):
    """Metadata-only user correction for an inaccurate or uncertain scan."""

    scan_id: UUID | None = None
    predicted_category: str
    corrected_category: str
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    location: str = Field(default="berkeley", min_length=1, max_length=64)
    model_version: str | None = Field(default=None, max_length=64)
    comment: str | None = Field(default=None, max_length=200)

    @field_validator("predicted_category", "corrected_category", mode="before")
    @classmethod
    def validate_categories(cls, value: Any) -> str:
        return _normalize_category_value(value)

    @field_validator("location")
    @classmethod
    def normalize_location(cls, value: str) -> str:
        cleaned = value.strip().lower().replace("_", "-").replace(" ", "-")
        if not cleaned:
            raise ValueError("Location must be a non-empty string")
        return cleaned


class ScanFeedbackResponse(BaseModel):
    status: Literal["recorded"] = "recorded"
    feedback_id: UUID
    timestamp: AwareDatetime
    predicted_category: str
    corrected_category: str
