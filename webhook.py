"""Entrada WSGI (PythonAnywhere) y CLI para administrar el webhook de Telegram.

En el archivo WSGI de PythonAnywhere:
    import sys
    sys.path.insert(0, "/home/TU_USUARIO/gastos_bot")
    from webhook import application

Desde la consola Bash de PythonAnywhere:
    python3 webhook.py generate-secret
    python3 webhook.py set
    python3 webhook.py info
    python3 webhook.py delete
"""

import asyncio
import atexit
import hmac
import json
import logging
import re
import secrets
import sys
import threading

from telegram import Bot, Update
from telegram.request import HTTPXRequest

from bot import build_application
from config import Config
from sheets import SheetsStore

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
SECRET_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

_init_lock = threading.Lock()
_request_lock = threading.Lock()
_runtime: tuple[Config, SheetsStore] | None = None
_ptb_loop: asyncio.AbstractEventLoop | None = None
_ptb_app = None


def _configure_logging() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_runtime() -> tuple[Config, SheetsStore]:
    global _runtime
    if _runtime is None:
        with _init_lock:
            if _runtime is None:
                _configure_logging()
                config = Config.load()
                store = SheetsStore(config)
                _runtime = (config, store)
    return _runtime


def _shutdown_app() -> None:
    global _ptb_loop, _ptb_app
    if _ptb_app is not None and _ptb_loop is not None and not _ptb_loop.is_closed():
        try:
            _ptb_loop.run_until_complete(_ptb_app.shutdown())
        except Exception as exc:  # noqa: BLE001
            logger.debug("Error al cerrar aplicación (%s)", type(exc).__name__)
    if _ptb_loop is not None and not _ptb_loop.is_closed():
        _ptb_loop.close()
    _ptb_app = None
    _ptb_loop = None


atexit.register(_shutdown_app)


def process_payload(config: Config, store: SheetsStore, payload: dict) -> None:
    global _ptb_loop, _ptb_app
    with _request_lock:
        if _ptb_app is None or _ptb_loop is None or _ptb_loop.is_closed():
            loop = asyncio.new_event_loop()
            ptb_app = build_application(config, store, use_updater=False)
            try:
                loop.run_until_complete(ptb_app.initialize())
            except Exception:
                try:
                    loop.run_until_complete(ptb_app.shutdown())
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Error al limpiar inicialización fallida (%s)", type(exc).__name__)
                loop.close()
                raise
            _ptb_loop = loop
            _ptb_app = ptb_app
        update = Update.de_json(payload, _ptb_app.bot)
        if update is not None:
            _ptb_loop.run_until_complete(_ptb_app.process_update(update))


def _respond(start_response, status: str, body: str) -> list[bytes]:
    data = body.encode("utf-8")
    start_response(status, [
        ("Content-Type", "text/plain; charset=utf-8"),
        ("Content-Length", str(len(data))),
    ])
    return [data]


def application(environ: dict, start_response) -> list[bytes]:
    """Aplicación WSGI estándar (PEP 3333) para PythonAnywhere."""
    path = (environ.get("PATH_INFO") or "/").rstrip("/") or "/"
    method = (environ.get("REQUEST_METHOD") or "GET").upper()

    if path in ("/", "/health"):
        if method != "GET":
            return _respond(start_response, "405 Method Not Allowed", "method not allowed")
        return _respond(start_response, "200 OK", "ok")

    if path != "/webhook":
        return _respond(start_response, "404 Not Found", "not found")

    if method != "POST":
        return _respond(start_response, "405 Method Not Allowed", "method not allowed")

    try:
        config, store = get_runtime()
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al inicializar el bot para webhook (%s)", type(exc).__name__)
        return _respond(start_response, "503 Service Unavailable", "service unavailable")

    if not config.webhook_secret:
        logger.error("TELEGRAM_WEBHOOK_SECRET no está configurado en .env")
        return _respond(start_response, "503 Service Unavailable", "webhook secret not configured")

    provided_secret = environ.get("HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN", "")
    if not hmac.compare_digest(provided_secret.encode("utf-8"), config.webhook_secret.encode("utf-8")):
        return _respond(start_response, "403 Forbidden", "forbidden")

    try:
        content_length = int(environ.get("CONTENT_LENGTH") or "0")
    except ValueError:
        return _respond(start_response, "400 Bad Request", "invalid content length")
    if content_length < 0 or content_length > MAX_BODY_BYTES:
        return _respond(start_response, "413 Payload Too Large", "payload too large")

    raw_body = environ["wsgi.input"].read(content_length) if content_length else b""
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _respond(start_response, "400 Bad Request", "invalid json")
    if not isinstance(payload, dict):
        return _respond(start_response, "400 Bad Request", "invalid payload")

    try:
        process_payload(config, store, payload)
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al procesar webhook (%s)", type(exc).__name__)
        return _respond(start_response, "500 Internal Server Error", "internal error")

    return _respond(start_response, "200 OK", "ok")


async def _manage_webhook(action: str) -> None:
    config = Config.load()
    request = HTTPXRequest(connection_pool_size=4, connect_timeout=10.0, read_timeout=15.0)
    async with Bot(token=config.telegram_token, request=request) as bot:
        if action == "set":
            if not config.webhook_url.startswith("https://"):
                raise SystemExit("Completá TELEGRAM_WEBHOOK_URL en .env con una URL https:// válida.")
            if not SECRET_PATTERN.fullmatch(config.webhook_secret):
                raise SystemExit(
                    "Completá TELEGRAM_WEBHOOK_SECRET en .env (1 a 256 caracteres: letras, números, _ o -). "
                    "Podés generar uno con: python3 webhook.py generate-secret"
                )
            await bot.set_webhook(
                url=config.webhook_url,
                secret_token=config.webhook_secret,
                allowed_updates=["message"],
                max_connections=1,
            )
            print(f"Webhook registrado en: {config.webhook_url}")
        elif action == "delete":
            await bot.delete_webhook(drop_pending_updates=False)
            print("Webhook eliminado. Ya podés usar polling con python3 bot.py.")
        elif action == "info":
            info = await bot.get_webhook_info()
            print(f"URL: {info.url or '(ninguna)'}")
            print(f"Pendientes: {info.pending_update_count}")
            if info.last_error_message:
                print(f"Último error: {info.last_error_message}")


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in ("set", "delete", "info", "generate-secret"):
        raise SystemExit("Uso: python3 webhook.py [generate-secret|set|info|delete]")
    action = args[0]
    if action == "generate-secret":
        print(secrets.token_urlsafe(32))
        return
    asyncio.run(_manage_webhook(action))


if __name__ == "__main__":
    main()
