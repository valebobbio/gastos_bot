"""Persistencia atómica en las hojas de la plantilla de gastos."""

import math
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher

import gspread
from google.oauth2.service_account import Credentials

from config import Config
from messages import (
    DEFAULT_ACCOUNT,
    HEADERS,
    SHOW_FORMATS,
    AdjustmentQuery,
    InputError,
    Movement,
    RowEdit,
    SummaryQuery,
)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]
LOG_SHEET = "_BotRegistro"
LOG_HEADERS = ["Mensaje Telegram", "Movimientos"]
LOG_MAX_ROWS = 200
LOG_TRIM_KEEP = 100
DROPDOWN_CACHE_TTL = 300.0
CALENDAR_CACHE_TTL = 1800.0
PRODUCT_HISTORY_CACHE_TTL = 600.0
_PRODUCT_STOP_TOKENS = frozenset({
    "kg", "kgs", "kilo", "g", "gr", "grs", "un", "uni", "unid", "u", "ud",
    "lt", "lts", "l", "ml", "cc", "paq", "pza", "cj", "x",
    "de", "la", "el", "los", "las", "del", "al", "con", "sin", "por", "en", "a", "y",
})
SUMMARY_SHEET = "Resumen"
CALENDAR_SHEET = "Calendario_pagos"
DROPDOWN_COLUMNS = {
    "Egresos": (
        (1, "B2", "Tipo", False),
        (6, "G2", "Origen", True),
    ),
    "Ingresos": (
        (1, "B2", "Destino", True),
    ),
}
ACCOUNT_COLUMNS = {
    sheet: col_index
    for sheet, columns in DROPDOWN_COLUMNS.items()
    for col_index, _, _, has_default in columns
    if has_default
}


class SheetLayoutError(ValueError):
    """El documento no coincide con la plantilla esperada."""


def quote_sheet(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.strip())
    without_accents = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return without_accents.lower()


def _tokenize(text: str) -> list[str]:
    split_camel = re.sub(r"(?<=[a-zñáéíóúü])(?=[A-ZÑÁÉÍÓÚÜ])", " ", text)
    return re.findall(r"[a-z0-9]+", _normalize_text(split_camel))


def _product_tokens(text: str) -> list[str]:
    return [
        token for token in _tokenize(text)
        if len(token) >= 2 and not token.isdigit() and token not in _PRODUCT_STOP_TOKENS
    ]


def _token_similarity(first: str, second: str) -> float:
    if first == second:
        return 1.0
    if len(first) >= 4 and len(second) >= 4:
        if first.startswith(second) or second.startswith(first):
            return 0.9
        ratio = SequenceMatcher(None, first, second).ratio()
        if ratio >= 0.78:
            return ratio * 0.85
    return 0.0


def _default_other_type(allowed_types: list[str] | None, fallback: str = "Otros") -> str:
    if allowed_types:
        for opt in allowed_types:
            if _normalize_text(opt) in ("otro", "otros"):
                return opt
    return fallback


def _index_expense_history(
    history: list[tuple[str, str]],
    *,
    allowed_types: list[str] | None = None,
) -> tuple[dict[str, Counter[str]], Counter[tuple[str, tuple[str, ...], str]]]:
    allowed_by_norm = {_normalize_text(opt): opt for opt in allowed_types} if allowed_types else None
    exact_by_clean: dict[str, Counter[str]] = {}
    grouped: Counter[tuple[str, tuple[str, ...], str]] = Counter()
    for hist_product, hist_type in history:
        raw_type = hist_type.strip()
        if not raw_type:
            continue
        if allowed_by_norm is not None:
            canonical = allowed_by_norm.get(_normalize_text(raw_type))
            if canonical is None:
                continue
        else:
            canonical = raw_type
        h_tokens = _product_tokens(hist_product)
        if not h_tokens:
            continue
        h_clean = " ".join(h_tokens)
        if h_clean == "ajuste":
            continue
        exact_by_clean.setdefault(h_clean, Counter())[canonical] += 1
        grouped[(h_clean, tuple(h_tokens), canonical)] += 1
    return exact_by_clean, grouped


def _infer_expense_type_indexed(
    product: str,
    exact_by_clean: dict[str, Counter[str]],
    grouped: Counter[tuple[str, tuple[str, ...], str]],
    fallback: str,
) -> str:
    q_tokens = _product_tokens(product)
    if not q_tokens or not grouped:
        return fallback
    q_clean = " ".join(q_tokens)
    exact_counts = exact_by_clean.get(q_clean)
    if exact_counts:
        return exact_counts.most_common(1)[0][0]

    scores: dict[str, float] = {}
    for (h_clean, h_tokens, canonical), count in grouped.items():
        q_matches = [max(_token_similarity(qt, ht) for ht in h_tokens) for qt in q_tokens]
        h_matches = [max(_token_similarity(ht, qt) for qt in q_tokens) for ht in h_tokens]
        best_token = max(q_matches)
        full_ratio = SequenceMatcher(None, q_clean, h_clean).ratio()
        if best_token < 0.75 and full_ratio < 0.78:
            continue
        q_cov = sum(q_matches) / len(q_tokens)
        h_cov = sum(h_matches) / len(h_tokens)
        similarity = max(q_cov, 0.75 * h_cov, full_ratio if full_ratio >= 0.78 else 0.0)
        if similarity >= 0.5:
            weight = 1.0 + math.log2(count)
            scores[canonical] = scores.get(canonical, 0.0) + (similarity * similarity * weight)

    if scores:
        return max(scores.items(), key=lambda item: item[1])[0]
    return fallback


