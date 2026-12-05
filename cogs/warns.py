import discord
from discord.ext import commands
from discord import app_commands, ui
from datetime import timedelta, datetime
from typing import Literal, Optional
import asyncio
import os
from utils.branding import get_current_colour

import logging
import re
import time

logger = logging.getLogger(__name__)


# =========================================================
# ================= PROFANITY REVIEW VIEW =================
# =========================================================

class ProfanityReviewView(discord.ui.View):
    def __init__(self, bot: commands.Bot, member: discord.Member, reason: str, message_content: str,
                 filter_result: dict, message: discord.Message = None):
        super().__init__(timeout=None)
        self.bot = bot
        self.member = member
        self.reason = reason
        self.message_content = message_content
        self.filter_result = filter_result
        self.message = message

    async def _disable_buttons(self, interaction: discord.Interaction, status_text: str):
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

        embed = interaction.message.embeds[0]
        embed.add_field(name="📌 Entscheidung", value=status_text, inline=False)
        embed.color = discord.Color.greyple()

        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Annehmen", style=discord.ButtonStyle.success, emoji="✅")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Automod Aktion ausführen
        warn_cog = self.bot.get_cog("Warn")
        if warn_cog:
            if self.message:
                try:
                    if hasattr(self.bot, 'automod_deleted_messages'):
                        self.bot.automod_deleted_messages.add(self.message.id)
                    await self.message.delete()
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    pass
            # Wir simulieren einen Warn-Aufruf
            # Da warn() eine Interaction erwartet, extrahieren wir die Logik
            await self._execute_automod(interaction)
            await self._disable_buttons(interaction, f"✅ Bestätigt von {interaction.user.mention}")
        else:
            await interaction.response.send_message("Fehler: Warn-System nicht gefunden.", ephemeral=True)

    @discord.ui.button(label="Ablehnen", style=discord.ButtonStyle.danger, emoji="❌")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._disable_buttons(interaction, f"❌ Abgelehnt von {interaction.user.mention}")

    async def _execute_automod(self, interaction: discord.Interaction):
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                # 1. Warn eintragen
                await cursor.execute(
                    "SELECT COALESCE(MAX(warnID), 0) FROM warns WHERE userID=%s AND guildID=%s",
                    (self.member.id, interaction.guild.id)
                )
                count_row = await cursor.fetchone()
                max_warns = count_row[0] if count_row else 0
                warnid = max_warns + 1

                await cursor.execute(
                    "INSERT INTO warns (guildID, userID, reason, warnID) VALUES (%s,%s,%s,%s)",
                    (interaction.guild.id, self.member.id, self.reason, warnid)
                )

                # 2. Modlog über Warnung (nicht Automod-Eskalation selbst)
                log_channel = None
                await cursor.execute(
                    "SELECT channelID, COALESCE(status,1) FROM modlog WHERE serverID=%s",
                    (interaction.guild.id,)
                )
                modlog_row = await cursor.fetchone()
                if modlog_row and (len(modlog_row) == 1 or int(modlog_row[1]) == 1):
                    log_channel = interaction.guild.get_channel(int(modlog_row[0])) if modlog_row[0] else None
                    if log_channel:
                        log_embed = discord.Embed(
                            colour=discord.Colour.orange(),
                            description=f"{self.member} (`{self.member.id}`) wurde verwarnt (manuelle Bestätigung)."
                        )
                        log_embed.add_field(name="👤 Member", value=self.member.mention, inline=False)
                        log_embed.add_field(
                            name="👮 Moderator",
                            value=f"{interaction.user} (`{interaction.user.id}`)",
                            inline=False
                        )
                        log_embed.add_field(name="📄 Grund", value=self.reason, inline=False)
                        log_embed.set_author(name=self.member, icon_url=self.member.display_avatar.url)
                        await log_channel.send(embed=log_embed)

                # 3. Automod Eskalations-Check
                await cursor.execute(
                    "SELECT action, warns, timeout_seconds FROM automod WHERE guildID=%s",
                    (interaction.guild.id,)
                )
                rules = await cursor.fetchall()
                if rules:
                    rules = sorted(rules, key=lambda x: int(x[1]), reverse=True)
                    for action, warn_limit, timeout_seconds in rules:
                        if warnid >= int(warn_limit):
                            # Automod Aktion ausführen
                            if action == "Kick":
                                await self.member.kick(reason="Automod: Beleidigungsfilter")
                            elif action == "Ban":
                                await self.member.ban(reason="Automod: Beleidigungsfilter")
                            elif action == "Timeout":
                                duration = timeout_seconds if timeout_seconds else 30
                                await self.member.timeout(timedelta(seconds=int(duration)),
                                                          reason="Automod: Beleidigungsfilter")

                            # Automod Log
                            if log_channel:
                                auto_embed = discord.Embed(
                                    title="🤖 Automod ausgelöst",
                                    colour=discord.Colour.dark_orange(),
                                    timestamp=discord.utils.utcnow()
                                )
                                auto_embed.add_field(name="👤 Member", value=self.member.mention, inline=False)
                                auto_embed.add_field(name="📊 Verwarnungen", value=f"{warnid} / {warn_limit}",
                                                     inline=True)
                                auto_embed.add_field(name="⚙️ Aktion", value=action, inline=True)
                                auto_embed.add_field(name="🔔 Auslöser", value="Beleidigungsfilter (Bestätigt)",
                                                     inline=False)
                                await log_channel.send(embed=auto_embed)
                            break


# =========================================================
# ================= AUTOMOD SETUP VIEW(Components V2) ====================
# =========================================================

