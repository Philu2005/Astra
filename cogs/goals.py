import discord
from discord.ext import commands
from discord import app_commands
from typing import Optional
import asyncio
import logging
from dateutil import tz
import re
from datetime import datetime, timedelta, timezone
import time
from utils.branding import get_current_colour

GOAL_TYPES = {
    "messages": ("Nachrichten", "💬"),
    "voice_minutes": ("Voice-Minuten", "🔊"),
    "xp": ("XP", "✨"),
    "levelups": ("Level-Ups", "⬆️"),
    "new_users": ("Neue User", "👤"),
    "ban_free": ("Ban-freie Tage", "🕊️"),
    "commands_used": ("Befehle genutzt", "⚡"),
}

def parse_time_input(time_str: str) -> Optional[int]:
    now = datetime.now(timezone.utc)
    local_zone = tz.tzlocal()
    if re.fullmatch(r"\d{1,2}", time_str):
        tage = int(time_str)
        if 1 <= tage <= 60:
            return int((now + timedelta(days=tage)).timestamp())
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s+(\d{1,2})(?::(\d{1,2}))?)?", time_str)
    if m:
        tag, monat, jahr = int(m[1]), int(m[2]), int(m[3])
        stunde = int(m[4]) if m[4] else 0
        minute = int(m[5]) if m[5] else 0
        try:
            dt_local = datetime(jahr, monat, tag, stunde, minute, tzinfo=local_zone)
            dt_utc = dt_local.astimezone(timezone.utc)
            if dt_utc.timestamp() > now.timestamp():
                return int(dt_utc.timestamp())
        except Exception:
            return None
    m = re.fullmatch(r"(\d{1,2})(?::(\d{1,2}))?", time_str)
    if m:
        stunde = int(m[1])
        minute = int(m[2]) if m[2] else 0
        try:
            now_local = datetime.now(local_zone)
            dt_local = now_local.replace(hour=stunde, minute=minute, second=0, microsecond=0)
            if dt_local.timestamp() <= now_local.timestamp():
                dt_local += timedelta(days=1)
            return int(dt_local.astimezone(timezone.utc).timestamp())
        except Exception:
            return None
    return None

def format_goal_embed(conds, reward_text, ends_at_ts, finished, total, reward_role=None, status=None):
    sum_percent = 0
    cond_lines = []
    for typ, target, value in conds:
        percent = min(1.0, value / target if target > 0 else 0)
        sum_percent += percent
        icon, name = GOAL_TYPES.get(typ, ("???", "❓"))
        cond_lines.append(f"{icon} **{name}:** {value:,} / {target:,}")
    avg_percent = sum_percent / len(conds) if conds else 0
    bar_blocks = 20
    filled = int(avg_percent * bar_blocks)
    empty = bar_blocks - filled
    bar = f"[{'█'*filled}{'–'*empty}] {avg_percent*100:4.1f}%"
    embed = discord.Embed(
        title=status or "🎯 Community Goal Status",
        description=f"Läuft bis <t:{ends_at_ts}:f>\n\n"
                    + "\n".join(cond_lines)
                    + "\n\n__**Fortschritt insgesamt:**__\n"
                    + bar,
        color=get_current_colour() if not status else (discord.Color.green() if "GESCHAFFT" in status else discord.Color.red())
    )
    if reward_text or reward_role:
        val = reward_text or "*Keine Belohnung angegeben*"
        if reward_role and (not reward_text or reward_role.mention not in reward_text):
            val += f"\n{reward_role.mention}"
        embed.add_field(name="🎁 Belohnung", value=val, inline=False)
    return embed



ASTRA_EMOJIS = {
    "accept": "<:Astra_accept:1141303821176422460>",
    "time": "<:Astra_time:1141303932061233202>",
    "x": "<:Astra_x:1141303954555289600>",
    "locked": "<:Astra_locked:1141824745243942912>",
    "file": "<:Astra_file1:1141303837181886494>",
    "support": "<:Astra_support:1141303923752325210>",
    "user": "<:Astra_user2:1141303942324699206>",
    "ticket": "<:Astra_ticket:1141833836204937347>",
}


def _goal_progress_bar(percent: float, width: int = 14) -> str:
    percent = max(0.0, min(100.0, float(percent)))
    filled = round(width * percent / 100)
    return f"`{'▰' * filled}{'▱' * (width - filled)}`"


def _goal_summary_lines(conditions):
    lines = []
    percentages = []
    for typ, target, current in conditions:
        icon, name = GOAL_TYPES.get(typ, ("🎯", typ.replace("_", " ").title()))
        target = max(1, int(target or 1))
        current = max(0, min(int(current or 0), target))
        percent = min(100.0, current / target * 100)
        percentages.append(percent)
        state = ASTRA_EMOJIS["accept"] if percent >= 100 else "▫️"
        lines.append(
            f"{state} **{icon} {name}**\n"
            f"{_goal_progress_bar(percent)}  **{percent:.0f}%**\n"
            f"`{current:,}` / `{target:,}`"
        )
    overall = sum(percentages) / len(percentages) if percentages else 0.0
    return lines, percentages, overall


