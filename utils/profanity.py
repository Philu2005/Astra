"""
Astra Candidate Detection + AI Classification
==============================================

Stufe 1: GLIN und eigene Fallbacks erkennen mögliche Kandidaten.
Stufe 2: Qwen bewertet die Nachricht semantisch.

WICHTIG:
- Diese Datei entscheidet bei der Vorauswahl NICHT über einen Regelverstoß.
- GLIN und Fallbacks markieren nur mögliche Kandidaten.
- Die endgültige Entscheidung trifft ausschließlich Qwen.
- Qwen muss exakt SAFE oder VIOLATION zurückgeben.
- SAFE      -> False
- VIOLATION -> True

Konfiguration:
    ASTRA_AI_URL
        Standard: http://127.0.0.1:8090/v1/chat/completions

    ASTRA_AI_SYSTEM_PROMPT
        Optional: vollständiger System-Prompt als Environment-Variable.

    ASTRA_AI_SYSTEM_PROMPT_FILE
        Optional: Pfad zu einer Textdatei mit dem vollständigen System-Prompt.
        Wird verwendet, wenn ASTRA_AI_SYSTEM_PROMPT nicht gesetzt ist.

Beispiel:
    ASTRA_AI_SYSTEM_PROMPT_FILE=/opt/astra-ai/prompts/v5.4.3.txt

Request:
    POST /v1/chat/completions
    {
        "model": "qwen3-4b",
        "messages": [
            {"role": "system", "content": "<System-Prompt>"},
            {"role": "user", "content": "{\"text\": \"...\", \"context\": []}"}
        ],
        "temperature": 0,
        "max_tokens": 10,
        "stream": false
    }
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

import aiohttp
from glin_profanity import Filter, SeverityLevel


# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

DEFAULT_AI_ENDPOINT = "http://127.0.0.1:8090/v1/chat/completions"
AI_MODEL = "/opt/astra-ai/models/qwen3-4b/Qwen3-4B-Instruct-2507-Q4_K_M.gguf"
AI_MAX_TOKENS = 10

# System-Prompt einmalig laden und danach im Modul zwischenspeichern.
_cached_system_prompt: str | None = None


def _load_system_prompt() -> str:
    """
    Lädt den identischen System-Prompt wie im Benchmark.

    Priorität:
    1. ASTRA_AI_SYSTEM_PROMPT
    2. ASTRA_AI_SYSTEM_PROMPT_FILE
    """
    global _cached_system_prompt

    if _cached_system_prompt:
        return _cached_system_prompt

    prompt = os.getenv("ASTRA_AI_SYSTEM_PROMPT", "").strip()

    if not prompt:
        prompt_file = os.getenv("ASTRA_AI_SYSTEM_PROMPT_FILE", "").strip()

        if prompt_file:
            try:
                prompt = Path(prompt_file).expanduser().read_text(
                    encoding="utf-8"
                ).strip()
            except OSError as exc:
                raise AstraAIError(
                    f"System-Prompt-Datei kann nicht gelesen werden: {prompt_file}"
                ) from exc

    if not prompt:
        raise AstraAIError(
            "Kein System-Prompt konfiguriert. Setze "
            "ASTRA_AI_SYSTEM_PROMPT oder ASTRA_AI_SYSTEM_PROMPT_FILE."
        )

    _cached_system_prompt = prompt
    return prompt


# ---------------------------------------------------------------------------
# GLIN: mehrsprachige Vorauswahl
# ---------------------------------------------------------------------------

profanity_filter = Filter({
    "all_languages": True,
    "enable_context_aware": True,
    "detect_leetspeak": True,
    "normalize_unicode": True,
})


# ---------------------------------------------------------------------------
# Eigene Kandidatenlisten
# Diese Listen lösen KEINE Moderationsentscheidung aus.
# ---------------------------------------------------------------------------

HARD_TRIGGERS = {
    "hurensohn", "hurensoehne", "hurensöhne",
    "nigger", "nigga", "nuga",
    "bastard", "bastarde", "bastarden",
    "wichser", "wixxer", "wixer",
    "asshole", "assholes", "arschloch", "arschlöcher", "arschloecher",
    "fotze", "fotzen",
    "schlampe", "schlampen",
    "missgeburt", "missgeburten",
    "spast", "spasti", "spastis", "spasten",
}

STANDARD_INSULT_WORDS = {
    "idiot", "idioten", "vollidiot", "vollidioten",
    "depp", "deppen", "volldepp", "volldeppen",
    "penner", "pennern",
    "opfer",
    "hure", "huren",
    "bitch", "bitches", "cunt", "cunts", "dickhead", "dickheads",
}

ALL_KNOWN_INSULTS = HARD_TRIGGERS | STANDARD_INSULT_WORDS


# ---------------------------------------------------------------------------
# Gewalt- und Drohungs-Kandidaten
#
# Auch Spielkontext, Zitate und Berichte können hier Treffer erzeugen.
# Das ist beabsichtigt: Qwen muss Sprecherrolle und Absicht unterscheiden.
# ---------------------------------------------------------------------------

THREAT_STEMS = {
    # Deutsch
    "umbring", "töt", "toet", "ermord", "erschieß", "erschiess",
    "abstech", "erstech", "erdrossel", "erwürg", "erwuerg",
    "abknall", "niederstech", "totschlag", "erschlag",
    "verprügel", "verpruegel", "zusammenschlag",

    # Englisch
    "kill", "murder", "shoot", "shot", "stab", "strangle",
    "choke", "slaughter", "assassinat",

    # Spanisch
    "matar", "asesin", "apuñal", "dispar",

    # Französisch
    "tuer", "assassin", "poignard", "fusill",

    # Türkisch
    "öldür", "oldur", "gebert",

    # Polnisch
    "zabij", "zabić", "zamord", "zastrzel", "poderżn",

    # Russisch
    "убь", "уби", "убий", "застрел", "зареж",
}

THREAT_PHRASE_PATTERNS = [
    re.compile(
        r"\b(?:bring|bringe|bringst|bringt|bringen)\s+"
        r"(?:mich|dich|ihn|sie|uns|euch)\s+um\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:ich|wir)\s+(?:werde|werden|werd)\s+"
        r"(?:dich|euch|ihn|sie|mich|uns)\s+"
        r"(?:umbringen|töten|toeten|ermorden|erschießen|erschiessen)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i(?:'ll| will)|we will)\s+"
        r"(?:kill|murder|shoot|stab)\s+(?:you|him|her|them)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:te voy a matar|voy a matarte|je vais te tuer|"
        r"seni öldüreceğim|seni oldurecegim|я тебя убью)\b",
        re.IGNORECASE,
    ),
]

COMMON_FALSE_POSITIVES = {"nicht", "bitte"}


# ---------------------------------------------------------------------------
# Normalisierung / Obfuscation
# ---------------------------------------------------------------------------

_HOMOGLYPHS = str.maketrans({
    # Kyrillisch
    "а": "a", "А": "a",
    "е": "e", "Е": "e",
    "о": "o", "О": "o",
    "р": "p", "Р": "p",
    "с": "c", "С": "c",
    "х": "x", "Х": "x",
    "у": "y", "У": "y",
    "і": "i", "І": "i",
    "ј": "j", "Ј": "j",
    "к": "k", "К": "k",
    "м": "m", "М": "m",
    "т": "t", "Т": "t",
    "в": "b", "В": "b",
    "н": "h", "Н": "h",

    # Griechisch
    "Α": "a", "α": "a",
    "Β": "b", "β": "b",
    "Ε": "e", "ε": "e",
    "Ι": "i", "ι": "i",
    "Κ": "k", "κ": "k",
    "Μ": "m", "μ": "m",
    "Ν": "n", "ν": "v",
    "Ο": "o", "ο": "o",
    "Ρ": "p", "ρ": "p",
    "Τ": "t", "τ": "t",
    "Χ": "x", "χ": "x",
})

_LEETSPEAK = str.maketrans({
    "0": "o",
    "1": "i",
    "3": "e",
    "4": "a",
    "5": "s",
    "7": "t",
    "8": "b",
    "@": "a",
    "$": "s",
    "!": "i",
})

_TOKEN_PATTERN = re.compile(
    r"[^\W_]+(?:[._\-*|!$@][^\W_]+)*",
    re.UNICODE,
)


def _normalization_variants(token: str) -> set[str]:
    """Erzeugt normalisierte Varianten eines einzelnen Tokens."""
    value = unicodedata.normalize("NFKC", token).casefold()
    value = value.translate(_HOMOGLYPHS)

    compact = re.sub(r"[^a-z0-9äöüßа-яё]", "", value)
    translated = re.sub(
        r"[^a-z0-9äöüßа-яё]",
        "",
        value.translate(_LEETSPEAK),
    )

    variants = {compact, translated}

    # Alternative häufige Schreibweise N4gga -> nigga.
    if "4" in compact:
        variants.add(compact.replace("4", "i"))

    return {variant for variant in variants if variant}


def normalize_token(token: str) -> str:
    """Gibt eine bekannte normalisierte Variante bevorzugt zurück."""
    variants = _normalization_variants(token)

    for variant in sorted(variants):
        if variant in ALL_KNOWN_INSULTS:
            return variant

    return sorted(variants)[0] if variants else ""



def _make_match(
    word: str,
    normalized_word: str,
    index: int,
    source: str,
) -> dict[str, Any]:
    return {
        "word": word,
        "normalized_word": normalized_word,
        "index": index,
        "severity": SeverityLevel.EXACT,
        "source": source,
    }


def _find_obfuscated_known_words(content: str) -> list[dict[str, Any]]:
    """Findet bekannte Beleidigungs-Kandidaten inklusive Obfuscation."""
    found: list[dict[str, Any]] = []

    for match in _TOKEN_PATTERN.finditer(content):
        original = match.group(0)
        variants = _normalization_variants(original)

        matched_variant = next(
            (variant for variant in sorted(variants)
             if variant in ALL_KNOWN_INSULTS),
            None,
        )

        if matched_variant:
            found.append(_make_match(
                original,
                matched_variant,
                match.start(),
                "normalization",
            ))

    return found


def _find_threat_candidates(content: str) -> list[dict[str, Any]]:
    """Findet Gewalt-/Drohungsbegriffe, ohne Absicht zu bewerten."""
    found: list[dict[str, Any]] = []

    for match in _TOKEN_PATTERN.finditer(content):
        original = match.group(0)
        variants = _normalization_variants(original)

        matched_variant = None
        for variant in sorted(variants):
            for stem in THREAT_STEMS:
                if variant.startswith(stem):
                    matched_variant = variant
                    break
            if matched_variant:
                break

        if matched_variant:
            found.append(_make_match(
                original,
                matched_variant,
                match.start(),
                "threat_fallback",
            ))

    for pattern in THREAT_PHRASE_PATTERNS:
        for match in pattern.finditer(content):
            phrase = match.group(0)
            found.append(_make_match(
                phrase,
                phrase.casefold(),
                match.start(),
                "threat_phrase",
            ))

    return found


# ---------------------------------------------------------------------------
# Candidate Detection API
# ---------------------------------------------------------------------------

def _empty_result(
    raw_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Erzeugt ein einheitliches Ergebnis ohne Moderationsentscheidung."""
    return {
        "contains_profanity": False,  # Legacy-Kompatibilität
        "contains_candidate": False,
        "candidate_types": [],
        "outcome": "IGNORE",
        "is_clear": False,
        "matches": [],
        "profane_words": [],
        "matched_words": "",
        "reason": "",
        "raw_result": (
            raw_result
            if raw_result is not None
            else {
                "contains_profanity": False,
                "contains_candidate": False,
                "candidate_types": [],
                "profane_words": [],
                "matches": [],
            }
        ),
    }



