"""Entrada WSGI (PythonAnywhere) y CLI para administrar el webhook de Telegram.

En el archivo WSGI de PythonAnywhere:
    import sys
    sys.path.insert(0, "/home/TU_USUARIO/gastos_bot")
    from webhook import application

Desde la consola Bash (o desde tu PC local con TELEGRAM_WEBHOOK_URL/SECRET en .env):
    python3 webhook.py generate-secret
    python3 webhook.py set
    python3 webhook.py info
    python3 webhook.py delete
"""

import asyncio
import hmac
import json
import logging
import re
import secrets
import sys
import threading

from telegram import Bot, ReplyParameters, Update

from bot import RetryingHTTPXRequest, dispatch_webhook_update
from config import Config
from sheets import SheetsStore

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
SECRET_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

_init_lock = threading.Lock()
_request_lock = threading.Lock()
_runtime: tuple[Config, SheetsStore] | None = None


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


def _build_inline_reply(chat_id: int, message_id: int, text: str) -> dict:
    return {
        "method": "sendMessage",
        "chat_id": chat_id,
        "text": text,
        "reply_parameters": {
            "message_id": message_id,
            "allow_sending_without_reply": True,
        },
    }


async def _send_extra_chunks(config: Config, chat_id: int, message_id: int, chunks: list[str]) -> bool:
    """Envía bloques adicionales (cuando un mensaje supera 3500 caracteres) por la API saliente."""
    request = RetryingHTTPXRequest(connection_pool_size=4, connect_timeout=10.0, read_timeout=15.0)
    try:
        async with Bot(token=config.telegram_token, request=request) as bot:
            for chunk in chunks:
                await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    reply_parameters=ReplyParameters(
                        message_id=message_id,
                        allow_sending_without_reply=True,
                    ),
                )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("No se pudieron enviar bloques extra por API saliente (%s)", type(exc).__name__)
        return False


async def _process_payload_async(config: Config, store: SheetsStore, payload: dict) -> dict | None:
    update = Update.de_json(payload, None)
    if update is None or update.effective_message is None or update.effective_chat is None:
        return None
    chunks = await dispatch_webhook_update(update, config, store)
    if not chunks:
        return None
    chat_id = update.effective_chat.id
    message_id = update.effective_message.message_id
    if len(chunks) == 1:
        # Respuesta inline en el 200 OK del webhook: cero llamadas salientes a Telegram.
        return _build_inline_reply(chat_id, message_id, chunks[0])
    # Si hay varios bloques (ej. mostrar - 50), intentamos enviar los primeros en orden y devolver el último inline.
    if await _send_extra_chunks(config, chat_id, message_id, chunks[:-1]):
        return _build_inline_reply(chat_id, message_id, chunks[-1])
    return _build_inline_reply(chat_id, message_id, chunks[0])


def process_payload(config: Config, store: SheetsStore, payload: dict) -> dict | None:
    with _request_lock:
        return asyncio.run(_process_payload_async(config, store, payload))


def _respond(start_response, status: str, body: str, *, content_type: str = "text/plain; charset=utf-8") -> list[bytes]:
    data = body.encode("utf-8")
    start_response(status, [
        ("Content-Type", content_type),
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
        inline_reply = process_payload(config, store, payload)
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al procesar webhook (%s)", type(exc).__name__)
        return _respond(start_response, "500 Internal Server Error", "internal error")

    if inline_reply is not None:
        return _respond(
            start_response,
            "200 OK",
            json.dumps(inline_reply, ensure_ascii=False),
            content_type="application/json; charset=utf-8",
        )
    return _respond(start_response, "200 OK", "ok")


async def _manage_webhook(action: str) -> None:
    config = Config.load()
    request = RetryingHTTPXRequest(connection_pool_size=4, connect_timeout=10.0, read_timeout=15.0)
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