class GoalPublicView(discord.ui.LayoutView):
    """Clean, persistent Components V2 card for the currently published goal."""

    def __init__(self, conditions, reward_text, ends_at_ts, reward_role=None, status="active", started_at=None):
        super().__init__(timeout=None)
        self.conditions = conditions
        self.reward_text = reward_text
        self.ends_at_ts = int(ends_at_ts or 0)
        self.reward_role = reward_role
        self.status = status
        self.started_at = started_at
        self._build()

    def _build(self):
        labels = {
            "active": ("🟢", "COMMUNITY GOAL", "Das Ziel läuft – gemeinsam schaffen wir das."),
            "paused": ("🟡", "ZIEL PAUSIERT", "Der Fortschritt bleibt gespeichert, bis es weitergeht."),
            "completed": (ASTRA_EMOJIS["accept"], "ZIEL ERREICHT", "Alle Bedingungen wurden erfolgreich erfüllt."),
            "expired": (ASTRA_EMOJIS["x"], "ZIEL NICHT ERREICHT", "Die Laufzeit ist abgelaufen."),
            "cancelled": (ASTRA_EMOJIS["locked"], "ZIEL BEENDET", "Dieses Ziel wurde vorzeitig beendet."),
        }
        icon, title, subtitle = labels.get(self.status, labels["active"])
        card = discord.ui.Container(accent_color=get_current_colour().value)
        card.add_item(discord.ui.TextDisplay(
            f"# {icon}  {title}\n"
            f"*{subtitle}*\n\n"
            f"{ASTRA_EMOJIS['time']} **Ende**  <t:{self.ends_at_ts}:F>  ·  <t:{self.ends_at_ts}:R>"
            if self.ends_at_ts else f"# {icon}  {title}\n*{subtitle}*"
        ))
        card.add_item(discord.ui.Separator())

        lines, percentages, overall = _goal_summary_lines(self.conditions)
        completed_count = sum(1 for value in percentages if value >= 100)
        card.add_item(discord.ui.TextDisplay(
            "## 📈 Fortschritt\n"
            + ("\n\n".join(lines) if lines else "*Keine Zielbedingungen hinterlegt.*")
        ))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(
            "## Gesamtfortschritt\n"
            f"**{overall:.1f}%**  {_goal_progress_bar(overall, 18)}\n"
            f"-# {completed_count} von {len(percentages)} Bedingungen erreicht"
        ))

        reward_parts = []
        if self.reward_text:
            reward_parts.append(str(self.reward_text)[:900])
        if self.reward_role:
            reward_parts.append(f"{ASTRA_EMOJIS['user']} **Rollenbelohnung**\n{self.reward_role.mention}")
        if reward_parts:
            card.add_item(discord.ui.Separator())
            card.add_item(discord.ui.TextDisplay("## 🎁 Belohnung\n" + "\n\n".join(reward_parts)))

        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay("-# ASTRA  ·  COMMUNITY GOALS"))
        self.add_item(card)


class GoalResultView(discord.ui.LayoutView):
    """Dedicated completion/expiry announcement, visually distinct from the live card."""

    def __init__(self, conditions, reward_text, reward_role=None, status="completed"):
        super().__init__(timeout=None)
        self.conditions = conditions
        self.reward_text = reward_text
        self.reward_role = reward_role
        self.status = status
        self._build()

    def _build(self):
        if self.status == "completed":
            headline = f"{ASTRA_EMOJIS['accept']}  COMMUNITY GOAL GESCHAFFT!"
            subtitle = "Starke Leistung – eure Community hat alle Ziele erreicht."
            accent = discord.Color.green().value
            result_line = f"{ASTRA_EMOJIS['accept']} **Alle Bedingungen erfüllt**"
        elif self.status == "expired":
            headline = f"{ASTRA_EMOJIS['x']}  COMMUNITY GOAL NICHT ERREICHT"
            subtitle = "Die Laufzeit ist vorbei. Danke an alle, die mitgemacht haben!"
            accent = discord.Color.orange().value
            result_line = f"{ASTRA_EMOJIS['time']} **Laufzeit abgelaufen**"
        else:
            headline = f"{ASTRA_EMOJIS['locked']}  COMMUNITY GOAL BEENDET"
            subtitle = "Dieses Community-Ziel wurde vorzeitig beendet."
            accent = get_current_colour().value
            result_line = f"{ASTRA_EMOJIS['x']} **Vorzeitig beendet**"

        card = discord.ui.Container(accent_color=accent)
        card.add_item(discord.ui.TextDisplay(f"# {headline}\n*{subtitle}*"))
        card.add_item(discord.ui.Separator())
        lines, percentages, overall = _goal_summary_lines(self.conditions)
        card.add_item(discord.ui.TextDisplay(
            f"## 🏁 Ergebnis\n{result_line}\n\n"
            f"**Gesamtfortschritt: {overall:.1f}%**  {_goal_progress_bar(overall, 18)}\n\n"
            + ("\n\n".join(lines) if lines else "*Keine Bedingungen vorhanden.*")
        ))
        reward_parts = []
        if self.reward_text:
            reward_parts.append(str(self.reward_text)[:900])
        if self.reward_role and self.status == "completed":
            reward_parts.append(f"{ASTRA_EMOJIS['user']} **Freigeschaltete Rollenbelohnung**\n{self.reward_role.mention}")
        if reward_parts:
            card.add_item(discord.ui.Separator())
            card.add_item(discord.ui.TextDisplay("## 🎁 Belohnung\n" + "\n\n".join(reward_parts)))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay("-# ASTRA  ·  COMMUNITY GOALS"))
        self.add_item(card)


def build_goal_view(conditions, reward_text, ends_at_ts, reward_role=None, status="active", started_at=None):
    return GoalPublicView(conditions, reward_text, ends_at_ts, reward_role, status, started_at)


def build_goal_result_view(conditions, reward_text, reward_role=None, status="completed"):
    return GoalResultView(conditions, reward_text, reward_role, status)

# --- BUTTON/MODAL FLOW IMPLEMENTATION wie gehabt ---


class GoalSetupState:
    def __init__(self, interaction: discord.Interaction, ziel_kanal, reward_role, data_page1):
        self.interaction = interaction
        self.ziel_kanal = ziel_kanal
        self.reward_role = reward_role
        self.data_page1 = data_page1
        self.data_page2 = {}



