"""Bot de Telegram: python3 bot.py."""

import asyncio
import logging
import re
from collections import Counter
from datetime import datetime

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.request import HTTPXRequest

from config import Config
from messages import (
    AdjustmentQuery,
    DEFAULT_ACCOUNT,
    HELP_TEXT,
    InputError,
    ShowQuery,
    SummaryQuery,
    extract_show_sheet,
    format_show_header,
    parse_adjustment_query,
    parse_message,
    parse_row_edits,
    parse_show_query,
    parse_summary_query,
)
from sheets import ACCOUNT_COLUMNS, SheetLayoutError, SheetsStore, SummaryRow, suggest_shortcuts

logger = logging.getLogger(__name__)
ROW_EDIT_PREFIX = re.compile(r"^\d+\s*-")
_last_shown_sheet: dict[int, str] = {}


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
    if update.effective_message:
        for chunk in _split_chunks(text, header=repeat_header):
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


async def accounts_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    store = context.application.bot_data["store"]
    try:
        origins = await asyncio.to_thread(store.expense_origins)
    except Exception as exc:
        logger.error("Error al leer cuentas en Sheets (%s)", type(exc).__name__)
        await send_text(update, "No pude leer las cuentas desde Google Sheets.")
        return
    if not origins:
        await send_text(update, "No encontré una lista desplegable de cuentas en Egresos!G2.")
        return
    lines = ["Cuentas disponibles (Origen en Egresos / Destino en Ingresos):"]
    for origin in origins:
        shortcuts = suggest_shortcuts(origin, origins)
        suffix = " (por defecto)" if origin == DEFAULT_ACCOUNT else ""
        if shortcuts:
            lines.append(f"- {origin}{suffix} → {', '.join(shortcuts)}")
        else:
            lines.append(f"- {origin}{suffix}")
    lines.append(f"\nSi dejás el campo vacío o con -, se usa {DEFAULT_ACCOUNT}.")
    await send_text(update, "\n".join(lines))


async def types_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    store = context.application.bot_data["store"]
    try:
        types = await asyncio.to_thread(store.expense_types)
    except Exception as exc:
        logger.error("Error al leer tipos en Sheets (%s)", type(exc).__name__)
        await send_text(update, "No pude leer los tipos desde Google Sheets.")
        return
    if not types:
        await send_text(update, "No encontré una lista desplegable de tipos en Egresos!B2.")
        return
    lines = ["Tipos disponibles para Egresos:"]
    for item in types:
        shortcuts = suggest_shortcuts(item, types)
        if shortcuts:
            lines.append(f"- {item} → {', '.join(shortcuts)}")
        else:
            lines.append(f"- {item}")
    await send_text(update, "\n".join(lines))


def format_summary_rows(rows: list[SummaryRow], *, detailed: bool = False) -> str:
    grouped: dict[str, list[SummaryRow]] = {}
    for row in rows:
        grouped.setdefault(row.month, []).append(row)
    sections = []
    for month_name, items in grouped.items():
        if not detailed:
            lines = [f"Balance total ({month_name}):"]
            lines.extend(f"- {item.account}: {item.total_balance}" for item in items)
        else:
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
    except Exception as exc:
        logger.error("Error al leer Resumen en Sheets (%s)", type(exc).__name__)
        await send_text(update, "No pude leer el resumen desde Google Sheets.")
        return
    await send_text(update, format_summary_rows(rows, detailed=query.detailed))


async def summary_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    message = update.effective_message
    if not message or not message.text:
        return
    try:
        query = parse_summary_query(message.text)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    if query is not None:
        await _handle_summary(update, context, query)


async def _append_expense_balances(reply: str, store: SheetsStore, movements: list) -> str:
    if not any(movement.sheet == "Egresos" for movement in movements):
        return reply
    try:
        balances = await asyncio.to_thread(store.expense_balances, movements)
    except Exception as exc:
        logger.warning("No se pudo leer el balance en Resumen (%s)", type(exc).__name__)
        balances = []
    if not balances:
        return reply
    grouped_balances: dict[str, list[tuple[str, str]]] = {}
    for month_name, account, balance in balances:
        grouped_balances.setdefault(month_name, []).append((account, balance))
    sections = []
    for month_name, items in grouped_balances.items():
        lines = [f"Balance total ({month_name}):"]
        lines.extend(f"- {account}: {balance}" for account, balance in items)
        sections.append("\n".join(lines))
    return reply + "\n\n" + "\n".join(sections)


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
    except Exception as exc:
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


async def adjustment_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    message = update.effective_message
    if not message or not message.text:
        return
    try:
        query = parse_adjustment_query(message.text)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    if query is not None:
        await _handle_adjustment(update, context, query)


async def _handle_show(update: Update, context: ContextTypes.DEFAULT_TYPE, query: ShowQuery) -> None:
    store = context.application.bot_data["store"]
    try:
        rows = await asyncio.to_thread(store.last_rows, query.sheet, query.count)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:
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


