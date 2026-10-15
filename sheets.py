"""Persistencia atómica en las hojas de la plantilla de gastos."""

from datetime import date
from decimal import Decimal

import gspread
from google.oauth2.service_account import Credentials

from config import Config
from messages import HEADERS, Movement

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]
LOG_SHEET = "_BotRegistro"
LOG_HEADERS = ["Mensaje Telegram", "Movimientos"]


class SheetLayoutError(ValueError):
    """El documento no coincide con la plantilla esperada."""


def quote_sheet(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def next_data_row(rows: list[list]) -> int:
    """Ignora las filas que únicamente contienen fórmulas precargadas."""
    last = 1
    for index, row in enumerate(rows[1:], 2):
        if any(value not in ("", None) and not (isinstance(value, str) and value.startswith("=")) for value in row):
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
        return {
            "userEnteredValue": {"numberValue": float(value)},
            "userEnteredFormat": {"numberFormat": {
                "type": "NUMBER", "pattern": "0" if isinstance(value, int) else "#,##0.00",
            }},
        }
    # stringValue evita interpretar productos/comentarios que comiencen con =.
    return {"userEnteredValue": {"stringValue": "" if value is None else str(value)}}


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

    def save(self, movements: list[Movement], message_key: str) -> bool:
        """Guarda todo o nada. False si ese mensaje ya había sido guardado.

        Ejecutar secuencialmente: un único proceso del bot por documento.
        """
        names = list(dict.fromkeys(movement.sheet for movement in movements)) + [LOG_SHEET]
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
        # Refrescar el tamaño evita reducir una grilla ampliada desde Google Sheets.
        metadata = self.book.fetch_sheet_metadata(params={"fields": "sheets.properties"})
        row_counts = {
            item["properties"]["sheetId"]: item["properties"]["gridProperties"]["rowCount"]
            for item in metadata["sheets"]
        }
        starts = {name: next_data_row(rows) for name, rows in snapshots.items()}
        grouped = {name: [] for name in names}
        for movement in movements:
            row_number = starts[movement.sheet] + len(grouped[movement.sheet])
            formulas = {5} if movement.sheet == "Egresos" else {6, 7, 9} if movement.sheet == "Deudas" else set()
            cells = [cell_data(value, formula=i in formulas) for i, value in enumerate(movement.cells(row_number))]
            grouped[movement.sheet].append({"values": cells})
        grouped[LOG_SHEET].append({"values": [cell_data(message_key), cell_data(len(movements))]})
        requests = []
        for name, rows in grouped.items():
            sheet = self.sheets[name]
            last_row = starts[name] + len(rows) - 1
            if last_row > row_counts[sheet.id]:
                requests.append({"updateSheetProperties": {
                    "properties": {"sheetId": sheet.id, "gridProperties": {"rowCount": last_row + 100}},
                    "fields": "gridProperties.rowCount",
                }})
            requests.append({"updateCells": {
                "start": {"sheetId": sheet.id, "rowIndex": starts[name] - 1, "columnIndex": 0},
                "rows": rows,
                "fields": "userEnteredValue,userEnteredFormat.numberFormat",
            }})
        # batchUpdate es atómico incluso si el mensaje mezcla hojas.
        # El registro de Telegram se guarda en la misma transacción.
        self.book.batch_update({"requests": requests})
        return True