def infer_expense_type(
    product: str,
    history: list[tuple[str, str]],
    *,
    allowed_types: list[str] | None = None,
    default_type: str = "Otros",
) -> str:
    """Infiere el Tipo más probable buscando coincidencias en el historial de Egresos."""
    fallback = _default_other_type(allowed_types, default_type)
    if not history or not _product_tokens(product):
        return fallback
    exact_by_clean, grouped = _index_expense_history(history, allowed_types=allowed_types)
    return _infer_expense_type_indexed(product, exact_by_clean, grouped, fallback)


def resolve_origin(
    raw: str, options: list[str], *, label: str = "Origen", default_hint: str | None = DEFAULT_ACCOUNT,
) -> str:
    """Resuelve un valor al nombre exacto de la lista de validación."""
    if raw in options:
        return raw
    query = _normalize_text(raw)
    q_tokens = _tokenize(raw)
    q_compact = "".join(q_tokens)
    if not q_compact:
        raise InputError(f"{label} inválido: {raw!r}. Opciones: {', '.join(options)}.")

    indexed = [
        (opt, _normalize_text(opt), _tokenize(opt), "".join(_tokenize(opt)))
        for opt in options
    ]

    # 1. Coincidencia exacta normalizada (sin tildes, mayúsculas ni separadores).
    exact = [opt for opt, norm, _, compact in indexed if norm == query or compact == q_compact]
    if len(exact) == 1:
        return exact[0]

    # 2. Siglas / iniciales (ej. mp -> MercadoPago, bsb -> Brou/Semanal-Beca).
    if len(q_compact) >= 2:
        acronyms = [
            opt for opt, _, tokens, _ in indexed
            if tokens and "".join(token[0] for token in tokens) == q_compact
        ]
        if len(acronyms) == 1:
            return acronyms[0]
        if len(acronyms) > 1:
            raise InputError(f"{label} ambiguo: {raw!r}. Coincide con: {', '.join(acronyms)}.")

    # 3. Prefijo único del nombre completo (ej. ita -> Itaú, cred -> Cred-Itaú).
    prefixes = [
        opt for opt, norm, _, compact in indexed
        if norm.startswith(query) or compact.startswith(q_compact)
    ]
    if len(prefixes) == 1:
        return prefixes[0]

    # 4. Coincidencia por palabras/tokens (ej. semanal -> Brou/Semanal-Beca, beca -> Brou/Beca).
    for matcher in (
        lambda qt, tokens: qt in tokens,
        lambda qt, tokens: len(qt) >= 2 and any(token.startswith(qt) for token in tokens),
    ):
        matches = [
            (opt, len(tokens)) for opt, _, tokens, _ in indexed
            if all(matcher(qt, tokens) for qt in q_tokens)
        ]
        if len(matches) == 1:
            return matches[0][0]
        if len(matches) > 1:
            min_len = min(length for _, length in matches)
            shortest = [opt for opt, length in matches if length == min_len]
            if len(shortest) == 1:
                return shortest[0]
            candidates = ", ".join(opt for opt, _ in matches)
            raise InputError(f"{label} ambiguo: {raw!r}. Coincide con: {candidates}.")

    # 5. Similitud difusa para pequeños errores de tipeo (ej. efectibo -> Efectivo).
    scored = []
    for opt, _, tokens, compact in indexed:
        score = max(
            SequenceMatcher(None, q_compact, compact).ratio(),
            max((SequenceMatcher(None, q_compact, token).ratio() for token in tokens), default=0.0),
        )
        scored.append((score, opt))
    scored.sort(reverse=True)
    best_score, best_opt = scored[0]
    if best_score >= 0.75:
        if len(scored) == 1 or best_score - scored[1][0] >= 0.1:
            return best_opt
        close = ", ".join(opt for score, opt in scored if best_score - score < 0.1)
        raise InputError(f"{label} ambiguo: {raw!r}. Coincide con: {close}.")

    hint = f" (o dejalo vacío para usar {default_hint})" if default_hint else ""
    raise InputError(f"{label} inválido: {raw!r}. Opciones: {', '.join(options)}{hint}.")


def _resolves_to(candidate: str, option: str, options: list[str]) -> bool:
    try:
        return resolve_origin(candidate, options) == option
    except InputError:
        return False


def suggest_shortcuts(option: str, options: list[str]) -> list[str]:
    """Sugiere hasta 2 abreviaciones cortas válidas para una opción."""
    tokens = _tokenize(option)
    norm = _normalize_text(option)
    suggestions = []

    def add_if_valid(candidate: str) -> None:
        if (
            candidate
            and candidate != norm
            and candidate not in suggestions
            and _resolves_to(candidate, option, options)
        ):
            suggestions.append(candidate)

    if len(tokens) >= 2:
        add_if_valid("".join(token[0] for token in tokens))

    option_tokens = [_tokenize(opt) for opt in options]
    ranked_tokens = sorted(
        enumerate(tokens),
        key=lambda item: (sum(item[1] in toks for toks in option_tokens), len(item[1]), -item[0]),
    )
    for _, token in ranked_tokens:
        if len(token) < len(norm) and _resolves_to(token, option, options):
            add_if_valid(token)
            break

    if len(suggestions) < 2 and not any(len(s) >= 3 and s in norm for s in suggestions):
        for size in range(3, min(7, len(norm))):
            prefix = norm[:size]
            if prefix[-1].isalnum() and _resolves_to(prefix, option, options):
                add_if_valid(prefix)
                break

    if len(suggestions) < 2 and len(tokens) >= 3:
        add_if_valid(f"{tokens[-2][:3]} {tokens[-1]}")

    return suggestions[:2]


