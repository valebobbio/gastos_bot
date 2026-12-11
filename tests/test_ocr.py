import unittest
from datetime import date
from decimal import Decimal

from ocr import (
    ReceiptItem,
    extract_receipt_date,
    format_receipt_number,
    parse_receipt_text,
)

DISCO_TICKET_TEXT = """
Supermercados Disco del Uruguay S.A. LOCAL 3
Rut: 210274130017
Arenal Grande 1376
Montevideo
Teléfonos: 24004633 - 24012483

e-Ticket
BN2013981                          10/12/2026
CONTADO

         CONSUMO FINAL

MONEDA: UYU
BIZCOCHOS   KG                         44.81
0.066 KG x 679.00
YERBA CAMPOCLARO                      150.00
1.000 UN x 150.00
TOTAL:                              $ 194.81
Tarjeta Credito/Debito              $ 194.81
Desc. Ley 19210                     $  -3.46
Pago total                          $ 191.35
CAMBIO                              $   0.00
"""


class OcrTests(unittest.TestCase):
    def test_parse_disco_receipt_extracts_items_and_date(self):
        parsed = parse_receipt_text(DISCO_TICKET_TEXT)
        self.assertEqual(parsed.receipt_date, date(2026, 12, 10))
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("bizcochos kg", Decimal("0.066"), Decimal(679)),
                ReceiptItem("yerba campoclaro", Decimal(1), Decimal(150)),
            ],
        )

    def test_parse_receipt_handles_noisy_ocr_separators_and_single_line_items(self):
        text = """
        Fecha: 2026-11-05
        PAN FLAUTA              85,00
        7730123456789 LECHE CONAPROLE 1L
        2,000 UN X 48,50
        DESCUENTO SOCIO         -10,00
        3 x 35.00 ALFAJOR PORTENO 105.00
        TOTAL                   $ 277.00
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(parsed.receipt_date, date(2026, 11, 5))
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("pan flauta", Decimal(1), Decimal(85)),
                ReceiptItem("leche conaprole 1l", Decimal(2), Decimal("48.5")),
                ReceiptItem("alfajor porteno", Decimal(3), Decimal(35)),
            ],
        )

    def test_parse_receipt_supports_qty_before_product_and_inline_qty(self):
        text = """
        01/12/2026
        0,250 KG * 400,00
        QUESO DAMBO             100,00
        MANZANA ROJA 1.5 KG x 90.00 135.00
        SUBTOTAL                235.00
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("queso dambo", Decimal("0.25"), Decimal(400)),
                ReceiptItem("manzana roja", Decimal("1.5"), Decimal(90)),
            ],
        )

    def test_parse_receipt_ignores_empty_or_garbage_text(self):
        parsed = parse_receipt_text("Supermercados Disco\nRut: 210274130017\nMontevideo\nTOTAL $ 0.00")
        self.assertEqual(parsed.items, [])
        self.assertIsNone(parsed.receipt_date)

    def test_extract_receipt_date_skips_invalid_dates(self):
        self.assertEqual(extract_receipt_date("99/99/2026 luego 05/03/2026"), date(2026, 3, 5))
        self.assertIsNone(extract_receipt_date("sin fecha"))

    def test_format_receipt_number_matches_spanish_input_format(self):
        self.assertEqual(format_receipt_number(Decimal("0.0660")), "0,066")
        self.assertEqual(format_receipt_number(Decimal("1.000")), "1")
        self.assertEqual(format_receipt_number(Decimal("679.00"), is_price=True), "679")
        self.assertEqual(format_receipt_number(Decimal("48.5"), is_price=True), "48,50")


if __name__ == "__main__":
    unittest.main()
