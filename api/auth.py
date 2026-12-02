import hmac
import os
import logging
from functools import wraps
from flask import request, jsonify, current_app
from dotenv import dotenv_values

logger = logging.getLogger("astra.api.auth")

ENV_FILE_PATH = os.getenv("ASTRA_ENV_FILE", ".env")
ENV_API_KEY_NAME = "ASTRA_INTERNAL_API_KEY"


def get_expected_api_key(env_path: str = ENV_FILE_PATH) -> str | None:
    """Lädt den internen API-Schlüssel aus Konfiguration oder optionaler .env-Datei.
    
    Verwendet bevorzugt App-Konfiguration/Umgebungsvariablen und optional
    einen Dateifallback über python-dotenv. Gibt None zurück, wenn kein
    gültiger Schlüssel verfügbar ist.
    """
    # 1) Zuerst Prozess-Umgebung prüfen (direkt gesetzte Env-Variablen)
    env_key = os.getenv(ENV_API_KEY_NAME)
    if env_key:
        env_key_str = str(env_key).strip()
        if env_key_str:
            return env_key_str

    # 2) Dann App‑Konfiguration
    if current_app:
        app_key = current_app.config.get(ENV_API_KEY_NAME)
        if app_key:
            app_key_str = str(app_key).strip()
            if app_key_str:
                return app_key_str

    # 3) Optional .env‑Datei (Fallback)
    if not os.path.exists(env_path):
        return None

    try:
        env_values = dotenv_values(dotenv_path=env_path)
        raw_key = env_values.get(ENV_API_KEY_NAME)
        if raw_key:
            clean_key = str(raw_key).strip()
            if clean_key:
                return clean_key
        return None
    except Exception as e:
        logger.error(f"Fehler beim Einlesen der .env-Datei '{env_path}': {e}")
        return None


def verify_service_token(token: str | None) -> bool:
    """Verifiziert den Service-Token mit hmac.compare_digest."""
    expected = get_expected_api_key()
    if not expected or not token:
        return False
    try:
        return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
    except Exception:
        return False


def require_service_auth(f):
    """Decorator für geschützte Endpoints.
    
    Erfordert 'Authorization: Bearer <ASTRA_INTERNAL_API_KEY>'.
    Gibt bei fehlerhafter oder fehlender Authentifizierung HTTP 401 zurück.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "").strip()
        if not auth_header:
            return jsonify(success=False, error="Unauthorized: Missing Authorization header"), 401

        parts = auth_header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return jsonify(success=False, error="Unauthorized: Invalid Authorization header format"), 401

        token = parts[1].strip()
        if not verify_service_token(token):
            logger.warning("Abgelehnter API-Zugriff: Ungültiger interner API-Schlüssel.")
            return jsonify(success=False, error="Unauthorized: Invalid API key"), 401

        return f(*args, **kwargs)

    return decorated_function
