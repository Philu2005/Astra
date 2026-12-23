
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, time as datetime_time, timedelta
from enum import Enum
from pathlib import Path
from typing import Optional, Union
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

logger = logging.getLogger("Astra.Branding")

BERLIN_TZ = ZoneInfo("Europe/Berlin")

# utils/branding.py -> Projektstamm
PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILBILDER_DIR = PROJECT_ROOT / "cogs" / "assets" / "Profilbilder"
STATE_FILE = PROJECT_ROOT / ".astra_branding_state.json"

# .env aus dem Projektstamm laden
load_dotenv(PROJECT_ROOT / ".env", override=False)

# Feature-Flag ausschließlich über .env steuern
BRANDING_ENABLE_DISCORD_UPDATES = (
    os.getenv("ASTRA_BRANDING_ENABLE", "0").strip() == "1"
)


class BrandingEvent(str, Enum):
    EASTER = "ostern"
    HALLOWEEN = "halloween"
    CHRISTMAS = "weihnachten"
    STANDARD = "standard"


@dataclass(frozen=True)
class BrandingInfo:
    event: BrandingEvent
    name: str
    colour: discord.Colour
    avatar_filename: str
    avatar_path: Path


# Zentrale Branding-Konfiguration
BRANDING_CONFIGS: dict[BrandingEvent, dict[str, object]] = {
    BrandingEvent.STANDARD: {
        "name": "Standard",
        "colour": discord.Colour.blue(),
        "filename": "Idee_2_blau.png",
    },
    BrandingEvent.HALLOWEEN: {
        "name": "Halloween",
        "colour": discord.Colour.orange(),
        "filename": "Astra_halloween.jpg",
    },
    BrandingEvent.EASTER: {
        "name": "Ostern",
        "colour": discord.Colour.dark_green(),
        "filename": "Astra_ostern.jpg",
    },
    BrandingEvent.CHRISTMAS: {
        "name": "Weihnachten",
        "colour": discord.Colour.red(),
        "filename": "Astra_weihnachten.jpg",
    },
}


def calculate_easter_sunday(year: int) -> date:
    """Berechnet Ostersonntag im gregorianischen Kalender."""
    if year < 1583:
        raise ValueError("Die Osterberechnung erwartet ein Jahr ab 1583.")

    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451

    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1

    return date(year, month, day)


def get_easter_range(year: int) -> tuple[date, date]:
    """Liefert Karfreitag und Ostermontag."""
    easter_sunday = calculate_easter_sunday(year)
    return (
        easter_sunday - timedelta(days=2),
        easter_sunday + timedelta(days=1),
    )


def _to_berlin_date(
    value: Optional[Union[datetime, date]] = None,
) -> date:
    """Wandelt einen Zeitpunkt in das Berliner Kalenderdatum um."""
    if value is None:
        return datetime.now(BERLIN_TZ).date()

    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.date()
        return value.astimezone(BERLIN_TZ).date()

    if isinstance(value, date):
        return value

    raise TypeError("value muss datetime, date oder None sein.")


def _get_branding_info(event: BrandingEvent) -> BrandingInfo:
    config = BRANDING_CONFIGS[event]
    filename = str(config["filename"])

    return BrandingInfo(
        event=event,
        name=str(config["name"]),
        colour=config["colour"],  # type: ignore[arg-type]
        avatar_filename=filename,
        avatar_path=PROFILBILDER_DIR / filename,
    )


def get_current_branding(
    dt: Optional[Union[datetime, date]] = None,
) -> BrandingInfo:
    """Ermittelt das aktive Branding nach Berliner Kalenderdatum."""
    check_date = _to_berlin_date(dt)
    year = check_date.year

    # Priorität: Ostern, Halloween, Weihnachten, Standard.
    easter_start, easter_end = get_easter_range(year)

    if easter_start <= check_date <= easter_end:
        return _get_branding_info(BrandingEvent.EASTER)

    if date(year, 10, 25) <= check_date <= date(year, 10, 31):
        return _get_branding_info(BrandingEvent.HALLOWEEN)

    if date(year, 12, 24) <= check_date <= date(year, 12, 26):
        return _get_branding_info(BrandingEvent.CHRISTMAS)

    return _get_branding_info(BrandingEvent.STANDARD)


def get_current_colour(
    dt: Optional[Union[datetime, date]] = None,
) -> discord.Colour:
    return get_current_branding(dt).colour


def get_current_avatar_path(
    dt: Optional[Union[datetime, date]] = None,
) -> Path:
    return get_current_branding(dt).avatar_path


def _read_saved_event() -> Optional[tuple[BrandingEvent, str]]:
    """Liest den zuletzt erfolgreich hochgeladenen Avatar-Status."""
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))

        event = BrandingEvent(data["event"])
        filename = data["avatar_filename"]

        if not isinstance(filename, str):
            return None

        return event, filename

    except FileNotFoundError:
        return None

    except (
        OSError,
        json.JSONDecodeError,
        KeyError,
        ValueError,
        TypeError,
    ):
        logger.warning(
            "[Branding] Statusdatei fehlt oder ist ungültig. "
            "Ein erneuter Abgleich wird durchgeführt."
        )
        return None