def _parse_calendar_date(value) -> tuple[date | None, tuple[int, int]] | None:
    """Devuelve (fecha_completa_o_None, (mes, día)) para una celda de Calendario_pagos."""
    if isinstance(value, bool) or value in ("", None):
        return None
    if isinstance(value, (int, float)):
        parsed = date(1899, 12, 30) + timedelta(days=int(value))
        return parsed, (parsed.month, parsed.day)
    text = str(value).strip()
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if match:
        day, month, year = map(int, match.groups())
        try:
            parsed = date(year, month, day)
        except ValueError:
            return None
        return parsed, (parsed.month, parsed.day)
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match:
        year, month, day = map(int, match.groups())
        try:
            parsed = date(year, month, day)
        except ValueError:
            return None
        return parsed, (parsed.month, parsed.day)
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})", text)
    if match:
        day, month = map(int, match.groups())
        try:
            date(2000, month, day)
        except ValueError:
            return None
        return None, (month, day)
    return None


def resolve_billing_month(target: date, rows: list[list]) -> str | None:
    """Encuentra el mes (col A) cuyo rango Inicio..Fin (cols B..C, inclusivo) contiene target."""
    entries = []
    for row in rows:
        if len(row) < 3:
            continue
        month_name = str(row[0]).strip()
        start = _parse_calendar_date(row[1])
        end = _parse_calendar_date(row[2])
        if month_name and start and end:
            entries.append((month_name, start, end))

    for month_name, (start_date, _), (end_date, _) in entries:
        if start_date and end_date and start_date <= target <= end_date:
            return month_name

    target_md = (target.month, target.day)
    for month_name, (_, start_md), (_, end_md) in entries:
        if start_md <= end_md:
            if start_md <= target_md <= end_md:
                return month_name
        elif target_md >= start_md or target_md <= end_md:
            return month_name
    return None


@dataclass(frozen=True)
class SummaryRow:
    month: str
    account: str
    previous_total: str
    total_income: str
    total_expenses: str
    monthly_balance: str
    total_balance: str


def _iter_summary_rows(rows: list[list]):
    """Itera filas de Resumen propagando el mes (soporta celdas de mes combinadas)."""
    current_month = ""
    for row in rows[1:]:
        if not row:
            continue
        raw_month = str(row[0]).strip() if row[0] is not None else ""
        if raw_month:
            current_month = raw_month
        account = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
        if account:
            yield current_month, account, row


def extract_summary_rows(rows: list[list]) -> list[SummaryRow]:
    """Extrae filas completas (cols A..G) desde la hoja Resumen."""
    items: list[SummaryRow] = []
    for current_month, account, row in _iter_summary_rows(rows):
        cols = [str(row[i]).strip() if i < len(row) and row[i] is not None else "" for i in range(2, 7)]
        if current_month and any(cols):
            items.append(SummaryRow(
                month=current_month,
                account=account,
                previous_total=cols[0],
                total_income=cols[1],
                total_expenses=cols[2],
                monthly_balance=cols[3],
                total_balance=cols[4],
            ))
    return items


def extract_balances(rows: list[list]) -> dict[tuple[str, str], str]:
    """Mapea (mes_normalizado, cuenta_normalizada) -> Balance total (col G) desde Resumen."""
    return {
        (_normalize_text(item.month), _normalize_text(item.account)): item.total_balance
        for item in extract_summary_rows(rows)
        if item.total_balance
    }


def _parse_numeric_balance(value) -> Decimal | None:
    if isinstance(value, bool) or value in ("", None):
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    cleaned = re.sub(r"[^0-9,.\-]", "", str(value).strip())
    if not cleaned or cleaned == "-":
        return None
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def extract_numeric_balances(rows: list[list]) -> tuple[list[str], dict[tuple[str, str], Decimal]]:
    """Extrae cuentas disponibles y (mes_norm, cuenta_norm) -> Balance total numérico desde Resumen."""
    accounts: list[str] = []
    seen_accounts: set[str] = set()
    balances: dict[tuple[str, str], Decimal] = {}
    for current_month, account, row in _iter_summary_rows(rows):
        if account not in seen_accounts:
            seen_accounts.add(account)
            accounts.append(account)
        if current_month and len(row) >= 7:
            numeric = _parse_numeric_balance(row[6])
            if numeric is not None:
                balances[(_normalize_text(current_month), _normalize_text(account))] = numeric
    return accounts, balances


def resolve_summary_months(query: str, available_months: list[str]) -> list[str]:
    """Devuelve todos los meses que coinciden con el prefijo (incluyendo sep -> Setiembre)."""
    norm_query = _normalize_text(query)
    if not norm_query:
        return []
    matches = []
    for month in available_months:
        norm_month = _normalize_text(month)
        if norm_month.startswith(norm_query) or (
            norm_month == "setiembre" and "septiembre".startswith(norm_query)
        ):
            matches.append(month)
    return matches


def _first_validation_condition(metadata: dict) -> dict:
    for sheet in metadata.get("sheets", []):
        for grid in sheet.get("data", []):
            for row in grid.get("rowData", []):
                for cell in row.get("values", []):
                    condition = cell.get("dataValidation", {}).get("condition", {})
                    if condition:
                        return condition
    return {}


