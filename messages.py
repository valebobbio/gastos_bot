"""Formato de entrada y validación. No depende de Telegram ni de Google."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

HELP_TEXT = """Registro de gastos, ingresos y deudas

Cada línea es un movimiento. Separá los campos con |, ; o doble espacio ("  ").
Podés mezclar tipos en un mismo mensaje.

Gasto (podés omitir "gasto" al inicio):
gasto | producto | tipo | cantidad | precio unitario | origen | fecha
producto | tipo | cantidad | precio unitario | origen | fecha

Ingreso:
ingreso | origen | destino | total | comentario | fecha

Deuda:
deuda | acreedor | descripción | total | cuotas | cuotas pagadas | vencimiento | fecha

Ejemplo (3 movimientos):
gasto | Leche | Alimentos | 2 | 1500 | Efectivo
gasto | Pan | Alimentos | 1 | 2500 | Efectivo
ingreso | Trabajo | Banco | 850000 | Sueldo

Ejemplo de deuda:
deuda | Banco | Notebook | 600000 | 6 | 0 | 15/11/2026

La fecha final es opcional; por defecto, hoy.
Fechas: DD/MM/AAAA o AAAA-MM-DD; también hoy.
Vencimiento: una fecha o - si no tiene.
Importes: 1500, 1500,50 o 1.500,50. Punto solo: decimal (1500.50).
Cantidad 0, vacía o -: se toma el precio unitario como total.
Cuenta (Origen en gasto / Destino en ingreso): si queda vacía o con -, usa Itaú por defecto.
Cuotas 0: deuda sin cuotas. Cuotas pagadas debe ser 0.
Usá - para un comentario vacío.
También podés usar /gasto, /ingreso o /deuda al inicio de una línea.

/ayuda: este mensaje
/cuentas: cuentas disponibles (Origen en gastos y Destino en ingresos) y sus abreviaciones
/tipos: tipos disponibles para gastos y sus abreviaciones
/resumen: balance del mes actual (también: resumen mes:dic, resumen ita, resumen ita dic; agregá -c para ver todas las columnas)
/ajuste: registra un gasto de ajuste según el saldo real (ejemplo: ajuste ita 15000)
/mostrar: últimas N filas de una hoja (ej: mostrar - 5, mostrar ingresos 5); respondé ese mensaje con "<fila>- ..." para editar o "<fila>- -q" para vaciar la fila
/id: tu ID para autorizarlo en .env

Tickets por foto (OCR local):
Enviá una foto de un ticket (opcionalmente con la cuenta en el comentario, ej. "mp"). El bot arma un borrador infiriendo cada Tipo desde tu historial de Egresos; respondé "ok" para guardar, "cancelar" para descartar o enviá el borrador corregido.

Si una línea tiene errores, no se guarda ninguna.
Registrar una deuda no genera un gasto automáticamente.
"""

HEADERS = {
    "Egresos": ["Producto", "Tipo", "Fecha", "Cantidad", "Precio unitario", "Precio total", "Origen"],
    "Ingresos": ["Origen", "Destino", "Fecha", "Comentario", "Total"],
    "Deudas": ["Fecha", "Acreedor", "Descripción", "Total", "Cuotas", "Cuotas pagadas", "Monto cuota", "Pagado", "FechaLim", "Estado"],
}
SHOW_FORMATS = {
    "Egresos": ("Producto | Tipo | Cantidad | Precio unitario | Origen | Fecha", (0, 1, 3, 4, 6, 2)),
    "Ingresos": ("Origen | Destino | Total | Comentario | Fecha", (0, 1, 4, 3, 2)),
    "Deudas": ("Acreedor | Descripción | Total | Cuotas | Cuotas pagadas | Vencimiento | Fecha", (1, 2, 3, 4, 5, 8, 0)),
}
DEFAULT_ACCOUNT = "Itaú"
DEFAULT_SHOW_COUNT = 5
MAX_MOVEMENTS_PER_MESSAGE = 50
RECEIPT_DRAFT_HEADER = "Ticket detectado (borrador):"
RECEIPT_DRAFT_FOOTER_PREFIX = 'Respondé "ok"'
_RECEIPT_DRAFT_HEADER_RE = re.compile(
    r"^Ticket detectado \(borrador\):(?:\s+#([A-Za-z0-9_-]+))?(?:\s+\((\d+)/(\d+)\))?$"
    r"|^Ticket detectado \(borrador(?:\s+#([A-Za-z0-9_-]+))?(?:(?:,\s*|\s+)(\d+)/(\d+))?\):$"
)


class InputError(ValueError):
    """Error de entrada que puede mostrarse al usuario."""


def _extract_command_tokens(text: str, expected: str) -> list[str] | None:
    """Devuelve los tokens de un comando de una línea (sin | ni ;) si coincide con `expected`."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or "|" in lines[0] or ";" in lines[0]:
        return None
    raw_tokens = lines[0].split()
    command = raw_tokens[0].lower().lstrip("/").split("@", 1)[0]
    return raw_tokens if command == expected else None


