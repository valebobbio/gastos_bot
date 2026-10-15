import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from messages import HEADERS, parse_message
from sheets import LOG_HEADERS, LOG_SHEET, SheetsStore, cell_data, next_data_row


class SheetTests(unittest.TestCase):
    def make_store(self, snapshots=None, row_count=1000):
        store = SheetsStore.__new__(SheetsStore)
        names = list(HEADERS) + [LOG_SHEET]
        store.sheets = {
            name: SimpleNamespace(id=index, row_count=row_count)
            for index, name in enumerate(names, 1)
        }
        store.book = Mock()
        store.book.fetch_sheet_metadata.return_value = {"sheets": [
            {"properties": {"sheetId": sheet.id, "gridProperties": {"rowCount": row_count}}}
            for sheet in store.sheets.values()
        ]}
        snapshots = snapshots or {}

        def get_ranges(ranges, params):
            values = []
            for item in ranges:
                name = item.split("'")[1]
                rows = snapshots.get(name, [HEADERS.get(name, LOG_HEADERS)])
                values.append({"values": rows})
            return {"valueRanges": values}

        store.book.values_batch_get.side_effect = get_ranges
        return store

    def test_preloaded_formulas_do_not_skip_empty_rows(self):
        self.assertEqual(next_data_row([HEADERS["Egresos"], [], [], ["", "", "", "", "", "=D4*E4"]]), 2)
        self.assertEqual(next_data_row([HEADERS["Egresos"], ["Pan"], [], ["=D4*E4"]]), 3)
        self.assertEqual(next_data_row([HEADERS["Egresos"], [], ["Pan"]]), 4)

    def test_values_are_typed_and_text_is_not_a_formula(self):
        self.assertEqual(cell_data("=HYPERLINK(\"url\")")["userEnteredValue"], {"stringValue": '=HYPERLINK("url")'})
        self.assertEqual(cell_data(Decimal("1500.50"))["userEnteredValue"], {"numberValue": 1500.5})
        self.assertEqual(cell_data(date(2026, 10, 2))["userEnteredValue"], {"numberValue": 46297})
        self.assertEqual(cell_data(date(2026, 10, 2))["userEnteredFormat"]["numberFormat"]["type"], "DATE")

    def test_atomic_save_across_sheets_and_log(self):
        store = self.make_store()
        movements = parse_message(
            "gasto | Pan | Comida | 1 | 100 | Banco\n"
            "gasto | Leche | Comida | 2 | 50 | Banco\n"
            "ingreso | Trabajo | Banco | 500 | -\n"
            "deuda | Juan | Préstamo | 600 | 6 | 0 | -", date(2026, 10, 2),
        )
        self.assertTrue(store.save(movements, "123:45"))
        store.book.batch_update.assert_called_once()
        requests = store.book.batch_update.call_args.args[0]["requests"]
        self.assertEqual(len(requests), 4)
        expenses = requests[0]["updateCells"]
        self.assertEqual(expenses["start"]["rowIndex"], 1)
        self.assertEqual(len(expenses["rows"]), 2)
        self.assertEqual(expenses["rows"][1]["values"][5]["userEnteredValue"]["formulaValue"], "=IF(D3=0,E3,D3*E3)")
        self.assertEqual(requests[-1]["updateCells"]["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "123:45"})

    def test_duplicate_message_not_written(self):
        store = self.make_store({LOG_SHEET: [LOG_HEADERS, ["123:45", 1]]})
        movements = parse_message("ingreso | Trabajo | Banco | 500 | -", date(2026, 10, 2))
        self.assertFalse(store.save(movements, "123:45"))
        store.book.batch_update.assert_not_called()

    def test_append_after_real_data_and_expand_grid(self):
        store = self.make_store({"Ingresos": [HEADERS["Ingresos"], ["Trabajo", "Banco", 46297, "", 100]]}, row_count=2)
        movements = parse_message("ingreso | Trabajo | Banco | 500 | -", date(2026, 10, 2))
        store.save(movements, "123:46")
        requests = store.book.batch_update.call_args.args[0]["requests"]
        self.assertEqual(requests[0]["updateSheetProperties"]["properties"]["gridProperties"]["rowCount"], 103)
        self.assertEqual(requests[1]["updateCells"]["start"]["rowIndex"], 2)

    def test_failed_write_does_not_claim_success(self):
        store = self.make_store()
        store.book.batch_update.side_effect = RuntimeError("Google unavailable")
        movements = parse_message("ingreso | Trabajo | Banco | 500 | -", date(2026, 10, 2))
        with self.assertRaises(RuntimeError):
            store.save(movements, "123:45")

    def test_existing_expanded_grid_is_not_shrunk(self):
        store = self.make_store({"Ingresos": [HEADERS["Ingresos"], ["Trabajo"]]}, row_count=2)
        store.book.fetch_sheet_metadata.return_value["sheets"][1]["properties"]["gridProperties"]["rowCount"] = 2000
        movements = parse_message("ingreso | Trabajo | Banco | 500 | -", date(2026, 10, 2))
        store.save(movements, "123:45")
        requests = store.book.batch_update.call_args.args[0]["requests"]
        self.assertTrue(all("updateSheetProperties" not in request for request in requests))


if __name__ == "__main__":
    unittest.main()