def dropdown_options(metadata: dict) -> list[str] | None:
    """Extrae las opciones de una regla ONE_OF_LIST desde metadata de una celda."""
    condition = _first_validation_condition(metadata)
    if condition.get("type") != "ONE_OF_LIST":
        return None
    values = [
        item["userEnteredValue"]
        for item in condition.get("values", [])
        if "userEnteredValue" in item
    ]
    return values or None


def _dropdown_range(metadata: dict) -> str | None:
    """Extrae el rango referenciado si la regla es ONE_OF_RANGE."""
    condition = _first_validation_condition(metadata)
    if condition.get("type") != "ONE_OF_RANGE":
        return None
    values = condition.get("values", [])
    if values and "userEnteredValue" in values[0]:
        return str(values[0]["userEnteredValue"]).lstrip("=").strip() or None
    return None


def _has_real_data(row: list) -> bool:
    """True si la fila tiene algún valor distinto de vacío o fórmula precargada."""
    return any(
        value not in ("", None) and not (isinstance(value, str) and value.startswith("="))
        for value in row
    )


def next_data_row(rows: list[list]) -> int:
    """Ignora las filas que únicamente contienen fórmulas precargadas."""
    last = 1
    for index, row in enumerate(rows[1:], 2):
        if _has_real_data(row):
            last = index
    return last + 1


def cell_data(value, *, formula: bool = False) -> dict:
    if formula:
        return {"userEnteredValue": {"formulaValue": value}}
    if isinstance(value, date):
        # Fechas reales de Sheets, no texto: compatibles con SUMIFS de Resumen.
        return {
            "userEnteredValue": {"numberValue": (value - date(1899, 12, 30)).days},
            "userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd/mm/yyyy"}},
        }
    if isinstance(value, (Decimal, int, float)):
        if isinstance(value, int):
            pattern = "0"
        elif isinstance(value, Decimal) and isinstance(exp := value.normalize().as_tuple().exponent, int) and exp < -2:
            pattern = "#,##0.####"
        else:
            pattern = "#,##0.00"
        return {
            "userEnteredValue": {"numberValue": float(value)},
            "userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": pattern}},
        }
    # stringValue evita interpretar productos/comentarios que comiencen con =.
    return {"userEnteredValue": {"stringValue": "" if value is None else str(value)}}


def row_update_requests(sheet_id: int, start_row: int, rows: list[list[dict | None]]) -> list[dict]:
    """Genera updateCells omitiendo las celdas None para no escribirlas."""
    if all(cell is not None for row in rows for cell in row):
        return [{"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": start_row - 1, "columnIndex": 0},
            "rows": [{"values": row} for row in rows],
            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
        }}]
    requests = []
    for offset, row in enumerate(rows):
        row_index = start_row - 1 + offset
        col = 0
        while col < len(row):
            if row[col] is None:
                col += 1
                continue
            start_col = col
            chunk = []
            while col < len(row) and row[col] is not None:
                chunk.append(row[col])
                col += 1
            requests.append({"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": row_index, "columnIndex": start_col},
                "rows": [{"values": chunk}],
                "fields": "userEnteredValue,userEnteredFormat.numberFormat",
            }})
    return requests


