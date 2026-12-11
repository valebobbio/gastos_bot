"""Configuración del bot desde el .env ubicado junto al programa."""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Config:
    telegram_token: str
    allowed_users: frozenset[int]
    spreadsheet_name: str
    spreadsheet_id: str
    credentials_file: Path
    credentials_info: dict | None
    timezone: ZoneInfo
    webhook_url: str = ""
    webhook_secret: str = ""
    tesseract_cmd: str = ""
    ocr_lang: str = ""

    @classmethod
    def load(cls) -> "Config":
        load_dotenv(BASE_DIR / ".env")
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token or token.startswith("CAMBIAR"):
            raise ValueError("Completá TELEGRAM_BOT_TOKEN en .env.")
        try:
            users = frozenset(
                int(value.strip())
                for value in os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").split(",")
                if value.strip()
            )
            if any(user <= 0 for user in users):
                raise ValueError
        except ValueError as exc:
            raise ValueError("TELEGRAM_ALLOWED_USER_IDS debe contener IDs positivos.") from exc
        try:
            timezone = ZoneInfo(os.getenv("BOT_TIMEZONE", "America/Argentina/Buenos_Aires"))
        except ZoneInfoNotFoundError as exc:
            raise ValueError("BOT_TIMEZONE no es una zona horaria válida.") from exc
        raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        try:
            info = json.loads(raw_json) if raw_json else None
            if info is not None and not isinstance(info, dict):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON debe ser un objeto JSON válido.") from exc
        filename = Path(os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "credentials.json"))
        return cls(
            token,
            users,
            os.getenv("GOOGLE_SPREADSHEET_NAME", "2026").strip() or "2026",
            os.getenv("GOOGLE_SPREADSHEET_ID", "").strip(),
            filename if filename.is_absolute() else BASE_DIR / filename,
            info,
            timezone,
            os.getenv("TELEGRAM_WEBHOOK_URL", "").strip(),
            os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip(),
            os.getenv("TESSERACT_CMD", "").strip(),
            os.getenv("OCR_LANG", "").strip(),
        )