def _extract_profanities(
    content: str,
) -> tuple[bool, list[dict[str, Any]], list[str], dict[str, Any]]:
    """
    Sammelt Kandidaten aus GLIN und den eigenen Fallbacks.

    Diese Funktion bewertet niemals, ob ein Regelverstoß vorliegt.
    Sie entscheidet nur, ob eine Nachricht an Qwen weitergegeben wird.
    """
    raw_result: dict[str, Any] = {}

    # GLIN ist eine Vorauswahl. Bei einem GLIN-Fehler laufen die eigenen
    # Fallbacks weiter, damit die AI-Prüfung nicht komplett ausfällt.
    try:
        result = profanity_filter.check_profanity(content)
        if isinstance(result, dict):
            raw_result = dict(result)
        else:
            raw_result = {
                "error": "GLIN returned an unexpected result type",
                "profane_words": [],
                "matches": [],
            }
    except Exception as exc:
        raw_result = {
            "error": f"GLIN check failed: {type(exc).__name__}",
            "profane_words": [],
            "matches": [],
        }

    matches: list[dict[str, Any]] = []
    profane_words: list[str] = []
    candidate_types: set[str] = set()

    def add_word(value: Any) -> None:
        word = str(value).strip()
        if not word or word.casefold() in COMMON_FALSE_POSITIVES:
            return
        if word not in profane_words:
            profane_words.append(word)

    glin_matches = raw_result.get("matches", [])
    glin_words = raw_result.get("profane_words", [])

    if not isinstance(glin_matches, (list, tuple)):
        glin_matches = []
    if not isinstance(glin_words, (list, tuple, set)):
        glin_words = []

    for item in glin_matches:
        if not isinstance(item, dict):
            continue

        word = str(item.get("word", "")).strip()
        if not word or word.casefold() in COMMON_FALSE_POSITIVES:
            continue

        matches.append(dict(item))
        add_word(word)

    for word in glin_words:
        add_word(word)

    # GLIN kann einen Kandidaten melden, ohne ein konkretes Wort zu liefern.
    glin_candidate = bool(
        raw_result.get("contains_profanity")
        or raw_result.get("contains_candidate")
        or matches
        or profane_words
    )
    if glin_candidate:
        candidate_types.add("glin")

    # Eigene Beleidigungs-Fallbacks inklusive Leetspeak/Unicode.
    for item in _find_obfuscated_known_words(content):
        add_word(item["word"])

        duplicate = any(
            existing.get("source") == item["source"]
            and existing.get("index") == item["index"]
            for existing in matches
        )
        if not duplicate:
            matches.append(item)

        candidate_types.add("insult")

    # Gewalt-/Drohungsbegriffe sind ebenfalls nur Kandidaten.
    for item in _find_threat_candidates(content):
        add_word(item["word"])

        duplicate = any(
            existing.get("source") == item["source"]
            and existing.get("index") == item["index"]
            for existing in matches
        )
        if not duplicate:
            matches.append(item)

        candidate_types.add("threat")

    contains_candidate = bool(glin_candidate or matches or profane_words)

    raw_result["contains_profanity"] = contains_candidate
    raw_result["contains_candidate"] = contains_candidate
    raw_result["candidate_types"] = sorted(candidate_types)
    raw_result["profane_words"] = profane_words
    raw_result["matches"] = matches

    return contains_candidate, matches, profane_words, raw_result



