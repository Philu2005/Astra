import os
import imghdr
import secrets
from typing import Tuple
from io import BytesIO
from PIL import Image, UnidentifiedImageError


MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_IMG_TYPES = {"png", "jpeg", "gif", "webp"}
# Max. Auflösung (Breite*Höhe) und Kantenlängen begrenzen
MAX_IMAGE_PIXELS = 10_000_000  # 10 Megapixel
MAX_IMAGE_DIMENSION = 8000     # max Breite/Höhe in Pixel


def _ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _detect_image_type(data: bytes) -> str | None:
    """Bestimmt sicher den Typ anhand tatsächlicher Inhalte.

    Priorität: Pillow → imghdr (Fallback)
    """
    # Zuerst mit Pillow öffnen (validiert Header & Struktur)
    try:
        # Schutz gegen Zip-Bomben / riesige Bilder
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(BytesIO(data)) as img:
            fmt = (img.format or "").lower()
            if fmt == "jpg":
                fmt = "jpeg"
            # Dimensionen begrenzen
            w, h = img.size
            if w <= 0 or h <= 0 or w > MAX_IMAGE_DIMENSION or h > MAX_IMAGE_DIMENSION:
                return None
            # Für animierte GIF/WebP akzeptieren wir Grundformat
            return fmt if fmt in ALLOWED_IMG_TYPES else None
    except (UnidentifiedImageError, OSError, ValueError):
        # Fallback auf imghdr
        kind = imghdr.what(None, h=data)
        if kind == "jpg":
            kind = "jpeg"
        return kind if kind in ALLOWED_IMG_TYPES else None


def safe_save_guild_image(base_dir: str, guild_id: int, kind: str, data: bytes) -> Tuple[str, str]:
    """
    Speichert ein Bild sicher unterhalb von base_dir/personalization/<guild_id>/<kind>.<ext>
    und gibt (abs_path, rel_path) zurück. kind ist "avatar" oder "banner".
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError("Invalid data")

    # Schon beim Einlesen begrenzen
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("File too large")

    img_type = _detect_image_type(bytes(data))
    if img_type is None:
        raise ValueError("Unsupported or invalid image")

    rel_dir = os.path.join("data", "personalization", str(guild_id))
    abs_dir = os.path.join(base_dir, rel_dir)
    _ensure_dir(abs_dir)

    # Zufälliger Dateiname zur Kollisionvermeidung, feste Endung nach Typ
    safe_kind = "avatar" if kind == "avatar" else ("banner" if kind == "banner" else "image")
    name = f"{safe_kind}_{secrets.token_hex(8)}.{ 'jpg' if img_type=='jpeg' else img_type }"
    rel_path = os.path.join(rel_dir, name).replace("\\", "/")
    abs_path = os.path.join(base_dir, rel_path)

    with open(abs_path, "wb") as f:
        f.write(data)

    return abs_path, rel_path


def safe_delete_file(base_dir: str, rel_path: str | None) -> None:
    if not rel_path:
        return
    # Nur relative Pfade unterhalb des Projekts erlauben
    if os.path.isabs(rel_path) or ".." in rel_path.replace("\\", "/"):
        return
    abs_path = os.path.join(base_dir, rel_path)
    try:
        if os.path.isfile(abs_path):
            os.remove(abs_path)
    except Exception:
        # still safe: ignoring removal failure
        pass
