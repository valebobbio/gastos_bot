import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from messages import (
    HEADERS,
    InputError,
    parse_adjustment_query,
    parse_message,
    parse_row_edits,
    parse_summary_query,
)
from sheets import (
    CALENDAR_SHEET,
    LOG_HEADERS,
    LOG_MAX_ROWS,
    LOG_SHEET,
    LOG_TRIM_KEEP,
    SUMMARY_SHEET,
    SheetsStore,
    cell_data,
    extract_balances,
    infer_expense_type,
    next_data_row,
    resolve_billing_month,
    resolve_origin,
    resolve_summary_months,
    suggest_shortcuts,
)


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
        self.assertEqual(cell_data(Decimal("1500.50"))["userEnteredFormat"]["numberFormat"]["pattern"], "#,##0.00")
        self.assertEqual(cell_data(Decimal("0.108"))["userEnteredValue"], {"numberValue": 0.108})
        self.assertEqual(cell_data(Decimal("0.108"))["userEnteredFormat"]["numberFormat"]["pattern"], "#,##0.####")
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
        self.assertEqual(len(requests), 5)
        self.assertEqual(requests[0]["copyPaste"]["pasteType"], "PASTE_DATA_VALIDATION")
        self.assertEqual(requests[0]["copyPaste"]["destination"]["startRowIndex"], 2)
        self.assertEqual(requests[0]["copyPaste"]["destination"]["endRowIndex"], 3)
        expenses = requests[1]["updateCells"]
        self.assertEqual(expenses["start"]["rowIndex"], 1)
        self.assertEqual(len(expenses["rows"]), 2)
        self.assertIn("D3*E3", expenses["rows"][1]["values"][5]["userEnteredValue"]["formulaValue"])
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
        self.assertEqual(requests[1]["copyPaste"]["pasteType"], "PASTE_DATA_VALIDATION")
        self.assertEqual(requests[2]["updateCells"]["start"]["rowIndex"], 2)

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

    def test_expense_origin_requires_exact_dropdown_match_and_allows_default(self):
        store = self.make_store()
        properties_metadata = store.book.fetch_sheet_metadata.return_value
        validation_metadata = {"sheets": [{"data": [{"rowData": [{"values": [{
            "dataValidation": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [
                        {"userEnteredValue": "Itaú"},
                        {"userEnteredValue": "Brou/Ahorro"},
                        {"userEnteredValue": "Efectivo"},
                    ],
                }
            }
        }]}]}]}]}

        def metadata_side_effect(params):
            if params.get("ranges") == ["'Egresos'!G2"]:
                return validation_metadata
            return properties_metadata

        store.book.fetch_sheet_metadata.side_effect = metadata_side_effect

        ok_movements = parse_message(
            "gasto | Pan | Comida | 1 | 100 | \n"
            "gasto | Leche | Comida | 1 | 200 | Brou/Ahorro",
            date(2026, 10, 2),
        )
        self.assertTrue(store.save(ok_movements, "123:45"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        rows = requests[1]["updateCells"]["rows"]
        self.assertEqual(rows[0]["values"][6]["userEnteredValue"], {"stringValue": "Itaú"})
        self.assertEqual(rows[1]["values"][6]["userEnteredValue"], {"stringValue": "Brou/Ahorro"})

        store.book.batch_update.reset_mock()
        bad_movements = parse_message("gasto | Pan | Comida | 1 | 100 | xyz", date(2026, 10, 2))
        with self.assertRaisesRegex(InputError, "Origen inválido: 'xyz'"):
            store.save(bad_movements, "123:46")
        store.book.batch_update.assert_not_called()

    def test_resolve_origin_smart_matching_and_ambiguity(self):
        options = [
            "Itaú",
            "Brou/Ahorro",
            "Brou/Beca",
            "Brou/Semanal-Beca",
            "Brou/Reservado-Beca",
            "Cred-Itaú",
            "Brou/Reservado-Ahorros",
            "Efectivo",
            "MercadoPago",
        ]
        cases = [
            ("Itaú", "Itaú"),
            ("itau", "Itaú"),
            ("ita", "Itaú"),
            ("mp", "MercadoPago"),
            ("mercado pago", "MercadoPago"),
            ("beca", "Brou/Beca"),
            ("semanal", "Brou/Semanal-Beca"),
            ("sem", "Brou/Semanal-Beca"),
            ("ahorro", "Brou/Ahorro"),
            ("cred", "Cred-Itaú"),
            ("res beca", "Brou/Reservado-Beca"),
            ("res ahor", "Brou/Reservado-Ahorros"),
            ("efectibo", "Efectivo"),
            ("mercdopago", "MercadoPago"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(resolve_origin(raw, options), expected)

        for ambiguous in ("reservado", "brou"):
            with self.subTest(ambiguous=ambiguous), self.assertRaisesRegex(InputError, "Origen ambiguo"):
                resolve_origin(ambiguous, options)

        with self.assertRaisesRegex(InputError, "Origen inválido"):
            resolve_origin("tarjeta desconocida", options)

    def test_suggest_shortcuts_all_resolve_cleanly(self):
        options = [
            "Itaú",
            "Brou/Ahorro",
            "Brou/Beca",
            "Brou/Semanal-Beca",
            "Brou/Reservado-Beca",
            "Cred-Itaú",
            "Brou/Reservado-Ahorros",
            "Efectivo",
            "MercadoPago",
        ]
        for option in options:
            shortcuts = suggest_shortcuts(option, options)
            self.assertTrue(shortcuts, f"Sin atajos sugeridos para {option}")
            for shortcut in shortcuts:
                with self.subTest(option=option, shortcut=shortcut):
                    self.assertEqual(resolve_origin(shortcut, options), option)
        self.assertIn("mp", suggest_shortcuts("MercadoPago", options))
        self.assertIn("ita", suggest_shortcuts("Itaú", options))
        self.assertIn("semanal", suggest_shortcuts("Brou/Semanal-Beca", options))
        self.assertIn("beca", suggest_shortcuts("Brou/Beca", options))

    def test_income_destination_smart_resolution_and_validation(self):
        store = self.make_store()
        properties_metadata = store.book.fetch_sheet_metadata.return_value
        validation_metadata = {"sheets": [{"data": [{"rowData": [{"values": [{
            "dataValidation": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [
                        {"userEnteredValue": "Itaú"},
                        {"userEnteredValue": "Brou/Reservado-Beca"},
                        {"userEnteredValue": "Brou/Reservado-Ahorros"},
                        {"userEnteredValue": "MercadoPago"},
                    ],
                }
            }
        }]}]}]}]}

        def metadata_side_effect(params):
            if params.get("ranges") == ["'Ingresos'!B2"]:
                return validation_metadata
            return properties_metadata

        store.book.fetch_sheet_metadata.side_effect = metadata_side_effect

        ok_movements = parse_message(
            "ingreso | Trabajo |  | 500 | Sueldo\n"
            "ingreso | Venta | mp | 200 | -",
            date(2026, 10, 2),
        )
        self.assertTrue(store.save(ok_movements, "123:50"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        rows = requests[1]["updateCells"]["rows"]
        self.assertEqual(rows[0]["values"][1]["userEnteredValue"], {"stringValue": "Itaú"})
        self.assertEqual(rows[1]["values"][1]["userEnteredValue"], {"stringValue": "MercadoPago"})

        store.book.batch_update.reset_mock()
        ambiguous = parse_message("ingreso | Trabajo | reservado | 500 | -", date(2026, 10, 2))
        with self.assertRaisesRegex(InputError, "Destino ambiguo: 'reservado'"):
            store.save(ambiguous, "123:51")
        store.book.batch_update.assert_not_called()

    def test_resolve_billing_month_inclusive_bounds_and_formats(self):
        calendar_text = [
            ["Mes", "Inicio", "Fin"],
            ["Agosto", "6/8", "2/9"],
            ["Setiembre", "3/9", "7/10"],
            ["Octubre", "8/10", "4/11"],
            ["Noviembre", "5/11", "2/12"],
            ["Diciembre", "3/12", "31/12"],
        ]
        cases = [
            (date(2026, 8, 6), "Agosto"),
            (date(2026, 9, 2), "Agosto"),
            (date(2026, 9, 3), "Setiembre"),
            (date(2026, 10, 7), "Setiembre"),
            (date(2026, 10, 8), "Octubre"),
            (date(2026, 11, 4), "Octubre"),
            (date(2026, 11, 5), "Noviembre"),
            (date(2026, 12, 2), "Noviembre"),
            (date(2026, 12, 3), "Diciembre"),
            (date(2026, 12, 31), "Diciembre"),
            (date(2026, 8, 5), None),
        ]
        for target, expected in cases:
            with self.subTest(target=target):
                self.assertEqual(resolve_billing_month(target, calendar_text), expected)

        # Fechas seriales de Sheets (incluso guardadas con otro año en la plantilla).
        serial = lambda d: (d - date(1899, 12, 30)).days
        calendar_serial = [
            ["Mes", "Inicio", "Fin"],
            ["Octubre", serial(date(2025, 10, 8)), serial(date(2025, 11, 4))],
        ]
        self.assertEqual(resolve_billing_month(date(2026, 10, 15), calendar_serial), "Octubre")

    def test_extract_balances_supports_flat_and_merged_month_cells(self):
        rows = [
            ["Mes", "Cuenta", "Total anterior", "Total ingresos", "Total egresos", "Balance mensual", "Balance total"],
            ["Octubre", "Itaú", "0", "1000", "200", "800", "$ 800,00"],
            ["", "MercadoPago", "0", "500", "100", "400", "$ 400,00"],
            ["Noviembre", "Itaú", "800", "0", "300", "-300", "$ 500,00"],
        ]
        balances = extract_balances(rows)
        self.assertEqual(balances[("octubre", "itau")], "$ 800,00")
        self.assertEqual(balances[("octubre", "mercadopago")], "$ 400,00")
        self.assertEqual(balances[("noviembre", "itau")], "$ 500,00")

    def test_expense_balances_reads_summary_for_involved_accounts_and_months(self):
        store = self.make_store({
            CALENDAR_SHEET: [
                ["Mes", "Inicio", "Fin"],
                ["Setiembre", "3/9", "7/10"],
                ["Octubre", "8/10", "4/11"],
            ],
            SUMMARY_SHEET: [
                ["Mes", "Cuenta", "Total anterior", "Total ingresos", "Total egresos", "Balance mensual", "Balance total"],
                ["Setiembre", "Itaú", "0", "0", "0", "0", "$ 1.200,00"],
                ["Octubre", "Itaú", "0", "0", "0", "0", "$ 950,00"],
                ["Octubre", "MercadoPago", "0", "0", "0", "0", "$ 400,00"],
            ],
        })
        store.sheets[CALENDAR_SHEET] = SimpleNamespace(id=5, row_count=100)
        store.sheets[SUMMARY_SHEET] = SimpleNamespace(id=6, row_count=100)
        movements = parse_message(
            "gasto | Pan | Comida | 1 | 100 | Itaú | 01/10/2026\n"
            "gasto | Leche | Comida | 1 | 100 | Itaú | 15/10/2026\n"
            "gasto | Café | Comida | 1 | 50 | Itaú | 16/10/2026\n"
            "gasto | Agua | Comida | 1 | 50 | MercadoPago | 20/10/2026\n"
            "ingreso | Trabajo | Itaú | 500 | - | 20/10/2026",
            date(2026, 10, 20),
        )
        self.assertEqual(
            store.expense_balances(movements),
            [
                ("Setiembre", "Itaú", "$ 1.200,00"),
                ("Octubre", "Itaú", "$ 950,00"),
                ("Octubre", "MercadoPago", "$ 400,00"),
            ],
        )

    def test_resolve_summary_months_prefix_setiembre_and_multiple(self):
        months = ["Abril", "Agosto", "Setiembre", "Octubre", "Diciembre"]
        self.assertEqual(resolve_summary_months("dic", months), ["Diciembre"])
        self.assertEqual(resolve_summary_months("sep", months), ["Setiembre"])
        self.assertEqual(resolve_summary_months("septiembre", months), ["Setiembre"])
        self.assertEqual(resolve_summary_months("set", months), ["Setiembre"])
        self.assertEqual(resolve_summary_months("a", months), ["Abril", "Agosto"])
        self.assertEqual(resolve_summary_months("xyz", months), [])

    def test_query_summary_modes(self):
        store = self.make_store({
            CALENDAR_SHEET: [
                ["Mes", "Inicio", "Fin"],
                ["Agosto", "6/8", "2/9"],
                ["Setiembre", "3/9", "7/10"],
                ["Octubre", "8/10", "4/11"],
                ["Diciembre", "3/12", "31/12"],
            ],
            SUMMARY_SHEET: [
                ["Mes", "Cuenta", "Total anterior", "Total ingresos", "Total egresos", "Balance mensual", "Balance total"],
                ["Abril", "Itaú", "$ 100", "$ 200", "$ 50", "$ 150", "$ 250"],
                ["Agosto", "Itaú", "$ 250", "$ 300", "$ 100", "$ 200", "$ 450"],
                ["Setiembre", "Itaú", "$ 450", "$ 0", "$ 50", "-$ 50", "$ 400"],
                ["Diciembre", "Itaú", "$ 400", "$ 1.000", "$ 200", "$ 800", "$ 1.200"],
                ["Diciembre", "Brou/Reservado-Beca", "$ 500", "$ 100", "$ 0", "$ 100", "$ 600"],
                ["Diciembre", "MercadoPago", "$ 100", "$ 50", "$ 20", "$ 30", "$ 130"],
            ],
        })
        store.sheets[CALENDAR_SHEET] = SimpleNamespace(id=5, row_count=100)
        store.sheets[SUMMARY_SHEET] = SimpleNamespace(id=6, row_count=100)
        today = date(2026, 12, 8)

        # resumen -> todas las cuentas del mes actual (Diciembre)
        rows = store.query_summary(parse_summary_query("resumen"), today)
        self.assertEqual([(r.month, r.account, r.total_balance) for r in rows], [
            ("Diciembre", "Itaú", "$ 1.200"),
            ("Diciembre", "Brou/Reservado-Beca", "$ 600"),
            ("Diciembre", "MercadoPago", "$ 130"),
        ])

        # resumen mes:sep -> caso particular sep -> Setiembre
        rows = store.query_summary(parse_summary_query("resumen mes:sep"), today)
        self.assertEqual([(r.month, r.account) for r in rows], [("Setiembre", "Itaú")])

        # resumen mes:a -> prefijo con varios meses (Abril y Agosto)
        rows = store.query_summary(parse_summary_query("resumen mes:a"), today)
        self.assertEqual([(r.month, r.account) for r in rows], [("Abril", "Itaú"), ("Agosto", "Itaú")])

        # resumen <cuenta con espacio> -> mes actual
        rows = store.query_summary(parse_summary_query("resumen res beca"), today)
        self.assertEqual([(r.month, r.account, r.total_balance) for r in rows], [
            ("Diciembre", "Brou/Reservado-Beca", "$ 600"),
        ])

        # resumen <cuenta con espacio> <mes>
        rows = store.query_summary(parse_summary_query("resumen res beca dic"), today)
        self.assertEqual([(r.month, r.account) for r in rows], [("Diciembre", "Brou/Reservado-Beca")])

        # resumen <cuenta> mes:<mes>
        rows = store.query_summary(parse_summary_query("resumen ita mes:sep"), today)
        self.assertEqual([(r.month, r.account, r.total_balance) for r in rows], [("Setiembre", "Itaú", "$ 400")])

        # Fecha fuera de Calendario_pagos
        with self.assertRaisesRegex(InputError, "Calendario_pagos"):
            store.query_summary(parse_summary_query("resumen"), date(2026, 1, 15))

    def test_save_adjustment_writes_expense_with_empty_quantity_and_balance_diff(self):
        store = self.make_store({
            CALENDAR_SHEET: [
                ["Mes", "Inicio", "Fin"],
                ["Diciembre", "3/12", "31/12"],
            ],
            SUMMARY_SHEET: [
                ["Mes", "Cuenta", "Total anterior", "Total ingresos", "Total egresos", "Balance mensual", "Balance total"],
                ["Diciembre", "Itaú", 10000, 5000, 0, 5000, 15000],
                ["Diciembre", "MercadoPago", 0, 10000, 0, 10000, 10000],
            ],
        })
        store.sheets[CALENDAR_SHEET] = SimpleNamespace(id=5, row_count=100)
        store.sheets[SUMMARY_SHEET] = SimpleNamespace(id=6, row_count=100)
        today = date(2026, 12, 8)

        saved, movement = store.save_adjustment(parse_adjustment_query("ajuste ita 12000"), today, "123:70")
        self.assertTrue(saved)
        self.assertEqual(movement.sheet, "Egresos")
        self.assertEqual(movement.values, ("Ajuste", "Otros", today, None, Decimal("3000.00"), None, "Itaú"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        expense_updates = [
            req["updateCells"]
            for req in requests
            if "updateCells" in req and req["updateCells"]["start"]["sheetId"] == store.sheets["Egresos"].id
        ]
        # Columna D (índice 3) no se escribe: A:C y E:G
        self.assertEqual(len(expense_updates), 2)
        self.assertEqual(expense_updates[0]["start"]["columnIndex"], 0)
        self.assertEqual(expense_updates[0]["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "Ajuste"})
        self.assertEqual(expense_updates[0]["rows"][0]["values"][1]["userEnteredValue"], {"stringValue": "Otros"})
        self.assertEqual(expense_updates[1]["start"]["columnIndex"], 4)
        self.assertEqual(expense_updates[1]["rows"][0]["values"][0]["userEnteredValue"], {"numberValue": 3000.0})
        self.assertEqual(expense_updates[1]["rows"][0]["values"][2]["userEnteredValue"], {"stringValue": "Itaú"})

        # Si el monto real es mayor al balance actual, el ajuste resulta negativo.
        store.book.batch_update.reset_mock()
        saved2, movement2 = store.save_adjustment(parse_adjustment_query("ajuste mp 12500"), today, "123:71")
        self.assertTrue(saved2)
        self.assertEqual(movement2.values[4], Decimal("-2500.00"))
        self.assertEqual(movement2.values[6], "MercadoPago")

        # Si el balance ya coincide, no guarda nada.
        store.book.batch_update.reset_mock()
        with self.assertRaisesRegex(InputError, "ya es 15000"):
            store.save_adjustment(parse_adjustment_query("ajuste ita 15000"), today, "123:72")
        store.book.batch_update.assert_not_called()

        # Si el mensaje ya estaba registrado en _BotRegistro, devuelve (False, None) antes de comparar saldo.
        store_dup = self.make_store({
            LOG_SHEET: [LOG_HEADERS, ["123:70", 1]],
            CALENDAR_SHEET: [["Mes", "Inicio", "Fin"], ["Diciembre", "3/12", "31/12"]],
            SUMMARY_SHEET: [
                ["Mes", "Cuenta", "Total anterior", "Total ingresos", "Total egresos", "Balance mensual", "Balance total"],
                ["Diciembre", "Itaú", 0, 12000, 0, 12000, 12000],
            ],
        })
        store_dup.sheets[CALENDAR_SHEET] = SimpleNamespace(id=5, row_count=100)
        store_dup.sheets[SUMMARY_SHEET] = SimpleNamespace(id=6, row_count=100)
        saved_dup, mov_dup = store_dup.save_adjustment(parse_adjustment_query("ajuste ita 12000"), today, "123:70")
        self.assertFalse(saved_dup)
        self.assertIsNone(mov_dup)
        store_dup.book.batch_update.assert_not_called()

    def test_expense_type_smart_resolution_and_validation(self):
        store = self.make_store()
        properties_metadata = store.book.fetch_sheet_metadata.return_value
        type_validation = {"sheets": [{"data": [{"rowData": [{"values": [{
            "dataValidation": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [
                        {"userEnteredValue": "Alimentos"},
                        {"userEnteredValue": "Transporte"},
                        {"userEnteredValue": "Salud Pública"},
                        {"userEnteredValue": "Otros"},
                    ],
                }
            }
        }]}]}]}]}

        def metadata_side_effect(params):
            if params.get("ranges") == ["'Egresos'!B2"]:
                return type_validation
            return properties_metadata

        store.book.fetch_sheet_metadata.side_effect = metadata_side_effect

        ok_movements = parse_message(
            "gasto | Pan | ali | 1 | 100 | Itaú\n"
            "gasto | Bondi | tra | 1 | 50 | Itaú\n"
            "gasto | Consulta | sp | 1 | 200 | Itaú",
            date(2026, 10, 2),
        )
        self.assertTrue(store.save(ok_movements, "123:80"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        rows = requests[1]["updateCells"]["rows"]
        self.assertEqual(rows[0]["values"][1]["userEnteredValue"], {"stringValue": "Alimentos"})
        self.assertEqual(rows[1]["values"][1]["userEnteredValue"], {"stringValue": "Transporte"})
        self.assertEqual(rows[2]["values"][1]["userEnteredValue"], {"stringValue": "Salud Pública"})

        store.book.batch_update.reset_mock()
        bad = parse_message("gasto | Pan | xyz | 1 | 100 | Itaú", date(2026, 10, 2))
        with self.assertRaises(InputError) as ctx:
            store.save(bad, "123:81")
        self.assertIn("Tipo inválido: 'xyz'", str(ctx.exception))
        self.assertNotIn("Itaú", str(ctx.exception))
        store.book.batch_update.assert_not_called()

    def test_last_rows_returns_last_non_empty_rows_in_edit_order(self):
        store = self.make_store({
            "Egresos": [
                HEADERS["Egresos"],
                ["Pan", "Alimentos", "01/10/2026", "1", "100", "=IF(D2=0;E2;D2*E2)", "Itaú"],
                ["", "", "", "", "", "=IF(D3=0;E3;D3*E3)", ""],
                ["Café", "Alimentos", "02/10/2026", "", "200", "=IF(D4=0;E4;D4*E4)", "MercadoPago"],
                ["Bondi", "Transporte", "03/10/2026", "2", "50", "=IF(D5=0;E5;D5*E5)", "Efectivo"],
            ],
        })
        rows = store.last_rows("Egresos", 2)
        self.assertEqual(rows, [
            (4, ["Café", "Alimentos", "", "200", "MercadoPago", "02/10/2026"]),
            (5, ["Bondi", "Transporte", "2", "50", "Efectivo", "03/10/2026"]),
        ])

    def test_apply_edits_only_updates_specified_cells_and_resolves_dropdowns(self):
        store = self.make_store()
        properties_metadata = store.book.fetch_sheet_metadata.return_value
        type_validation = {"sheets": [{"data": [{"rowData": [{"values": [{
            "dataValidation": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [{"userEnteredValue": "Alimentos"}, {"userEnteredValue": "Transporte"}],
                }
            }
        }]}]}]}]}

        def metadata_side_effect(params):
            if params.get("ranges") == ["'Egresos'!B2"]:
                return type_validation
            return properties_metadata

        store.book.fetch_sheet_metadata.side_effect = metadata_side_effect

        edits = parse_row_edits("4- | tra | - | 250 | |", "Egresos", date(2026, 10, 2))
        self.assertTrue(store.apply_edits(edits, "123:90"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        expense_updates = [
            req["updateCells"]
            for req in requests
            if "updateCells" in req and req["updateCells"]["start"]["sheetId"] == store.sheets["Egresos"].id
        ]
        # Solo columnas 1 (Tipo), 3 (Cantidad -> vaciar), 4 (Precio unitario)
        self.assertEqual([u["start"] for u in expense_updates], [
            {"sheetId": 1, "rowIndex": 3, "columnIndex": 1},
            {"sheetId": 1, "rowIndex": 3, "columnIndex": 3},
            {"sheetId": 1, "rowIndex": 3, "columnIndex": 4},
        ])
        self.assertEqual(expense_updates[0]["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "Transporte"})
        self.assertEqual(expense_updates[1]["rows"][0]["values"][0], {})
        self.assertEqual(expense_updates[1]["fields"], "userEnteredValue")
        self.assertEqual(expense_updates[2]["rows"][0]["values"][0]["userEnteredValue"], {"numberValue": 250.0})

    def test_apply_edits_clear_row_with_dash_q(self):
        store = self.make_store()
        edits = parse_row_edits("10- -q", "Egresos", date(2026, 10, 2))
        self.assertTrue(store.apply_edits(edits, "123:91"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        expense_updates = [
            req["updateCells"]
            for req in requests
            if "updateCells" in req and req["updateCells"]["start"]["sheetId"] == store.sheets["Egresos"].id
        ]
        self.assertEqual([u["start"]["columnIndex"] for u in expense_updates], list(range(7)))
        self.assertTrue(all(u["rows"] == [{"values": [{}]}] and u["fields"] == "userEnteredValue" for u in expense_updates))

    def test_dropdown_and_row_count_caching_and_auto_refresh(self):
        store = self.make_store()
        properties_metadata = store.book.fetch_sheet_metadata.return_value
        origins = [{"userEnteredValue": "Itaú"}, {"userEnteredValue": "MercadoPago"}]

        def make_val(values):
            return {"sheets": [{"data": [{"rowData": [{"values": [{
                "dataValidation": {"condition": {"type": "ONE_OF_LIST", "values": values}},
            }]}]}]}]}

        def metadata_side_effect(params):
            if params.get("ranges") == ["'Egresos'!G2"]:
                return make_val(origins)
            if params.get("ranges") == ["'Egresos'!B2"]:
                return make_val([{"userEnteredValue": "Otros"}])
            return properties_metadata

        store.book.fetch_sheet_metadata.side_effect = metadata_side_effect

        # Primer gasto: carga desplegables (2 llamadas metadata) y NO pide rowCount (entra en 1000).
        self.assertTrue(store.save(parse_message("gasto | Pan | Otros | 1 | 100 | ita", date(2026, 12, 8)), "1:1"))
        self.assertEqual(store.book.fetch_sheet_metadata.call_count, 2)

        # Segundo gasto: usa caché de desplegables y de rowCount -> 0 llamadas metadata.
        store.book.fetch_sheet_metadata.reset_mock()
        self.assertTrue(store.save(parse_message("gasto | Café | Otros | 1 | 200 | mp", date(2026, 12, 8)), "1:2"))
        store.book.fetch_sheet_metadata.assert_not_called()

        # Si se agrega una cuenta nueva en Sheets, un fallo invalida caché y reintenta automáticamente.
        origins.append({"userEnteredValue": "Prex"})
        self.assertTrue(store.save(parse_message("gasto | Agua | Otros | 1 | 50 | prex", date(2026, 12, 8)), "1:3"))
        self.assertEqual(store.book.fetch_sheet_metadata.call_count, 1)

    def test_calendar_cache_avoids_repeated_reads(self):
        store = self.make_store({
            CALENDAR_SHEET: [["Mes", "Inicio", "Fin"], ["Diciembre", "3/12", "31/12"]],
            SUMMARY_SHEET: [
                ["Mes", "Cuenta", "Total anterior", "Total ingresos", "Total egresos", "Balance mensual", "Balance total"],
                ["Diciembre", "Itaú", "0", "0", "0", "0", "$ 1.000"],
            ],
        })
        store.sheets[CALENDAR_SHEET] = SimpleNamespace(id=5, row_count=100)
        store.sheets[SUMMARY_SHEET] = SimpleNamespace(id=6, row_count=100)
        movs = parse_message("gasto | Pan | Otros | 1 | 100 | Itaú | 08/12/2026", date(2026, 12, 8))
        self.assertEqual(store.expense_balances(movs), [("Diciembre", "Itaú", "$ 1.000")])
        self.assertEqual(store.expense_balances(movs), [("Diciembre", "Itaú", "$ 1.000")])
        calendar_calls = [
            call for call in store.book.values_batch_get.call_args_list
            if call.args[0] == [f"'{CALENDAR_SHEET}'!A:C"]
        ]
        self.assertEqual(len(calendar_calls), 1)

    def test_log_sheet_trims_oldest_rows_when_exceeding_max(self):
        log_rows = [LOG_HEADERS] + [[f"1:{i}", 1] for i in range(1, LOG_MAX_ROWS + 1)]
        store = self.make_store({LOG_SHEET: log_rows})
        movs = parse_message("ingreso | Trabajo | Itaú | 500 | -", date(2026, 12, 8))
        self.assertTrue(store.save(movs, "1:999"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        deletes = [req["deleteDimension"] for req in requests if "deleteDimension" in req]
        self.assertEqual(len(deletes), 1)
        expected_trim = LOG_MAX_ROWS - LOG_TRIM_KEEP
        self.assertEqual(deletes[0]["range"], {
            "sheetId": store.sheets[LOG_SHEET].id,
            "dimension": "ROWS",
            "startIndex": 1,
            "endIndex": 1 + expected_trim,
        })
        log_update = requests[-1]["updateCells"]
        self.assertEqual(log_update["start"]["rowIndex"], LOG_TRIM_KEEP + 1)

    def test_empty_expense_quantity_does_not_write_column_d(self):
        store = self.make_store()
        movements = parse_message("gasto | Pan | Comida |  | 100 | Itaú", date(2026, 10, 2))
        self.assertTrue(store.save(movements, "123:45"))
        requests = store.book.batch_update.call_args.args[0]["requests"]
        expense_updates = [
            req["updateCells"]
            for req in requests
            if "updateCells" in req and req["updateCells"]["start"]["sheetId"] == store.sheets["Egresos"].id
        ]
        self.assertEqual(len(expense_updates), 2)
        self.assertEqual(expense_updates[0]["start"], {"sheetId": 1, "rowIndex": 1, "columnIndex": 0})
        self.assertEqual(len(expense_updates[0]["rows"][0]["values"]), 3)
        self.assertEqual(expense_updates[1]["start"], {"sheetId": 1, "rowIndex": 1, "columnIndex": 4})
        self.assertEqual(len(expense_updates[1]["rows"][0]["values"]), 3)

    def test_infer_expense_type_uses_history_and_falls_back_to_otro(self):
        history = [
            ("bizcochos", "Gustito"),
            ("bizcochos", "Gustito"),
            ("bizcochos", "Comida"),
            ("yerba canarias", "Comida"),
            ("yerba", "Comida"),
            ("cebolla", "Comida"),
            ("Ajuste", "Otros"),
        ]
        allowed = ["Comida", "Gustito", "Transporte", "Otros"]
        self.assertEqual(infer_expense_type("bizcochos kg", history, allowed_types=allowed), "Gustito")
        self.assertEqual(infer_expense_type("yerba campoclaro", history, allowed_types=allowed), "Comida")
        self.assertEqual(infer_expense_type("cebollas", history, allowed_types=allowed), "Comida")
        self.assertEqual(infer_expense_type("shampoo pantene", history, allowed_types=allowed), "Otros")
        # Si la lista desplegable usa "Otro" en singular, respeta ese nombre exacto.
        self.assertEqual(
            infer_expense_type("shampoo pantene", history, allowed_types=["Comida", "Otro"]),
            "Otro",
        )

    def test_store_infer_expense_types_caches_history_and_invalidates_on_save(self):
        store = self.make_store()
        history_values = [["yerba", "Comida"], ["bizcochos", "Gustito"]]

        def fake_batch_get(ranges, params=None):
            if ranges == ["'Egresos'!A2:B"]:
                return {"valueRanges": [{"values": list(history_values)}]}
            return {
                "valueRanges": [
                    {"values": [["Producto", "Tipo", "Fecha", "Cantidad", "Precio unitario", "Precio total", "Origen"]]}
                    if "Egresos" in r
                    else {"values": [["Mensaje Telegram", "Movimientos"]]}
                    for r in ranges
                ]
            }

        store.book.values_batch_get.side_effect = fake_batch_get
        store.book.fetch_sheet_metadata.return_value = {
            "sheets": [{"data": [{"rowData": [{"values": [{
                "dataValidation": {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [{"userEnteredValue": v} for v in ("Comida", "Gustito", "Otros")],
                    }
                }
            }]}]}]}],
        }
        self.assertEqual(
            store.infer_expense_types(["yerba campoclaro", "bizcochos kg", "desconocido"]),
            ["Comida", "Gustito", "Otros"],
        )
        self.assertEqual(store.infer_expense_types(["yerba"]), ["Comida"])
        history_calls = [
            call for call in store.book.values_batch_get.call_args_list
            if call.args[0] == ["'Egresos'!A2:B"]
        ]
        self.assertEqual(len(history_calls), 1)

        # Guardar un egreso invalida el caché de historial.
        store._dropdown_cache = {
            ("Egresos", "B2"): (["Comida", "Gustito", "Otros"], float("inf")),
            ("Egresos", "G2"): (["Itaú", "MercadoPago"], float("inf")),
        }
        history_values.append(["shampoo", "Gustito"])
        self.assertTrue(store.save(parse_message("gasto | shampoo | Gustito | 1 | 200 | Itaú", date(2026, 10, 2)), "1:1"))
        self.assertEqual(store.infer_expense_types(["shampoo"]), ["Gustito"])
        history_calls = [
            call for call in store.book.values_batch_get.call_args_list
            if call.args[0] == ["'Egresos'!A2:B"]
        ]
        self.assertEqual(len(history_calls), 2)

        # Editar una fila de Egresos también invalida el caché de historial.
        history_values.append(["jabon", "Comida"])
        edits = parse_row_edits("2- jabon | Comida", "Egresos", date(2026, 10, 2))
        self.assertTrue(store.apply_edits(edits, "1:2"))
        self.assertEqual(store.infer_expense_types(["jabon"]), ["Comida"])
        history_calls = [
            call for call in store.book.values_batch_get.call_args_list
            if call.args[0] == ["'Egresos'!A2:B"]
        ]
        self.assertEqual(len(history_calls), 3)

    def test_store_resolve_account(self):
        store = self.make_store()
        store.book.fetch_sheet_metadata.return_value = {
            "sheets": [{"data": [{"rowData": [{"values": [{
                "dataValidation": {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [{"userEnteredValue": v} for v in ("Itaú", "MercadoPago", "Efectivo")],
                    }
                }
            }]}]}]}],
        }
        self.assertEqual(store.resolve_account(""), "Itaú")
        self.assertEqual(store.resolve_account(" - "), "Itaú")
        self.assertEqual(store.resolve_account("mp"), "MercadoPago")
        with self.assertRaises(InputError):
            store.resolve_account("inexistente")


if __name__ == "__main__":
    unittest.main()