class AutomodSetupView(discord.ui.LayoutView):
    TOTAL_STEPS = 4

    def __init__(self, bot: commands.Bot, invoker: discord.User):
        super().__init__(timeout=None)

        self.bot = bot
        self.invoker = invoker
        self.page = 0

        # Warn-System
        self.warn_rules: list[tuple[int, str, int | None]] = []

        # Caps
        self.caps_enabled: bool = False
        self.caps_percent: int = 50

        # Blacklist (Filter)
        self.blacklist_enabled: bool = False

    def _parse_duration(self, value: str) -> int | None:
        if not value:
            return None

        value = value.lower()

        units = {
            "w": 604800,
            "d": 86400,
            "h": 3600,
            "m": 60,
            "s": 1
        }

        total_seconds = 0
        parts = value.split(",")

        for part in parts:
            part = part.strip()

            if not part:
                continue

            if len(part) < 2:
                return None

            number = part[:-1]
            unit = part[-1]

            if not number.isdigit() or unit not in units:
                return None

            total_seconds += int(number) * units[unit]

        # Discord Timeout Limit (28 Tage)
        if total_seconds <= 0 or total_seconds > 2419200:
            return None

        return total_seconds

    async def _already_configured(self, guild_id: int) -> bool:
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                # Warn-System
                await cursor.execute(
                    "SELECT guildID FROM automod WHERE guildID=%s LIMIT 1",
                    (guild_id,)
                )
                warn_exists = await cursor.fetchone()

                # Caps
                await cursor.execute(
                    "SELECT guildID FROM capslock WHERE guildID=%s LIMIT 1",
                    (guild_id,)
                )
                caps_exists = await cursor.fetchone()

                # Blacklist
                await cursor.execute(
                    "SELECT status FROM blacklist_settings WHERE serverID=%s LIMIT 1",
                    (guild_id,)
                )
                blacklist_settings_exists = await cursor.fetchone()

                return bool(
                    warn_exists
                    or caps_exists
                    or blacklist_settings_exists
                )

    async def start(self, interaction: discord.Interaction) -> bool:

        exists = await self._already_configured(interaction.guild.id)

        if exists:
            red_view = discord.ui.LayoutView()

            container = discord.ui.Container(
                accent_color=discord.Colour.red().value
            )

            container.add_item(discord.ui.TextDisplay(
                "## ⚠️ Automod bereits eingerichtet\n\n"
                "Für diesen Server existiert bereits eine Konfiguration.\n\n"
                "Bitte nutze stattdessen den **/automod config** Command,\n"
                "um Einstellungen zu bearbeiten."
            ))

            red_view.add_item(container)

            await interaction.response.send_message(
                view=red_view,
                ephemeral=True
            )

            return False  # ← WICHTIG

        self._build()
        await interaction.response.send_message(
            view=self,
            ephemeral=True
        )

        return True  # ← WICHTIG

    # =========================================================
    # PROGRESS BAR
    # =========================================================

    def _progress_bar(self):
        if self.page == 0:
            return "░" * 14
        filled = int(self.page / self.TOTAL_STEPS * 14)
        return "█" * filled + "░" * (14 - filled)

    # =========================================================
    # BUILD
    # =========================================================

    def _build(self):
        self.clear_items()

        container = discord.ui.Container(
            accent_color=get_current_colour().value
        )

        container.add_item(discord.ui.TextDisplay(
            "# 🤖 Automod Setup\n"
            f"**Schritt {self.page}/{self.TOTAL_STEPS}**\n"
            f"`{self._progress_bar()}`"
        ))
        container.add_item(discord.ui.Separator())

        # PAGE 0
        if self.page == 0:

            container.add_item(discord.ui.TextDisplay(
                "## Überblick\n\n"
                "<:Astra_punkt:1141303896745201696> **Warn-System konfigurieren**\n"
                "<:Astra_punkt:1141303896745201696> **Caps-Filter einstellen**\n"
                "<:Astra_punkt:1141303896745201696> **Beleidigungsfilter aktivieren**\n\n"
                "<:Astra_light_on:1141303864134467675> "
                "Alle Moderationsfunktionen werden hier zentral eingerichtet."
            ))

            container.add_item(discord.ui.Separator())

            start = discord.ui.Button(
                label="Setup starten",
                emoji="<:Astra_boost:1141303827107164270>",
                style=discord.ButtonStyle.success,
                custom_id="automod_setup_start_button"
            )

            async def start_cb(interaction):
                await self._switch(interaction, 1)

            start.callback = start_cb
            container.add_item(discord.ui.ActionRow(start))

        # PAGE 1
        elif self.page == 1:

            rules_text = (
                "\n".join(
                    f"<:Astra_punkt:1141303896745201696> "
                    f"**{warns} Warns** → {action}"
                    + (f" (`{timeout}s Timeout`)" if timeout else "")
                    for warns, action, timeout in self.warn_rules
                )
                if self.warn_rules
                else "<:Astra_x:1141303954555289600> Keine Regeln gesetzt."
            )

            container.add_item(discord.ui.TextDisplay(
                "## Warn-System\n\n"
                f"{rules_text}\n\n"
                "<:Astra_light_on:1141303864134467675> "
                "Du kannst mehrere Eskalationsstufen definieren."
            ))

            container.add_item(discord.ui.Separator())

            add_btn = discord.ui.Button(
                label="Regel hinzufügen",
                emoji="<:Astra_accept:1141303821176422460>",
                style=discord.ButtonStyle.success,
                custom_id="automod_setup_add_warn_button"
            )

            async def add_cb(interaction):

                class WarnModal(discord.ui.Modal, title="Neue Warn-Regel"):

                    warns = discord.ui.TextInput(label="Warn Grenze (1-10)")
                    action = discord.ui.TextInput(label="Aktion (Kick/Ban/Timeout)")
                    timeout_input = discord.ui.TextInput(
                        label="Timeout (optional)",
                        placeholder="z.B. 1h, 30m | w=Wochen d=Tage h=Stunden m=Min s=Sek",
                        required=False
                    )

                    def __init__(self, parent):
                        super().__init__()
                        self.parent = parent

                    async def on_submit(self, inter):

                        try:
                            warns_val = int(self.warns.value)
                        except:
                            return await inter.response.send_message(
                                "<:Astra_x:1141303954555289600> Ungültige Warn-Zahl.",
                                ephemeral=True
                            )

                        timeout_val = None

                        if self.timeout_input.value:
                            timeout_val = self.parent._parse_duration(self.timeout_input.value)

                            if timeout_val is None:
                                return await inter.response.send_message(
                                    "<:Astra_x:1141303954555289600> Ungültiges Zeitformat. Nutze z.B. 1w, 1d, 2h, 3m oder 4s.",
                                    ephemeral=True
                                )

                        self.parent.warn_rules.append(
                            (warns_val, self.action.value.strip().capitalize(), timeout_val)
                        )

                        self.parent._build()
                        await inter.response.edit_message(view=self.parent)

                await interaction.response.send_modal(WarnModal(self))

            add_btn.callback = add_cb
            container.add_item(discord.ui.ActionRow(add_btn))

        # PAGE 2
        elif self.page == 2:

            active = self.caps_enabled

            status_emoji = (
                "<:Astra_accept:1141303821176422460>"
                if active else
                "<:Astra_x:1141303954555289600>"
            )

            status_text = "Aktiv" if active else "Deaktiviert"

            toggle_label = "Ein" if not active else "Aus"
            toggle_style = (
                discord.ButtonStyle.success
                if not active else
                discord.ButtonStyle.danger
            )

            toggle_btn = discord.ui.Button(
                label=toggle_label,
                style=toggle_style,
                custom_id="automod_setup_toggle_button_1"
            )

            async def toggle_cb(interaction):
                self.caps_enabled = not self.caps_enabled
                self._build()
                await interaction.response.edit_message(view=self)

            toggle_btn.callback = toggle_cb

            section = discord.ui.Section(
                discord.ui.TextDisplay(
                    "## Caps-Filter\n\n"
                    f"{status_emoji} **Status:** {status_text}\n"
                    f"<:Astra_punkt:1141303896745201696> "
                    f"Limit: **{self.caps_percent}% Großbuchstaben**\n\n"
                    "<:Astra_light_on:1141303864134467675> "
                    "Nach Überschreitung wird die Nachricht gelöscht."
                ),
                accessory=toggle_btn
            )

            container.add_item(section)
            container.add_item(discord.ui.Separator())

            percent_select = discord.ui.Select(
                placeholder="Caps-Limit ändern",
                options=[
                    discord.SelectOption(label=f"{i}%", value=str(i))
                    for i in range(10, 101, 10)
                ],
                custom_id="automod_setup_percent_select"
            )

            async def percent_cb(interaction):
                self.caps_percent = int(percent_select.values[0])
                self._build()
                await interaction.response.edit_message(view=self)

            percent_select.callback = percent_cb
            container.add_item(discord.ui.ActionRow(percent_select))

        # PAGE 3
        elif self.page == 3:

            active = self.blacklist_enabled
            status_emoji = "<:Astra_accept:1141303821176422460>" if active else "<:Astra_x:1141303954555289600>"
            status_text = "Aktiv" if active else "Deaktiviert"

            toggle_label = "Ein" if not active else "Aus"
            toggle_style = discord.ButtonStyle.success if not active else discord.ButtonStyle.danger

            toggle_btn = discord.ui.Button(
                label=toggle_label,
                style=toggle_style,
                custom_id="automod_setup_toggle_blacklist"
            )

            async def toggle_cb(interaction):
                if not self.blacklist_enabled:
                    async with self.bot.pool.acquire() as conn:
                        async with conn.cursor() as cursor:
                            await cursor.execute(
                                "SELECT channelID FROM modlog WHERE serverID = %s",
                                (interaction.guild.id,)
                            )
                            result = await cursor.fetchone()

                            if not result:
                                embed = discord.Embed(
                                    title="<:Astra_x:1141303954555289600> Modlog benötigt",
                                    description=(
                                        "Um den **Beleidigungsfilter** zu aktivieren, muss ein **Modlog-Kanal** eingerichtet sein.\n\n"
                                        "Bitte richte erst einen Modlog mit `/modlog setup` ein."
                                    ),
                                    colour=discord.Colour.red()
                                )
                                return await interaction.response.send_message(embed=embed, ephemeral=True)

                self.blacklist_enabled = not self.blacklist_enabled
                self._build()
                await interaction.response.edit_message(view=self)

            toggle_btn.callback = toggle_cb

            container.add_item(discord.ui.Section(
                discord.ui.TextDisplay(
                    "## Beleidigungsfilter\n\n"
                    f"{status_emoji} **Status:** {status_text}\n\n"
                    "<:Astra_light_on:1141303864134467675> "
                    "Schützt deinen Server automatisch vor Beleidigungen und Schimpfwörtern. "
                    "Unterstützt Deutsch, Englisch und Slang."
                ),
                accessory=toggle_btn
            ))

        # PAGE 4
        elif self.page == 4:

            container.add_item(discord.ui.TextDisplay(
                "## Abschluss & Übersicht\n\n"
                f"<:Astra_punkt:1141303896745201696> "
                f"Warn-Regeln: **{len(self.warn_rules)}**\n"
                f"<:Astra_punkt:1141303896745201696> "
                f"Caps: **{'Aktiv' if self.caps_enabled else 'Deaktiviert'} "
                f"({self.caps_percent}%)**\n"
                f"<:Astra_punkt:1141303896745201696> "
                f"Beleidigungsfilter: **{'Aktiv' if self.blacklist_enabled else 'Deaktiviert'}**\n\n"
                "<:Astra_accept:1141303821176422460> "
                "Wenn alles korrekt ist, kann gespeichert werden."
            ))

            container.add_item(discord.ui.Separator())

            save = discord.ui.Button(
                label="Automod speichern",
                emoji="<:Astra_accept:1141303821176422460>",
                style=discord.ButtonStyle.success,
                custom_id="automod_setup_save_button"
            )

            async def save_cb(interaction):

                if interaction.user.id != self.invoker.id:
                    return await interaction.response.send_message(
                        "<:Astra_x:1141303954555289600> "
                        "Nur der Ersteller darf speichern.",
                        ephemeral=True
                    )

                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cursor:

                        await cursor.execute(
                            "DELETE FROM automod WHERE guildID=%s",
                            (interaction.guild.id,)
                        )

                        await cursor.execute(
                            "DELETE FROM capslock WHERE guildID=%s",
                            (interaction.guild.id,)
                        )

                        await cursor.execute(
                            "DELETE FROM blacklist_settings WHERE serverID=%s",
                            (interaction.guild.id,)
                        )

                        await cursor.execute(
                            "DELETE FROM blacklist_words WHERE serverID=%s",
                            (interaction.guild.id,)
                        )

                        for warns, action, timeout in self.warn_rules:
                            await cursor.execute(
                                "INSERT INTO automod "
                                "(guildID, warns, action, timeout_seconds) "
                                "VALUES (%s,%s,%s,%s)",
                                (interaction.guild.id, warns, action, timeout)
                            )

                        if self.caps_enabled:
                            await cursor.execute(
                                "INSERT INTO capslock (guildID, percent, status) "
                                "VALUES (%s,%s,%s)",
                                (interaction.guild.id, self.caps_percent, 1)
                            )

                        if self.blacklist_enabled:
                            await cursor.execute(
                                "INSERT INTO blacklist_settings (serverID, status) "
                                "VALUES (%s,%s)",
                                (interaction.guild.id, 1)
                            )

                success_view = discord.ui.LayoutView()

                success_container = discord.ui.Container(
                    accent_color=discord.Colour.green().value
                )

                success_container.add_item(discord.ui.TextDisplay(
                    "## <:Astra_accept:1141303821176422460> Automod eingerichtet\n\n"
                    "Die Konfiguration wurde erfolgreich gespeichert.\n\n"
                    "Alle Moderationsfunktionen sind nun aktiv."
                ))

                success_view.add_item(success_container)

                await interaction.response.defer()
                await interaction.edit_original_response(view=success_view)

            save.callback = save_cb
            container.add_item(discord.ui.ActionRow(save))

        nav = []

        if self.page > 0:
            back = discord.ui.Button(
                label="Zurück",
                emoji="<:Astra_arrow_backwards:1392540551546671348>",
                style=discord.ButtonStyle.secondary,
                custom_id="automod_setup_back_button"
            )

            async def back_cb(interaction):
                await self._switch(interaction, self.page - 1)

            back.callback = back_cb
            nav.append(back)

        if self.page < self.TOTAL_STEPS:
            nxt = discord.ui.Button(
                label="Weiter",
                emoji="<:Astra_arrow:1141303823600717885>",
                style=discord.ButtonStyle.primary,
                custom_id="automod_setup_next_button"
            )

            async def next_cb(interaction):
                await self._switch(interaction, self.page + 1)

            nxt.callback = next_cb
            nav.append(nxt)

        cancel = discord.ui.Button(
            label="Abbrechen",
            emoji="<:Astra_x:1141303954555289600>",
            style=discord.ButtonStyle.danger,
            custom_id="automod_setup_cancel_button"
        )

        async def cancel_cb(interaction):
            await interaction.response.defer()
            await interaction.delete_original_response()

        cancel.callback = cancel_cb
        nav.append(cancel)

        container.add_item(discord.ui.ActionRow(*nav))
        self.add_item(container)

    async def _switch(self, interaction, page: int):
        self.page = page
        self._build()
        await interaction.response.edit_message(view=self)


