from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional, Sequence


PermissionKey = str
ModuleId = Literal["tickets", "moderation", "automations", "roles", "metrics"]


@dataclass
class ModuleRequirement:
    module: ModuleId
    required: list[PermissionKey] = field(default_factory=list)
    optional: list[PermissionKey] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    oauth_scopes: list[str] = field(default_factory=lambda: ["bot", "applications.commands"])
    explanations: dict[str, str] = field(default_factory=dict)
    recommendations: dict[str, dict] = field(default_factory=dict)  # key -> {reason, impact}
    relevant_channels: list[str] = field(default_factory=list)


@dataclass
class SummaryItem:
    module: ModuleId
    status: Literal["ok", "warning", "error"]
    missing: list[PermissionKey] = field(default_factory=list)
    notes: str | None = None


@dataclass
class SummaryResponse:
    guildId: str
    generatedAt: str
    overall: dict
    modules: list[SummaryItem]


@dataclass
class CheckItem:
    key: PermissionKey
    type: Literal["permission", "intent", "scope"]
    required: Literal["required", "optional"]
    present: bool
    source: Literal["bot_role", "guild", "channel_overwrite", "unknown"]
    explanation: str


@dataclass
class DetailsResponse:
    guildId: str
    module: ModuleId
    status: Literal["ok", "warning", "error"]
    checks: list[CheckItem]
    recommendations: list[dict] = field(default_factory=list)
    affectedResources: list[dict] = field(default_factory=list)


@dataclass
class AuditItem:
    id: str
    timestamp: str
    actor: dict
    change: dict
    moduleImpact: list[ModuleId]


@dataclass
class AuditResponse:
    guildId: str
    items: list[AuditItem]
    nextCursor: Optional[str]


def asdict_dataclass(obj):
    if hasattr(obj, "__dataclass_fields__"):
        return {k: asdict_dataclass(v) for k, v in obj.__dict__.items()}
    if isinstance(obj, list):
        return [asdict_dataclass(x) for x in obj]
    return obj