class GoalSetupStartView(discord.ui.LayoutView):
    """Initial setup landing card before opening the first modal."""

    def __init__(self, owner_id, channel, reward_role=None):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.channel = channel
        self.reward_role = reward_role
        card = discord.ui.Container(accent_color=get_current_colour().value)
        card.add_item(discord.ui.TextDisplay(
            "# 🧩 COMMUNITY GOALS\n"
            "*Erstelle ein gemeinsames Ziel für deinen Server.*\n\n"
            "In wenigen Schritten legst du Laufzeit, Zielwerte und Belohnungen fest. "
            "Anschließend erhältst du eine Vorschau, bevor das Goal veröffentlicht wird."
        ))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(
            f"## 📢 Veröffentlichung\n**Channel:** {self.channel.mention}\n"
            + (f"**Rollenbelohnung:** {self.reward_role.mention}" if self.reward_role else "**Rollenbelohnung:** Keine")
        ))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(
            "## 🛠️ Setup-Ablauf\n"
            "1. Laufzeit, erste Ziele und Belohnung festlegen\n"
            "2. Weitere Zielbedingungen ergänzen\n"
            "3. Alles prüfen und veröffentlichen"
        ))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay("-# ASTRA  ·  COMMUNITY GOALS"))
        self.add_item(card)

        row = discord.ui.ActionRow()
        button = discord.ui.Button(label="Setup starten", style=discord.ButtonStyle.primary, emoji="🧩")
        button.callback = self._start
        row.add_item(button)
        self.add_item(row)

    async def _start(self, interaction):
        if interaction.user.id != self.owner_id:
            return await interaction.response.send_message(
                "Nur die Person, die das Setup gestartet hat, kann fortfahren.",
                ephemeral=True,
            )
        await interaction.response.send_modal(GoalModalPage1(self.channel, self.reward_role))


class GoalSetupPage1View(discord.ui.LayoutView):
    """Ephemeral V2 setup panel shown after the first modal."""

    def __init__(self, setup_state):
        super().__init__(timeout=300)
        self.setup_state = setup_state
        self._build()

    def _build(self):
        data = self.setup_state.data_page1
        ends_ts = parse_time_input(data["dauer"])
        card = discord.ui.Container(accent_color=get_current_colour().value)
        card.add_item(discord.ui.TextDisplay(
            "# 🧩 COMMUNITY GOAL ERSTELLEN\n"
            "*Schritt 1 von 2 · Grundeinstellungen*\n\n"
            f"📢 **Ziel-Channel**\n{self.setup_state.ziel_kanal.mention}\n\n"
            f"{ASTRA_EMOJIS['time']} **Laufzeit**\n<t:{ends_ts}:F>  ·  <t:{ends_ts}:R>"
        ))
        conditions = []
        for key, typ in (("nachrichten", "messages"), ("voice_minuten", "voice_minutes"), ("xp", "xp")):
            if data.get(key):
                icon, name = GOAL_TYPES[typ]
                conditions.append(f"{icon} **{name}:** `{int(data[key]):,}`")
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(
            "## 🎯 Bisherige Ziele\n" + ("\n".join(conditions) if conditions else "*Weitere Ziele legst du im nächsten Schritt fest.*")
        ))
        if data.get("belohnung_text") or self.setup_state.reward_role:
            reward = data.get("belohnung_text") or ""
            if self.setup_state.reward_role:
                reward += ("\n" if reward else "") + self.setup_state.reward_role.mention
            card.add_item(discord.ui.Separator())
            card.add_item(discord.ui.TextDisplay("## 🎁 Belohnung\n" + reward[:900]))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay("-# Prüfe deine Angaben. Im nächsten Schritt kannst du weitere Bedingungen hinzufügen."))
        self.add_item(card)

        row = discord.ui.ActionRow()
        next_button = discord.ui.Button(label="Weitere Ziele festlegen", style=discord.ButtonStyle.primary, emoji="➡️")
        next_button.callback = self._next
        row.add_item(next_button)
        self.add_item(row)

    async def _next(self, interaction):
        if interaction.user.id != self.setup_state.interaction.user.id:
            return await interaction.response.send_message("Nur die Person, die das Ziel erstellt, kann fortfahren.", ephemeral=True)
        await interaction.response.send_modal(GoalModalPage2(self.setup_state))


class GoalSetupReviewView(discord.ui.LayoutView):
    """Final review card with a publish action."""

    def __init__(self, setup_state, conditions, ends_ts):
        super().__init__(timeout=300)
        self.setup_state = setup_state
        self.conditions = conditions
        self.ends_ts = ends_ts
        self._build()

    def _build(self):
        state = self.setup_state
        card = discord.ui.Container(accent_color=get_current_colour().value)
        card.add_item(discord.ui.TextDisplay(
            "# 🚀 COMMUNITY GOAL\n"
            "*Letzter Schritt · Prüfen & veröffentlichen*\n\n"
            f"📢 **Veröffentlichung**\n{state.ziel_kanal.mention}\n\n"
            f"{ASTRA_EMOJIS['time']} **Endet**\n<t:{self.ends_ts}:F>  ·  <t:{self.ends_ts}:R>"
        ))
        lines = []
        for typ, target in self.conditions:
            icon, name = GOAL_TYPES.get(typ, ("🎯", typ))
            lines.append(f"{icon} **{name}** · `{target:,}`")
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay("## 🎯 Zielbedingungen\n" + "\n".join(lines)))
        reward_parts = []
        if state.data_page1.get("belohnung_text"):
            reward_parts.append(state.data_page1["belohnung_text"][:900])
        if state.reward_role:
            reward_parts.append(f"{ASTRA_EMOJIS['user']} {state.reward_role.mention}")
        if reward_parts:
            card.add_item(discord.ui.Separator())
            card.add_item(discord.ui.TextDisplay("## 🎁 Belohnung\n" + "\n".join(reward_parts)))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(
            "Alles korrekt? Mit **Veröffentlichen** wird das Ziel im ausgewählten Channel gepostet."
        ))
        self.add_item(card)

        row = discord.ui.ActionRow()
        publish = discord.ui.Button(label="Goal veröffentlichen", style=discord.ButtonStyle.success, emoji="🚀")
        publish.callback = self._publish
        row.add_item(publish)
        self.add_item(row)

    async def _publish(self, interaction):
        if interaction.user.id != self.setup_state.interaction.user.id:
            return await interaction.response.send_message("Nur die Person, die das Ziel erstellt, kann es veröffentlichen.", ephemeral=True)
        await CommunityGoalsGroup.create_goal_from_modal(
            {**self.setup_state.data_page1, **self.setup_state.data_page2},
            self.setup_state.ziel_kanal,
            interaction,
            self.setup_state.reward_role
        )
        try:
            await interaction.message.edit(view=None)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