class SheetsStore:
    def __init__(self, config: Config):
        if config.credentials_info:
            credentials = Credentials.from_service_account_info(config.credentials_info, scopes=SCOPES)
        else:
            credentials = Credentials.from_service_account_file(str(config.credentials_file), scopes=SCOPES)
        client = gspread.authorize(credentials)
        if config.spreadsheet_id:
            self.book = client.open_by_key(config.spreadsheet_id)
        else:
            matches = client.openall(title=config.spreadsheet_name)
            if len(matches) != 1:
                raise SheetLayoutError(
                    f"Se encontraron {len(matches)} documentos llamados {config.spreadsheet_name!r}. "
                    "Verificá el nombre o completá GOOGLE_SPREADSHEET_ID."
                )
            self.book = matches[0]
        self.sheets = {sheet.title: sheet for sheet in self.book.worksheets()}
        missing = set(HEADERS) - self.sheets.keys()
        if missing:
            raise SheetLayoutError("Faltan hojas de la plantilla: " + ", ".join(sorted(missing)))
        names = list(HEADERS)
        result = self.book.values_batch_get(
            [f"{quote_sheet(name)}!1:1" for name in names],
            params={"valueRenderOption": "FORMULA"},
        )
        for name, value_range in zip(names, result["valueRanges"]):
            rows = value_range.get("values", [])
            header = [str(value).strip() for value in rows[0]] if rows else []
            if header[:len(HEADERS[name])] != HEADERS[name]:
                raise SheetLayoutError(f"Los encabezados de {name} no coinciden con la plantilla.")
        self._ensure_log()

    def _ensure_log(self) -> None:
        if LOG_SHEET in self.sheets:
            if self.sheets[LOG_SHEET].row_values(1) != LOG_HEADERS:
                raise SheetLayoutError(f"La hoja {LOG_SHEET} existe pero no tiene el formato esperado.")
            return
        sheet_id = max(sheet.id for sheet in self.sheets.values()) + 1
        self.book.batch_update({"requests": [
            {"addSheet": {"properties": {
                "sheetId": sheet_id, "title": LOG_SHEET, "hidden": True,
                "gridProperties": {"rowCount": 1000, "columnCount": 2},
            }}},
            {"updateCells": {
                "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
                "rows": [{"values": [cell_data(value) for value in LOG_HEADERS]}],
                "fields": "userEnteredValue",
            }},
        ]})
        self.sheets[LOG_SHEET] = self.book.worksheet(LOG_SHEET)

    def _dropdown_for(self, sheet_name: str, cell_ref: str) -> list[str] | None:
        metadata = self.book.fetch_sheet_metadata(params={
            "ranges": [f"{quote_sheet(sheet_name)}!{cell_ref}"],
            "fields": "sheets.data.rowData.values.dataValidation",
        })
        options = dropdown_options(metadata)
        if options is not None:
            return options
        ref_range = _dropdown_range(metadata)
        if not ref_range:
            return None
        result = self.book.values_batch_get([ref_range], params={"valueRenderOption": "FORMATTED_VALUE"})
        values = [
            str(cell).strip()
            for row in result["valueRanges"][0].get("values", [])
            for cell in row
            if cell is not None and str(cell).strip()
        ]
        return list(dict.fromkeys(values)) or None

    def _dropdown_cache_dict(self) -> dict[tuple[str, str], tuple[list[str] | None, float]]:
        cache = getattr(self, "_dropdown_cache", None)
        if cache is None:
            cache = {}
            self._dropdown_cache = cache
        return cache

    def _get_dropdown(
        self, sheet_name: str, cell_ref: str, *, force_refresh: bool = False,
    ) -> tuple[list[str] | None, bool]:
        cache = self._dropdown_cache_dict()
        key = (sheet_name, cell_ref)
        now = time.monotonic()
        if not force_refresh and key in cache:
            options, expires_at = cache[key]
            if now < expires_at:
                return options, True
        options = self._dropdown_for(sheet_name, cell_ref)
        cache[key] = (options, now + DROPDOWN_CACHE_TTL)
        return options, False

    def _get_dropdown_with_fallback(
        self, sheet_name: str, cell_ref: str, *, force_refresh: bool = False,
    ) -> tuple[list[str] | None, bool]:
        options, from_cache = self._get_dropdown(sheet_name, cell_ref, force_refresh=force_refresh)
        if not options and sheet_name == "Ingresos" and cell_ref == "B2":
            return self._get_dropdown("Egresos", "G2", force_refresh=force_refresh)
        return options, from_cache

    def _resolve_field(
        self, raw: str, sheet_name: str, cell_ref: str, label: str, has_default: bool,
    ) -> str:
        default_hint = DEFAULT_ACCOUNT if has_default else None
        allowed, from_cache = self._get_dropdown_with_fallback(sheet_name, cell_ref)
        if not allowed:
            return raw
        try:
            return resolve_origin(raw, allowed, label=label, default_hint=default_hint)
        except InputError:
            if not from_cache:
                raise
            # Refresca una vez por si se agregó una cuenta/tipo nuevo en Google Sheets.
            allowed, _ = self._get_dropdown_with_fallback(sheet_name, cell_ref, force_refresh=True)
            if not allowed:
                return raw
            return resolve_origin(raw, allowed, label=label, default_hint=default_hint)

    def _row_counts_dict(self) -> dict[int, int]:
        counts = getattr(self, "_row_counts", None)
        if counts is None:
            counts = {sheet.id: sheet.row_count for sheet in self.sheets.values()}
            self._row_counts = counts
        return counts

    def _ensure_row_counts(self, required_last_rows: dict[int, int]) -> dict[int, int]:
        """Refresca rowCount desde Google Sheets únicamente cuando alguna hoja necesita crecer."""
        counts = self._row_counts_dict()
        if any(last_row > counts.get(sheet_id, 0) for sheet_id, last_row in required_last_rows.items()):
            metadata = self.book.fetch_sheet_metadata(params={"fields": "sheets.properties"})
            for item in metadata["sheets"]:
                props = item["properties"]
                counts[props["sheetId"]] = props["gridProperties"]["rowCount"]
        return counts

    def _log_write_requests(
        self, log_rows: list[list], message_key: str, count: int, row_counts: dict[int, int],
    ) -> tuple[list[dict], int | None]:
        """Genera las operaciones sobre _BotRegistro, recortando entradas viejas si supera LOG_MAX_ROWS."""
        log_sheet = self.sheets[LOG_SHEET]
        log_row = next_data_row(log_rows)
        requests: list[dict] = []
        new_row_count: int | None = None
        current_count = row_counts[log_sheet.id]
        if log_row > LOG_MAX_ROWS + 1:
            trim_count = (log_row - 2) - LOG_TRIM_KEEP
            requests.append({"deleteDimension": {"range": {
                "sheetId": log_sheet.id,
                "dimension": "ROWS",
                "startIndex": 1,
                "endIndex": 1 + trim_count,
            }}})
            log_row -= trim_count
            current_count -= trim_count
            new_row_count = current_count
        if log_row > current_count:
            new_row_count = log_row + 100
            requests.append({"updateSheetProperties": {
                "properties": {"sheetId": log_sheet.id, "gridProperties": {"rowCount": new_row_count}},
                "fields": "gridProperties.rowCount",
            }})
        requests.append({"updateCells": {
            "start": {"sheetId": log_sheet.id, "rowIndex": log_row - 1, "columnIndex": 0},
            "rows": [{"values": [cell_data(message_key), cell_data(count)]}],
            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
        }})
        return requests, new_row_count

    def expense_origins(self) -> list[str] | None:
        return self._get_dropdown("Egresos", "G2", force_refresh=True)[0]

    def expense_types(self) -> list[str] | None:
        return self._get_dropdown("Egresos", "B2", force_refresh=True)[0]

    def resolve_account(self, raw: str) -> str:
        """Resuelve un nombre/abreviación de cuenta contra Egresos!G2 (vacío o '-' -> Itaú)."""
        cleaned = raw.strip()
        if not cleaned or cleaned == "-":
            return DEFAULT_ACCOUNT
        return self._resolve_field(cleaned, "Egresos", "G2", "Origen", True)

    def expense_product_history(self, *, force_refresh: bool = False) -> list[tuple[str, str]]:
        """Lee (Producto, Tipo) históricos de Egresos!A2:B con caché TTL."""
        cached = getattr(self, "_product_history_cache", None)
        now = time.monotonic()
        if not force_refresh and cached is not None and now < cached[1]:
            return cached[0]
        result = self.book.values_batch_get(
            [f"{quote_sheet('Egresos')}!A2:B"],
            params={"valueRenderOption": "FORMATTED_VALUE"},
        )
        rows = result["valueRanges"][0].get("values", [])
        history: list[tuple[str, str]] = []
        for row in rows:
            if len(row) < 2:
                continue
            product = str(row[0]).strip() if row[0] is not None else ""
            category = str(row[1]).strip() if row[1] is not None else ""
            if product and category and _normalize_text(product) != "ajuste":
                history.append((product, category))
        self._product_history_cache = (history, now + PRODUCT_HISTORY_CACHE_TTL)
        return history

    def infer_expense_types(self, products: list[str]) -> list[str]:
        """Infiere el Tipo más probable para cada producto usando el historial de Egresos."""
        if not products:
            return []
        allowed, _ = self._get_dropdown("Egresos", "B2")
        history = self.expense_product_history()
        fallback = _default_other_type(allowed)
        if not history:
            return [fallback] * len(products)
        exact_by_clean, grouped = _index_expense_history(history, allowed_types=allowed)
        return [
            _infer_expense_type_indexed(product, exact_by_clean, grouped, fallback)
            for product in products
        ]

    def last_rows(self, sheet_name: str, count: int) -> list[tuple[int, list[str]]]:
        """Devuelve las últimas `count` filas con valor de `sheet_name` en formato de edición."""
        if sheet_name not in SHOW_FORMATS or sheet_name not in self.sheets:
            raise InputError(f"Hoja no disponible: {sheet_name}.")
        col_end = chr(64 + len(HEADERS[sheet_name]))
        target_range = f"{quote_sheet(sheet_name)}!A:{col_end}"
        formula_rows = self.book.values_batch_get(
            [target_range], params={"valueRenderOption": "FORMULA"},
        )["valueRanges"][0].get("values", [])
        formatted_rows = self.book.values_batch_get(
            [target_range], params={"valueRenderOption": "FORMATTED_VALUE"},
        )["valueRanges"][0].get("values", [])
        display_indices = SHOW_FORMATS[sheet_name][1]
        non_empty: list[tuple[int, list[str]]] = []
        for row_number, raw_row in enumerate(formula_rows[1:], 2):
            if not _has_real_data(raw_row):
                continue
            fmt_row = formatted_rows[row_number - 1] if row_number - 1 < len(formatted_rows) else []
            fields = [
                str(fmt_row[col]).strip() if col < len(fmt_row) and fmt_row[col] is not None else ""
                for col in display_indices
            ]
            non_empty.append((row_number, fields))
        return non_empty[-count:]

    def apply_edits(self, edits: list[RowEdit], message_key: str) -> bool:
        """Modifica únicamente las celdas indicadas en cada RowEdit de forma atómica."""
        if not edits:
            return False
        sheet_names = list(dict.fromkeys(edit.sheet for edit in edits))
        for sheet_name in sheet_names:
            for col_index, cell_ref, label, has_default in DROPDOWN_COLUMNS.get(sheet_name, ()):
                for edit in edits:
                    if edit.sheet == sheet_name and edit.updates.get(col_index) is not None:
                        edit.updates[col_index] = self._resolve_field(
                            str(edit.updates[col_index]), sheet_name, cell_ref, label, has_default,
                        )

        log_rows = self.book.values_batch_get(
            [f"{quote_sheet(LOG_SHEET)}!A:B"], params={"valueRenderOption": "FORMULA"},
        )["valueRanges"][0].get("values", [])
        if any(row and row[0] == message_key for row in log_rows[1:]):
            return False

        log_sheet = self.sheets[LOG_SHEET]
        required_rows: dict[int, int] = {log_sheet.id: next_data_row(log_rows)}
        for edit in edits:
            sheet_id = self.sheets[edit.sheet].id
            required_rows[sheet_id] = max(required_rows.get(sheet_id, 0), edit.row)
        row_counts = self._ensure_row_counts(required_rows)
        requests = []
        for edit in edits:
            sheet = self.sheets[edit.sheet]
            if edit.row > row_counts[sheet.id]:
                raise InputError(f"La fila {edit.row} no existe en {edit.sheet}.")
            for col_index, value in sorted(edit.updates.items()):
                if value is None:
                    requests.append({"updateCells": {
                        "start": {"sheetId": sheet.id, "rowIndex": edit.row - 1, "columnIndex": col_index},
                        "rows": [{"values": [{}]}],
                        "fields": "userEnteredValue",
                    }})
                else:
                    requests.append({"updateCells": {
                        "start": {"sheetId": sheet.id, "rowIndex": edit.row - 1, "columnIndex": col_index},
                        "rows": [{"values": [cell_data(value)]}],
                        "fields": "userEnteredValue,userEnteredFormat.numberFormat",
                    }})

        log_reqs, new_log_row_count = self._log_write_requests(log_rows, message_key, len(edits), row_counts)
        requests.extend(log_reqs)
        self.book.batch_update({"requests": requests})
        if new_log_row_count is not None:
            row_counts[log_sheet.id] = new_log_row_count
        if "Egresos" in sheet_names:
            self._product_history_cache = None
        return True

    def _read_calendar_rows(self, *, force_refresh: bool = False) -> list[list]:
        cached = getattr(self, "_calendar_cache", None)
        now = time.monotonic()
        if not force_refresh and cached is not None and now < cached[1]:
            return cached[0]
        calendar_result = self.book.values_batch_get(
            [f"{quote_sheet(CALENDAR_SHEET)}!A:C"],
            params={"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"},
        )
        rows = calendar_result["valueRanges"][0].get("values", [])
        self._calendar_cache = (rows, now + CALENDAR_CACHE_TTL)
        return rows

    def _resolve_month_cached(self, target: date) -> str | None:
        cached = getattr(self, "_calendar_cache", None)
        from_cache = cached is not None and time.monotonic() < cached[1]
        rows = self._read_calendar_rows()
        month = resolve_billing_month(target, rows)
        if month is None and from_cache:
            rows = self._read_calendar_rows(force_refresh=True)
            month = resolve_billing_month(target, rows)
        return month

    def _read_summary_rows(self, *, unformatted: bool = False) -> list[list]:
        option = "UNFORMATTED_VALUE" if unformatted else "FORMATTED_VALUE"
        summary_result = self.book.values_batch_get(
            [f"{quote_sheet(SUMMARY_SHEET)}!A:G"],
            params={"valueRenderOption": option},
        )
        return summary_result["valueRanges"][0].get("values", [])

    def save_adjustment(
        self, query: AdjustmentQuery, today: date, message_key: str,
    ) -> tuple[bool, Movement | None]:
        """Registra un egreso de ajuste para que Balance total coincida con query.amount."""
        log_rows = self.book.values_batch_get(
            [f"{quote_sheet(LOG_SHEET)}!A:B"], params={"valueRenderOption": "FORMULA"},
        )["valueRanges"][0].get("values", [])
        if any(row and row[0] == message_key for row in log_rows[1:]):
            return False, None
        if SUMMARY_SHEET not in self.sheets:
            raise InputError(f"No encontré la hoja {SUMMARY_SHEET}.")
        if CALENDAR_SHEET not in self.sheets:
            raise InputError(f"No encontré la hoja {CALENDAR_SHEET}.")
        current_month = self._resolve_month_cached(today)
        if not current_month:
            raise InputError(
                f"La fecha actual no corresponde a ningún mes en {CALENDAR_SHEET}."
            )
        available_accounts, numeric_balances = extract_numeric_balances(
            self._read_summary_rows(unformatted=True)
        )
        if not available_accounts:
            raise InputError(f"No hay datos en la hoja {SUMMARY_SHEET}.")
        resolved_account = resolve_origin(query.account, available_accounts, label="Cuenta")
        key = (_normalize_text(current_month), _normalize_text(resolved_account))
        if key not in numeric_balances:
            raise InputError(
                f"No encontré un Balance total numérico para {resolved_account} en {current_month}."
            )
        difference = (numeric_balances[key] - query.amount).quantize(Decimal("0.01"))
        if difference == 0:
            raise InputError(
                f"El balance actual de {resolved_account} en {current_month} ya es {query.amount}; "
                "no se registró ningún ajuste."
            )
        movement = Movement("Egresos", (
            "Ajuste", "Otros", today, None, difference, None, resolved_account,
        ))
        saved = self.save([movement], message_key)
        return saved, movement

    def query_summary(self, query: SummaryQuery, today: date) -> list[SummaryRow]:
        """Consulta filas de Resumen según mes (actual o indicado) y cuenta opcional."""
        if SUMMARY_SHEET not in self.sheets:
            raise InputError(f"No encontré la hoja {SUMMARY_SHEET}.")
        summary_items = extract_summary_rows(self._read_summary_rows())
        if not summary_items:
            raise InputError(f"No hay datos en la hoja {SUMMARY_SHEET}.")

        available_months = list(dict.fromkeys(item.month for item in summary_items))
        available_accounts = list(dict.fromkeys(item.account for item in summary_items))

        def current_billing_month() -> str:
            if CALENDAR_SHEET not in self.sheets:
                raise InputError(f"No encontré la hoja {CALENDAR_SHEET}. Usá resumen mes:<mes>.")
            current = self._resolve_month_cached(today)
            if not current:
                raise InputError(
                    f"La fecha actual no corresponde a ningún mes en {CALENDAR_SHEET}. "
                    "Usá resumen mes:<mes>."
                )
            return current

        account_query: str | None = None
        if query.month_explicit:
            target_months = resolve_summary_months(query.month or "", available_months)
            if not target_months:
                raise InputError(
                    f"Mes inválido: {query.month!r}. Meses disponibles: {', '.join(available_months)}."
                )
            if query.tokens:
                account_query = " ".join(query.tokens)
        elif not query.tokens:
            target_months = [current_billing_month()]
        elif len(query.tokens) == 1:
            account_query = query.tokens[0]
            target_months = [current_billing_month()]
        else:
            trailing_months = resolve_summary_months(query.tokens[-1], available_months)
            if trailing_months:
                target_months = trailing_months
                account_query = " ".join(query.tokens[:-1])
            else:
                account_query = " ".join(query.tokens)
                target_months = [current_billing_month()]

        resolved_account: str | None = None
        if account_query is not None:
            resolved_account = resolve_origin(account_query, available_accounts, label="Cuenta")

        target_account_norm = _normalize_text(resolved_account) if resolved_account else None
        rows: list[SummaryRow] = []
        for month in target_months:
            month_norm = _normalize_text(month)
            for item in summary_items:
                if _normalize_text(item.month) != month_norm:
                    continue
                if target_account_norm is not None and _normalize_text(item.account) != target_account_norm:
                    continue
                rows.append(item)

        if not rows:
            if resolved_account:
                raise InputError(
                    f"No hay datos en {SUMMARY_SHEET} para {resolved_account} en {', '.join(target_months)}."
                )
            raise InputError(f"No hay datos en {SUMMARY_SHEET} para {', '.join(target_months)}.")
        return rows

    def expense_balances(self, movements: list[Movement]) -> list[tuple[str, str, str]]:
        """Lee el Balance total (col G de Resumen) para los (mes, cuenta) de los egresos."""
        expenses = [movement for movement in movements if movement.sheet == "Egresos"]
        if not expenses or SUMMARY_SHEET not in self.sheets or CALENDAR_SHEET not in self.sheets:
            return []
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for movement in expenses:
            month_name = self._resolve_month_cached(movement.values[2])
            if not month_name:
                continue
            account = str(movement.values[6])
            key = (_normalize_text(month_name), _normalize_text(account))
            if key not in seen:
                seen.add(key)
                pairs.append((month_name, account))
        if not pairs:
            return []
        balances = extract_balances(self._read_summary_rows())
        result = []
        for month_name, account in pairs:
            key = (_normalize_text(month_name), _normalize_text(account))
            if key in balances:
                result.append((month_name, account, balances[key]))
        return result

    def save(self, movements: list[Movement], message_key: str) -> bool:
        """Guarda todo o nada. False si ese mensaje ya había sido guardado.

        Ejecutar secuencialmente: un único proceso del bot por documento.
        """
        names = list(dict.fromkeys(movement.sheet for movement in movements)) + [LOG_SHEET]
        for sheet_name, columns in DROPDOWN_COLUMNS.items():
            if sheet_name not in names:
                continue
            for col_index, cell_ref, label, has_default in columns:
                for index, movement in enumerate(movements):
                    if movement.sheet == sheet_name:
                        resolved = self._resolve_field(
                            str(movement.values[col_index]), sheet_name, cell_ref, label, has_default,
                        )
                        if resolved != movement.values[col_index]:
                            values = list(movement.values)
                            values[col_index] = resolved
                            movements[index] = Movement(movement.sheet, tuple(values))
        ranges = [
            f"{quote_sheet(name)}!A:{chr(64 + (len(HEADERS[name]) if name in HEADERS else 2))}"
            for name in names
        ]
        result = self.book.values_batch_get(ranges, params={"valueRenderOption": "FORMULA"})
        snapshots = {
            name: item.get("values", [])
            for name, item in zip(names, result["valueRanges"])
        }
        if any(row and row[0] == message_key for row in snapshots[LOG_SHEET][1:]):
            return False
        data_names = [name for name in names if name != LOG_SHEET]
        starts = {name: next_data_row(snapshots[name]) for name in data_names}
        grouped = {name: [] for name in data_names}
        for movement in movements:
            row_number = starts[movement.sheet] + len(grouped[movement.sheet])
            formulas = {5} if movement.sheet == "Egresos" else {6, 7, 9} if movement.sheet == "Deudas" else set()
            cells = [
                None if value is None and i not in formulas else cell_data(value, formula=i in formulas)
                for i, value in enumerate(movement.cells(row_number))
            ]
            grouped[movement.sheet].append(cells)
        log_sheet = self.sheets[LOG_SHEET]
        required_rows = {
            self.sheets[name].id: starts[name] + len(rows) - 1
            for name, rows in grouped.items()
        }
        required_rows[log_sheet.id] = next_data_row(snapshots[LOG_SHEET])
        row_counts = self._ensure_row_counts(required_rows)
        pending_row_counts: dict[int, int] = {}
        requests = []
        for name, rows in grouped.items():
            sheet = self.sheets[name]
            last_row = starts[name] + len(rows) - 1
            if last_row > row_counts[sheet.id]:
                new_count = last_row + 100
                pending_row_counts[sheet.id] = new_count
                requests.append({"updateSheetProperties": {
                    "properties": {"sheetId": sheet.id, "gridProperties": {"rowCount": new_count}},
                    "fields": "gridProperties.rowCount",
                }})
            if name in HEADERS and last_row > 2:
                requests.append({"copyPaste": {
                    "source": {
                        "sheetId": sheet.id,
                        "startRowIndex": 1, "endRowIndex": 2,
                        "startColumnIndex": 0, "endColumnIndex": len(HEADERS[name]),
                    },
                    "destination": {
                        "sheetId": sheet.id,
                        "startRowIndex": max(2, starts[name] - 1), "endRowIndex": last_row,
                        "startColumnIndex": 0, "endColumnIndex": len(HEADERS[name]),
                    },
                    "pasteType": "PASTE_DATA_VALIDATION",
                }})
            requests.extend(row_update_requests(sheet.id, starts[name], rows))
        log_reqs, new_log_row_count = self._log_write_requests(
            snapshots[LOG_SHEET], message_key, len(movements), row_counts,
        )
        if new_log_row_count is not None:
            pending_row_counts[log_sheet.id] = new_log_row_count
        requests.extend(log_reqs)
        # batchUpdate es atómico incluso si el mensaje mezcla hojas.
        # El registro de Telegram se guarda en la misma transacción.
        self.book.batch_update({"requests": requests})
        row_counts.update(pending_row_counts)
        if "Egresos" in grouped:
            self._product_history_cache = None
        return True