def _parse_multiline(text: str, parse_item, *, empty_msg: str, limit_msg: str, error_header: str) -> list:
    lines = [(i, line.strip()) for i, line in enumerate(text.splitlines(), 1) if line.strip()]
    if not lines:
        raise InputError(empty_msg)
    if len(lines) > MAX_MOVEMENTS_PER_MESSAGE:
        raise InputError(limit_msg)
    items = []
    errors = []
    for index, line in lines:
        try:
            items.append(parse_item(line))
        except InputError as exc:
            errors.append(f"Línea {index}: {exc}")
    if errors:
        raise InputError(f"{error_header}\n" + "\n".join(errors))
    return items


@dataclass(frozen=True)
class SummaryQuery:
    tokens: tuple[str, ...]
    month: str | None = None
    month_explicit: bool = False
    detailed: bool = False


def parse_summary_query(text: str) -> SummaryQuery | None:
    """Parsea 'resumen ...' o '/resumen ...'. Devuelve None si el texto no es un resumen."""
    raw_tokens = _extract_command_tokens(text, "resumen")
    if raw_tokens is None:
        return None

    detailed = False
    month: str | None = None
    month_explicit = False
    rest: list[str] = []
    for token in raw_tokens[1:]:
        lower = token.lower()
        if lower == "-c":
            detailed = True
        elif lower.startswith("mes:"):
            if month_explicit:
                raise InputError("Indicá solo un parámetro mes:<mes>.")
            value = token[4:].strip()
            if not value:
                raise InputError("Indicá un mes después de mes: (ejemplo: resumen mes:dic).")
            month = value
            month_explicit = True
        else:
            rest.append(token)
    return SummaryQuery(tuple(rest), month=month, month_explicit=month_explicit, detailed=detailed)


@dataclass(frozen=True)
class AdjustmentQuery:
    account: str
    amount: Decimal


def parse_adjustment_query(text: str) -> AdjustmentQuery | None:
    """Parsea 'ajuste <cuenta> <monto>' o '/ajuste <cuenta> <monto>'."""
    raw_tokens = _extract_command_tokens(text, "ajuste")
    if raw_tokens is None:
        return None
    if len(raw_tokens) < 3:
        raise InputError("Uso: ajuste <cuenta> <monto> (ejemplo: ajuste ita 15000).")
    account = " ".join(raw_tokens[1:-1]).strip()
    if not account:
        raise InputError("Cuenta: no puede estar vacía.")
    return AdjustmentQuery(account=account, amount=signed_number(raw_tokens[-1], "Monto"))


@dataclass(frozen=True)
class ShowQuery:
    sheet: str
    count: int


@dataclass(frozen=True)
class RowEdit:
    sheet: str
    row: int
    # Mapeo col_index (0-based en la hoja) -> nuevo valor (None significa vaciar celda).
    updates: dict[int, object]


def _resolve_sheet_name(raw: str) -> str:
    token = raw.strip().lower()
    if token in ("-", "egresos", "egreso", "gastos", "gasto") or "egresos".startswith(token):
        return "Egresos"
    if token in ("ingresos", "ingreso") or "ingresos".startswith(token):
        return "Ingresos"
    if token in ("deudas", "deuda") or "deudas".startswith(token):
        return "Deudas"
    raise InputError(f"Hoja inválida: {raw!r}. Usá Egresos, Ingresos, Deudas o -.")


