"""Bot de Telegram: python3 bot.py."""

import asyncio
import logging
import re
from collections import Counter
from contextvars import ContextVar
from datetime import date, datetime
from types import SimpleNamespace

from telegram import Bot, Update
from telegram.error import NetworkError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from config import Config
from messages import (
    DEFAULT_ACCOUNT,
    HELP_TEXT,
    MAX_MOVEMENTS_PER_MESSAGE,
    AdjustmentQuery,
    InputError,
    ShowQuery,
    SummaryQuery,
    extract_receipt_draft_info,
    extract_show_sheet,
    format_receipt_draft_header,
    format_show_header,
    parse_adjustment_query,
    parse_message,
    parse_row_edits,
    parse_show_query,
    parse_summary_query,
)
from ocr import (
    OcrError,
    ParsedReceipt,
    extract_text_from_image,
    format_receipt_number,
    parse_receipt_text,
)
from sheets import (
    ACCOUNT_COLUMNS,
    SheetLayoutError,
    SheetsStore,
    SummaryRow,
    suggest_shortcuts,
)

logger = logging.getLogger(__name__)
ROW_EDIT_PREFIX = re.compile(r"^\d+\s*-")
TELEGRAM_RETRY_DELAYS = (0.5, 1.0, 2.0)
MAX_RECEIPT_IMAGE_BYTES = 15 * 1024 * 1024
IMAGE_TOO_LARGE_MSG = "La imagen es demasiado grande (máximo 15 MB). Enviala como foto normal."
DRAFT_CHUNK_CHAR_LIMIT = 3500
MOVEMENT_KIND_KEYWORDS = frozenset({"gasto", "egreso", "ingreso", "deuda"})
CONFIRM_WORDS = frozenset({"ok", "si", "sí", "confirmar", "guardar"})
CANCEL_WORDS = frozenset({"no", "cancelar", "descartar"})
_last_shown_sheet: dict[int, str] = {}
_pending_receipts: dict[int, list[tuple[str, str | None]]] = {}
_inline_replies: ContextVar[list[str] | None] = ContextVar("_inline_replies", default=None)


class RetryingHTTPXRequest(HTTPXRequest):
    """Reintenta errores transitorios de red/proxy (ej. 503 en PythonAnywhere)."""

    def __init__(self, *args, retry_delays: tuple[float, ...] = TELEGRAM_RETRY_DELAYS, **kwargs):
        super().__init__(*args, **kwargs)
        self._retry_delays = retry_delays

    async def do_request(self, *args, **kwargs) -> tuple[int, bytes]:
        for attempt, delay in enumerate(self._retry_delays, 1):
            try:
                status, payload = await super().do_request(*args, **kwargs)
            except NetworkError:
                logger.warning("Reintentando llamada a Telegram tras NetworkError (intento %d)", attempt)
                await asyncio.sleep(delay)
                continue
            if status in (502, 503, 504):
                logger.warning("Reintentando llamada a Telegram tras HTTP %d (intento %d)", status, attempt)
                await asyncio.sleep(delay)
                continue
            return status, payload
        return await super().do_request(*args, **kwargs)


def _split_chunks(text: str, *, limit: int = 3500, header: str = "") -> list[str]:
    """Divide texto por saltos de línea sin exceder `limit` caracteres por mensaje."""
    if len(text) <= limit:
        return [text]
    prefix = f"{header}\n" if header else ""
    max_body = limit - len(prefix)
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        segments = [line[i:i + max_body] for i in range(0, len(line), max_body)] if len(line) > max_body else [line]
        for segment in segments:
            candidate = f"{current}\n{segment}" if current else segment
            if len(candidate) <= max_body:
                current = candidate
            else:
                if current:
                    chunks.append(prefix + current)
                current = segment
    if current:
        chunks.append(prefix + current)
    return chunks or [text]