class GoalModalPage1(discord.ui.Modal, title="Community Goal erstellen (1/2)"):
    dauer = discord.ui.TextInput(label="Ende (Tage, Datum oder Uhrzeit)", required=True, placeholder="z.B. 14 oder 05.08.2025 18:00 oder 18:00")
    belohnung_text = discord.ui.TextInput(label="Belohnung (optional, Text)", required=False, placeholder="Text, z.B. '500 Coins'")
    nachrichten = discord.ui.TextInput(label="Nachrichten-Ziel (optional)", required=False, placeholder="z.B. 2500")
    voice_minuten = discord.ui.TextInput(label="Voice-Minuten-Ziel (optional)", required=False, placeholder="z.B. 1000")
    xp = discord.ui.TextInput(label="XP-Ziel (optional)", required=False, placeholder="z.B. 25000")

    def __init__(self, ziel_kanal: discord.TextChannel, reward_role: Optional[discord.Role]):
        super().__init__()
        self.ziel_kanal = ziel_kanal
        self.reward_role = reward_role

    async def on_submit(self, interaction: discord.Interaction):
        data_page1 = {
            "dauer": self.dauer.value.strip(),
            "belohnung_text": self.belohnung_text.value.strip(),
            "nachrichten": self.nachrichten.value.strip(),
            "voice_minuten": self.voice_minuten.value.strip(),
            "xp": self.xp.value.strip(),
        }

        ends_ts = parse_time_input(data_page1["dauer"])
        if not ends_ts or ends_ts <= int(time.time()):
            return await interaction.response.send_message("Ungültiges Enddatum.", ephemeral=True)

        setup_state = GoalSetupState(interaction, self.ziel_kanal, self.reward_role, data_page1)
        await interaction.response.send_message(view=GoalSetupPage1View(setup_state), ephemeral=True)
        return None


class GoalModalPage2(discord.ui.Modal, title="Community Goal erstellen (2/2)"):
    levelups = discord.ui.TextInput(label="Level-Ups-Ziel (optional)", required=False, placeholder="z.B. 15")
    neue_mitglieder = discord.ui.TextInput(label="Neue Mitglieder-Ziel (optional)", required=False, placeholder="z.B. 12")
    banfrei = discord.ui.TextInput(label="Ban-freie Tage (optional)", required=False, placeholder="z.B. 14")
    befehle = discord.ui.TextInput(label="Befehle genutzt-Ziel (optional)", required=False, placeholder="z.B. 200")

    def __init__(self, setup_state: GoalSetupState):
        super().__init__()
        self.setup_state = setup_state

    async def on_submit(self, interaction: discord.Interaction):
        data_page2 = {
            "levelups": self.levelups.value.strip(),
            "neue_mitglieder": self.neue_mitglieder.value.strip(),
            "banfrei": self.banfrei.value.strip(),
            "befehle": self.befehle.value.strip(),
        }
        self.setup_state.data_page2 = data_page2

        full_data = {**self.setup_state.data_page1, **data_page2}

        def to_int(s):
            return int(s.replace(".", "").replace(",", "")) if s else None

        mapping = [
            ("messages", to_int(full_data.get("nachrichten"))),
            ("voice_minutes", to_int(full_data.get("voice_minuten"))),
            ("xp", to_int(full_data.get("xp"))),
            ("levelups", to_int(full_data.get("levelups"))),
            ("new_users", to_int(full_data.get("neue_mitglieder"))),
            ("ban_free", to_int(full_data.get("banfrei"))),
            ("commands_used", to_int(full_data.get("befehle"))),
        ]
        conds = [(typ, val) for typ, val in mapping if val and val > 0]
        if not conds:
            return await interaction.response.send_message(
                "Du musst mindestens eine Bedingung mit einem Wert größer als 0 festlegen.",
                ephemeral=True,
            )

        ends_ts = parse_time_input(full_data["dauer"])
        if not ends_ts or ends_ts <= int(time.time()):
            return await interaction.response.send_message(
                "Das Enddatum ist ungültig oder liegt in der Vergangenheit.",
                ephemeral=True,
            )

        await interaction.response.edit_message(
            view=GoalSetupReviewView(self.setup_state, conds, ends_ts)
        )