def parse_show_query(text: str) -> ShowQuery | None:
    """Parsea 'mostrar [hoja|-] [número|-]' o '/mostrar ...'."""
    raw_tokens = _extract_command_tokens(text, "mostrar")
    if raw_tokens is None:
        return None
    if len(raw_tokens) == 1:
        sheet_raw, count_raw = "-", "-"
    elif len(raw_tokens) == 2:
        if raw_tokens[1] == "-":
            sheet_raw, count_raw = "-", "-"
        elif re.fullmatch(r"\d+", raw_tokens[1]):
            sheet_raw, count_raw = "-", raw_tokens[1]
        else:
            sheet_raw, count_raw = raw_tokens[1], "-"
    elif len(raw_tokens) == 3:
        sheet_raw, count_raw = raw_tokens[1], raw_tokens[2]
    else:
        raise InputError("Uso: mostrar [hoja|-] [cantidad|-] (ejemplo: mostrar, mostrar - 5, mostrar ingresos).")
    sheet = _resolve_sheet_name(sheet_raw)
    if count_raw == "-":
        return ShowQuery(sheet=sheet, count=DEFAULT_SHOW_COUNT)
    if not re.fullmatch(r"\d{1,3}", count_raw) or not (1 <= int(count_raw) <= 50):
        raise InputError("La cantidad de filas a mostrar debe ser un entero entre 1 y 50.")
    return ShowQuery(sheet=sheet, count=int(count_raw))


def format_show_header(sheet: str) -> str:
    return f"{sheet} (fila- {SHOW_FORMATS[sheet][0]}):"


def extract_show_sheet(reply_text: str) -> str | None:
    """Detecta la hoja a partir de la primera línea de una respuesta de /mostrar."""
    first_line = next((line.strip() for line in reply_text.splitlines() if line.strip()), "")
    for sheet in SHOW_FORMATS:
        if first_line.startswith(f"{sheet} (fila- "):
            return sheet
    return None


def format_receipt_draft_header(draft_id: str = "", *, part: int = 1, total_parts: int = 1) -> str:
    """Formatea el encabezado de un borrador de ticket (con ID y parte opcionales)."""
    parts = [RECEIPT_DRAFT_HEADER]
    if draft_id:
        parts.append(f"#{draft_id}")
    if total_parts > 1:
        parts.append(f"({part}/{total_parts})")
    return " ".join(parts)


def extract_receipt_draft_info(reply_text: str) -> tuple[str, str | None] | None:
    """Extrae (texto_borrador, id_borrador) desde un mensaje de borrador de OCR."""
    lines = reply_text.splitlines()
    if not lines:
        return None
    header_match = _RECEIPT_DRAFT_HEADER_RE.match(lines[0].strip())
    if not header_match:
        return None
    raw_id = header_match.group(1) or header_match.group(4)
    part_num = header_match.group(2) or header_match.group(5)
    draft_id = f"{raw_id}-p{part_num}" if (raw_id and part_num) else raw_id
    draft_lines: list[str] = []
    for index, line in enumerate(lines[1:], 1):
        stripped = line.strip()
        if stripped.startswith(RECEIPT_DRAFT_FOOTER_PREFIX):
            break
        if not stripped:
            # Permite líneas vacías entre ítems si el usuario editó un borrador copiado,
            # pero corta si lo que sigue es el pie o texto libre sin separadores de campos.
            rest_non_empty = [ln.strip() for ln in lines[index + 1:] if ln.strip()]
            if not rest_non_empty or rest_non_empty[0].startswith(RECEIPT_DRAFT_FOOTER_PREFIX):
                break
            if not any("|" in ln or ";" in ln or "  " in ln for ln in rest_non_empty):
                break
            continue
        draft_lines.append(stripped)
    if not draft_lines:
        return None
    return "\n".join(draft_lines), draft_id


def extract_receipt_draft(reply_text: str) -> str | None:
    """Extrae las líneas de borrador desde una respuesta de OCR de ticket."""
    info = extract_receipt_draft_info(reply_text)
    return info[0] if info is not None else None


