import io
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

from PIL import Image

import ocr
from ocr import (
    MAX_IMAGE_DIMENSION,
    MAX_IMAGE_PIXELS_PROCESSED,
    OCR_TIMEOUT_SECONDS,
    OcrError,
    ReceiptItem,
    extract_receipt_date,
    extract_text_from_image,
    format_receipt_number,
    parse_receipt_text,
    preprocess_receipt_image,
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

    def test_parse_receipt_handles_lowercase_units_discounts_and_packs(self):
        text = """
        BIZCOCHOS KG 44.81
        0.066 kg x 679.00
        PROMO 2X1 -$ 50.00
        DESCUENTO EXTRA 10.00-
        CERVEZA 6 X 330 450.00
        GASEOSA 6 X 500
        1.000 un x 320.00
        CAFE - 120.00
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("bizcochos kg", Decimal("0.066"), Decimal(679)),
                ReceiptItem("cerveza 6 x 330", Decimal(1), Decimal(450)),
                ReceiptItem("gaseosa 6 x 500", Decimal(1), Decimal(320)),
                ReceiptItem("cafe", Decimal(1), Decimal(120)),
            ],
        )

    def test_parse_receipt_handles_thousands_without_decimals_and_zero_leading_decimals(self):
        text = """
        ASADO 2.000 KG x 1.500
        NOTEBOOK 1.000 UN x 1.200.000
        BOLSA 1.000 UN x 0.500
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("asado", Decimal(2), Decimal(1500)),
                ReceiptItem("notebook", Decimal(1), Decimal(1200000)),
                ReceiptItem("bolsa", Decimal(1), Decimal("0.5")),
            ],
        )

    def test_parse_receipt_aligns_qty_before_product_with_headers_and_mixed_items(self):
        text = """
        DETALLE DE COMPRA
        0,250 KG * 400,00
        QUESO DAMBO 100,00
        PAN FLAUTA 85,00
        0,500 KG * 200,00
        JAMON COCIDO 100,00
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("queso dambo", Decimal("0.25"), Decimal(400)),
                ReceiptItem("pan flauta", Decimal(1), Decimal(85)),
                ReceiptItem("jamon cocido", Decimal("0.5"), Decimal(200)),
            ],
        )

    def test_parse_receipt_avoids_false_positives_and_stops_on_real_footers(self):
        text = """
        DISCO EMPANADA 120.00
        CAJA DE TE 80.00
        TOTAL MAGNESIANO 300.00
        /LECHE |L 95.00
        PAN; INTEGRAL 70.00
        TOTAL A PAGAR $ 665.00
        SUB-TOTAL 665.00
        VISA DEBITO 665.00
        REDONDEO 0.00
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("disco empanada", Decimal(1), Decimal(120)),
                ReceiptItem("caja de te", Decimal(1), Decimal(80)),
                ReceiptItem("total magnesiano", Decimal(1), Decimal(300)),
                ReceiptItem("leche l", Decimal(1), Decimal(95)),
                ReceiptItem("pan integral", Decimal(1), Decimal(70)),
            ],
        )

    def test_extract_receipt_date_prefers_four_digit_year_over_two_digit_noise(self):
        self.assertEqual(
            extract_receipt_date("Fecha: 2026-11-05\nVencimiento CAE: 31/12/2027"),
            date(2026, 11, 5),
        )
        self.assertEqual(extract_receipt_date("TEL 24-01-24\nFECHA: 10/12/2026"), date(2026, 12, 10))
        self.assertEqual(extract_receipt_date("SUC 01-02-03\nFECHA: 10/12/2026"), date(2026, 12, 10))
        self.assertEqual(extract_receipt_date("Ticket 10/12/26 14:30"), date(2026, 12, 10))

    def test_qty_price_line_with_mismatched_total_does_not_become_product(self):
        text = """
        10/12/2026
        2 UN x 100.00 999.00
        YERBA CAMPOCLARO 150.00
        1.000 UN x 150.00
        TOTAL $ 150.00
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(parsed.items, [ReceiptItem("yerba campoclaro", Decimal(1), Decimal(150))])

    def test_disco_format_stays_aligned_when_ocr_misreads_price_before_priceless_item(self):
        text = """
        10/12/2026
        BIZCOCHOS KG 14.81
        0.066 KG x 679.00
        LECHE CONAPROLE 1L
        2.000 UN x 48.50
        TOTAL $ 141.81
        """
        parsed = parse_receipt_text(text)
        self.assertEqual(
            parsed.items,
            [
                ReceiptItem("bizcochos kg", Decimal("0.066"), Decimal(679)),
                ReceiptItem("leche conaprole 1l", Decimal(2), Decimal("48.5")),
            ],
        )

    def test_preprocess_receipt_image_bounds_dimensions_and_handles_rgba(self):
        # Imagen angosta y muy alta: no debe explotar en RAM.
        tall_buf = io.BytesIO()
        Image.new("RGB", (100, 8000), color=(255, 255, 255)).save(tall_buf, format="PNG")
        processed_tall = preprocess_receipt_image(tall_buf.getvalue())
        try:
            self.assertEqual(processed_tall.mode, "L")
            self.assertLessEqual(max(processed_tall.size), MAX_IMAGE_DIMENSION)
            self.assertLessEqual(processed_tall.size[0] * processed_tall.size[1], MAX_IMAGE_PIXELS_PROCESSED)
        finally:
            processed_tall.close()

        # PNG RGBA con fondo transparente: el fondo queda blanco, no negro.
        rgba = Image.new("RGBA", (200, 100), color=(0, 0, 0, 0))
        rgba.putpixel((10, 10), (0, 0, 0, 255))
        rgba_buf = io.BytesIO()
        rgba.save(rgba_buf, format="PNG")
        processed_rgba = preprocess_receipt_image(rgba_buf.getvalue())
        try:
            self.assertEqual(processed_rgba.mode, "L")
            # Un píxel que era transparente debe quedar claro (blanco).
            self.assertGreater(processed_rgba.getpixel((processed_rgba.width - 5, processed_rgba.height - 5)), 200)
        finally:
            processed_rgba.close()

        with self.assertRaises(OcrError):
            preprocess_receipt_image(b"not-an-image")

    def test_extract_text_from_image_passes_timeout_and_does_not_cache_lang_failures(self):
        img_buf = io.BytesIO()
        Image.new("RGB", (400, 200), color=(255, 255, 255)).save(img_buf, format="PNG")
        img_bytes = img_buf.getvalue()

        fake_pytesseract = Mock()
        fake_pytesseract.TesseractNotFoundError = FileNotFoundError
        fake_pytesseract.pytesseract = Mock()
        fake_pytesseract.get_languages.side_effect = [RuntimeError("temp error"), ["eng", "spa"]]
        fake_pytesseract.image_to_string.return_value = "PAN 100.00"

        ocr._DETECTED_LANGS.clear()
        with patch.dict("sys.modules", {"pytesseract": fake_pytesseract}):
            first = extract_text_from_image(img_bytes, tesseract_cmd="/fake/tesseract")
            second = extract_text_from_image(img_bytes, tesseract_cmd="/fake/tesseract")

        self.assertEqual(first, "PAN 100.00")
        self.assertEqual(second, "PAN 100.00")
        self.assertEqual(fake_pytesseract.image_to_string.call_count, 2)
        first_call = fake_pytesseract.image_to_string.call_args_list[0].kwargs
        second_call = fake_pytesseract.image_to_string.call_args_list[1].kwargs
        self.assertEqual(first_call["lang"], "eng")
        self.assertEqual(first_call["timeout"], OCR_TIMEOUT_SECONDS)
        # En el segundo intento volvió a consultar idiomas porque no cacheó el fallo.
        self.assertEqual(second_call["lang"], "spa+eng")

        # Timeout de Tesseract se traduce en OcrError amigable.
        fake_pytesseract.image_to_string.side_effect = RuntimeError("Tesseract process timeout")
        with (
            patch.dict("sys.modules", {"pytesseract": fake_pytesseract}),
            self.assertRaisesRegex(OcrError, "tardó demasiado"),
        ):
            extract_text_from_image(img_bytes, tesseract_cmd="/fake/tesseract")


if __name__ == "__main__":
    unittest.main()