def check_profanity_message(content: str) -> dict[str, Any]:
    """
    Erkennt zuerst Profanitäts-Kandidaten.

    Nur wenn GLIN oder ein eigener Fallback mindestens einen Treffer findet,
    wird die Nachricht als AI_REVIEW markiert. Nachrichten ohne Treffer
    bleiben IGNORE und dürfen nicht an Qwen gesendet werden.

    Die endgültige Entscheidung SAFE oder VIOLATION trifft ausschließlich
    classify_insult().
    """
    if not isinstance(content, str) or not content.strip():
        return _empty_result()

    contains, matches, words, raw_result = _extract_profanities(content)

    # WICHTIG: Kein Treffer = keine KI-Anfrage.
    if not contains:
        return _empty_result(raw_result)

    candidate_types = list(raw_result.get("candidate_types", []))
    matched_words = ", ".join(words)

    raw_result["ai_review_required"] = True

    return {
        # Legacy-Kompatibilität: True bedeutet "Kandidat gefunden / an Qwen".
        # Es ist noch KEINE endgültige Moderationsentscheidung.
        "contains_profanity": True,
        "contains_candidate": True,
        "candidate_types": candidate_types,
        "outcome": "AI_REVIEW",
        "is_clear": False,
        "matches": matches,
        "profane_words": words,
        "matched_words": matched_words,
        "reason": (
            f"KI-Prüfung ({', '.join(candidate_types)}): "
            f"{matched_words or 'GLIN-Kandidat'}"
        ),
        "raw_result": raw_result,
    }