def parse_row_edit_line(line: str, sheet: str, today: date) -> RowEdit:
    match = re.fullmatch(r"(\d+)\s*-\s*(.*)", line.strip())
    if not match:
        raise InputError(f"Usá el formato: <fila>- {SHOW_FORMATS[sheet][0]}")
    row_number = int(match.group(1))
    if row_number < 2:
        raise InputError("El número de fila debe ser mayor o igual a 2 (la fila 1 son los encabezados).")
    rest = match.group(2)
    if rest.strip().lower() == "-q":
        if sheet not in HEADERS:
            raise InputError(f"Hoja no soportada: {sheet}.")
        return RowEdit(
            sheet=sheet,
            row=row_number,
            updates={col: None for col in range(len(HEADERS[sheet]))},
        )
    parts = split_fields(rest) if rest.strip() else []
    max_fields = len(SHOW_FORMATS[sheet][1])
    if len(parts) > max_fields:
        raise InputError(f"{sheet}: se esperan como máximo {max_fields} campos después de '<fila>-'.")
    padded = parts + [""] * (max_fields - len(parts))
    updates: dict[int, object] = {}

    if sheet == "Egresos":
        product, category, quantity, price, origin, when_raw = padded
        if product:
            updates[0] = required(product, "Producto")
        if category:
            updates[1] = required(category, "Tipo")
        if quantity:
            updates[3] = None if quantity == "-" else number(quantity, "Cantidad", allow_zero=True, max_decimals=4)
        if price:
            updates[4] = number(price, "Precio unitario")
        if origin:
            updates[6] = DEFAULT_ACCOUNT if origin == "-" else origin
        if when_raw:
            updates[2] = parse_date(when_raw, today)
    elif sheet == "Ingresos":
        origin, destination, total, comment, when_raw = padded
        if origin:
            updates[0] = required(origin, "Origen")
        if destination:
            updates[1] = DEFAULT_ACCOUNT if destination == "-" else destination
        if total:
            updates[4] = number(total, "Total")
        if comment:
            updates[3] = "" if comment == "-" else comment
        if when_raw:
            updates[2] = parse_date(when_raw, today)
    elif sheet == "Deudas":
        creditor, description, total, installments, paid, due, when_raw = padded
        if creditor:
            updates[1] = required(creditor, "Acreedor")
        if description:
            updates[2] = required(description, "Descripción")
        if total:
            updates[3] = number(total, "Total")
        if installments:
            updates[4] = integer(installments, "Cuotas")
        if paid:
            updates[5] = integer(paid, "Cuotas pagadas")
        if 4 in updates and 5 in updates and updates[5] > updates[4]:
            raise InputError("Cuotas pagadas no puede superar Cuotas.")
        if due:
            updates[8] = "" if due == "-" else parse_date(due, today)
        if when_raw:
            updates[0] = parse_date(when_raw, today)
        if 0 in updates and 8 in updates and updates[8] and updates[8] < updates[0]:
            raise InputError("El vencimiento no puede ser anterior a la fecha de la deuda.")
    else:
        raise InputError(f"Hoja no soportada: {sheet}.")

    if not updates:
        raise InputError("Indicá al menos un campo para modificar.")
    return RowEdit(sheet=sheet, row=row_number, updates=updates)


def parse_row_edits(text: str, sheet: str, today: date) -> list[RowEdit]:
    return _parse_multiline(
        text,
        lambda line: parse_row_edit_line(line, sheet, today),
        empty_msg=f"Indicá al menos una fila a editar: <fila>- {SHOW_FORMATS[sheet][0]}",
        limit_msg="El máximo es 50 ediciones por mensaje.",
        error_header="No se modificó ninguna fila.",
    )


@dataclass(frozen=True)
class Movement:
    sheet: str
    # Se usan Decimal y date hasta serializar para Google Sheets.
    values: tuple

    def cells(self, row: int) -> list:
        values = list(self.values)
        if self.sheet == "Egresos":
            values[5] = f"=IF(D{row}=0;E{row};D{row}*E{row})"
        elif self.sheet == "Deudas":
            values[6] = f"=IF(E{row}=0;D{row};D{row}/E{row})"
            values[7] = f"=IF(E{row}=0;0;MIN(D{row};F{row}*G{row}))"
            values[9] = (
                f'=IF(H{row}>=D{row};"Pagada";'
                f'IF(AND(ISNUMBER(I{row});I{row}<TODAY());"Vencida";"Pendiente"))'
            )
        return values


def number(text: str, label: str, *, allow_zero: bool = False, max_decimals: int = 2) -> Decimal:
    text = text.strip()
    # Con coma: formato español, puntos de miles estrictamente agrupados.
    if "," in text:
        valid = re.fullmatch(rf"(?:\d+|\d{{1,3}}(?:\.\d{{3}})+),\d{{1,{max_decimals}}}", text)
        normalized = text.replace(".", "").replace(",", ".")
    else:
        valid = re.fullmatch(rf"\d+(?:\.\d{{1,{max_decimals}}})?", text)
        normalized = text
    if not valid:
        raise InputError(f"{label}: número inválido. Usá 1500, 1500,50 o 1.500,50.")
    try:
        result = Decimal(normalized)
    except InvalidOperation as exc:
        raise InputError(f"{label}: número inválido.") from exc
    if result > Decimal(1000000000000) or result < 0 or (result == 0 and not allow_zero):
        raise InputError(f"{label}: debe ser {'mayor o igual a' if allow_zero else 'mayor que'} 0 y no superar 1 billón.")
    return result


