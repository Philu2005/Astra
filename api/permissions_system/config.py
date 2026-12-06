from __future__ import annotations

from typing import Dict
from .schemas import ModuleRequirement


# Achtung: Diese Konfiguration leitet sich aus den realen Funktionen der Cogs ab
# (cogs/ticket.py, cogs/mod.py, cogs/warns.py, ReactionRoles/Autorole/Analytics).

MODULES: Dict[str, ModuleRequirement] = {
    "tickets": ModuleRequirement(
        module="tickets",
        required=[
            "VIEW_CHANNEL",
            "SEND_MESSAGES",
            "READ_MESSAGE_HISTORY",
            "MANAGE_THREADS",
        ],
        optional=[
            "MANAGE_MESSAGES",  # effizientere Moderation im Ticket
            "MANAGE_CHANNELS",  # für Panel/Channel-Verwaltung optional
            "EMBED_LINKS",
            "ATTACH_FILES",
            "ADD_REACTIONS",
        ],
        intents=[
            # Tickets nutzen Interactions und Nachrichten-Events (für Buttons/Views)
            "GUILD_MESSAGES",
            "GUILDS",
        ],
        explanations={
            "VIEW_CHANNEL": "Der Bot muss den Kanal sehen können, um Tickets zu verwalten.",
            "SEND_MESSAGES": "Der Bot muss Nachrichten in Ticket-Kanälen senden können.",
            "READ_MESSAGE_HISTORY": "Zum Lesen des bisherigen Ticketverlaufs.",
            "MANAGE_THREADS": "Erforderlich zum Verwalten von Ticket-Threads.",
            "MANAGE_MESSAGES": "Empfohlen für effizientere Ticket-Verwaltung.",
            "MANAGE_CHANNELS": "Empfohlen für automatisierte Panel-/Channel-Anpassungen.",
            "EMBED_LINKS": "Ermöglicht Links/Embeds in Status-/Hilfenachrichten.",
            "ATTACH_FILES": "Zum Anhängen von Dateien in Tickets.",
            "ADD_REACTIONS": "Für Reaktions-Interaktionen in älteren Flows.",
        },
        recommendations={
            "MANAGE_MESSAGES": {"reason": "Ermöglicht eine effizientere Nachrichtenverwaltung.", "impact": "low"},
        },
    ),
    "moderation": ModuleRequirement(
        module="moderation",
        required=[
            "KICK_MEMBERS",
            "BAN_MEMBERS",
            "MANAGE_MESSAGES",
            "VIEW_CHANNEL",
            "SEND_MESSAGES",
            "READ_MESSAGE_HISTORY",
        ],
        optional=["MODERATE_MEMBERS", "EMBED_LINKS", "ATTACH_FILES"],
        intents=["GUILDS", "GUILD_MEMBERS", "GUILD_MESSAGES"],
        explanations={
            "KICK_MEMBERS": "Benötigt für Kick-Befehl.",
            "BAN_MEMBERS": "Benötigt für Ban/Unban.",
            "MANAGE_MESSAGES": "Benötigt für Clear/Löschen.",
            "MODERATE_MEMBERS": "Empfohlen für Timeouts.",
        },
    ),
    "automations": ModuleRequirement(
        module="automations",
        required=["VIEW_CHANNEL", "SEND_MESSAGES", "READ_MESSAGE_HISTORY"],
        optional=["MANAGE_MESSAGES", "EMBED_LINKS", "ATTACH_FILES"],
        intents=["GUILDS", "GUILD_MESSAGES"],
        explanations={
            "MANAGE_MESSAGES": "Ermöglicht Automod-Aktionen (z.B. Löschen von Nachrichten).",
        },
    ),
    "roles": ModuleRequirement(
        module="roles",
        required=["MANAGE_ROLES"],
        optional=["VIEW_CHANNEL", "SEND_MESSAGES", "ADD_REACTIONS"],
        intents=["GUILDS"],
        explanations={
            "MANAGE_ROLES": "Erforderlich für ReactionRoles/Autorole.",
        },
    ),
    "metrics": ModuleRequirement(
        module="metrics",
        required=[],
        optional=["VIEW_CHANNEL", "READ_MESSAGE_HISTORY"],  # Analytics/Read-only
        intents=["GUILDS", "GUILD_MESSAGES", "GUILD_VOICE_STATES"],
        explanations={},
    ),
}


ALLOWED_PERMISSIONS = sorted({p for m in MODULES.values() for p in (m.required + m.optional)})


def get_module_config(module_id: str) -> ModuleRequirement | None:
    return MODULES.get(module_id)