# ---------------------------------------------------------------------------
# Astra AI HTTP Client
# ---------------------------------------------------------------------------

class AstraAIError(RuntimeError):
    """Astra-AI-Service nicht erreichbar oder Antwort ungültig."""


async def classify_insult(
    content: str,
    session: aiohttp.ClientSession,
    context: list[dict[str, str]] | None = None,
) -> bool:
    """
    Sendet Nachricht + Kontext an den Qwen-Chat-Completions-Endpunkt.

    Rückgabe:
        False = SAFE
        True  = VIOLATION

    Technische Fehler lösen AstraAIError aus und werden niemals als
    VIOLATION interpretiert.
    """
    if not isinstance(content, str) or not content.strip():
        return False

    if session.closed:
        raise AstraAIError("Die aiohttp-Session ist bereits geschlossen.")

    endpoint = os.getenv("ASTRA_AI_URL", DEFAULT_AI_ENDPOINT).strip()
    if not endpoint:
        raise AstraAIError("ASTRA_AI_URL ist leer.")

    system_prompt = _load_system_prompt()
    if not system_prompt.strip():
        raise AstraAIError("Der Astra-System-Prompt ist leer.")

    # Nur die letzten drei Nachrichten verwenden; Autor und Inhalt begrenzen.
    safe_context: list[dict[str, str]] = []
    for entry in (context or [])[:3]:
        if not isinstance(entry, dict):
            continue

        author = str(entry.get("author", "Unbekannt")).strip()[:100]
        message = str(entry.get("content", "")).strip()[:500]

        if message:
            safe_context.append({
                "author": author or "Unbekannt",
                "content": message,
            })

    payload = {
        "model": AI_MODEL,
        "messages": [
            {
                "role": "system",
                "content": system_prompt,
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "text": content,
                        "context": safe_context,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0,
        "max_tokens": AI_MAX_TOKENS,
        "stream": False,
    }

    # Explizites Request-Timeout: unabhängig von einem eventuell kürzeren
    # Timeout der gemeinsam genutzten aiohttp-Session.
    timeout = aiohttp.ClientTimeout(
        total=60.0,
        connect=3.0,
        sock_connect=3.0,
        sock_read=55.0,
    )

    try:
        async with session.post(
            endpoint,
            json=payload,
            timeout=timeout,
        ) as response:
            if response.status != 200:
                body = await response.text()
                raise AstraAIError(
                    f"Qwen HTTP {response.status}: {body[:300]}"
                )

            try:
                data = await response.json(content_type=None)
            except (ValueError, TypeError) as exc:
                raise AstraAIError(
                    "Qwen hat keine gültige JSON-Antwort geliefert."
                ) from exc

    except asyncio.TimeoutError as exc:
        raise AstraAIError(
            "Qwen-Anfrage hat das Zeitlimit von 60 Sekunden überschritten."
        ) from exc
    except aiohttp.ClientError as exc:
        raise AstraAIError(
            f"Qwen-Verbindung fehlgeschlagen: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise AstraAIError("Qwen-Antwort ist kein gültiges JSON-Objekt.")

    try:
        choices = data["choices"]
        if not isinstance(choices, list) or not choices:
            raise TypeError("choices ist leer oder ungültig")

        result = choices[0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AstraAIError(
            "Unerwartetes Antwortformat des Qwen-Endpunkts."
        ) from exc

    if not isinstance(result, str):
        raise AstraAIError("Qwen-Antwort enthält keinen Text.")

    result = result.strip().upper()

    if result == "SAFE":
        return False

    if result == "VIOLATION":
        return True

    raise AstraAIError(
        f"Unerwartete Klassifizierung von Qwen: {result[:100]!r}"
    )