def signed_number(text: str, label: str) -> Decimal:
    text = text.strip()
    negative = text.startswith("-")
    unsigned = text[1:] if negative else text
    if not unsigned:
        raise InputError(f"{label}: número inválido. Usá 1500, 1500,50 o 1.500,50.")
    value = number(unsigned, label, allow_zero=True)
    return -value if negative else value


def integer(text: str, label: str) -> int:
    if not re.fullmatch(r"\d{1,6}", text):
        raise InputError(f"{label}: debe ser un entero entre 0 y 999999.")
    return int(text)


def parse_date(text: str, today: date) -> date:
    if text.lower() == "hoy":
        return today
    for pattern, fmt in ((r"\d{2}/\d{2}/\d{4}", "%d/%m/%Y"), (r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d")):
        if re.fullmatch(pattern, text):
            try:
                value = datetime.strptime(text, fmt).date()
                if value.year < 1900:
                    break
                return value
            except ValueError:
                break
    raise InputError(f"Fecha inválida: {text}. Usá DD/MM/AAAA o AAAA-MM-DD (desde 1900).")


def required(text: str, label: str) -> str:
    if not text or text == "-":
        raise InputError(f"{label}: no puede estar vacío.")
    return text


FIELD_SEPARATOR = re.compile(r"\s*[|;]\s*| {2}")


def split_fields(line: str) -> list[str]:
    return [part.strip() for part in FIELD_SEPARATOR.split(line.strip())]


def parse_line(line: str, today: date) -> Movement:
    parts = split_fields(line)
    kind = parts[0].lower().lstrip("/").split("@", 1)[0]
    sizes = {"gasto": 6, "egreso": 6, "ingreso": 5, "deuda": 7}
    if kind not in sizes:
        if parts[0].startswith("/"):
            raise InputError("El primer campo debe ser gasto, ingreso o deuda. Consultá /ayuda.")
        parts = ["gasto", *parts]
        kind = "gasto"
    expected = sizes[kind]
    if len(parts) not in (expected, expected + 1):
        raise InputError(
            f"{kind}: se esperan {expected - 1} campos después del tipo "
            "(o 5 campos directos para gasto) y, opcionalmente, la fecha. Consultá /ayuda."
        )
    when = parse_date(parts[-1], today) if len(parts) == expected + 1 else today
    fields = parts[1:expected]
    if kind in ("gasto", "egreso"):
        product, category, quantity, price, origin = fields
        return Movement("Egresos", (
            required(product, "Producto"), required(category, "Tipo"), when,
            None if not quantity or quantity == "-" else number(quantity, "Cantidad", allow_zero=True, max_decimals=4),
            number(price, "Precio unitario"),
            None, DEFAULT_ACCOUNT if not origin or origin == "-" else origin,
        ))
    if kind == "ingreso":
        origin, destination, total, comment = fields
        return Movement("Ingresos", (
            required(origin, "Origen"),
            DEFAULT_ACCOUNT if not destination or destination == "-" else destination,
            when,
            "" if comment == "-" else comment, number(total, "Total"),
        ))
    creditor, description, total, installments, paid, due = fields
    count = integer(installments, "Cuotas")
    paid_count = integer(paid, "Cuotas pagadas")
    if paid_count > count:
        raise InputError("Cuotas pagadas no puede superar Cuotas.")
    deadline = "" if due == "-" else parse_date(due, today)
    if deadline and deadline < when:
        raise InputError("El vencimiento no puede ser anterior a la fecha de la deuda.")
    return Movement("Deudas", (
        when, required(creditor, "Acreedor"), required(description, "Descripción"),
        number(total, "Total"), count, paid_count, None, None, deadline, None,
    ))


def parse_message(text: str, today: date) -> list[Movement]:
    return _parse_multiline(
        text,
        lambda line: parse_line(line, today),
        empty_msg="Enviá al menos un movimiento. Consultá /ayuda.",
        limit_msg="El máximo es 50 movimientos por mensaje.",
        error_header="No se guardó ningún movimiento.",
    )