@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_events=True)
class CommunityGoalsGroup(app_commands.Group):
    def __init__(self, cog):
        super().__init__(name="communitygoals", description="Communityziele!")
        self.cog = cog

    @app_commands.command(name="erstellen", description="Setzt ein neues Communityziel via Modal.")
    @app_commands.describe(
        channel="Channel für das Ziel-Embed & Updates.",
        belohnung_rolle="Optionale Rolle als Belohnung"
    )
    @app_commands.checks.has_permissions(manage_events=True)
    async def erstellen(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        belohnung_rolle: Optional[discord.Role] = None
    ):
        await interaction.response.send_message(
            view=GoalSetupStartView(interaction.user.id, channel, belohnung_rolle),
            ephemeral=True,
        )

    @staticmethod
    async def create_goal_from_modal(goal_data, channel, interaction: discord.Interaction,
                                     reward_role: Optional[discord.Role] = None):
        now_ts = int(time.time())
        ends_raw = goal_data.get("dauer", "")
        ends_ts = parse_time_input(ends_raw)
        if not ends_ts or ends_ts <= now_ts:
            try:
                await interaction.response.send_message(
                    "Ungültiges oder vergangenes Enddatum. Bitte gib einen gültigen Wert an.", ephemeral=True)
            except discord.InteractionResponded:
                pass
            return

        belohnung_text = goal_data.get("belohnung_text") or None

        def to_int(s):
            try:
                return int(s.replace(".", "").replace(",", "")) if s else None
            except Exception:
                return None

        nachrichten = to_int(goal_data.get("nachrichten"))
        voice_minuten = to_int(goal_data.get("voice_minuten"))
        xp = to_int(goal_data.get("xp"))
        levelups = to_int(goal_data.get("levelups"))
        neue_mitglieder = to_int(goal_data.get("neue_mitglieder"))
        banfrei = to_int(goal_data.get("banfrei"))
        befehle = to_int(goal_data.get("befehle"))

        conds = []
        mapping = [
            ("messages", nachrichten),
            ("voice_minutes", voice_minuten),
            ("xp", xp),
            ("levelups", levelups),
            ("new_users", neue_mitglieder),
            ("ban_free", banfrei),
            ("commands_used", befehle),
        ]
        for key, val in mapping:
            if val is not None and val > 0:
                conds.append((key, val))
        if not conds:
            embed = discord.Embed(
                title="🚫 Fehler",
                description="Mindestens eine Bedingung mit Wert > 0 angeben.",
                color=discord.Color.red()
            )
            try:
                await interaction.response.send_message(embed=embed, ephemeral=True)
            except discord.InteractionResponded:
                pass
            return

        embed = format_goal_embed(
            [(typ, val, 0) for typ, val in conds],
            belohnung_text,
            ends_ts,
            0,
            len(conds),
            reward_role=reward_role
        )

        previous_goal = None
        previous_conditions = []
        async with interaction.client.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id,guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,reward_granted FROM community_goals WHERE guild_id=%s AND active=1 AND status='active' ORDER BY started_at DESC LIMIT 1",
                    (interaction.guild.id,),
                )
                previous_goal = await cur.fetchone()
                if previous_goal:
                    await cur.execute("SELECT type,target,progress FROM community_goal_conditions WHERE goal_id=%s ORDER BY id", (int(previous_goal[0]),))
                    previous_conditions = [(r[0], int(r[1]), int(r[2] or 0)) for r in (await cur.fetchall() or [])]

        goal_message = await channel.send(view=build_goal_view([(typ, val, 0) for typ, val in conds], belohnung_text, ends_ts, reward_role, "active", now_ts))
        msg_id = goal_message.id
        ziel_kanal_id = channel.id

        async with interaction.client.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("UPDATE community_goals SET active=FALSE,status='paused' WHERE guild_id=%s", (interaction.guild.id,))
                await cur.execute(
                    "INSERT INTO community_goals (guild_id, started_at, ends_at, reward_role_id, reward_text, active, channel_id, msg_id, status, created_by) VALUES (%s, %s, %s, %s, %s, TRUE, %s, %s, 'active', %s)",
                    (interaction.guild.id, now_ts, ends_ts, reward_role.id if reward_role else None, belohnung_text,
                     ziel_kanal_id, msg_id, interaction.user.id)
                )
                if hasattr(cur, "lastrowid"):
                    goal_id = cur.lastrowid
                else:
                    await cur.execute("SELECT LAST_INSERT_ID()")
                    goal_id = (await cur.fetchone())[0]
                for typ, val in conds:
                    await cur.execute(
                        "INSERT INTO community_goal_conditions (goal_id, type, target, progress) VALUES (%s, %s, %s, 0)",
                        (goal_id, typ, val)
                    )
                await conn.commit()

        # Starte Task für Auto-Update!
        cog = interaction.client.get_cog("CommunityGoalsCog")
        if cog:
            if previous_goal:
                await cog._edit_public_message(previous_goal, previous_conditions, "paused")
            cog.start_goal_task(goal_id, interaction.guild.id, ends_ts)

        try:
            await interaction.response.send_message(
                f"Community Goal wurde erstellt und im Channel {channel.mention} gepostet!", ephemeral=True
            )
        except discord.InteractionResponded:
            pass

    @app_commands.command(name="status", description="Zeigt das aktuelle Communityziel und den Fortschritt.")
    @app_commands.checks.has_permissions(manage_events=True)
    async def status(self, interaction: discord.Interaction):
        cog = self.cog
        async with cog.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id,guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,reward_granted "
                    "FROM community_goals WHERE guild_id=%s AND active=1 AND status='active' LIMIT 1",
                    (interaction.guild.id,),
                )
                goal = await cur.fetchone()
                if not goal:
                    await interaction.response.send_message("Aktuell läuft kein Community Goal.", ephemeral=True)
                    return
                await cur.execute(
                    "SELECT type,target,progress,announced FROM community_goal_conditions WHERE goal_id=%s ORDER BY id",
                    (int(goal[0]),),
                )
                rows = await cur.fetchall()
        conditions, _ = await cog._current_conditions(goal, rows)
        role = interaction.guild.get_role(int(goal[4])) if goal[4] else None
        await interaction.response.send_message(
            view=build_goal_view(conditions, goal[5], int(goal[3]), role, "active", int(goal[2] or 0)),
            ephemeral=True,
        )

