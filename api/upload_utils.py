import os
import imghdr
import secrets
from typing import Tuple


MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_IMG_TYPES = {"png", "jpeg", "gif", "webp"}


def _ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _detect_image_type(data: bytes) -> str | None:
    kind = imghdr.what(None, h=data)
    if kind == "jpg":
        kind = "jpeg"
    return kind


def safe_save_guild_image(base_dir: str, guild_id: int, kind: str, data: bytes) -> Tuple[str, str]:
    """
    Speichert ein Bild sicher unterhalb von base_dir/personalization/<guild_id>/<kind>.<ext>
    und gibt (abs_path, rel_path) zurück. kind ist "avatar" oder "banner".
    """
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("File too large")
    img_type = _detect_image_type(data)
    if img_type is None or img_type not in ALLOWED_IMG_TYPES:
        raise ValueError("Unsupported image type")

    rel_dir = os.path.join("data", "personalization", str(guild_id))
    abs_dir = os.path.join(base_dir, rel_dir)
    _ensure_dir(abs_dir)

    # Zufälliger Dateiname zur Kollisionvermeidung, feste Endung nach Typ
    name = f"{kind}_{secrets.token_hex(8)}.{ 'jpg' if img_type=='jpeg' else img_type }"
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