async def show_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    message = update.effective_message
    if not message or not message.text:
        return
    try:
        query = parse_show_query(message.text)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    if query is not None:
        await _handle_show(update, context, query)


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
    original_types = [
        str(edit.updates[1])
        for edit in edits
        if edit.sheet == "Egresos" and edit.updates.get(1) is not None
    ]
    account_col = ACCOUNT_COLUMNS[sheet][0] if sheet in ACCOUNT_COLUMNS else None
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
    except Exception as exc:
        logger.error("Error al editar filas en Sheets (%s)", type(exc).__name__)
        await send_text(update,
            "No pude confirmar la edición en Google Sheets. Revisá el documento antes de reenviar."
        )
        return
    if not saved:
        await send_text(update, "Este mensaje ya estaba aplicado; no se duplicó.")
        return
    row_list = ", ".join(str(edit.row) for edit in edits)
    reply = f"Actualizadas {len(edits)} fila(s) en {sheet} ({row_list})."
    resolved_types = [
        str(edit.updates[1])
        for edit in edits
        if edit.sheet == "Egresos" and edit.updates.get(1) is not None
    ]
    type_changes = list(dict.fromkeys(
        f"{before} → {after}"
        for before, after in zip(original_types, resolved_types)
        if before != after
    ))
    resolved_accounts = [
        str(edit.updates[account_col])
        for edit in edits
        if account_col is not None and edit.updates.get(account_col) is not None
    ]
    account_changes = list(dict.fromkeys(
        f"{before} → {after}"
        for before, after in zip(original_accounts, resolved_accounts)
        if before != after
    ))
    if type_changes:
        reply += "\nTipos resueltos: " + ", ".join(type_changes)
    if account_changes:
        reply += "\nCuentas resueltas: " + ", ".join(account_changes)
    await send_text(update, reply)


async def register(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await authorized(update, context):
        return
    message = update.effective_message
    if not message or not message.text:
        return
    non_empty_lines = [line.strip() for line in message.text.splitlines() if line.strip()]
    is_row_edit = bool(non_empty_lines) and all(ROW_EDIT_PREFIX.match(line) for line in non_empty_lines)
    if is_row_edit:
        reply_to = getattr(message, "reply_to_message", None)
        reply_sheet = extract_show_sheet(reply_to.text) if reply_to and getattr(reply_to, "text", None) else None
        if reply_sheet is None and update.effective_chat is not None:
            reply_sheet = _last_shown_sheet.get(update.effective_chat.id)
        if reply_sheet is None:
            await send_text(
                update,
                "No puedo saber qué hoja querés editar (el servidor se reinició o no ejecutaste /mostrar). "
                "Respondé directamente al mensaje de /mostrar o volvé a ejecutar /mostrar.",
            )
            return
        await _handle_row_edits(update, context, reply_sheet)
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
    config = context.application.bot_data["config"]
    try:
        movements = parse_message(message.text, datetime.now(config.timezone).date())
    except InputError as exc:
        await send_text(update, str(exc))
        return
    store = context.application.bot_data["store"]
    key = f"{update.effective_chat.id}:{message.message_id}"
    original_types = [movement.values[1] for movement in movements if movement.sheet == "Egresos"]
    original_accounts = [
        movement.values[ACCOUNT_COLUMNS[movement.sheet][0]]
        for movement in movements
        if movement.sheet in ACCOUNT_COLUMNS
    ]
    try:
        async with context.application.bot_data["write_lock"]:
            saved = await asyncio.to_thread(store.save, movements, key)
    except InputError as exc:
        await send_text(update, str(exc))
        return
    except Exception as exc:
        # No registrar el mensaje financiero, tokens ni respuestas de Google.
        logger.error("Error al guardar en Sheets (%s)", type(exc).__name__)
        await send_text(update,
            "No pude confirmar el guardado en Google Sheets. Revisá el documento antes de reenviar: "
            "si hubo un corte de conexión, el mensaje podría haberse guardado."
        )
        return
    if not saved:
        await send_text(update, "Este mensaje ya estaba guardado; no se duplicó.")
        return
    counts = Counter(movement.sheet for movement in movements)
    details = ", ".join(f"{sheet}: {count}" for sheet, count in counts.items())
    resolved_types = [movement.values[1] for movement in movements if movement.sheet == "Egresos"]
    type_changes = list(dict.fromkeys(
        f"{before} → {after}"
        for before, after in zip(original_types, resolved_types)
        if before != after
    ))
    resolved_accounts = [
        movement.values[ACCOUNT_COLUMNS[movement.sheet][0]]
        for movement in movements
        if movement.sheet in ACCOUNT_COLUMNS
    ]
    changes = list(dict.fromkeys(
        f"{before} → {after}"
        for before, after in zip(original_accounts, resolved_accounts)
        if before != after
    ))
    reply = f"Guardados {len(movements)} movimientos en {config.spreadsheet_name}.\n{details}"
    if type_changes:
        reply += "\nTipos resueltos: " + ", ".join(type_changes)
    if changes:
        reply += "\nCuentas resueltas: " + ", ".join(changes)
    reply = await _append_expense_balances(reply, store, movements)
    await send_text(update, reply)


async def unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await authorized(update, context):
        await send_text(update, "Enviá los movimientos como texto. Consultá /ayuda para ver el formato.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Error del bot (%s)", type(context.error).__name__)


def build_application(config: Config, store: SheetsStore, *, use_updater: bool = True) -> Application:
    builder = Application.builder().token(config.telegram_token).concurrent_updates(False)
    if not use_updater:
        builder = builder.updater(None).request(
            HTTPXRequest(connection_pool_size=8, connect_timeout=10.0, read_timeout=15.0)
        )
    app = builder.build()
    app.bot_data.update(config=config, store=store, write_lock=asyncio.Lock())
    app.add_handler(CommandHandler("id", identity))
    app.add_handler(CommandHandler(["start", "help", "ayuda"], help_command))
    app.add_handler(CommandHandler("cuentas", accounts_command))
    app.add_handler(CommandHandler("tipos", types_command))
    app.add_handler(CommandHandler("resumen", summary_command))
    app.add_handler(CommandHandler("ajuste", adjustment_command))
    app.add_handler(CommandHandler("mostrar", show_command))
    # Los comandos de registro pasan por el mismo parser que el texto normal.
    app.add_handler(CommandHandler(["gasto", "egreso", "ingreso", "deuda"], register))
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
    except Exception as exc:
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