class AutomodConfigView(discord.ui.LayoutView):

    def __init__(self, bot: commands.Bot, invoker: discord.User, guild: discord.Guild):
        super().__init__(timeout=None)

        self.bot = bot
        self.invoker = invoker
        self.guild = guild

        self.warn_rules: list[tuple[int, str, int | None]] = []
        self.caps_percent: int | None = None

    def _parse_duration(self, value: str) -> int | None:
        if not value:
            return None

        value = value.lower()

        units = {
            "w": 604800,
            "d": 86400,
            "h": 3600,
            "m": 60,
            "s": 1
        }

        total_seconds = 0
        parts = value.split(",")

        for part in parts:
            part = part.strip()

            if not part:
                continue

            if len(part) < 2:
                return None

            number = part[:-1]
            unit = part[-1]

            if not number.isdigit() or unit not in units:
                return None

            total_seconds += int(number) * units[unit]

        # Discord Timeout Limit (28 Tage)
        if total_seconds <= 0 or total_seconds > 2419200:
            return None

        return total_seconds

    # =========================================================
    # START
    # =========================================================

    async def start(self, interaction: discord.Interaction):
        await self._load_data()
        self._build()
        await interaction.response.send_message(view=self, ephemeral=True)

    # =========================================================
    # LOAD DATA
    # =========================================================

    async def _load_data(self):
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:

                # =========================================================
                # WARN SYSTEM
                # =========================================================

                await cursor.execute(
                    "SELECT warns, action, timeout_seconds "
                    "FROM automod WHERE guildID=%s",
                    (self.guild.id,)
                )
                self.warn_rules = await cursor.fetchall() or []

                # =========================================================
                # CAPSLOCK
                # =========================================================

                await cursor.execute(
                    "SELECT percent, status FROM capslock WHERE guildID=%s",
                    (self.guild.id,)
                )
                caps = await cursor.fetchone()

                if caps:
                    self.caps_percent = caps[0]
                    self.caps_status = caps[1]
                else:
                    # Defaultwerte wenn noch kein Eintrag existiert
                    self.caps_percent = 50
                    self.caps_status = 0

                # =========================================================
                # BLACKLIST
                # =========================================================

                # Status laden
                await cursor.execute(
                    "SELECT status FROM blacklist_settings WHERE serverID=%s",
                    (self.guild.id,)
                )
                row = await cursor.fetchone()

                if row:
                    self.blacklist_status = row[0]
                else:
                    self.blacklist_status = 0

    # =========================================================
    # PERMISSION CHECK
    # =========================================================

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.invoker.id:
            await interaction.response.send_message(
                "<:Astra_x:1141303954555289600> "
                "Nur der Command-Ersteller darf dieses Panel bedienen.",
                ephemeral=True
            )
            return False
        return True

    # =========================================================
    # BUILD
    # =========================================================

    def _build(self):
        self.clear_items()

        container = discord.ui.Container(
            accent_color=get_current_colour().value
        )

        # =====================================================
        # HEADER SECTION
        # =====================================================

        container.add_item(discord.ui.TextDisplay(
            "# ⚙️ Automod Konfiguration\n\n"
            "<:Astra_light_on:1141303864134467675> "
            "Hier kannst du bestehende Moderations-Regeln anpassen."
        ))

        container.add_item(discord.ui.Separator())

        # =====================================================
        # WARN SYSTEM
        # =====================================================

        warn_text = (
            "\n".join(
                f"<:Astra_punkt:1141303896745201696> "
                f"**{w} Warns** → {a}"
                + (f" (`{t}s Timeout`)" if t else "")
                for w, a, t in self.warn_rules
            )
            if self.warn_rules
            else "<:Astra_x:1141303954555289600> Keine Regeln gesetzt."
        )

        container.add_item(discord.ui.TextDisplay(
            "## Warn-System\n\n"
            f"{warn_text}\n\n"
            "<:Astra_light_on:1141303864134467675> "
            "Regeln werden bei Erreichen der Warn-Grenze ausgelöst."
        ))

        container.add_item(discord.ui.Separator())

        add_rule = discord.ui.Button(
            label="Regel hinzufügen",
            emoji="<:Astra_accept:1141303821176422460>",
            style=discord.ButtonStyle.success,
            custom_id="automod_config_add_rule_button"
        )

        remove_rule = discord.ui.Button(
            label="Regel entfernen",
            emoji="<:Astra_x:1141303954555289600>",
            style=discord.ButtonStyle.danger,
            custom_id="automod_config_remove_rule_button"
        )

        async def add_rule_cb(interaction):

            class RuleModal(discord.ui.Modal, title="Neue Warn-Regel"):

                warns = discord.ui.TextInput(label="Warn Grenze (1-10)")
                action = discord.ui.TextInput(label="Aktion (Kick/Ban/Timeout)")
                timeout_input = discord.ui.TextInput(
                    label="Timeout (optional)",
                    placeholder="z.B. 1h, 30m | w=Wochen d=Tage h=Stunden m=Min s=Sek",
                    required=False
                )

                def __init__(self, parent):
                    super().__init__()
                    self.parent = parent

                async def on_submit(self, inter):

                    timeout_val = None

                    if self.timeout_input.value:
                        timeout_val = self.parent._parse_duration(self.timeout_input.value)

                        if timeout_val is None:
                            return await inter.response.send_message(
                                "<:Astra_x:1141303954555289600> Ungültiges Zeitformat. Nutze z.B. 1w, 1d, 2h, 3m oder 4s.",
                                ephemeral=True
                            )

                    async with self.parent.bot.pool.acquire() as conn:
                        async with conn.cursor() as cursor:
                            await cursor.execute(
                                "INSERT INTO automod "
                                "(guildID, warns, action, timeout_seconds) "
                                "VALUES (%s,%s,%s,%s)",
                                (
                                    self.parent.guild.id,
                                    self.warns.value,
                                    self.action.value,
                                    timeout_val
                                )
                            )

                    await self.parent.refresh_view(inter)

            await interaction.response.send_modal(RuleModal(self))

        async def remove_rule_cb(interaction):

            class RemoveModal(discord.ui.Modal, title="Warn-Regel entfernen"):
                warns = discord.ui.TextInput(label="Warn Grenze")

                def __init__(self, parent):
                    super().__init__()
                    self.parent = parent

                async def on_submit(self, inter):
                    async with self.parent.bot.pool.acquire() as conn:
                        async with conn.cursor() as cursor:
                            await cursor.execute(
                                "DELETE FROM automod "
                                "WHERE guildID=%s AND warns=%s",
                                (self.parent.guild.id, self.warns.value)
                            )

                    await self.parent.refresh_view(inter)

            await interaction.response.send_modal(RemoveModal(self))

        add_rule.callback = add_rule_cb
        remove_rule.callback = remove_rule_cb

        container.add_item(discord.ui.ActionRow(add_rule, remove_rule))
        container.add_item(discord.ui.Separator())

        # =====================================================
        # CAPS FILTER
        # =====================================================

        # Status und Prozent aus geladenen Daten
        caps_enabled = getattr(self, "caps_status", 0) == 1
        current_percent = self.caps_percent if self.caps_percent is not None else 50

        status_emoji = (
            "<:Astra_accept:1141303821176422460>"
            if caps_enabled else
            "<:Astra_x:1141303954555289600>"
        )

        status_text = "Aktiv" if caps_enabled else "Deaktiviert"

        toggle_label = "Aus" if caps_enabled else "Ein"
        toggle_style = (
            discord.ButtonStyle.danger
            if caps_enabled else
            discord.ButtonStyle.success
        )

        toggle_btn = discord.ui.Button(
            label=toggle_label,
            style=toggle_style,
            custom_id="automod_config_toggle_button_1"
        )

        # ---------- TOGGLE STATUS ----------

        async def toggle_caps(interaction):

            new_status = 0 if caps_enabled else 1

            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cursor:

                    # Prüfen ob Eintrag existiert
                    await cursor.execute(
                        "SELECT guildID FROM capslock WHERE guildID=%s",
                        (self.guild.id,)
                    )
                    exists = await cursor.fetchone()

                    if exists:
                        # Nur Status ändern
                        await cursor.execute(
                            "UPDATE capslock SET status=%s WHERE guildID=%s",
                            (new_status, self.guild.id)
                        )
                    else:
                        # Neu anlegen mit Default-Prozent
                        await cursor.execute(
                            "INSERT INTO capslock (guildID, percent, status) VALUES (%s,%s,%s)",
                            (self.guild.id, current_percent, new_status)
                        )

            await self.refresh_view(interaction)

        toggle_btn.callback = toggle_caps

        # ---------- SECTION ----------

        section = discord.ui.Section(
            discord.ui.TextDisplay(
                "## Caps-Filter\n\n"
                f"{status_emoji} **Status:** {status_text}\n"
                f"<:Astra_punkt:1141303896745201696> "
                f"Limit: **{current_percent}%**\n\n"
                "<:Astra_light_on:1141303864134467675> "
                "Nach Überschreitung wird die Nachricht entfernt."
            ),
            accessory=toggle_btn
        )

        container.add_item(section)

        # ---------- SELECT MENU (NUR WENN AKTIV) ----------

        if caps_enabled:
            options = [
                discord.SelectOption(
                    label=f"{i}%",
                    value=str(i),
                    default=(current_percent == i)
                )
                for i in range(10, 101, 10)
            ]

            percent_select = discord.ui.Select(
                placeholder="Prozent wählen...",
                min_values=1,
                max_values=1,
                options=options,
                custom_id="automod_config_percent_select"
            )

            async def percent_select_cb(interaction):
                value = int(percent_select.values[0])

                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute(
                            "UPDATE capslock SET percent=%s WHERE guildID=%s",
                            (value, self.guild.id)
                        )

                await self.refresh_view(interaction)

            percent_select.callback = percent_select_cb

            container.add_item(discord.ui.ActionRow(percent_select))

        container.add_item(discord.ui.Separator())

        # =====================================================
        # BLACKLIST (Beleidigungsfilter)
        # =====================================================

        # Status aus _load_data()
        blacklist_enabled = getattr(self, "blacklist_status", 0) == 1

        status_emoji = (
            "<:Astra_accept:1141303821176422460>"
            if blacklist_enabled else
            "<:Astra_x:1141303954555289600>"
        )

        status_text = "Aktiv" if blacklist_enabled else "Deaktiviert"

        # ---------- TOGGLE BUTTON ----------

        toggle_label = "Aus" if blacklist_enabled else "Ein"
        toggle_style = (
            discord.ButtonStyle.danger
            if blacklist_enabled else
            discord.ButtonStyle.success
        )

        toggle_blacklist = discord.ui.Button(
            label=toggle_label,
            style=toggle_style,
            custom_id="automod_config_toggle_button_2"
        )

        async def toggle_blacklist_cb(interaction):

            new_status = 0 if blacklist_enabled else 1

            if new_status == 1:
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute(
                            "SELECT channelID, COALESCE(status,1) FROM modlog WHERE serverID = %s",
                            (self.guild.id,)
                        )
                        result = await cursor.fetchone()

                        if (not result) or (len(result) > 1 and int(result[1]) == 0) or (result[0] is None):
                            embed = discord.Embed(
                                title="<:Astra_x:1141303954555289600> Modlog benötigt",
                                description=(
                                    "Um den **Beleidigungsfilter** zu aktivieren, muss ein **Modlog-Kanal** eingerichtet sein.\n\n"
                                    "Bitte richte erst einen Modlog mit `/modlog setup` ein."
                                ),
                                colour=discord.Colour.red()
                            )
                            return await interaction.response.send_message(embed=embed, ephemeral=True)

            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute(
                        "INSERT INTO blacklist_settings (serverID, status) "
                        "VALUES (%s,%s) "
                        "ON DUPLICATE KEY UPDATE status=%s",
                        (self.guild.id, new_status, new_status)
                    )

            # Cache invalidieren, damit der Bot den neuen Status sofort nutzt
            warn_cog = self.bot.get_cog("Warn")
            if warn_cog:
                try:
                    warn_cog._bl_cache.pop(self.guild.id, None)
                except Exception:
                    pass

            await self.refresh_view(interaction)

        toggle_blacklist.callback = toggle_blacklist_cb

        # ---------- SECTION ----------

        blacklist_section = discord.ui.Section(
            discord.ui.TextDisplay(
                "## Beleidigungsfilter\n\n"
                f"{status_emoji} Status: **{status_text}**\n\n"
                "<:Astra_light_on:1141303864134467675> "
                "Manueller Blacklist-Filter: Hier kannst du Wörter definieren, "
                "die auf deinem Server nicht erlaubt sind."
            ),
            accessory=toggle_blacklist
        )

        container.add_item(blacklist_section)

        # ---------- WORD MANAGEMENT BUTTONS ----------
        add_words_btn = discord.ui.Button(
            label="Wörter hinzufügen",
            emoji="➕",
            style=discord.ButtonStyle.primary,
            custom_id="automod_config_blacklist_add"
        )

        remove_words_btn = discord.ui.Button(
            label="Wörter entfernen",
            emoji="➖",
            style=discord.ButtonStyle.secondary,
            custom_id="automod_config_blacklist_remove"
        )

        show_words_btn = discord.ui.Button(
            label="Wörter anzeigen",
            emoji="📜",
            style=discord.ButtonStyle.secondary,
            custom_id="automod_config_blacklist_show"
        )

        async def invalidate_bl_cache():
            warn_cog = self.bot.get_cog("Warn")
            if warn_cog:
                try:
                    warn_cog._bl_cache.pop(self.guild.id, None)
                except Exception:
                    pass

        async def add_words_cb(interaction):
            if not (interaction.user.guild_permissions.administrator or interaction.user.id == self.invoker.id):
                return await interaction.response.send_message(
                    "<:Astra_x:1141303954555289600> Keine Berechtigung.", ephemeral=True
                )

            class AddWordsModal(discord.ui.Modal, title="Blacklist – Wörter hinzufügen"):
                words = discord.ui.TextInput(
                    label="Wörter (ein Wort pro Zeile)",
                    style=discord.TextStyle.paragraph,
                    placeholder="z.B.\nhurensohn\nbastard\narschloch",
                )

                def __init__(self, parent):
                    super().__init__()
                    self.parent = parent

                async def on_submit(self, inter: discord.Interaction):
                    lines = [s.strip() for s in str(self.words.value or "").splitlines()]
                    items = []
                    seen = set()
                    for s in lines:
                        if not s:
                            continue
                        s = s[:255]
                        key = s.casefold()
                        if key in seen:
                            continue
                        seen.add(key)
                        items.append(s)

                    if not items:
                        return await inter.response.send_message(
                            "<:Astra_x:1141303954555289600> Keine gültigen Wörter angegeben.",
                            ephemeral=True,
                        )

                    inserted = 0
                    async with self.parent.bot.pool.acquire() as conn:
                        async with conn.cursor() as cursor:
                            await cursor.execute(
                                "SELECT word FROM blacklist_words WHERE serverID=%s",
                                (self.parent.guild.id,)
                            )
                            existing = {str(w or "").casefold() for (w,) in (await cursor.fetchall() or [])}
                            for w in items:
                                if w.casefold() in existing:
                                    continue
                                await cursor.execute(
                                    "INSERT INTO blacklist_words (serverID, word) VALUES (%s,%s)",
                                    (self.parent.guild.id, w)
                                )
                                inserted += 1

                    await invalidate_bl_cache()
                    await inter.response.send_message(
                        f"<:Astra_accept:1141303821176422460> {inserted} Wort/Wörter hinzugefügt.",
                        ephemeral=True,
                    )

            await interaction.response.send_modal(AddWordsModal(self))

        async def remove_words_cb(interaction):
            if not (interaction.user.guild_permissions.administrator or interaction.user.id == self.invoker.id):
                return await interaction.response.send_message(
                    "<:Astra_x:1141303954555289600> Keine Berechtigung.", ephemeral=True
                )

            class RemoveWordsModal(discord.ui.Modal, title="Blacklist – Wörter entfernen"):
                words = discord.ui.TextInput(
                    label="Wörter (ein Wort pro Zeile)",
                    style=discord.TextStyle.paragraph,
                    placeholder="z.B.\nhurensohn\nbastard\narschloch",
                )

                def __init__(self, parent):
                    super().__init__()
                    self.parent = parent

                async def on_submit(self, inter: discord.Interaction):
                    lines = [s.strip() for s in str(self.words.value or "").splitlines()]
                    targets = {s.casefold() for s in lines if s.strip()}
                    if not targets:
                        return await inter.response.send_message(
                            "<:Astra_x:1141303954555289600> Keine gültigen Wörter angegeben.",
                            ephemeral=True,
                        )

                    deleted = 0
                    async with self.parent.bot.pool.acquire() as conn:
                        async with conn.cursor() as cursor:
                            await cursor.execute(
                                "SELECT word FROM blacklist_words WHERE serverID=%s",
                                (self.parent.guild.id,)
                            )
                            current = [str(w or "") for (w,) in (await cursor.fetchall() or [])]
                            to_delete = [w for w in current if w.casefold() in targets]
                            for w in to_delete:
                                await cursor.execute(
                                    "DELETE FROM blacklist_words WHERE serverID=%s AND word=%s",
                                    (self.parent.guild.id, w)
                                )
                                deleted += 1

                    await invalidate_bl_cache()
                    await inter.response.send_message(
                        f"<:Astra_accept:1141303821176422460> {deleted} Wort/Wörter entfernt.",
                        ephemeral=True,
                    )

            await interaction.response.send_modal(RemoveWordsModal(self))

        async def show_words_cb(interaction):
            if not (interaction.user.guild_permissions.administrator or interaction.user.id == self.invoker.id):
                return await interaction.response.send_message(
                    "<:Astra_x:1141303954555289600> Keine Berechtigung.", ephemeral=True
                )

            async with self.bot.pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute(
                        "SELECT word FROM blacklist_words WHERE serverID=%s ORDER BY word ASC",
                        (self.guild.id,)
                    )
                    rows = [str(w or "") for (w,) in (await cursor.fetchall() or [])]

            if not rows:
                # Zeige einen leeren Browser mit Rückkehr-Button
                await self._render_words_browser(interaction, [], 0)
                return

            # Zeige Wörter in einem Seiten-Browser innerhalb desselben Containers
            await self._render_words_browser(interaction, rows, 0)

        add_words_btn.callback = add_words_cb
        remove_words_btn.callback = remove_words_cb
        show_words_btn.callback = show_words_cb

        container.add_item(discord.ui.ActionRow(add_words_btn, remove_words_btn, show_words_btn))
        self.add_item(container)

    # =========================================================
    # REFRESH
    # =========================================================

    async def refresh_view(self, interaction: discord.Interaction):
        await self._load_data()
        self._build()
        await interaction.response.edit_message(view=self)

    # =========================================================
    # BLACKLIST-WÖRTER – SEITENANSICHT IM KONFIG-CONTAINER
    # =========================================================

    async def _render_words_browser(self, interaction: discord.Interaction, words: list[str], page: int = 0):
        """Ersetzt den aktuellen Config-Container temporär durch eine paginierte Liste
        der Blacklist-Wörter – optisch an den Haupt-Container angelehnt.
        Navigation: Zurück, ◀️, ▶️. Rückkehr zum ursprünglichen Container jederzeit möglich.
        """
        # State zwischenspeichern
        self._words_browser_state = {
            "words": list(words or []),
            "page": max(0, int(page or 0))
        }

        PAGE_SIZE = 30

        def get_total_pages() -> int:
            return max(1, (len(self._words_browser_state["words"]) + PAGE_SIZE - 1) // PAGE_SIZE)

        def slice_page(p: int) -> list[str]:
            start = p * PAGE_SIZE
            end = start + PAGE_SIZE
            return self._words_browser_state["words"][start:end]

        # View neu aufbauen
        self.clear_items()

        container = discord.ui.Container(
            accent_color=get_current_colour().value
        )

        total = len(self._words_browser_state["words"])
        total_pages = get_total_pages()
        cur_page = max(0, min(self._words_browser_state["page"], total_pages - 1))
        self._words_browser_state["page"] = cur_page

        # Status-Emoji/Texte wie im Hauptcontainer
        blacklist_enabled = getattr(self, "blacklist_status", 0) == 1
        status_emoji = (
            "<:Astra_accept:1141303821176422460>" if blacklist_enabled else "<:Astra_x:1141303954555289600>"
        )
        status_text = "Aktiv" if blacklist_enabled else "Deaktiviert"

        # Header (gleiche Stilistik wie Hauptansicht)
        header = (
            "# Automod Konfiguration – Blacklist\n\n"
            "## Wörter anzeigen\n\n"
            f"{status_emoji} Status: **{status_text}**\n\n"
            f"<:Astra_punkt:1141303896745201696> Insgesamt **{total}** Wörter\n"
            f"<:Astra_punkt:1141303896745201696> Seite **{cur_page + 1}/{total_pages}**\n\n"
            "<:Astra_light_on:1141303864134467675> Benutze die Navigation unten, um zu blättern."
        )

        container.add_item(discord.ui.TextDisplay(header))
        container.add_item(discord.ui.Separator())

        # Seite rendern
        page_words = slice_page(cur_page)
        if page_words:
            # Bullets an die im Container bereits genutzten Emojis anlehnen
            lines = "\n".join(
                f"<:Astra_punkt:1141303896745201696> {discord.utils.escape_markdown(w)}" for w in page_words
            )
        else:
            lines = "<:Astra_x:1141303954555289600> Keine Wörter hinterlegt."

        container.add_item(discord.ui.TextDisplay(lines))
        container.add_item(discord.ui.Separator())

        # Navigation
        back_btn = discord.ui.Button(
            label="Zurück zur Konfiguration",
            # Pfeil bleibt als Navigationssymbol bestehen, Inhalt nutzt Astra-Emojis
            emoji="◀️",
            style=discord.ButtonStyle.secondary,
            custom_id="automod_words_back"
        )

        prev_btn = discord.ui.Button(
            label="Zurück",
            emoji="◀️",
            style=discord.ButtonStyle.secondary,
            disabled=(cur_page <= 0),
            custom_id="automod_words_prev"
        )

        next_btn = discord.ui.Button(
            label="Weiter",
            emoji="▶️",
            style=discord.ButtonStyle.secondary,
            disabled=(cur_page >= total_pages - 1),
            custom_id="automod_words_next"
        )

        page_indicator = discord.ui.Button(
            label=f"Seite {cur_page + 1}/{total_pages}",
            style=discord.ButtonStyle.secondary,
            disabled=True
        )

        async def back_cb(inter: discord.Interaction):
            # Ursprünglichen Container wiederherstellen
            await self.refresh_view(inter)

        async def prev_cb(inter: discord.Interaction):
            self._words_browser_state["page"] = max(0, self._words_browser_state["page"] - 1)
            await self._render_words_browser(inter, self._words_browser_state["words"], self._words_browser_state["page"])

        async def next_cb(inter: discord.Interaction):
            self._words_browser_state["page"] = min(get_total_pages() - 1, self._words_browser_state["page"] + 1)
            await self._render_words_browser(inter, self._words_browser_state["words"], self._words_browser_state["page"])

        back_btn.callback = back_cb
        prev_btn.callback = prev_cb
        next_btn.callback = next_cb

        container.add_item(discord.ui.ActionRow(back_btn, prev_btn, page_indicator, next_btn))

        self.add_item(container)

        # Aktuelle Nachricht bearbeiten
        try:
            await interaction.response.edit_message(view=self)
        except discord.InteractionResponded:
            await interaction.edit_original_response(view=self)


@app_commands.guild_only()
class Automod(app_commands.Group):

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        super().__init__(
            name="automod",
            description="Konfiguriere das Automod-System"
        )

    # =====================================================
    # SETUP
    # =====================================================

    @app_commands.command(
        name="setup",
        description="Starte das interaktive Automod Setup."
    )
    @app_commands.checks.cooldown(1, 5, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup(self, interaction: discord.Interaction):

        view = AutomodSetupView(self.bot, interaction.user)
        started = await view.start(interaction)

        if not started:
            return  # ← KEIN Modlog senden

        # ── MODLOG ──
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT channelID FROM modlog WHERE serverID = %s",
                    (interaction.guild.id,)
                )
                modlog = await cursor.fetchone()

                if modlog:
                    channel = interaction.guild.get_channel(int(modlog[0]))
                    if channel:
                        embed = discord.Embed(
                            title="⚙️ Automod Setup gestartet",
                            description=f"{interaction.user} (`{interaction.user.id}`) hat das Setup gestartet.",
                            colour=discord.Colour.red(),
                            timestamp=discord.utils.utcnow()
                        )
                        await channel.send(embed=embed)

    # =====================================================
    # CONFIG
    # =====================================================

    @app_commands.command(
        name="config",
        description="Öffne das Automod Kontrollpanel."
    )
    @app_commands.checks.cooldown(1, 5, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.checks.has_permissions(manage_guild=True)
    async def config(self, interaction: discord.Interaction):

        view = AutomodConfigView(
            self.bot,
            interaction.user,
            interaction.guild
        )

        await view.start(interaction)

    # =====================================================
    # RESET
    # =====================================================

    @app_commands.command(
        name="reset",
        description="Setze das gesamte Automod-System zurück."
    )
    @app_commands.checks.cooldown(1, 10, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.checks.has_permissions(administrator=True)
    async def reset(self, interaction: discord.Interaction):

        class ConfirmReset(ui.View):

            def __init__(self, bot):
                super().__init__(timeout=30)
                self.bot = bot

            @ui.button(label="Bestätigen", style=discord.ButtonStyle.danger)
            async def confirm(self, inter: discord.Interaction, button: ui.Button):

                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute(
                            "DELETE FROM automod WHERE guildID=%s",
                            (inter.guild.id,)
                        )
                        await cursor.execute(
                            "DELETE FROM capslock WHERE guildID=%s",
                            (inter.guild.id,)
                        )
                        await cursor.execute(
                            "DELETE FROM blacklist_settings WHERE serverID=%s",
                            (inter.guild.id,)
                        )
                        await cursor.execute(
                            "DELETE FROM blacklist_words WHERE serverID=%s",
                            (inter.guild.id,)
                        )

                await inter.response.edit_message(
                    content="🗑️ Automod wurde vollständig zurückgesetzt.",
                    view=None
                )

                # ── MODLOG ──
                async with self.bot.pool.acquire() as conn:
                    async with conn.cursor() as cursor:
                        await cursor.execute(
                            "SELECT channelID FROM modlog WHERE serverID = %s",
                            (inter.guild.id,)
                        )
                        modlog = await cursor.fetchone()

                        if modlog:
                            channel = inter.guild.get_channel(int(modlog[0]))
                            if channel:
                                embed = discord.Embed(
                                    title="🗑️ Automod Reset",
                                    description=f"{inter.user} (`{inter.user.id}`) hat Automod zurückgesetzt.",
                                    colour=discord.Colour.red(),
                                    timestamp=discord.utils.utcnow()
                                )
                                await channel.send(embed=embed)

            @ui.button(label="Abbrechen", style=discord.ButtonStyle.secondary)
            async def cancel(self, inter: discord.Interaction, button: ui.Button):
                await inter.response.edit_message(
                    content="Reset abgebrochen.",
                    view=None
                )

        await interaction.response.send_message(
            "⚠️ Möchtest du wirklich ALLE Automod-Regeln löschen?",
            view=ConfirmReset(self.bot),
            ephemeral=True
        )


# =========================================================
# ===================== AUTOMOD COG =======================
# =========================================================

@app_commands.context_menu(name="Warn")
async def warn_user_context(interaction: discord.Interaction, member: discord.Member):
    if not interaction.user.guild_permissions.moderate_members:
        return await interaction.response.send_message("❌ Keine Rechte.", ephemeral=True)

    class WarnModal(discord.ui.Modal, title="User verwarnen"):

        reason = discord.ui.TextInput(label="Grund", required=True)

        async def on_submit(self, inter: discord.Interaction):

            async with interaction.client.pool.acquire() as conn:
                async with conn.cursor() as cursor:

                    # WARN COUNT / NEXT ID
                    await cursor.execute(
                        "SELECT COALESCE(MAX(warnID), 0) FROM warns WHERE userID=%s AND guildID=%s",
                        (member.id, interaction.guild.id)
                    )
                    count_row = await cursor.fetchone()
                    max_warns = count_row[0] if count_row else 0

                    warnid = max_warns + 1

                    await cursor.execute(
                        "INSERT INTO warns (guildID, userID, reason, warnID) VALUES (%s,%s,%s,%s)",
                        (interaction.guild.id, member.id, self.reason.value, warnid)
                    )

                    # RESPONSE (IDENTISCH)
                    title = "Neue Verwarnung" if warnid == 1 else "Verwarnung hinzugefügt"

                    embed = discord.Embed(
                        title=title,
                        description=(
                            f"Der User {member.mention} wurde mit der Warn-ID ``{warnid}``\n\n"
                            f"📄 **Grund:** `{self.reason.value}`\n\n"
                            f"Nutze `/warn`, um weitere Verwarnungen zu vergeben."
                        ),
                        color=discord.Color.red()
                    )

                    await inter.response.send_message(embed=embed)

                    # MODLOG (IDENTISCH)
                    await cursor.execute(
                        "SELECT channelID FROM modlog WHERE serverID=%s",
                        (interaction.guild.id,)
                    )
                    modlog = await cursor.fetchone()

                    if modlog:
                        channel = interaction.guild.get_channel(int(modlog[0]))
                        if channel:
                            log_embed = discord.Embed(
                                colour=discord.Colour.orange(),
                                description=f"{member} (`{member.id}`) wurde verwarnt."
                            )
                            log_embed.add_field(name="👤 Member", value=member.mention, inline=False)
                            log_embed.add_field(
                                name="👮 Moderator",
                                value=f"{interaction.user} (`{interaction.user.id}`)",
                                inline=False
                            )
                            log_embed.add_field(name="📄 Grund", value=self.reason.value, inline=False)
                            log_embed.set_author(name=member, icon_url=member.avatar)
                            await channel.send(embed=log_embed)

                    # AUTOMOD (IDENTISCH)
                    await cursor.execute(
                        "SELECT action, warns, timeout_seconds FROM automod WHERE guildID=%s",
                        (interaction.guild.id,)
                    )
                    rules = await cursor.fetchall()

                    if not rules:
                        return

                    rules = sorted(rules, key=lambda x: int(x[1]), reverse=True)

                    for action, warn_limit, timeout_seconds in rules:
                        if warnid >= int(warn_limit):

                            if modlog:
                                channel = interaction.guild.get_channel(int(modlog[0]))
                                if channel:
                                    auto_embed = discord.Embed(
                                        title="🤖 Automod ausgelöst",
                                        colour=discord.Colour.dark_orange(),
                                        timestamp=discord.utils.utcnow()
                                    )
                                    auto_embed.add_field(name="👤 Member", value=member.mention, inline=False)
                                    auto_embed.add_field(
                                        name="📊 Verwarnungen",
                                        value=f"{warnid} / {warn_limit}",
                                        inline=True
                                    )
                                    auto_embed.add_field(name="⚙️ Aktion", value=action, inline=True)
                                    auto_embed.add_field(name="🔔 Auslöser", value="Warn-System", inline=False)
                                    await channel.send(embed=auto_embed)

                            if action == "Kick":
                                await member.kick(reason="Automod")

                            elif action == "Ban":
                                await member.ban(reason="Automod")

                            elif action == "Timeout":
                                duration = timeout_seconds if timeout_seconds else 30
                                await member.timeout(
                                    timedelta(seconds=int(duration)),
                                    reason="Automod"
                                )

                            break

    await interaction.response.send_modal(WarnModal())


@app_commands.context_menu(name="Unwarn")
async def unwarn_user_context(interaction: discord.Interaction, member: discord.Member):
    if not interaction.user.guild_permissions.moderate_members:
        await interaction.response.send_message("❌ Keine Rechte.", ephemeral=True)
        return

    class UnwarnModal(discord.ui.Modal, title="Warn entfernen"):

        warnid = discord.ui.TextInput(label="Warn ID (oder 'alle')", required=True)

        async def on_submit(self, inter: discord.Interaction):
            async with interaction.client.pool.acquire() as conn:
                async with conn.cursor() as cursor:
                    val = self.warnid.value.strip()
                    if val.lower() in ("alle", "all", "*"):
                        await cursor.execute(
                            "DELETE FROM warns WHERE guildID=%s AND userID=%s",
                            (interaction.guild.id, member.id)
                        )
                        if cursor.rowcount > 0:
                            embed = discord.Embed(
                                title="Verwarnungen gelöscht",
                                description=(
                                    f"Es wurden alle Verwarnungen ({cursor.rowcount}) des Users {member.mention} "
                                    f"gelöscht.\nUm jemanden zu warnen nutze `/warn`."
                                ),
                                color=discord.Color.green()
                            )
                        else:
                            embed = discord.Embed(
                                title="Keine aktuellen Verwarnungen",
                                description=(
                                    f"Es gibt aktuell keine Verwarnungen für den User {member.mention}!\n"
                                    f"Um jemanden zu warnen nutze `/warn`."
                                ),
                                color=discord.Color.green()
                            )
                    else:
                        await cursor.execute(
                            "DELETE FROM warns WHERE guildID=%s AND warnID=%s AND userID=%s",
                            (interaction.guild.id, val, member.id)
                        )

                        if cursor.rowcount > 0:
                            embed = discord.Embed(
                                title="Verwarnung gelöscht",
                                description=(
                                    f"Die Verwarnung des Users {member.mention} mit der ID: ``{val}`` "
                                    f"wurde gelöscht.\nUm jemanden zu warnen nutze `/warn`."
                                ),
                                color=discord.Color.green()
                            )
                        else:
                            embed = discord.Embed(
                                title="Keine aktuellen Verwarnungen",
                                description=(
                                    f"Es gibt aktuell keine Verwarnungen für den User {member.mention} "
                                    f"mit der WarnID: ``{val}``!\nUm jemanden zu warnen nutze `/warn`."
                                ),
                                color=discord.Color.green()
                            )

                    await inter.response.send_message(embed=embed)

    # ⚠️ DIREKT reagieren – nichts davor!
    await interaction.response.send_modal(UnwarnModal())


class Warn(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Cache: guild_id -> {"ts": epoch, "enabled": int(0/1), "words": set[str], "regex": Pattern}
        self._bl_cache: dict[int, dict] = {}
        self._bl_ttl_seconds = 30

    async def cog_load(self):
        # Keine KI-Initialisierung mehr erforderlich.
        # Sicherstellen, dass der Cache leer ist beim Laden.
        self._bl_cache.clear()

    async def cog_unload(self):
        # Keine KI-Resourcen mehr zu schließen.
        self._bl_cache.clear()

    # =============================
    # Blacklist-Utilities
    # =============================
    def _compile_blacklist_regex(self, words: list[str]) -> re.Pattern | None:
        cleaned = []
        for w in words:
            s = str(w).strip()
            if not s:
                continue
            # Escape für Regex und Begrenzung der Länge
            s = re.escape(s[:255])
            cleaned.append(s)
        if not cleaned:
            return None
        # Wortgrenzen nutzen, um unbeabsichtigte Teiltreffer zu vermeiden
        # Wichtig: nur eine Backslash-Ebene für \b, damit der Regex-Engine die Wortgrenze erkennt
        pattern = r"(?:\b(?:" + "|".join(cleaned) + r")\b)"
        try:
            return re.compile(pattern, re.IGNORECASE | re.UNICODE)
        except re.error:
            return None

    async def _get_blacklist(self, guild_id: int) -> tuple[int, list[str], re.Pattern | None]:
        now = time.time()
        cached = self._bl_cache.get(guild_id)
        if cached and (now - cached.get("ts", 0)) <= self._bl_ttl_seconds:
            return int(cached.get("enabled", 0)), list(cached.get("words", [])), cached.get("regex")

        enabled = 0
        words: list[str] = []
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT status FROM blacklist_settings WHERE serverID=%s",
                    (guild_id,),
                )
                row = await cursor.fetchone()
                enabled = int(row[0]) if row else 0

                await cursor.execute(
                    "SELECT word FROM blacklist_words WHERE serverID=%s",
                    (guild_id,),
                )
                words = [str(w or "") for (w,) in (await cursor.fetchall() or [])]

        regex = self._compile_blacklist_regex(words)
        self._bl_cache[guild_id] = {"ts": now, "enabled": enabled, "words": words, "regex": regex}
        return enabled, words, regex

    async def execute_automod_action(
            self,
            guild: discord.Guild,
            member: discord.Member,
            reason: str,
            log_channel: Optional[discord.TextChannel] = None,
    ) -> None:
        """Speichert einen KI-Verstoß als Warnung und prüft die Automod-Eskalation."""

        # 1. Nächste Warn-ID bestimmen und Warnung speichern.
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT COALESCE(MAX(warnID), 0)
                    FROM warns
                    WHERE userID = %s
                      AND guildID = %s
                    """,
                    (member.id, guild.id),
                )
                count_row = await cursor.fetchone()
                warnid = (int(count_row[0]) if count_row and count_row[0] is not None else 0) + 1

                await cursor.execute(
                    """
                    INSERT INTO warns (guildID, userID, reason, warnID)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (guild.id, member.id, reason, warnid),
                )

                # 2. Verwarnung im Modlog protokollieren.
                if log_channel is None:
                    await cursor.execute(
                        "SELECT channelID FROM modlog WHERE serverID = %s",
                        (guild.id,),
                    )
                    modlog_row = await cursor.fetchone()
                    if modlog_row:
                        log_channel = guild.get_channel(int(modlog_row[0]))

                if log_channel is not None:
                    warn_embed = discord.Embed(
                        colour=discord.Colour.orange(),
                        description=f"{member} (`{member.id}`) wurde automatisch verwarnt.",
                        timestamp=discord.utils.utcnow(),
                    )
                    warn_embed.add_field(
                        name="👤 User",
                        value=member.mention,
                        inline=False,
                    )
                    warn_embed.add_field(
                        name="📄 Grund",
                        value=reason[:1024],
                        inline=False,
                    )
                    warn_embed.add_field(
                        name="📊 Warn-ID",
                        value=str(warnid),
                        inline=True,
                    )
                    warn_embed.set_author(
                        name=member,
                        icon_url=member.display_avatar.url,
                    )
                    await log_channel.send(embed=warn_embed)

                # 3. Eskalationsregeln laden.
                await cursor.execute(
                    """
                    SELECT action, warns, timeout_seconds
                    FROM automod
                    WHERE guildID = %s
                    """,
                    (guild.id,),
                )
                rules = await cursor.fetchall()

        if not rules:
            return

        # Höchste erreichte Warn-Schwelle zuerst ausführen.
        rules = sorted(rules, key=lambda row: int(row[1]), reverse=True)

        for action, warn_limit, timeout_seconds in rules:
            warn_limit = int(warn_limit)
            if warnid < warn_limit:
                continue

            action_name = str(action).strip().capitalize()
            automod_reason = "Automod: Blacklist-Filter"

            if action_name == "Kick":
                await member.kick(reason=automod_reason)
            elif action_name == "Ban":
                await member.ban(reason=automod_reason)
            elif action_name == "Timeout":
                duration = int(timeout_seconds or 30)
                duration = max(1, min(duration, 2_419_200))
                await member.timeout(
                    timedelta(seconds=duration),
                    reason=automod_reason,
                )
            else:
                logger.warning(
                    "Unbekannte Automod-Aktion '%s' für Guild %s",
                    action,
                    guild.id,
                )
                break

            # 4. Ausgelöste Eskalation protokollieren.
            if log_channel is not None:
                auto_embed = discord.Embed(
                    title="🤖 Automod ausgelöst",
                    colour=discord.Colour.dark_orange(),
                    timestamp=discord.utils.utcnow(),
                )
                auto_embed.add_field(
                    name="👤 Member",
                    value=member.mention,
                    inline=False,
                )
                auto_embed.add_field(
                    name="📊 Verwarnungen",
                    value=f"{warnid} / {warn_limit}",
                    inline=True,
                )
                auto_embed.add_field(
                    name="⚙️ Aktion",
                    value=action_name,
                    inline=True,
                )
                auto_embed.add_field(
                    name="🔔 Auslöser",
                    value="Blacklist-Filter",
                    inline=False,
                )
                await log_channel.send(embed=auto_embed)

            # Pro Verstoß nur die höchste erreichte Eskalationsstufe.
            break

    @commands.Cog.listener()
    async def on_message(self, msg: discord.Message) -> None:
        if msg.author.bot or msg.guild is None:
            return

        # Admin/Owner-Ausnahme: Server-Owner und Mitglieder mit Administrator-Recht
        # sollen nicht vom Automod (Caps/Blacklist) betroffen sein.
        try:
            perms = getattr(msg.author, "guild_permissions", None)
            is_admin = bool(perms and getattr(perms, "administrator", False))
        except Exception:
            is_admin = False

        if msg.author.id == msg.guild.owner_id or is_admin:
            return

        caps_triggered = False

        # ---------------------------------------------------------
        # CAPS FILTER
        # ---------------------------------------------------------
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                if msg.author.id != msg.guild.owner_id:
                    await cursor.execute(
                        "SELECT percent FROM capslock WHERE guildID = %s AND status = 1",
                        (msg.guild.id,),
                    )
                    caps_row = await cursor.fetchone()

                    if caps_row and len(msg.content) >= 6:
                        percent_limit = int(caps_row[0])
                        uppercase_count = sum(
                            1 for char in msg.content if char.isupper()
                        )
                        uppercase_percent = (
                                                    uppercase_count / len(msg.content)
                                            ) * 100

                        if round(uppercase_percent) > percent_limit:
                            caps_triggered = True

                            reason = (
                                f"{msg.author.name} überschritt das Caps-Limit von "
                                f"`{percent_limit}%`. Die Nachricht hatte "
                                f"`{round(uppercase_percent)}%` Großbuchstaben!"
                            )

                            caps_embed = discord.Embed(
                                title="Bitte unterlasse übermäßige Caps!",
                                description=(
                                    f"Die Nachricht hatte `{round(uppercase_percent)}%` "
                                    f"Großbuchstaben.\nDu wurdest verwarnt {msg.author.mention}!"
                                ),
                                colour=discord.Colour.red(),
                                timestamp=discord.utils.utcnow(),
                            )
                            caps_embed.set_author(
                                name=msg.author,
                                icon_url=msg.author.display_avatar.url,
                            )
                            caps_embed.add_field(
                                name=f"User: {msg.author}",
                                value=f"Nachricht: {msg.content[:1024]}",
                                inline=False,
                            )
                            caps_embed.set_footer(
                                text=f"User: {msg.author} | ID: {msg.author.id}"
                            )

                            try:
                                await msg.channel.send(embed=caps_embed)
                            except discord.HTTPException:
                                pass

                            if hasattr(self.bot, "automod_deleted_messages"):
                                self.bot.automod_deleted_messages.add(msg.id)

                            try:
                                await msg.delete()
                            except discord.HTTPException:
                                pass

                            await cursor.execute(
                                "SELECT COALESCE(MAX(warnID), 0) "
                                "FROM warns WHERE userID = %s AND guildID = %s",
                                (msg.author.id, msg.guild.id),
                            )
                            warn_row = await cursor.fetchone()
                            warn_id = (warn_row[0] if warn_row else 0) + 1

                            await cursor.execute(
                                "INSERT INTO warns (guildID, userID, reason, warnID) "
                                "VALUES (%s, %s, %s, %s)",
                                (msg.guild.id, msg.author.id, reason, warn_id),
                            )

                            await cursor.execute(
                                "SELECT channelID FROM modlog WHERE serverID = %s",
                                (msg.guild.id,),
                            )
                            modlog_row = await cursor.fetchone()

                            if modlog_row:
                                modlog_channel = msg.guild.get_channel(
                                    int(modlog_row[0])
                                )
                                if modlog_channel:
                                    log_embed = discord.Embed(
                                        colour=discord.Colour.orange(),
                                        description=(
                                            f"Der User {msg.author} (`{msg.author.id}`) "
                                            "wurde verwarnt."
                                        ),
                                    )
                                    log_embed.add_field(
                                        name="👤 User:",
                                        value=msg.author.mention,
                                        inline=False,
                                    )
                                    log_embed.add_field(
                                        name="👮 Moderator:",
                                        value=f"{self.bot.user} (`{self.bot.user.id}`)",
                                        inline=False,
                                    )
                                    log_embed.add_field(
                                        name="📄 Grund:",
                                        value=reason,
                                        inline=False,
                                    )
                                    log_embed.set_author(
                                        name=msg.author,
                                        icon_url=msg.author.display_avatar.url,
                                    )
                                    try:
                                        await modlog_channel.send(embed=log_embed)
                                    except discord.HTTPException:
                                        pass

                # ---------------------------------------------------------
                # BLACKLIST PRÜFUNG (manuell, ohne KI)
                # ---------------------------------------------------------
                await cursor.execute(
                    "SELECT channelID FROM modlog WHERE serverID = %s",
                    (msg.guild.id,),
                )
                modlog_row = await cursor.fetchone()

        # Caps-Nachrichten wurden bereits behandelt und gelöscht.
        # Sie dürfen nicht zusätzlich durch die KI moderiert werden.
        if caps_triggered:
            return

        enabled, words, regex = await self._get_blacklist(msg.guild.id)
        if enabled != 1 or not regex:
            return

        content = msg.content or ""
        m = regex.search(content)
        if not m:
            return

        matched_word = m.group(0)
        reason = (
            "Nachricht enthielt ein durch den Blacklist-Filter gesperrtes Wort: "
            f"`{matched_word}`"
        )

        log_channel = None

        if modlog_row:
            log_channel = msg.guild.get_channel(int(modlog_row[0]))

        if hasattr(self.bot, "automod_deleted_messages"):
            self.bot.automod_deleted_messages.add(msg.id)

        try:
            await msg.delete()
        except discord.HTTPException:
            logger.warning(
                "KI-Verstoß konnte nicht gelöscht werden "
                "(Guild %s, Message %s)",
                msg.guild.id,
                msg.id,
            )

        # ---------------------------------------------------------
        # WARNUNG AN DEN USER
        # ---------------------------------------------------------
        warning_embed = discord.Embed(
            title="Bitte unterlasse Beleidigungen!",
            description=(
                f"{msg.author.mention}, deine Nachricht wurde als Beleidigung "
                "eingestuft und deshalb entfernt."
            ),
            colour=discord.Colour.red(),
            timestamp=discord.utils.utcnow(),
        )
        warning_embed.set_author(
            name=msg.author,
            icon_url=msg.author.display_avatar.url,
        )

        try:
            warning_message = await msg.channel.send(embed=warning_embed)
        except discord.HTTPException:
            warning_message = None

        # ---------------------------------------------------------
        # VERSTOSS AN WARN-/ESKALATIONSSYSTEM ÜBERGEBEN
        # ---------------------------------------------------------
        try:
            await self.execute_automod_action(
                msg.guild,
                msg.author,
                reason,
                log_channel,
            )
        except Exception:
            logger.exception(
                "KI-Verstoß konnte nicht an das Automod-System "
                "übergeben werden (Guild %s, User %s)",
                msg.guild.id,
                msg.author.id,
            )

        # ---------------------------------------------------------
        # WARNUNG NACH 7 SEKUNDEN ENTFERNEN
        # ---------------------------------------------------------
        if warning_message:
            await asyncio.sleep(7)

            try:
                await warning_message.delete()
            except discord.HTTPException:
                pass

    @app_commands.command(name="warn", description="Warne einen User.")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 5, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warn(self, interaction: discord.Interaction, member: discord.Member, reason: str):
        """Warne einen User."""
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:

                # ─────────────────────────────
                # WARN COUNT / NEXT ID HOLEN
                # ─────────────────────────────
                await cursor.execute(
                    "SELECT COALESCE(MAX(warnID), 0) FROM warns WHERE userID=%s AND guildID=%s",
                    (member.id, interaction.guild.id)
                )
                count_row = await cursor.fetchone()
                max_warns = count_row[0] if count_row else 0

                warnid = max_warns + 1

                await cursor.execute(
                    "INSERT INTO warns (guildID, userID, reason, warnID) VALUES (%s,%s,%s,%s)",
                    (interaction.guild.id, member.id, reason, warnid)
                )

                # ─────────────────────────────
                # RESPONSE EMBED
                # ─────────────────────────────
                title = "Neue Verwarnung" if warnid == 1 else "Verwarnung hinzugefügt"

                embed = discord.Embed(
                    title=title,
                    description=(
                        f"Der User {member.mention} wurde mit der Warn-ID ``{warnid}``\n\n"
                        f"📄 **Grund:** `{reason}`\n\n"
                        f"Nutze `/warn`, um weitere Verwarnungen zu vergeben."
                    ),
                    color=discord.Color.red()
                )

                await interaction.response.send_message(embed=embed)

                # ─────────────────────────────
                # MODLOG
                # ─────────────────────────────
                await cursor.execute(
                    "SELECT channelID FROM modlog WHERE serverID=%s",
                    (interaction.guild.id,)
                )
                modlog = await cursor.fetchone()

                if modlog:
                    channel = interaction.guild.get_channel(int(modlog[0]))
                    if channel:
                        log_embed = discord.Embed(
                            colour=discord.Colour.orange(),
                            description=f"{member} (`{member.id}`) wurde verwarnt."
                        )
                        log_embed.add_field(name="👤 Member", value=member.mention, inline=False)
                        log_embed.add_field(
                            name="👮 Moderator",
                            value=f"{interaction.user} (`{interaction.user.id}`)",
                            inline=False
                        )
                        log_embed.add_field(name="📄 Grund", value=reason, inline=False)
                        log_embed.set_author(name=member, icon_url=member.avatar)
                        await channel.send(embed=log_embed)

                # ─────────────────────────────
                # AUTOMOD CHECK (ESKALIEREND)
                # ─────────────────────────────
                await cursor.execute(
                    "SELECT action, warns, timeout_seconds FROM automod WHERE guildID=%s",
                    (interaction.guild.id,)
                )
                rules = await cursor.fetchall()

                if not rules:
                    return

                # höchste Regel zuerst
                rules = sorted(rules, key=lambda x: int(x[1]), reverse=True)

                for action, warn_limit, timeout_seconds in rules:
                    if warnid >= int(warn_limit):

                        # Automod Log
                        if modlog:
                            channel = interaction.guild.get_channel(int(modlog[0]))
                            if channel:
                                auto_embed = discord.Embed(
                                    title="🤖 Automod ausgelöst",
                                    colour=discord.Colour.dark_orange(),
                                    timestamp=discord.utils.utcnow()
                                )
                                auto_embed.add_field(name="👤 Member", value=member.mention, inline=False)
                                auto_embed.add_field(
                                    name="📊 Verwarnungen",
                                    value=f"{warnid} / {warn_limit}",
                                    inline=True
                                )
                                auto_embed.add_field(name="⚙️ Aktion", value=action, inline=True)
                                auto_embed.add_field(name="🔔 Auslöser", value="Warn-System", inline=False)
                                await channel.send(embed=auto_embed)

                        # Aktion ausführen (nur höchste!)
                        if action == "Kick":
                            await member.kick(reason="Automod")

                        elif action == "Ban":
                            await member.ban(reason="Automod")

                        elif action == "Timeout":
                            duration = timeout_seconds if timeout_seconds else 30
                            await member.timeout(
                                timedelta(seconds=int(duration)),
                                reason="Automod"
                            )

                        break  # ← nur höchste Regel!

    @app_commands.command(name="unwarn", description="Entferne Verwarnungen von einem User.")
    @app_commands.describe(
        member="Der User, dessen Verwarnung(en) entfernt werden sollen.",
        warnid="Die spezifische Warn-ID, die gelöscht werden soll.",
        alle="Setze auf True, um alle Verwarnungen des Users zu löschen."
    )
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 5, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.checks.has_permissions(moderate_members=True)
    async def unwarn(
            self,
            interaction: discord.Interaction,
            member: discord.Member,
            warnid: Optional[int] = None,
            alle: Optional[bool] = False
    ):
        """Entferne Verwarnungen von einem User."""
        if not alle and warnid is None:
            embed = discord.Embed(
                title="Ungültige Eingabe",
                description="Bitte gib entweder eine `warnid` an oder setze `alle` auf `True`, um alle Verwarnungen zu löschen.",
                color=discord.Color.red()
            )
            return await interaction.response.send_message(embed=embed, ephemeral=True)

        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                if alle:
                    await cursor.execute(
                        "DELETE FROM warns WHERE guildID=%s AND userID=%s",
                        (interaction.guild.id, member.id)
                    )
                    if cursor.rowcount > 0:
                        embed = discord.Embed(
                            title="Verwarnungen gelöscht",
                            description=(
                                f"Es wurden alle Verwarnungen ({cursor.rowcount}) des Users {member.mention} "
                                f"gelöscht.\nUm jemanden zu warnen nutze `/warn`."
                            ),
                            color=discord.Color.green()
                        )
                    else:
                        embed = discord.Embed(
                            title="Keine aktuellen Verwarnungen",
                            description=(
                                f"Es gibt aktuell keine Verwarnungen für den User {member.mention}!\n"
                                f"Um jemanden zu warnen nutze `/warn`."
                            ),
                            color=discord.Color.green()
                        )
                else:
                    await cursor.execute(
                        "DELETE FROM warns WHERE guildID=%s AND warnID=%s AND userID=%s",
                        (interaction.guild.id, warnid, member.id)
                    )

                    if cursor.rowcount > 0:
                        embed = discord.Embed(
                            title="Verwarnung gelöscht",
                            description=(
                                f"Die Verwarnung des Users {member.mention} mit der ID: ``{warnid}`` "
                                f"wurde gelöscht.\nUm jemanden zu warnen nutze `/warn`."
                            ),
                            color=discord.Color.green()
                        )
                    else:
                        embed = discord.Embed(
                            title="Keine aktuellen Verwarnungen",
                            description=(
                                f"Es gibt aktuell keine Verwarnungen für den User {member.mention} "
                                f"mit der WarnID: ``{warnid}``!\nUm jemanden zu warnen nutze `/warn`."
                            ),
                            color=discord.Color.green()
                        )

                await interaction.response.send_message(embed=embed)

    @app_commands.command(name="warns", description="Erhalte eine Liste mit allen Warns eines Users.")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 5, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.checks.has_permissions(moderate_members=True)
    async def warns(self, interaction: discord.Interaction, member: discord.Member):
        """Erhalte eine Liste mit allen Warns eines Users."""
        async with self.bot.pool.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(
                    "SELECT reason, warnID FROM warns WHERE guildID=%s AND userID=%s",
                    (interaction.guild.id, member.id)
                )
                result = await cursor.fetchall()

                if not result:
                    embed = discord.Embed(
                        title=f"Verwarnungen für {member.name}, {member.id}",
                        description=(
                            f"Der User {member.name} hat keine Verwarnungen.\n"
                            f"Um jemanden zu warnen nutze `/warn`."
                        ),
                        color=discord.Color.blue()
                    )
                else:
                    embed = discord.Embed(
                        title=f"Verwarnungen für {member.name}, {member.id}",
                        description=(
                            "Um jemanden zu warnen nutze `/warn`.\n"
                            "Um jemanden eine Verwarnung zu entfernen nutze `/unwarn`."
                        ),
                        color=discord.Color.blue(),
                        timestamp=discord.utils.utcnow()
                    )
                    embed.set_author(name=interaction.user, icon_url=interaction.user.avatar)

                    for reason, warnID in result:
                        embed.add_field(
                            name=f"WarnID: {warnID}",
                            value=f"Grund: {reason}",
                            inline=True
                        )

                await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Warn(bot))
    bot.tree.add_command(Automod(bot))
    bot.tree.add_command(warn_user_context)
    bot.tree.add_command(unwarn_user_context)