async def send_text(update: Update, text: str, *, repeat_header: str = "") -> None:
    """Telegram admite como máximo 4096 caracteres por mensaje."""
    if not update.effective_message:
        return
    chunks = _split_chunks(text, header=repeat_header)
    captured = _inline_replies.get()
    if captured is not None:
        captured.extend(chunks)
        return
    for chunk in chunks:
        await update.effective_message.reply_text(chunk)


def is_private(update: Update) -> bool:
    return update.effective_chat is not None and update.effective_chat.type == "private"


async def authorized(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    config = context.application.bot_data["config"]
    if not is_private(update):
        await send_text(update, "Usá el bot en un chat privado.")
        return False
    if update.effective_user is None or update.effective_user.id not in config.allowed_users:
        await send_text(update, "No estás autorizado. Usá /id y agregá tu ID a TELEGRAM_ALLOWED_USER_IDS en .env; luego reiniciá el bot.")
        return False
    return True


async def identity(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_private(update) and update.effective_user:
        await send_text(update, f"Tu ID de Telegram: {update.effective_user.id}")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await authorized(update, context):
        await send_text(update, HELP_TEXT)


async def _send_dropdown_list(
    update: Update,
    fetch_fn,
    *,
    title: str,
    empty_msg: str,
    error_log: str,
    error_msg: str,
    default_value: str | None = None,
    footer: str = "",
) -> None:
    try:
        items = await asyncio.to_thread(fetch_fn)
    except Exception as exc:  # noqa: BLE001
        logger.error(error_log, type(exc).__name__)
        await send_text(update, error_msg)
        return
    if not items:
        await send_text(update, empty_msg)
        return
    lines = [title]
    for item in items:
        shortcuts = suggest_shortcuts(item, items)
        suffix = " (por defecto)" if default_value and item == default_value else ""
        lines.append(f"- {item}{suffix} → {', '.join(shortcuts)}" if shortcuts else f"- {item}{suffix}")
    if footer:
        lines.append(f"\n{footer}")
    await send_text(update, "\n".join(lines))


async def accounts_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    store = context.application.bot_data["store"]
    await _send_dropdown_list(
        update,
        store.expense_origins,
        title="Cuentas disponibles (Origen en Egresos / Destino en Ingresos):",
        empty_msg="No encontré una lista desplegable de cuentas en Egresos!G2.",
        error_log="Error al leer cuentas en Sheets (%s)",
        error_msg="No pude leer las cuentas desde Google Sheets.",
        default_value=DEFAULT_ACCOUNT,
        footer=f"Si dejás el campo vacío o con -, se usa {DEFAULT_ACCOUNT}.",
    )


async def types_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    store = context.application.bot_data["store"]
    await _send_dropdown_list(
        update,
        store.expense_types,
        title="Tipos disponibles para Egresos:",
        empty_msg="No encontré una lista desplegable de tipos en Egresos!B2.",
        error_log="Error al leer tipos en Sheets (%s)",
        error_msg="No pude leer los tipos desde Google Sheets.",
    )


def _format_balance_groups(entries: list[tuple[str, str, str]], *, separator: str = "\n\n") -> str:
    grouped: dict[str, list[tuple[str, str]]] = {}
    for month_name, account, balance in entries:
        grouped.setdefault(month_name, []).append((account, balance))
    sections = []
    for month_name, items in grouped.items():
        lines = [f"Balance total ({month_name}):"]
        lines.extend(f"- {account}: {balance}" for account, balance in items)
        sections.append("\n".join(lines))
    return separator.join(sections)


def _format_resolved_changes(
    original_types: list[str],
    resolved_types: list[str],
    original_accounts: list[str],
    resolved_accounts: list[str],
) -> str:
    def diff_list(before_list: list[str], after_list: list[str]) -> list[str]:
        return list(dict.fromkeys(
            f"{before} → {after}"
            for before, after in zip(before_list, after_list)
            if before != after
        ))

    extra = ""
    type_changes = diff_list(original_types, resolved_types)
    account_changes = diff_list(original_accounts, resolved_accounts)
    if type_changes:
        extra += "\nTipos resueltos: " + ", ".join(type_changes)
    if account_changes:
        extra += "\nCuentas resueltas: " + ", ".join(account_changes)
    return extra


def format_summary_rows(rows: list[SummaryRow], *, detailed: bool = False) -> str:
    if not detailed:
        return _format_balance_groups([(row.month, row.account, row.total_balance) for row in rows])
    grouped: dict[str, list[SummaryRow]] = {}
    for row in rows:
        grouped.setdefault(row.month, []).append(row)
    sections = []
    for month_name, items in grouped.items():
        lines = [f"Resumen completo ({month_name}):"]
        for item in items:
            lines.append(f"- {item.account}")
            lines.append(
                f"  Anterior: {item.previous_total} | Ingresos: {item.total_income} | Egresos: {item.total_expenses}"
            )
            lines.append(
                f"  Mensual: {item.monthly_balance} | Balance total: {item.total_balance}"
            )
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


async def _handle_summary(update: Update, context: ContextTypes.DEFAULT_TYPE, query: SummaryQuery) -> None:
    config = context.application.bot_data["config"]
    store = context.application.bot_data["store"]
    today = datetime.now(config.timezone).date()
    try:
        rows = await asyncio.to_thread(store.query_summary, query, today)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al leer Resumen en Sheets (%s)", type(exc).__name__)
        await send_text(update, "No pude leer el resumen desde Google Sheets.")
        return
    await send_text(update, format_summary_rows(rows, detailed=query.detailed))


async def _append_expense_balances(reply: str, store: SheetsStore, movements: list) -> str:
    if not any(movement.sheet == "Egresos" for movement in movements):
        return reply
    try:
        balances = await asyncio.to_thread(store.expense_balances, movements)
    except Exception as exc:  # noqa: BLE001
        logger.warning("No se pudo leer el balance en Resumen (%s)", type(exc).__name__)
        balances = []
    if not balances:
        return reply
    return reply + "\n\n" + _format_balance_groups(balances, separator="\n")


async def _handle_adjustment(update: Update, context: ContextTypes.DEFAULT_TYPE, query: AdjustmentQuery) -> None:
    config = context.application.bot_data["config"]
    store = context.application.bot_data["store"]
    message = update.effective_message
    key = f"{update.effective_chat.id}:{message.message_id}"
    today = datetime.now(config.timezone).date()
    try:
        async with context.application.bot_data["write_lock"]:
            saved, movement = await asyncio.to_thread(store.save_adjustment, query, today, key)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al guardar ajuste en Sheets (%s)", type(exc).__name__)
        await send_text(update,
            "No pude confirmar el guardado del ajuste en Google Sheets. Revisá el documento antes de reenviar: "
            "si hubo un corte de conexión, el mensaje podría haberse guardado."
        )
        return
    if not saved:
        await send_text(update, "Este mensaje ya estaba guardado; no se duplicó.")
        return
    reply = (
        f"Ajuste guardado en {config.spreadsheet_name}.\n"
        f"Cuenta: {movement.values[6]} | Ajuste: {movement.values[4]:.2f}"
    )
    reply = await _append_expense_balances(reply, store, [movement])
    await send_text(update, reply)


async def _handle_show(update: Update, context: ContextTypes.DEFAULT_TYPE, query: ShowQuery) -> None:
    store = context.application.bot_data["store"]
    try:
        rows = await asyncio.to_thread(store.last_rows, query.sheet, query.count)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al leer filas en Sheets (%s)", type(exc).__name__)
        await send_text(update, "No pude leer las filas desde Google Sheets.")
        return
    if not rows:
        await send_text(update, f"No hay filas con datos en {query.sheet}.")
        return
    if update.effective_chat is not None:
        _last_shown_sheet[update.effective_chat.id] = query.sheet
    header = format_show_header(query.sheet)
    body_lines = [f"{row_number}- " + " | ".join(fields) for row_number, fields in rows]
    full_text = header + "\n" + "\n".join(body_lines)
    if len(full_text) <= 3500:
        await send_text(update, full_text)
    else:
        await send_text(update, "\n".join(body_lines), repeat_header=header)


async def _handle_row_edits(update: Update, context: ContextTypes.DEFAULT_TYPE, sheet: str) -> None:
    config = context.application.bot_data["config"]
    store = context.application.bot_data["store"]
    message = update.effective_message
    today = datetime.now(config.timezone).date()
    try:
        edits = parse_row_edits(message.text, sheet, today)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    account_col = ACCOUNT_COLUMNS.get(sheet)
    original_types = [
        str(edit.updates[1])
        for edit in edits
        if edit.sheet == "Egresos" and edit.updates.get(1) is not None
    ]
    original_accounts = [
        str(edit.updates[account_col])
        for edit in edits
        if account_col is not None and edit.updates.get(account_col) is not None
    ]
    key = f"{update.effective_chat.id}:{message.message_id}"
    try:
        async with context.application.bot_data["write_lock"]:
            saved = await asyncio.to_thread(store.apply_edits, edits, key)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al editar filas en Sheets (%s)", type(exc).__name__)
        await send_text(update,
            "No pude confirmar la edición en Google Sheets. Revisá el documento antes de reenviar."
        )
        return
    if not saved:
        await send_text(update, "Este mensaje ya estaba aplicado; no se duplicó.")
        return
    row_list = ", ".join(str(edit.row) for edit in edits)
    resolved_types = [
        str(edit.updates[1])
        for edit in edits
        if edit.sheet == "Egresos" and edit.updates.get(1) is not None
    ]
    resolved_accounts = [
        str(edit.updates[account_col])
        for edit in edits
        if account_col is not None and edit.updates.get(account_col) is not None
    ]
    reply = f"Actualizadas {len(edits)} fila(s) en {sheet} ({row_list})."
    reply += _format_resolved_changes(original_types, resolved_types, original_accounts, resolved_accounts)
    await send_text(update, reply)


async def _download_telegram_file(file_id: str, config: Config, bot=None) -> bytes:
    """Descarga los bytes de un archivo de Telegram (polling o webhook)."""
    async def _fetch(active_bot) -> bytes:
        tg_file = await active_bot.get_file(file_id)
        if (getattr(tg_file, "file_size", None) or 0) > MAX_RECEIPT_IMAGE_BYTES:
            raise InputError(IMAGE_TOO_LARGE_MSG)
        data = bytes(await tg_file.download_as_bytearray())
        if len(data) > MAX_RECEIPT_IMAGE_BYTES:
            raise InputError(IMAGE_TOO_LARGE_MSG)
        return data

    if bot is not None:
        return await _fetch(bot)
    request = RetryingHTTPXRequest(connection_pool_size=4, connect_timeout=10.0, read_timeout=20.0)
    async with Bot(token=config.telegram_token, request=request) as tmp_bot:
        return await _fetch(tmp_bot)


def _format_receipt_draft_line(item, category: str, account: str, when_str: str) -> str:
    head = item.product.lower().lstrip("/").split("@", 1)[0]
    prefix = "gasto | " if head in MOVEMENT_KIND_KEYWORDS else ""
    return (
        f"{prefix}{item.product} | {category} | {format_receipt_number(item.quantity)} | "
        f"{format_receipt_number(item.unit_price, is_price=True)} | {account} | {when_str}"
    )


def _format_receipt_drafts(
    parsed: ParsedReceipt,
    categories: list[str],
    account: str,
    fallback_date: date,
    *,
    draft_id: str = "",
) -> list[tuple[str, str | None, str]]:
    """Divide los ítems en uno o más borradores (<=50 ítems y <=3500 chars cada uno).

    Devuelve lista de (draft_text, chunk_draft_id, reply_message).
    """
    when = parsed.receipt_date or fallback_date
    when_str = when.strftime("%d/%m/%Y")
    lines = [
        _format_receipt_draft_line(item, category, account, when_str)
        for item, category in zip(parsed.items, categories)
    ]
    footer = (
        'Respondé "ok" (o "si") para guardar, "cancelar" para descartar, '
        "o enviá el borrador corregido directamente."
    )
    reserved_header = format_receipt_draft_header(draft_id, part=99, total_parts=99)
    max_body = DRAFT_CHUNK_CHAR_LIMIT - len(reserved_header) - len(footer) - 3

    batches: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        added_len = len(line) + (1 if current else 0)
        if current and (len(current) >= MAX_MOVEMENTS_PER_MESSAGE or current_len + added_len > max_body):
            batches.append(current)
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += added_len
    if current:
        batches.append(current)

    total_parts = len(batches)
    result: list[tuple[str, str | None, str]] = []
    for part, batch_lines in enumerate(batches, 1):
        header = format_receipt_draft_header(draft_id, part=part, total_parts=total_parts)
        draft_text = "\n".join(batch_lines)
        chunk_id = (
            f"{draft_id}-p{part}" if (draft_id and total_parts > 1)
            else (draft_id or None)
        )
        result.append((draft_text, chunk_id, f"{header}\n{draft_text}\n\n{footer}"))
    return result


def _extract_image_file_id(message) -> tuple[str | None, str | None]:
    """Devuelve (file_id, error_msg) si el mensaje trae una foto o imagen adjunta."""
    photos = getattr(message, "photo", None)
    if photos:
        photo_size = getattr(photos[-1], "file_size", None) or 0
        if photo_size > MAX_RECEIPT_IMAGE_BYTES:
            return None, IMAGE_TOO_LARGE_MSG
        return photos[-1].file_id, None
    document = getattr(message, "document", None)
    if document and (getattr(document, "mime_type", None) or "").startswith("image/"):
        file_size = getattr(document, "file_size", None) or 0
        if file_size > MAX_RECEIPT_IMAGE_BYTES:
            return None, IMAGE_TOO_LARGE_MSG
        return document.file_id, None
    return None, None


async def handle_receipt_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    message = update.effective_message
    if not message:
        return
    file_id, size_error = _extract_image_file_id(message)
    if size_error:
        await send_text(update, size_error)
        return
    if not file_id:
        await unsupported(update, context)
        return

    config = context.application.bot_data["config"]
    store = context.application.bot_data["store"]
    caption = (getattr(message, "caption", None) or "").strip()
    if caption:
        try:
            account = await asyncio.to_thread(store.resolve_account, caption)
        except InputError as exc:
            await send_text(update, str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            logger.error("Error al resolver cuenta para ticket (%s)", type(exc).__name__)
            await send_text(update, "No pude validar la cuenta indicada en el comentario.")
            return
    else:
        account = DEFAULT_ACCOUNT

    try:
        image_bytes = await _download_telegram_file(file_id, config, getattr(context, "bot", None))
    except InputError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Error al descargar foto desde Telegram (%s)", type(exc).__name__)
        await send_text(update, "No pude descargar la foto desde Telegram. Probá reenviarla en unos segundos.")
        return

    if len(image_bytes) > MAX_RECEIPT_IMAGE_BYTES:
        await send_text(update, IMAGE_TOO_LARGE_MSG)
        return

    try:
        raw_text = await asyncio.to_thread(
            extract_text_from_image,
            image_bytes,
            lang=getattr(config, "ocr_lang", ""),
            tesseract_cmd=getattr(config, "tesseract_cmd", ""),
        )
    except OcrError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Error inesperado en OCR (%s)", type(exc).__name__)
        await send_text(update, "No pude procesar la imagen del ticket.")
        return

    parsed = parse_receipt_text(raw_text)
    if not parsed.items:
        await send_text(
            update,
            "No pude detectar productos en el ticket. Probá con una foto más nítida, derecha y con buena luz.",
        )
        return

    try:
        categories = await asyncio.to_thread(
            store.infer_expense_types,
            [item.product for item in parsed.items],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("No se pudo leer historial de Egresos para inferir tipos (%s)", type(exc).__name__)
        categories = ["Otros"] * len(parsed.items)

    today = datetime.now(config.timezone).date()
    msg_id = getattr(message, "message_id", None)
    draft_id = str(msg_id) if msg_id is not None else ""
    drafts = _format_receipt_drafts(parsed, categories, account, today, draft_id=draft_id)
    chat_id = update.effective_chat.id if update.effective_chat is not None else None
    if chat_id is not None:
        _pending_receipts[chat_id] = [
            (draft_text, f"{chat_id}:draft:{chunk_id}" if chunk_id else None)
            for draft_text, chunk_id, _ in drafts
        ]
    for _, _, reply in drafts:
        await send_text(update, reply)


def _get_pending_entries(chat_id: int | None) -> list[tuple[str, str | None]]:
    if chat_id is None:
        return []
    raw = _pending_receipts.get(chat_id)
    if not raw:
        return []
    if isinstance(raw, str):
        return [(raw, None)]
    return list(raw)


def _matches_pending_entry(
    entry_text: str,
    entry_key: str | None,
    *,
    draft_text: str,
    draft_key: str | None,
) -> bool:
    if draft_key is not None and entry_key is not None:
        return entry_key == draft_key
    return entry_text == draft_text


def _remove_pending_entry(chat_id: int | None, *, draft_text: str, draft_key: str | None) -> None:
    if chat_id is None or chat_id not in _pending_receipts:
        return
    entries = _get_pending_entries(chat_id)
    remaining = [
        (text, key)
        for text, key in entries
        if not _matches_pending_entry(text, key, draft_text=draft_text, draft_key=draft_key)
    ]
    if remaining:
        _pending_receipts[chat_id] = remaining
    else:
        _pending_receipts.pop(chat_id, None)


async def _save_movements_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_text: str,
    *,
    idempotency_key: str | None = None,
    clear_pending: bool = True,
) -> bool:
    config = context.application.bot_data["config"]
    message = update.effective_message
    try:
        movements = parse_message(raw_text, datetime.now(config.timezone).date())
    except InputError as exc:
        await send_text(update, str(exc))
        return False
    store = context.application.bot_data["store"]
    key = idempotency_key or f"{update.effective_chat.id}:{message.message_id}"
    original_types = [movement.values[1] for movement in movements if movement.sheet == "Egresos"]
    original_accounts = [
        movement.values[ACCOUNT_COLUMNS[movement.sheet]]
        for movement in movements
        if movement.sheet in ACCOUNT_COLUMNS
    ]
    try:
        async with context.application.bot_data["write_lock"]:
            saved = await asyncio.to_thread(store.save, movements, key)
    except InputError as exc:
        await send_text(update, str(exc))
        return False
    except Exception as exc:  # noqa: BLE001
        # No registrar el mensaje financiero, tokens ni respuestas de Google.
        logger.error("Error al guardar en Sheets (%s)", type(exc).__name__)
        await send_text(update,
            "No pude confirmar el guardado en Google Sheets. Revisá el documento antes de reenviar: "
            "si hubo un corte de conexión, el mensaje podría haberse guardado."
        )
        return False
    if not saved:
        await send_text(update, "Este mensaje ya estaba guardado; no se duplicó.")
        return True
    if clear_pending and update.effective_chat is not None:
        _pending_receipts.pop(update.effective_chat.id, None)
    counts = Counter(movement.sheet for movement in movements)
    details = ", ".join(f"{sheet}: {count}" for sheet, count in counts.items())
    resolved_types = [movement.values[1] for movement in movements if movement.sheet == "Egresos"]
    resolved_accounts = [
        movement.values[ACCOUNT_COLUMNS[movement.sheet]]
        for movement in movements
        if movement.sheet in ACCOUNT_COLUMNS
    ]
    reply = f"Guardados {len(movements)} movimientos en {config.spreadsheet_name}.\n{details}"
    reply += _format_resolved_changes(original_types, resolved_types, original_accounts, resolved_accounts)
    reply = await _append_expense_balances(reply, store, movements)
    await send_text(update, reply)
    return True


async def register(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    message = update.effective_message
    if not message or not message.text:
        return
    chat_id = update.effective_chat.id if update.effective_chat is not None else None
    reply_to = getattr(message, "reply_to_message", None)
    reply_text = getattr(reply_to, "text", None) if reply_to else None

    non_empty_lines = [line.strip() for line in message.text.splitlines() if line.strip()]
    is_row_edit = bool(non_empty_lines) and all(ROW_EDIT_PREFIX.match(line) for line in non_empty_lines)
    if is_row_edit:
        reply_sheet = extract_show_sheet(reply_text) if reply_text else None
        if reply_sheet is None and chat_id is not None:
            reply_sheet = _last_shown_sheet.get(chat_id)
        if reply_sheet is None:
            await send_text(
                update,
                "No puedo saber qué hoja querés editar (el servidor se reinició o no ejecutaste /mostrar). "
                "Respondé directamente al mensaje de /mostrar o volvé a ejecutar /mostrar.",
            )
            return
        await _handle_row_edits(update, context, reply_sheet)
        return

    normalized_cmd = message.text.strip().lower()
    reply_draft_info = extract_receipt_draft_info(reply_text) if reply_text else None
    reply_draft_key: str | None = None
    if reply_draft_info is not None and chat_id is not None:
        _, reply_draft_id = reply_draft_info
        if reply_draft_id:
            reply_draft_key = f"{chat_id}:draft:{reply_draft_id}"
        elif getattr(reply_to, "message_id", None) is not None:
            reply_draft_key = f"{chat_id}:draft:msg:{reply_to.message_id}"

    if normalized_cmd in CONFIRM_WORDS:
        if reply_draft_info is not None:
            reply_draft_text, _ = reply_draft_info
            saved = await _save_movements_text(
                update,
                context,
                reply_draft_text,
                idempotency_key=reply_draft_key,
                clear_pending=False,
            )
            if saved:
                _remove_pending_entry(chat_id, draft_text=reply_draft_text, draft_key=reply_draft_key)
            return
        pending_entries = _get_pending_entries(chat_id)
        if pending_entries:
            for batch_text, batch_key in pending_entries:
                saved = await _save_movements_text(
                    update,
                    context,
                    batch_text,
                    idempotency_key=batch_key,
                    clear_pending=False,
                )
                if not saved:
                    break
                _remove_pending_entry(chat_id, draft_text=batch_text, draft_key=batch_key)
            return
        await send_text(
            update,
            "No hay ningún borrador de ticket pendiente (o el servidor se reinició). "
            'Si querés guardar un borrador anterior, respondé directamente a ese mensaje con "ok".',
        )
        return

    if normalized_cmd in CANCEL_WORDS:
        if reply_draft_info is not None:
            _remove_pending_entry(chat_id, draft_text=reply_draft_info[0], draft_key=reply_draft_key)
            await send_text(update, "Borrador de ticket descartado.")
            return
        if _get_pending_entries(chat_id):
            if chat_id is not None:
                _pending_receipts.pop(chat_id, None)
            await send_text(update, "Borrador de ticket descartado.")
            return
        await send_text(update, "No hay ningún borrador de ticket pendiente para descartar.")
        return

    try:
        summary_query = parse_summary_query(message.text)
        adjustment_query = None if summary_query is not None else parse_adjustment_query(message.text)
        show_query = None if (summary_query is not None or adjustment_query is not None) else parse_show_query(message.text)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    if summary_query is not None:
        await _handle_summary(update, context, summary_query)
        return
    if adjustment_query is not None:
        await _handle_adjustment(update, context, adjustment_query)
        return
    if show_query is not None:
        await _handle_show(update, context, show_query)
        return
    pasted_draft = extract_receipt_draft_info(message.text)
    if pasted_draft is not None:
        pasted_text, pasted_id = pasted_draft
        if pasted_id and chat_id is not None:
            saved = await _save_movements_text(update, context, pasted_text, clear_pending=False)
            if saved:
                _remove_pending_entry(
                    chat_id,
                    draft_text=pasted_text,
                    draft_key=f"{chat_id}:draft:{pasted_id}",
                )
            return
        await _save_movements_text(update, context, pasted_text)
        return
    await _save_movements_text(update, context, message.text)


async def unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await authorized(update, context):
        await send_text(update, "Enviá los movimientos como texto o una foto de ticket. Consultá /ayuda para ver el formato.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Error del bot (%s)", type(context.error).__name__)


async def dispatch_webhook_update(update: Update, config: Config, store: SheetsStore) -> list[str]:
    """Despacha un Update en modo webhook capturando las respuestas sin llamar a Telegram."""
    message = update.effective_message
    if message is None:
        return []
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"config": config, "store": store, "write_lock": asyncio.Lock()}
        )
    )
    captured: list[str] = []
    token = _inline_replies.set(captured)
    try:
        text = message.text
        file_id, size_error = _extract_image_file_id(message)
        if file_id or size_error:
            await handle_receipt_photo(update, context)
        elif not text:
            await unsupported(update, context)
        elif text.startswith("/"):
            head = re.split(r"[\s|;]", text, maxsplit=1)[0]
            cmd = head.lower().lstrip("/").split("@", 1)[0]
            if cmd == "id":
                await identity(update, context)
            elif cmd in ("start", "help", "ayuda"):
                await help_command(update, context)
            elif cmd == "cuentas":
                await accounts_command(update, context)
            elif cmd == "tipos":
                await types_command(update, context)
            elif cmd in ("resumen", "ajuste", "mostrar", "gasto", "egreso", "ingreso", "deuda"):
                await register(update, context)
            else:
                await unsupported(update, context)
        else:
            await register(update, context)
    finally:
        _inline_replies.reset(token)
    return captured


def build_application(config: Config, store: SheetsStore, *, use_updater: bool = True) -> Application:
    builder = Application.builder().token(config.telegram_token).concurrent_updates(False)
    if not use_updater:
        builder = builder.updater(None).request(
            RetryingHTTPXRequest(connection_pool_size=8, connect_timeout=10.0, read_timeout=15.0)
        )
    else:
        builder = builder.request(RetryingHTTPXRequest())
    app = builder.build()
    app.bot_data.update(config=config, store=store, write_lock=asyncio.Lock())
    app.add_handler(CommandHandler("id", identity))
    app.add_handler(CommandHandler(["start", "help", "ayuda"], help_command))
    app.add_handler(CommandHandler("cuentas", accounts_command))
    app.add_handler(CommandHandler("tipos", types_command))
    # Todos los comandos de consulta/edición/registro pasan por el mismo despachador.
    app.add_handler(CommandHandler(["resumen", "ajuste", "mostrar", "gasto", "egreso", "ingreso", "deuda"], register))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_receipt_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, register))
    app.add_handler(MessageHandler(filters.ALL, unsupported))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # HTTPX puede imprimir URLs que incluyen el token de Telegram.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        config = Config.load()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    try:
        store = SheetsStore(config)
    except SheetLayoutError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            f"No se pudo conectar a Google Sheets ({type(exc).__name__}). "
            "Revisá las credenciales, las APIs habilitadas y el permiso de Editor sobre el documento."
        ) from None
    app = build_application(config, store)
    if not config.allowed_users:
        logger.warning("No hay usuarios autorizados. Obtené tu ID con /id y completá .env.")
    logger.info("Bot listo. Documento: %s", config.spreadsheet_name)
    app.run_polling(allowed_updates=["message"], drop_pending_updates=False)


if __name__ == "__main__":
    main()
