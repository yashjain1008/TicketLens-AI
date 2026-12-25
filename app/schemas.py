"""
Data Contracts & Gemini Structured Output Schemas
=================================================
Library: `pydantic` (v2)
Key AI Engineering Concept — Structured Outputs:
  LLMs naturally generate free-form text, which breaks downstream APIs/databases.
  By passing `TriageAnalysis` directly into Gemini's `response_schema`, the model
  uses constrained decoding to guarantee valid JSON matching our exact types,
  Enums, and field names.

  TIP: Gemini reads every `Field(description=...)` inside `response_schema`.
  Clear field descriptions act as micro-prompts that boost extraction accuracy!
"""

from enum import Enum
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CustomerTier(str, Enum):
    FREE = "free"
    STANDARD = "standard"
    ENTERPRISE = "enterprise"


class TicketCategory(str, Enum):
    BILLING = "billing"
    TECHNICAL_BUG = "technical_bug"
    ACCOUNT_SECURITY = "account_security"
    FEATURE_REQUEST = "feature_request"
    GENERAL_INQUIRY = "general_inquiry"


class TicketPriority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Sentiment(str, Enum):
    POSITIVE = "positive"
    NEUTRAL = "neutral"
    FRUSTRATED = "frustrated"
    ANGRY = "angry"


# Strips non-printable ASCII control characters while preserving tabs & newlines
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class TriageRequest(BaseModel):
    """Validated input contract accepted by `/v1/triage` and `/v1/triage/stream`."""

    model_config = ConfigDict(extra="forbid")  # Reject unexpected fields (strict API contract)

    ticket_text: str = Field(
        ...,
        min_length=10,
        max_length=8000,
        description="Raw customer support message to classify and analyze.",
        examples=["I was charged twice on invoice #INV-9921 after upgrading to Pro."],
    )
    customer_tier: CustomerTier = Field(
        default=CustomerTier.STANDARD,
        description="Account tier helps the model calibrate urgency and escalation.",
    )

    @field_validator("ticket_text")
    @classmethod
    def sanitize_ticket_text(cls, value: str) -> str:
        # Remove null bytes & hidden control characters that can confuse tokenizers
        cleaned = _CONTROL_CHARS_RE.sub("", value).strip()
        if len(cleaned) < 10:
            raise ValueError("ticket_text must contain at least 10 printable characters.")
        return cleaned


class TriageAnalysis(BaseModel):
    """
    Exact JSON schema enforced on Gemini via `response_schema`.
    Keep schemas flat and explicit for highest model adherence and lowest latency.
    """

    category: TicketCategory = Field(
        ...,
        description="Best-fitting support category for the ticket.",
    )
    priority: TicketPriority = Field(
        ...,
        description=(
            "Urgency level: critical for security breaches, data loss, or enterprise outages; "
            "high for billing errors or broken core features; medium/low otherwise."
        ),
    )
    sentiment: Sentiment = Field(
        ...,
        description="Customer's emotional tone inferred from the message.",
    )
    summary: str = Field(
        ...,
        min_length=5,
        max_length=300,
        description="One-sentence objective summary of the customer's issue.",
    )
    key_entities: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="Extracted identifiers such as error codes, invoice IDs, or feature names.",
    )
    suggested_reply: str = Field(
        ...,
        min_length=10,
        max_length=1200,
        description=(
            "Polite, empathetic, actionable first-response draft. Never fabricate refund "
            "approvals, policy promises, or account details not present in the ticket."
        ),
    )
    requires_human_escalation: bool = Field(
        ...,
        description=(
            "True if the ticket involves security/fraud, legal threats, angry enterprise "
            "customers, billing refunds, or ambiguous/missing context."
        ),
    )
    confidence_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Model's self-assessed classification confidence from 0.0 to 1.0.",
    )


class TelemetryMetrics(BaseModel):
    """
    Production AI Telemetry (Cost + Latency Tracking).
    Important Gemini nuance: `thinking_tokens` (reasoning tokens) are additive to
    `output_tokens` for billing, not a subset of them.
    """

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    thinking_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    latency_ms: float = Field(..., ge=0.0)


class TriageResponse(BaseModel):
    """Final envelope returned by `POST /v1/triage`."""

    request_id: str
    prompt_version: str
    model: str
    analysis: TriageAnalysis
    telemetry: TelemetryMetrics


class ErrorResponse(BaseModel):
    """Standardized error format returned across all 4xx/5xx responses."""

    error_code: str
    message: str
    request_id: str