def _save_event(branding: BrandingInfo) -> None:
    """Speichert den erfolgreichen Upload atomar."""
    temporary_file = STATE_FILE.with_suffix(".tmp")

    data = {
        "event": branding.event.value,
        "avatar_filename": branding.avatar_filename,
        "updated_at": datetime.now(BERLIN_TZ).isoformat(),
    }

    temporary_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    temporary_file.replace(STATE_FILE)


_last_applied_event: Optional[tuple[BrandingEvent, str]] = (
    _read_saved_event()
)

_branding_task: Optional[tasks.Loop] = None
_task_bot_id: Optional[int] = None


async def update_avatar(
    bot: commands.Bot,
    force: bool = False,
) -> bool:
    """
    Aktualisiert ausschließlich das globale Bot-Profilbild.

    True = Discord-Upload erfolgreich.
    False = Kein Update notwendig oder fehlgeschlagen.
    """
    global _last_applied_event

    if not BRANDING_ENABLE_DISCORD_UPDATES:
        logger.info(
            "[Branding] Globale Avatar-Updates deaktiviert. "
            "ASTRA_BRANDING_ENABLE ist nicht auf 1 gesetzt."
        )
        return False

    if not bot.is_ready() or bot.user is None:
        logger.warning(
            "[Branding] Bot ist nicht bereit. Avatar-Update übersprungen."
        )
        return False

    branding = get_current_branding()

    current_state = (
        branding.event,
        branding.avatar_filename,
    )

    # Unnötige Uploads vermeiden.
    if not force and _last_applied_event == current_state:
        logger.debug(
            "[Branding] Globales Avatar ist bereits aktuell: %s",
            branding.name,
        )
        return False

    avatar_path = branding.avatar_path

    if not avatar_path.is_file():
        logger.error(
            "[Branding] Profilbilddatei nicht gefunden: %s",
            avatar_path,
        )
        return False

    try:
        avatar_bytes = avatar_path.read_bytes()

        if not avatar_bytes:
            logger.error(
                "[Branding] Profilbilddatei ist leer: %s",
                avatar_path,
            )
            return False

        logger.info(
            "[Branding] Lade globales Bot-Profilbild hoch: %s (%s)",
            branding.name,
            branding.avatar_filename,
        )

        # Ausschließlich das globale Discord-Bot-Profilbild ändern.
        await bot.user.edit(
            avatar=avatar_bytes,
        )

        # Status erst nach erfolgreicher Discord-Bestätigung speichern.
        _save_event(branding)
        _last_applied_event = current_state

        logger.info(
            "[Branding] Globales Bot-Profilbild erfolgreich geändert: %s",
            branding.name,
        )

        return True

    except discord.HTTPException:
        logger.exception(
            "[Branding] Discord-API-Fehler beim globalen Avatar-Update."
        )

    except OSError:
        logger.exception(
            "[Branding] Datei-/Dateisystemfehler beim Avatar-Update."
        )

    except Exception:
        logger.exception(
            "[Branding] Unerwarteter Fehler beim globalen Avatar-Update."
        )

    return False


def start_branding_task(bot: commands.Bot) -> tasks.Loop:
    """
    Startet den täglichen Branding-Task.

    - Initialer Abgleich direkt nach Bot-Start.
    - Tägliche Prüfung um 00:00 Uhr Europe/Berlin.
    - Höchstens ein Task pro Bot-Instanz.
    """
    global _branding_task, _task_bot_id

    bot_id = id(bot)

    if _branding_task is not None and _branding_task.is_running():
        if _task_bot_id == bot_id:
            logger.debug("[Branding] Task läuft bereits.")
            return _branding_task

        raise RuntimeError(
            "Der Branding-Task läuft bereits für eine andere Bot-Instanz."
        )

    @tasks.loop(
        time=datetime_time(
            hour=0,
            minute=0,
            tzinfo=BERLIN_TZ,
        ),
        reconnect=True,
    )
    async def branding_loop() -> None:
        logger.info(
            "[Branding] Tägliche Prüfung des globalen Bot-Profilbildes."
        )
        await update_avatar(bot)

    @branding_loop.before_loop
    async def before_branding_loop() -> None:
        await bot.wait_until_ready()

        logger.info(
            "[Branding] Bot bereit. Initialer Branding-Abgleich startet."
        )

        await update_avatar(bot)

        logger.info(
            "[Branding] Initialer Abgleich abgeschlossen."
        )

    @branding_loop.error
    async def branding_loop_error(error: BaseException) -> None:
        logger.error(
            "[Branding] Unerwarteter Fehler im Hintergrundtask.",
            exc_info=(
                type(error),
                error,
                error.__traceback__,
            ),
        )

    _branding_task = branding_loop
    _task_bot_id = bot_id

    branding_loop.start()

    logger.info(
        "[Branding] Saisonales globales Bot-Branding gestartet."
    )

    return branding_loop


def stop_branding_task() -> None:
    """Beendet den Branding-Task."""
    global _branding_task, _task_bot_id

    if _branding_task is not None and _branding_task.is_running():
        _branding_task.cancel()
        logger.info("[Branding] Branding-Task wurde beendet.")

    _branding_task = None
    _task_bot_id = None
