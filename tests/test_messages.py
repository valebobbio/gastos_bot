import unittest
from datetime import date
from decimal import Decimal

from messages import (
    RECEIPT_DRAFT_HEADER,
    AdjustmentQuery,
    InputError,
    ShowQuery,
    SummaryQuery,
    extract_receipt_draft,
    extract_receipt_draft_info,
    extract_show_sheet,
    format_receipt_draft_header,
    format_show_header,
    number,
    parse_adjustment_query,
    parse_message,
    parse_row_edits,
    parse_show_query,
    parse_summary_query,
)

TODAY = date(2026, 10, 2)


class MessageTests(unittest.TestCase):
    def test_multiple_products(self):
        items = parse_message(
            "gasto | Leche | Alimentos | 2 | 1500 | Efectivo\n"
            "\ngasto | Pan | Alimentos | 1 | 2.500,50 | Banco | 01/10/2026", TODAY,
        )
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].values[2], TODAY)
        self.assertEqual(items[1].values[4], Decimal("2500.50"))
        self.assertEqual(items[1].values[2], date(2026, 10, 1))
        self.assertEqual(items[0].cells(2)[5], "=IF(D2=0;E2;D2*E2)")

    def test_mixed_message(self):
        items = parse_message(
            "/gasto | Café | Comida | 0 | 2000 | Banco\n"
            "ingreso | Trabajo | Banco | 800000 | - | 2026-10-01\n"
            "deuda | Juan | Préstamo | 60000 | 6 | 2 | 15/11/2026", TODAY,
        )
        self.assertEqual([item.sheet for item in items], ["Egresos", "Ingresos", "Deudas"])
        self.assertEqual(items[1].values[3], "")
        self.assertEqual(items[2].values[8], date(2026, 11, 15))
        self.assertIn("F8*G8", items[2].cells(8)[7])
        estado_formula = items[2].cells(8)[9]
        self.assertIn("TODAY()", estado_formula)
        self.assertNotIn(",", estado_formula)
        self.assertIn('"Pagada";IF(', estado_formula)

    def test_amount_formats(self):
        for text, expected in [("1500", "1500"), ("1500,50", "1500.50"), ("1.500,50", "1500.50"), ("1500.50", "1500.50"), ("1.234.567,89", "1234567.89")]:
            with self.subTest(text=text):
                self.assertEqual(number(text, "Total"), Decimal(expected))

    def test_invalid_amounts(self):
        for text in ["-1", "NaN", "inf", "1e4", "$1500", "1.500", "1,234.56", "12.34,56", "1 500", "0", "1000000000001"]:
            with self.subTest(text=text), self.assertRaises(InputError):
                number(text, "Total")

    def test_no_installments(self):
        item = parse_message("deuda | Juan | Préstamo | 50000 | 0 | 0 | -", TODAY)[0]
        self.assertEqual(item.values[4:6], (0, 0))
        self.assertEqual(item.values[8], "")

    def test_debt_with_explicit_date(self):
        item = parse_message("deuda | Juan | Préstamo | 50000 | 0 | 0 | - | 01/10/2026", TODAY)[0]
        self.assertEqual(item.values[0], date(2026, 10, 1))

    def test_invalid_lines(self):
        for text in [
            "compra | Pan", "gasto | Pan | Comida | 1 | 2000",
            "gasto | | Comida | 1 | 2000 | Banco",
            "gasto | Pan | - | 1 | 2000 | Banco",
            "gasto | Pan | Comida | 1 | 0 | Banco",
            "gasto | Pan | Comida | 1 | 2000 | Banco | 31/02/2026",
            "gasto | Pan | Comida | 1 | 2000 | Banco | 2/10/2026",
            "gasto | Pan | Comida | 1 | 2000 | Banco | 01/01/1800",
            "deuda | Juan | Préstamo | 500 | 2 | 3 | -",
            "deuda | Juan | Préstamo | 500 | 0 | 1 | -",
            "deuda | Juan | Préstamo | 500 | 1,5 | 0 | -",
            "deuda | Juan | Préstamo | 500 | 2 | 0 | 01/10/2026",
        ]:
            with self.subTest(text=text), self.assertRaises(InputError):
                parse_message(text, TODAY)

    def test_all_lines_validated_before_save(self):
        with self.assertRaisesRegex(InputError, "Línea 2"):
            parse_message("gasto | Pan | Comida | 1 | 2000 | Banco\nincorrecto", TODAY)

    def test_empty_and_limit(self):
        for text in ["\n  ", "\n".join(["ingreso | Trabajo | Banco | 10 | -"] * 51)]:
            with self.assertRaises(InputError):
                parse_message(text, TODAY)

    def test_today_and_command_alias(self):
        item = parse_message("/egreso@MiBot | Pan | Comida | 1,5 | 100 | Banco | hoy", TODAY)[0]
        self.assertEqual(item.values[2], TODAY)
        self.assertEqual(item.values[3], Decimal("1.5"))

    def test_default_expense_origin(self):
        items = parse_message(
            "gasto | Pan | Comida | 1 | 100 | \n"
            "gasto | Leche | Comida | 2 | 150 | -\n"
            "gasto | Café | Comida | 1 | 200 | | 01/10/2026\n"
            "gasto | Agua | Comida | 1 | 50 | Brou/Ahorro",
            TODAY,
        )
        self.assertEqual([item.values[6] for item in items], ["Itaú", "Itaú", "Itaú", "Brou/Ahorro"])
        self.assertEqual(items[2].values[2], date(2026, 10, 1))

    def test_empty_expense_quantity(self):
        items = parse_message(
            "gasto | Pan | Comida |  | 100 | Itaú\n"
            "gasto | Leche | Comida | - | 150 | Itaú",
            TODAY,
        )
        self.assertEqual([item.values[3] for item in items], [None, None])

    def test_default_income_destination(self):
        items = parse_message(
            "ingreso | Trabajo |  | 500 | Sueldo\n"
            "ingreso | Venta | - | 200 | - | 01/10/2026\n"
            "ingreso | Beca | mp | 300 | -",
            TODAY,
        )
        self.assertEqual([item.values[1] for item in items], ["Itaú", "Itaú", "mp"])
        self.assertEqual(items[1].values[2], date(2026, 10, 1))

    def test_parse_summary_query(self):
        self.assertEqual(parse_summary_query("resumen"), SummaryQuery((), None, False, False))
        self.assertEqual(parse_summary_query("/resumen@MiBot -c"), SummaryQuery((), None, False, True))
        self.assertEqual(parse_summary_query("resumen mes:dic"), SummaryQuery((), "dic", True, False))
        self.assertEqual(parse_summary_query("resumen -c mes:dic"), SummaryQuery((), "dic", True, True))
        self.assertEqual(parse_summary_query("resumen res beca dic -c"), SummaryQuery(("res", "beca", "dic"), None, False, True))
        self.assertEqual(parse_summary_query("resumen ita mes:sep -c"), SummaryQuery(("ita",), "sep", True, True))
        self.assertIsNone(parse_summary_query("gasto | Pan | Comida | 1 | 100 | Itaú"))
        self.assertIsNone(parse_summary_query("hola mundo"))
        with self.assertRaises(InputError):
            parse_summary_query("resumen mes:")
        with self.assertRaises(InputError):
            parse_summary_query("resumen mes:oct mes:dic")

    def test_parse_adjustment_query(self):
        self.assertEqual(parse_adjustment_query("ajuste ita 12000"), AdjustmentQuery("ita", Decimal(12000)))
        self.assertEqual(
            parse_adjustment_query("/ajuste@MiBot res beca 5.000,50"),
            AdjustmentQuery("res beca", Decimal("5000.50")),
        )
        self.assertEqual(parse_adjustment_query("ajuste efe 0"), AdjustmentQuery("efe", Decimal(0)))
        self.assertEqual(parse_adjustment_query("ajuste cred -2500"), AdjustmentQuery("cred", Decimal(-2500)))
        self.assertIsNone(parse_adjustment_query("gasto | Pan | Comida | 1 | 100 | Itaú"))
        for bad in ("ajuste", "ajuste ita", "ajuste ita abc"):
            with self.subTest(bad=bad), self.assertRaises(InputError):
                parse_adjustment_query(bad)

    def test_semicolon_and_double_space_separators(self):
        items = parse_message(
            "gasto; Leche descremada; Alimentos; 2; 1500; Efectivo\n"
            "gasto  Pan francés  Alimentos  -  2500  -\n"
            "gasto  Café  Alimentos    1200  Itaú  01/10/2026\n"
            "ingreso; Trabajo; Itaú; 850000; Sueldo mensual\n"
            "ingreso  Venta bici  MercadoPago  120000  -  01/10/2026\n"
            "deuda; Banco; Notebook; 600000; 6; 0; 15/11/2026\n"
            "deuda  Juan Pérez  Préstamo personal  50000  0  0  -  01/10/2026",
            TODAY,
        )
        self.assertEqual([item.sheet for item in items], [
            "Egresos", "Egresos", "Egresos", "Ingresos", "Ingresos", "Deudas", "Deudas",
        ])
        self.assertEqual(items[0].values[0], "Leche descremada")
        self.assertEqual(items[0].values[3], Decimal(2))
        self.assertEqual(items[1].values[0], "Pan francés")
        self.assertIsNone(items[1].values[3])
        self.assertEqual(items[1].values[6], "Itaú")
        self.assertIsNone(items[2].values[3])
        self.assertEqual(items[2].values[2], date(2026, 10, 1))
        self.assertEqual(items[3].values[3], "Sueldo mensual")
        self.assertEqual(items[4].values[0], "Venta bici")
        self.assertEqual(items[4].values[1], "MercadoPago")
        self.assertEqual(items[4].values[3], "")
        self.assertEqual(items[5].values[1:4], ("Banco", "Notebook", Decimal(600000)))
        self.assertEqual(items[6].values[1:3], ("Juan Pérez", "Préstamo personal"))
        self.assertEqual(items[6].values[0], date(2026, 10, 1))

    def test_parse_show_query_and_header_detection(self):
        self.assertEqual(parse_show_query("mostrar"), ShowQuery("Egresos", 5))
        self.assertEqual(parse_show_query("mostrar -"), ShowQuery("Egresos", 5))
        self.assertEqual(parse_show_query("mostrar - -"), ShowQuery("Egresos", 5))
        self.assertEqual(parse_show_query("mostrar ingresos"), ShowQuery("Ingresos", 5))
        self.assertEqual(parse_show_query("mostrar ingresos -"), ShowQuery("Ingresos", 5))
        self.assertEqual(parse_show_query("mostrar - 5"), ShowQuery("Egresos", 5))
        self.assertEqual(parse_show_query("/mostrar@MiBot 3"), ShowQuery("Egresos", 3))
        self.assertEqual(parse_show_query("mostrar ingresos 10"), ShowQuery("Ingresos", 10))
        self.assertEqual(parse_show_query("/mostrar Deudas 2"), ShowQuery("Deudas", 2))
        self.assertIsNone(parse_show_query("gasto | Pan | Comida | 1 | 100 | Itaú"))
        for bad in ("mostrar - 0", "mostrar 0", "mostrar - 51", "mostrar - abc", "mostrar otra 5", "mostrar otra"):
            with self.subTest(bad=bad), self.assertRaises(InputError):
                parse_show_query(bad)
        for sheet in ("Egresos", "Ingresos", "Deudas"):
            self.assertEqual(extract_show_sheet(format_show_header(sheet) + "\n2- algo"), sheet)
        self.assertIsNone(extract_show_sheet("Guardados 1 movimientos"))

    def test_parse_row_edits_partial_fields(self):
        edits = parse_row_edits(
            "12- | | 3 | 1500 | |\n"
            "13- Pan integral; ali; -; ; mp; 01/10/2026",
            "Egresos",
            TODAY,
        )
        self.assertEqual(edits[0].row, 12)
        self.assertEqual(edits[0].updates, {3: Decimal(3), 4: Decimal(1500)})
        self.assertEqual(edits[1].row, 13)
        self.assertEqual(edits[1].updates, {
            0: "Pan integral", 1: "ali", 3: None, 6: "mp", 2: date(2026, 10, 1),
        })

        inc = parse_row_edits("5- | mp | 900000 | -", "Ingresos", TODAY)[0]
        self.assertEqual(inc.updates, {1: "mp", 4: Decimal(900000), 3: ""})

        debt = parse_row_edits("4- | | | | 2", "Deudas", TODAY)[0]
        self.assertEqual(debt.updates, {5: 2})

        for bad in ("1- Pan", "12- | | | | |", "Pan | Comida"):
            with self.subTest(bad=bad), self.assertRaises(InputError):
                parse_row_edits(bad, "Egresos", TODAY)

        cleared_exp = parse_row_edits("261- -q", "Egresos", TODAY)[0]
        self.assertEqual(cleared_exp.row, 261)
        self.assertEqual(cleared_exp.updates, {col: None for col in range(7)})

        cleared_inc = parse_row_edits("5- -Q", "Ingresos", TODAY)[0]
        self.assertEqual(cleared_inc.updates, {col: None for col in range(5)})

        with self.assertRaises(InputError):
            parse_row_edits("1- -q", "Egresos", TODAY)

    def test_implicit_expense_default_and_mistyped_kinds_fail(self):
        items = parse_message(
            "Leche | Alimentos | 2 | 1500 | Efectivo\n"
            "Pan francés  Alimentos  -  2500  -  01/10/2026\n"
            "Café; Alimentos; ; 1200; ",
            TODAY,
        )
        self.assertEqual([item.sheet for item in items], ["Egresos", "Egresos", "Egresos"])
        self.assertEqual(items[0].values, ("Leche", "Alimentos", TODAY, Decimal(2), Decimal(1500), None, "Efectivo"))
        self.assertEqual(items[1].values, ("Pan francés", "Alimentos", date(2026, 10, 1), None, Decimal(2500), None, "Itaú"))
        self.assertEqual(items[2].values, ("Café", "Alimentos", TODAY, None, Decimal(1200), None, "Itaú"))

        for mistyped in (
            "gast | Leche | Alimentos | 2 | 1500 | Efectivo",
            "/gast | Leche | Alimentos | 2 | 1500 | Efectivo",
            "deud | Banco | Notebook | 600000 | 6 | 0 | 15/11/2026",
            "ingres | Trabajo | Itaú | 850000 | Sueldo",
        ):
            with self.subTest(mistyped=mistyped), self.assertRaises(InputError):
                parse_message(mistyped, TODAY)

    def test_quantity_supports_up_to_four_decimals(self):
        items = parse_message(
            "carne picada; comida; 0,108; 369; -\n"
            "cebolla; comida; 0,258; 99; -\n"
            "especias; comida; 0.0125; 500; -",
            TODAY,
        )
        self.assertEqual(
            [item.values[3] for item in items],
            [Decimal("0.108"), Decimal("0.258"), Decimal("0.0125")],
        )
        edit = parse_row_edits("12- | | 0,108", "Egresos", TODAY)[0]
        self.assertEqual(edit.updates, {3: Decimal("0.108")})
        # Los precios siguen limitados a 2 decimales.
        with self.assertRaises(InputError):
            parse_message("carne; comida; 1; 1.500; -", TODAY)
        with self.assertRaises(InputError):
            parse_message("carne; comida; 0,12345; 100; -", TODAY)

    def test_receipt_draft_header_and_extraction(self):
        self.assertEqual(format_receipt_draft_header(), RECEIPT_DRAFT_HEADER)
        self.assertEqual(format_receipt_draft_header("70"), "Ticket detectado (borrador): #70")
        self.assertEqual(
            format_receipt_draft_header("70", part=2, total_parts=3),
            "Ticket detectado (borrador): #70 (2/3)",
        )

        msg = (
            "Ticket detectado (borrador): #70\n"
            "pan | Comida | 1 | 100 | Itaú | 10/12/2026\n"
            "leche | Comida | 2 | 50 | Itaú | 10/12/2026\n\n"
            'Respondé "ok" (o "si") para guardar.'
        )
        expected_draft = (
            "pan | Comida | 1 | 100 | Itaú | 10/12/2026\n"
            "leche | Comida | 2 | 50 | Itaú | 10/12/2026"
        )
        self.assertEqual(extract_receipt_draft_info(msg), (expected_draft, "70"))
        self.assertEqual(extract_receipt_draft(msg), expected_draft)

        # Soporta parte y borrador copiado/editado con línea vacía intermedia o sin línea vacía antes del pie.
        multipart = (
            "Ticket detectado (borrador): #70 (2/2)\n"
            "pan | Comida | 1 | 100 | Itaú | 10/12/2026\n\n"
            "leche | Comida | 2 | 50 | Itaú | 10/12/2026\n"
            'Respondé "ok" para guardar.'
        )
        self.assertEqual(extract_receipt_draft_info(multipart), (expected_draft, "70-p2"))
        self.assertIsNone(extract_receipt_draft("Guardados 2 movimientos"))


if __name__ == "__main__":
    unittest.main()
