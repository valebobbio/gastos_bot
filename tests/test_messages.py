import unittest
from datetime import date
from decimal import Decimal

from messages import InputError, number, parse_message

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
        self.assertEqual(items[0].cells(2)[5], "=IF(D2=0,E2,D2*E2)")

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
        self.assertIn("TODAY()", items[2].cells(8)[9])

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


if __name__ == "__main__":
    unittest.main()
