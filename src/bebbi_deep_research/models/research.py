"""Request models of the chat-turn and job endpoints."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from bebbi_deep_research.models.own_sources import MAX_TEXT, OwnSourcesRequest


class RunWhen(StrEnum):
    """When a job may start: at once (daytime rule applies) or in the night window."""

    NOW = "now"
    NIGHT = "night"


class PrivacyFinding(BaseModel):
    """What the pre-check found in an uploaded file (shown to the user on the card)."""

    model_config = ConfigDict(extra="forbid")

    file: str = Field(max_length=500)
    label: str = Field(max_length=100)
    text: str = Field(max_length=500)


class PrivacyKnowledge(BaseModel):
    """A knowledge base and its governance declaration as the pipe read it."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=500)
    # declared / undeclared / unknown (governance tables missing: the pipe's GOVERNANCE_OFF valve decided)
    declaration: Literal["declared", "undeclared", "unknown"]
    personal_data: bool | None = None
    used: bool = True  # False: refused (not declared), not passed to the research


class PrivacyRequest(BaseModel):
    """The personal-data decision of the daytime card, stored with the draft and the job and logged (audit).

    Who: the draft's and job's user_id. `own_only` makes the research use only the own sources (no web search, no
    MCP call), whatever the preset says.
    """

    model_config = ConfigDict(extra="forbid")

    # the card answer on the uploaded files: none (no personal data), pseudonymized (Anony-Mate), personal
    # (contains personal data / not pseudonymised), unasked (no files, or no card possible)
    answer: Literal["none", "pseudonymized", "personal", "unasked"] = "unasked"
    files: list[str] = Field(default_factory=list, max_length=50)  # names of the files the answer covers
    precheck: Literal["clean", "found", "unavailable", "skipped"] = "skipped"
    findings: list[PrivacyFinding] = Field(default_factory=list, max_length=200)
    continue_with_web: bool | None = None  # after findings: the user's choice (None: not asked)
    knowledge: list[PrivacyKnowledge] = Field(default_factory=list, max_length=50)
    own_only: bool = False
    reason: str = Field("", max_length=1000)  # why own_only (German, for the plan card and the log)
    at: float | None = None  # when the user answered (epoch seconds)


class PrecheckFile(BaseModel):
    """An uploaded file's text for the pre-check (the text the model would see)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=500)
    text: str = Field("", max_length=MAX_TEXT)


class PrecheckRequest(BaseModel):
    """Uploaded files to check for personal data once, before the job is queued."""

    model_config = ConfigDict(extra="forbid")

    files: list[PrecheckFile] = Field(default_factory=list, max_length=50)
    user_id: str | None = Field(None, max_length=200)


class ClarifyRequest(BaseModel):
    """A research task for which clarifying questions are wanted."""

    model_config = ConfigDict(extra="forbid")  # an unknown field is a contract mismatch, not something to ignore

    task: str = Field(max_length=20_000)
    preset: str = Field("verwaltung_web", max_length=300)  # a preset of the file or a mixed one (mix:...)
    depth: str = Field("standard", max_length=100)
    user_id: str | None = Field(None, max_length=200)
    own_sources: OwnSourcesRequest | None = None
    # One Deep Research model: the answer also suggests the preset ("preset", or None), which the user confirms.
    suggest_preset: bool = False
    privacy: PrivacyRequest | None = None  # plans: the personal-data decision (own_only: plan without web search)


class CreatePlanRequest(ClarifyRequest):
    """A research task to plan; `user_id` becomes the owner of the draft (checked on edit and submit)."""


class EditPlanRequest(BaseModel):
    """A change to a draft plan, in the user's words."""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(max_length=10_000)
    user_id: str | None = Field(None, max_length=200)


class SubmitJobRequest(BaseModel):
    """Start the research of an approved draft and deliver the report into a chat message."""

    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(max_length=100)
    user_id: str = Field(max_length=200)
    chat_id: str | None = Field(None, max_length=200)
    message_id: str | None = Field(None, max_length=200)
    when: RunWhen = RunWhen.NIGHT
    own_sources: OwnSourcesRequest | None = None
    privacy: PrivacyRequest | None = None  # the personal-data decision; own_only is kept from the draft too


class SelectionRequest(BaseModel):
    """What the user picked in the Deep Research card: sources (step 1) and report style (step 2)."""

    model_config = ConfigDict(extra="forbid")

    web: bool = True
    mcp: list[str] = Field(default_factory=list, max_length=20)  # MCP servers of `choices.sources`
    own: str = Field("prefer", pattern="^(prefer|only|off)$")  # the user's files and knowledge bases
    style: str = Field(max_length=100)
    own_attached: bool = True  # the chat has files or knowledge bases (else the line does not mention them)