# ---- CommunityGoalsCog wie gehabt, aber jetzt mit automatischem Embed-Update ----

class CommunityGoalsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.voice_time = {}
        self.goal_tasks_started = False
        self.goal_tasks = {}
        self.goal_locks = {}

    async def ensure_schema(self):
        """Idempotent compatibility migration for installations with the legacy schema."""
        statements = [
            "ALTER TABLE community_goals ADD COLUMN channel_id BIGINT NULL",
            "ALTER TABLE community_goals ADD COLUMN msg_id BIGINT NULL",
            "ALTER TABLE community_goals ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'active'",
            "ALTER TABLE community_goals ADD COLUMN finished_at BIGINT NULL",
            "ALTER TABLE community_goals ADD COLUMN created_by BIGINT NULL",
            "ALTER TABLE community_goals ADD COLUMN reward_granted TINYINT(1) NOT NULL DEFAULT 0",
            "ALTER TABLE community_goal_conditions ADD COLUMN announced TINYINT(1) NOT NULL DEFAULT 0",
            "CREATE INDEX idx_community_goals_guild_status ON community_goals (guild_id,status,active,started_at)",
            "CREATE INDEX idx_community_goal_conditions_goal_type ON community_goal_conditions (goal_id,type)",
        ]
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    try:
                        await cur.execute(statement)
                    except Exception as exc:
                        # Duplicate-column errors mean the migration already ran.
                        if getattr(exc, "args", [None])[0] not in {1060, 1061}:
                            raise
                await cur.execute("UPDATE community_goals SET status=CASE WHEN active=1 THEN 'active' ELSE 'paused' END WHERE finished_at IS NULL AND (status IS NULL OR status='' OR status='active')")
                await conn.commit()

    def _lock_for(self, guild_id):
        return self.goal_locks.setdefault(int(guild_id), asyncio.Lock())

    def start_goal_task(self, goal_id, guild_id, ends_at_ts):
        old = self.goal_tasks.get(int(goal_id))
        if old and not old.done():
            old.cancel()
        task = self.bot.loop.create_task(self.goal_auto_update_task(int(goal_id), int(guild_id), int(ends_at_ts)))
        self.goal_tasks[int(goal_id)] = task
        return task

    async def _get_goal_snapshot(self, goal_id):
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id,guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,reward_granted "
                    "FROM community_goals WHERE id=%s LIMIT 1", (goal_id,)
                )
                goal = await cur.fetchone()
                if not goal:
                    return None, []
                await cur.execute(
                    "SELECT type,target,progress,announced FROM community_goal_conditions WHERE goal_id=%s ORDER BY id",
                    (goal_id,)
                )
                return goal, await cur.fetchall()

    async def _current_conditions(self, goal, rows):
        goal_id, guild_id, started_at = int(goal[0]), int(goal[1]), int(goal[2] or 0)
        now = int(time.time())
        guild = self.bot.get_guild(guild_id)
        output = []
        newly_completed = []
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                for typ, target, progress, announced in rows:
                    target = int(target or 0)
                    value = int(progress or 0)
                    if typ == "xp":
                        await cur.execute("SELECT COALESCE(SUM(user_xp),0) FROM level_users WHERE guild_id=%s", (guild_id,))
                        value = int((await cur.fetchone())[0] or 0)
                    elif typ == "ban_free":
                        await cur.execute(
                            "SELECT MAX(UNIX_TIMESTAMP(time)) FROM goal_bans WHERE guild_id=%s AND time >= FROM_UNIXTIME(%s)",
                            (guild_id, started_at),
                        )
                        last_ban = (await cur.fetchone())[0]
                        reference = max(started_at, int(last_ban or started_at))
                        value = max(0, (now - reference) // 86400)
                    value = min(max(0, value), target)
                    if typ in {"xp", "ban_free"}:
                        await cur.execute(
                            "UPDATE community_goal_conditions SET progress=%s WHERE goal_id=%s AND type=%s",
                            (value, goal_id, typ),
                        )
                    output.append((typ, target, value))
                    if target > 0 and value >= target and not bool(announced):
                        newly_completed.append(typ)
        return output, newly_completed

    async def _edit_public_message(self, goal, conditions, status):
        guild_id, channel_id, message_id = int(goal[1]), int(goal[7] or 0), int(goal[8] or 0)
        guild = self.bot.get_guild(guild_id)
        if not guild or not channel_id or not message_id:
            return
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        try:
            message = await channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        role_id = int(goal[4]) if goal[4] else None
        role = guild.get_role(role_id) if role_id else None
        view = build_goal_view(conditions, goal[5], int(goal[3]), role, status, int(goal[2] or 0))
        try:
            await message.edit(content=None, embeds=[], view=view)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logger = logging.getLogger("Astra.CommunityGoals")
            logger.exception("Community Goal message %s could not be updated", message_id)

    async def announce_and_check_goal(self, guild_id):
        async with self._lock_for(guild_id):
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT id,guild_id,started_at,ends_at,reward_role_id,reward_text,active,channel_id,msg_id,status,reward_granted "
                        "FROM community_goals WHERE guild_id=%s AND active=1 AND status='active' ORDER BY started_at DESC LIMIT 1",
                        (guild_id,),
                    )
                    goal = await cur.fetchone()
                    if not goal:
                        return
                    await cur.execute(
                        "SELECT type,target,progress,announced FROM community_goal_conditions WHERE goal_id=%s ORDER BY id",
                        (int(goal[0]),),
                    )
                    rows = await cur.fetchall()
            conditions, newly_completed = await self._current_conditions(goal, rows)
            for typ in newly_completed:
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            "UPDATE community_goal_conditions SET announced=1 WHERE goal_id=%s AND type=%s AND announced=0",
                            (int(goal[0]), typ),
                        )
                        await conn.commit()
                guild = self.bot.get_guild(int(guild_id))
                channel = guild.get_channel(int(goal[7])) if guild and goal[7] else None
                if channel:
                    icon, name = GOAL_TYPES.get(typ, ("🎯", typ))
                    notice = discord.ui.LayoutView(timeout=None)
                    box = discord.ui.Container(accent_color=get_current_colour().value)
                    box.add_item(discord.ui.TextDisplay(f"# 🎉 Community-Ziel erreicht\n**{icon} {name}** wurde erfolgreich abgeschlossen!"))
                    notice.add_item(box)
                    try:
                        await channel.send(view=notice)
                    except (discord.Forbidden, discord.HTTPException):
                        pass
            all_done = bool(conditions) and all(value >= target for _, target, value in conditions)
            if all_done:
                await self._finalize_goal(int(goal[0]), "completed", conditions)
                return
            await self._edit_public_message(goal, conditions, "active")

    async def _finalize_goal(self, goal_id, status, conditions=None):
        goal, rows = await self._get_goal_snapshot(goal_id)
        if not goal or str(goal[9] or "active") in {"completed", "expired", "cancelled"}:
            return
        if conditions is None:
            conditions, _ = await self._current_conditions(goal, rows)
        guild_id = int(goal[1])
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE community_goals SET active=0,status=%s,finished_at=%s WHERE id=%s AND status IN ('active','paused')",
                    (status, int(time.time()), goal_id),
                )
                await conn.commit()
        goal = list(goal)
        goal[6] = 0
        goal[9] = status
        guild = self.bot.get_guild(guild_id)
        if status == "completed" and not bool(goal[10]) and guild and goal[4]:
            role = guild.get_role(int(goal[4]))
            if role:
                for member in list(guild.members):
                    try:
                        if role not in member.roles:
                            await member.add_roles(role, reason="Community Goal erfolgreich abgeschlossen")
                    except (discord.Forbidden, discord.HTTPException):
                        continue
            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("UPDATE community_goals SET reward_granted=1 WHERE id=%s", (goal_id,))
                    await conn.commit()
        await self._edit_public_message(tuple(goal), conditions, status)

        # A separate, polished result announcement is posted exactly once when a goal ends.
        channel_id = int(goal[7] or 0)
        channel = guild.get_channel(channel_id) if guild and channel_id else None
        if channel is None and guild and channel_id:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if channel:
            role = guild.get_role(int(goal[4])) if guild and goal[4] else None
            try:
                await channel.send(view=build_goal_result_view(
                    conditions, goal[5], role, status
                ))
            except (discord.Forbidden, discord.HTTPException):
                logging.getLogger("Astra.CommunityGoals").exception(
                    "Community Goal result announcement could not be sent for goal %s", goal_id
                )

    async def schedule_goal_end_tasks(self):
        await self.bot.wait_until_ready()
        if self.goal_tasks_started:
            return
        self.goal_tasks_started = True
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id,guild_id,ends_at FROM community_goals WHERE active=1 AND status='active'"
                )
                rows = await cur.fetchall() or []
        for goal_id, guild_id, ends_at in rows:
            self.start_goal_task(goal_id, guild_id, ends_at)

    async def goal_auto_update_task(self, goal_id, guild_id, ends_at_ts, reward_role_id=None):
        try:
            while True:
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            "SELECT active,status,ends_at FROM community_goals WHERE id=%s AND guild_id=%s LIMIT 1",
                            (goal_id, guild_id),
                        )
                        row = await cur.fetchone()
                if not row or not bool(row[0]) or row[1] != "active":
                    return
                remaining = int(row[2]) - int(time.time())
                if remaining > 0:
                    await self.announce_and_check_goal(guild_id)
                    await asyncio.sleep(min(60, remaining))
                    continue
                goal, rows = await self._get_goal_snapshot(goal_id)
                if not goal:
                    return
                conditions, _ = await self._current_conditions(goal, rows)
                all_done = bool(conditions) and all(value >= target for _, target, value in conditions)
                await self._finalize_goal(goal_id, "completed" if all_done else "expired", conditions)
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("[Goals] Fehler im goal_auto_update_task für Goal %s (Guild %s)", goal_id, guild_id)

    async def check_ban_in_period(self, guild_id, started_at: datetime, ends_at: datetime) -> bool:
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM goal_bans WHERE guild_id=%s AND time BETWEEN %s AND %s LIMIT 1",
                    (guild_id, started_at, ends_at)
                )
                return bool(await cur.fetchone())

    # Listener etc. wie gehabt ...

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot:
            return
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id, reward_text FROM community_goals WHERE guild_id=%s AND active=TRUE LIMIT 1",
                    (message.guild.id,)
                )
                res = await cur.fetchone()
                if not res:
                    return
                goal_id, reward_text = res

                channel_limit = None
                if reward_text and "CHANNEL:" in reward_text:
                    m = re.search(r"CHANNEL:(\d+)", reward_text)
                    if m:
                        channel_limit = int(m[1])
                if channel_limit and message.channel.id != channel_limit:
                    return

                await cur.execute(
                    "SELECT target, progress FROM community_goal_conditions WHERE goal_id=%s AND type='messages'", (goal_id,)
                )
                cond = await cur.fetchone()
                if cond:
                    target, progress = cond
                    if progress < target:
                        await cur.execute(
                            "UPDATE community_goal_conditions SET progress=LEAST(progress + 1, target) WHERE goal_id=%s AND type='messages'",
                            (goal_id,)
                        )
                        await conn.commit()
                        await self.announce_and_check_goal(message.guild.id)  # <- NEU!

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after):
        if not member.guild:
            return
        guild_id = member.guild.id
        user_id = member.id
        now = time.time()
        if after.channel and not before.channel:
            self.voice_time.setdefault(guild_id, {})[user_id] = now
        elif before.channel and not after.channel:
            if guild_id in self.voice_time and user_id in self.voice_time[guild_id]:
                joined_at = self.voice_time[guild_id].pop(user_id)
                minutes = int((now - joined_at) // 60)
                if minutes > 0:
                    async with self.bot.pool.acquire() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                """
                                SELECT g.id
                                FROM community_goals g
                                JOIN community_goal_conditions c ON g.id = c.goal_id
                                WHERE g.guild_id=%s AND g.active=TRUE AND c.type='voice_minutes'
                                LIMIT 1
                                """,
                                (guild_id,)
                            )
                            goal = await cur.fetchone()
                            if goal:
                                goal_id = goal[0]
                                await cur.execute(
                                    "SELECT target, progress FROM community_goal_conditions WHERE goal_id=%s AND type='voice_minutes'",
                                    (goal_id,)
                                )
                                cond = await cur.fetchone()
                                if cond:
                                    target, progress = cond
                                    if progress < target:
                                        add_minutes = min(minutes, target - progress)
                                        await cur.execute(
                                            "UPDATE community_goal_conditions SET progress=LEAST(progress + %s, target) WHERE goal_id=%s AND type='voice_minutes'",
                                            (add_minutes, goal_id)
                                        )
                                        await conn.commit()
                                        await self.announce_and_check_goal(member.guild.id)  # <- NEU!

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command):
        if not interaction.guild or interaction.user.bot:
            return
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT g.id
                    FROM community_goals g
                    JOIN community_goal_conditions c ON g.id = c.goal_id
                    WHERE g.guild_id=%s AND g.active=TRUE AND c.type='commands_used'
                    LIMIT 1
                    """,
                    (interaction.guild.id,)
                )
                goal = await cur.fetchone()
                if goal:
                    goal_id = goal[0]
                    await cur.execute(
                        "SELECT target, progress FROM community_goal_conditions WHERE goal_id=%s AND type='commands_used'",
                        (goal_id,)
                    )
                    cond = await cur.fetchone()
                    if cond:
                        target, progress = cond
                        if progress < target:
                            await cur.execute(
                                "UPDATE community_goal_conditions SET progress=LEAST(progress + 1, target) WHERE goal_id=%s AND type='commands_used'",
                                (goal_id,)
                            )
                            await conn.commit()
                            await self.announce_and_check_goal(interaction.guild.id)  # <- NEU!

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT g.id
                    FROM community_goals g
                    JOIN community_goal_conditions c ON g.id = c.goal_id
                    WHERE g.guild_id=%s AND g.active=TRUE AND c.type='new_users'
                    LIMIT 1
                    """,
                    (member.guild.id,)
                )
                goal = await cur.fetchone()
                if goal:
                    goal_id = goal[0]
                    await cur.execute(
                        "SELECT target, progress FROM community_goal_conditions WHERE goal_id=%s AND type='new_users'",
                        (goal_id,)
                    )
                    cond = await cur.fetchone()
                    if cond:
                        target, progress = cond
                        if progress < target:
                            await cur.execute(
                                "UPDATE community_goal_conditions SET progress=LEAST(progress + 1, target) WHERE goal_id=%s AND type='new_users'",
                                (goal_id,)
                            )
                            await conn.commit()
                            await self.announce_and_check_goal(member.guild.id)  # <- NEU!

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT id FROM community_goals WHERE guild_id=%s AND active=1 AND status='active' LIMIT 1",
                    (guild.id,),
                )
                goal = await cur.fetchone()
                if not goal:
                    return
                await cur.execute(
                    "INSERT INTO goal_bans (guild_id,user_id,mod_id,time) VALUES (%s,%s,NULL,UTC_TIMESTAMP())",
                    (guild.id, user.id),
                )
                await cur.execute(
                    "UPDATE community_goal_conditions SET progress=0,announced=0 WHERE goal_id=%s AND type='ban_free'",
                    (int(goal[0]),),
                )
                await conn.commit()
        await self.announce_and_check_goal(guild.id)

    async def count_levelup(self, guild_id):
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT g.id
                    FROM community_goals g
                    JOIN community_goal_conditions c ON g.id = c.goal_id
                    WHERE g.guild_id=%s AND g.active=TRUE AND c.type='levelups'
                    LIMIT 1
                    """,
                    (guild_id,)
                )
                goal = await cur.fetchone()
                if goal:
                    goal_id = goal[0]
                    await cur.execute(
                        "SELECT target, progress FROM community_goal_conditions WHERE goal_id=%s AND type='levelups'",
                        (goal_id,)
                    )
                    cond = await cur.fetchone()
                    if cond:
                        target, progress = cond
                        if progress < target:
                            await cur.execute(
                                "UPDATE community_goal_conditions SET progress=LEAST(progress + 1, target) WHERE goal_id=%s AND type='levelups'",
                                (goal_id,)
                            )
                            await conn.commit()
                            await self.announce_and_check_goal(guild_id)  # <- NEU!

async def setup(bot):
    cog = CommunityGoalsCog(bot)
    await cog.ensure_schema()
    await bot.add_cog(cog)
    bot.tree.add_command(CommunityGoalsGroup(cog))
    bot.loop.create_task(cog.schedule_goal_end_tasks())
