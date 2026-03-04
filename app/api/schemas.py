"""Pydantic request/response models for the Mini App and Admin APIs."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


# ── Auth ────────────────────────────────────────────────────────────────────

class TelegramAuthIn(BaseModel):
    init_data: str = Field(min_length=10, max_length=8192)


class TokenOut(BaseModel):
    token: str
    user_id: int
    display_name: str
    role: str


class AdminLoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


# ── Profile ─────────────────────────────────────────────────────────────────

class ProfileOut(BaseModel):
    display_name: str
    country: str | None
    city: str | None
    timezone: str | None
    languages_spoken: list[str]
    languages_learning: list[str]
    age_range: str | None
    gender: str | None
    gender_preference: str | None
    experience_level: str | None
    interests: list[str]
    skills: list[str]
    goals: list[str]
    availability: dict
    bio: str | None
    preferred_categories: list[str]
    settings: dict
    reputation: int
    badges: list[dict]
    is_premium: bool
    referral_code: str | None


class ProfileUpdateIn(BaseModel):
    display_name: str | None = Field(default=None, min_length=2, max_length=64)
    country: str | None = Field(default=None, max_length=64)
    city: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, max_length=48)
    languages_spoken: list[str] | None = Field(default=None, max_length=8)
    languages_learning: list[str] | None = Field(default=None, max_length=8)
    age_range: str | None = Field(default=None, max_length=16)
    gender: str | None = Field(default=None, max_length=16)
    gender_preference: str | None = Field(default=None, max_length=16)
    experience_level: str | None = Field(default=None, max_length=24)
    interests: list[str] | None = Field(default=None, max_length=15)
    skills: list[str] | None = Field(default=None, max_length=15)
    goals: list[str] | None = Field(default=None, max_length=10)
    availability: dict | None = None
    bio: str | None = Field(default=None, max_length=500)
    preferred_categories: list[str] | None = None
    settings: dict | None = None


# ── Categories ──────────────────────────────────────────────────────────────

class CategoryOut(BaseModel):
    id: int
    slug: str
    name: str
    description: str | None
    icon: str
    enabled: bool
    archived: bool
    sort_order: int


class CategoryIn(BaseModel):
    slug: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    name: str = Field(min_length=2, max_length=64)
    description: str | None = Field(default=None, max_length=255)
    icon: str = Field(default="💬", max_length=16)
    enabled: bool = True
    sort_order: int = 0


class CategoryUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=64)
    description: str | None = None
    icon: str | None = None
    enabled: bool | None = None
    archived: bool | None = None
    sort_order: int | None = None


# ── History / favourites ────────────────────────────────────────────────────

class ConversationOut(BaseModel):
    id: int
    partner_alias: str
    is_ai: bool
    category: str | None
    compatibility_score: float | None
    started_at: datetime
    ended_at: datetime | None
    duration_seconds: int | None
    my_messages: int


class FavouriteOut(BaseModel):
    id: int
    partner_alias: str
    created_at: datetime


# ── Safety ──────────────────────────────────────────────────────────────────

class SanctionOut(BaseModel):
    id: int
    type: str
    reason: str
    expires_at: datetime | None
    active: bool
    created_at: datetime


class AppealIn(BaseModel):
    sanction_id: int
    text: str = Field(min_length=10, max_length=2000)


class AppealOut(BaseModel):
    """Deliberately omits `reviewed_by` — that is a moderator's user id, and the
    appellant has no need for it."""

    id: int
    sanction_id: int
    status: str
    text: str
    created_at: datetime


class BlockOut(BaseModel):
    """A blocked person, described only by what the blocker themselves did.

    There is no stored name for a blocked user and we deliberately do not read
    their live profile — see `moderation.list_blocks`.
    """

    id: int
    label: str
    context: str | None
    muted_only: bool
    created_at: datetime


# ── Hand-off to the bot ─────────────────────────────────────────────────────

class HandoffIn(BaseModel):
    """A `Literal` is the whole authorization story here: no user-controlled
    text can ever reach `send_message`."""

    action: Literal["match", "premium", "invite"]


# ── Admin ───────────────────────────────────────────────────────────────────

class AdminUserOut(BaseModel):
    id: int
    tg_id: int
    tg_username: str | None
    display_name: str
    status: str
    role: str
    reputation: int
    onboarded: bool
    created_at: datetime
    last_active_at: datetime | None
    deleted: bool


class SanctionIn(BaseModel):
    type: str = Field(pattern=r"^(warning|mute|suspension|ban)$")
    reason: str = Field(min_length=3, max_length=500)
    days: int | None = Field(default=None, ge=1, le=365)


class ReportResolveIn(BaseModel):
    upheld: bool
    note: str | None = Field(default=None, max_length=500)
    sanction_type: str | None = Field(default=None, pattern=r"^(warning|mute|suspension|ban)$")


class FlagUpdateIn(BaseModel):
    enabled: bool


class SettingUpdateIn(BaseModel):
    value: Any
    description: str | None = None


class TemplateUpdateIn(BaseModel):
    text: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None


class PlanIn(BaseModel):
    name: str = Field(min_length=2, max_length=64)
    days: int = Field(ge=1, le=365)
    price_stars: int = Field(ge=1, le=100000)
    features: list[str] = []
    enabled: bool = True


class GrantPremiumIn(BaseModel):
    days: int = Field(ge=1, le=365)
