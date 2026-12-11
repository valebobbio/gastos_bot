"""OCR local con Tesseract + Pillow y parser de tickets de compra."""

import io
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

_DETECTED_LANG: str | None = None

_DATE_DMY_RE = re.compile(r"\b(\d{1,2})[/\-](\d{1,2})[/\-](20\d{2}|19\d{2})\b")
_DATE_YMD_RE = re.compile(r"\b(20\d{2}|19\d{2})[/\-](\d{1,2})[/\-](\d{1,2})\b")

_UNIT_PATTERN = r"(?:KG|KGS|KILO|GR|GRS|G|UN|UNI|UNID|U|UD|LT|LTS|L|ML|CC|PAQ|PZA|CJ)"
_PRICE_PATTERN = r"(?:\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})|\d+(?:[.,]\d{1,2})?)"
_QTY_PATTERN = r"\d+(?:[.,]\d{1,4})?"

# Línea del estilo: "0.066 KG x 679.00" o "1.000 UN x 150.00" o "2 x 50,00"
_QTY_PRICE_LINE_RE = re.compile(
    rf"^\s*({_QTY_PATTERN})\s*(?:{_UNIT_PATTERN}\.?)?\s*[xX×*]\s*\$?\s*({_PRICE_PATTERN})"
    rf"(?:\s+\$?\s*{_PRICE_PATTERN})?\s*$"
)
# Línea combinada: "BIZCOCHOS KG 0.066 KG x 679.00 44.81"
_PRODUCT_THEN_QTY_PRICE_RE = re.compile(
    rf"^\s*(.+?)\s+({_QTY_PATTERN})\s*(?:{_UNIT_PATTERN}\.?)?\s*[xX×*]\s*\$?\s*({_PRICE_PATTERN})"
    rf"(?:\s+\$?\s*{_PRICE_PATTERN})?\s*$"
)
# Línea combinada inversa: "2 x 150.00 YERBA CAMPOCLARO 300.00"
_QTY_PRICE_THEN_PRODUCT_RE = re.compile(
    rf"^\s*({_QTY_PATTERN})\s*(?:{_UNIT_PATTERN}\.?)?\s*[xX×*]\s*\$?\s*({_PRICE_PATTERN})\s+(.+?)\s*$"
)
# Precio decimal al final de la línea (ej. "BIZCOCHOS KG    44.81" o "Desc. Ley 19210  -3.46")
_TRAILING_DECIMAL_PRICE_RE = re.compile(
    r"^(.*?)\s+\$?\s*(-?\d{1,3}(?:[.,]\d{3})*[.,]\d{2}|-?\d+[.,]\d{2})\s*[A-Za-z*]?\s*$"
)
_LEADING_CODE_RE = re.compile(r"^\d{5,14}\s+")

# Marcadores de fin de lista de productos en tickets.
_FOOTER_STOP_RE = re.compile(
    r"^(?:(?:sub\s*)?total\b|pago\s+total\b|importe\s+total\b|a\s+pagar\b|"
    r"tarjeta\b|efectivo\b|cambio\b|vuelto\b|desc\.?\s*ley\b|"
    r"aplica\s+devolucion\b|adenda\b|cajera?\b|gracias\b)"
)

# Líneas que nunca son productos aunque aparezcan antes de los ítems.
_NON_PRODUCT_RE = re.compile(
    r"(?:^|\b)(?:supermercados?|disco\s+del\s+uruguay|devoto|geant|tienda\s+inglesa|"
    r"r\.?u\.?t\.?|telefonos?|tel\.?|montevideo|uruguay|sucursal|"
    r"e-?ticket|consumo\s+final|contado|moneda|uyu|usd|ars|"
    r"subtotal|pago\s+total|tarjeta|cambio|vuelto|desc\.?\s*ley|descuento|bonif(?:icacion)?|"
    r"devolucion|iva|factura|adenda|puntaje|saldo|cajera|comprobante|cfe|gracias)\b"
    r"|^(?:disco|tata|total|pago|local|caja|fecha|hora|trans)\b"
)


class OcrError(RuntimeError):
    """Error al ejecutar OCR local sobre una imagen."""


@dataclass(frozen=True)
class ReceiptItem:
    product: str
    quantity: Decimal
    unit_price: Decimal


@dataclass(frozen=True)
class ParsedReceipt:
    items: list[ReceiptItem]
    receipt_date: date | None


def _normalize_ascii(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.strip())
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").lower()


def _parse_receipt_decimal(raw: str, *, is_quantity: bool = False) -> Decimal | None:
    cleaned = raw.strip().replace(" ", "")
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            normalized = cleaned.replace(".", "").replace(",", ".")
        else:
            normalized = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) == 3 and not is_quantity and len(parts[0]) <= 3:
            normalized = cleaned.replace(",", "")
        else:
            normalized = cleaned.replace(",", ".")
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts) == 2 and len(parts[1]) == 3 and not is_quantity and len(parts[0]) <= 3:
            normalized = cleaned.replace(".", "")
        else:
            normalized = cleaned
    else:
        normalized = cleaned
    try:
        value = Decimal(normalized)
    except InvalidOperation:
        return None
    if value <= 0 or value > Decimal(1000000000000):
        return None
    return value


def _clean_decimal(value: Decimal, *, max_decimals: int) -> Decimal:
    quant = Decimal(10) ** -max_decimals
    rounded = value.quantize(quant)
    normalized = rounded.normalize()
    # Evita notación científica como 1E+2 en Decimal.normalize()
    if isinstance(normalized.as_tuple().exponent, int) and normalized.as_tuple().exponent > 0:
        return normalized.quantize(Decimal(1))
    return normalized


def format_receipt_number(value: Decimal, *, is_price: bool = False) -> str:
    """Formatea un Decimal al formato español compatible con messages.number()."""
    cleaned = _clean_decimal(value, max_decimals=2 if is_price else 4)
    if cleaned == cleaned.to_integral_value():
        return str(int(cleaned))
    if is_price:
        return f"{cleaned:.2f}".replace(".", ",")
    return format(cleaned, "f").replace(".", ",")


def _clean_product_name(raw: str) -> str:
    text = _LEADING_CODE_RE.sub("", raw.strip())
    text = re.sub(r"\s+", " ", text).strip(" -|*.;:")
    return text.lower()


def _is_valid_product_name(name: str) -> bool:
    if len(name) < 2:
        return False
    letters = sum(ch.isalpha() for ch in name)
    if letters < 2:
        return False
    norm = _normalize_ascii(name)
    if _NON_PRODUCT_RE.search(norm):
        return False
    return not _DATE_DMY_RE.search(name) and not _DATE_YMD_RE.search(name)


def extract_receipt_date(text: str) -> date | None:
    """Busca la primera fecha válida (DD/MM/AAAA o AAAA-MM-DD) en el texto del ticket."""
    for match in _DATE_DMY_RE.finditer(text):
        day, month, year = map(int, match.groups())
        try:
            return date(year, month, day)
        except ValueError:
            continue
    for match in _DATE_YMD_RE.finditer(text):
        year, month, day = map(int, match.groups())
        try:
            return date(year, month, day)
        except ValueError:
            continue
    return None


def parse_receipt_text(text: str) -> ParsedReceipt:
    """Extrae fecha e ítems (producto, cantidad, precio unitario) desde texto OCR de un ticket."""
    receipt_date = extract_receipt_date(text)
    lines = [re.sub(r"\s+", " ", raw).strip() for raw in text.splitlines()]
    lines = [line for line in lines if line]

    items: list[ReceiptItem] = []
    # (nombre_limpio, precio_linea_opcional) pendiente de confirmar si sigue "cant x precio"
    pending_candidate: tuple[str, Decimal | None] | None = None
    # (cantidad, precio_unitario) pendiente si vino antes del nombre del producto
    pending_qty_price: tuple[Decimal, Decimal] | None = None

    def flush_pending_candidate() -> None:
        nonlocal pending_candidate
        if pending_candidate is None:
            return
        name, line_price = pending_candidate
        pending_candidate = None
        if line_price is not None and line_price > 0:
            items.append(ReceiptItem(
                product=name,
                quantity=Decimal(1),
                unit_price=_clean_decimal(line_price, max_decimals=2),
            ))

    for line in lines:
        norm_line = _normalize_ascii(line)
        if _FOOTER_STOP_RE.match(norm_line):
            if items or pending_candidate is not None:
                flush_pending_candidate()
                break
            continue

        # 1. Línea pura "CANT [UNIDAD] x PRECIO" (formato Grupo Disco / Devoto / Géant)
        qp_match = _QTY_PRICE_LINE_RE.match(line)
        if qp_match:
            qty = _parse_receipt_decimal(qp_match.group(1), is_quantity=True)
            unit_price = _parse_receipt_decimal(qp_match.group(2), is_quantity=False)
            if qty is not None and unit_price is not None:
                if pending_candidate is not None:
                    name, _ = pending_candidate
                    pending_candidate = None
                    items.append(ReceiptItem(
                        product=name,
                        quantity=_clean_decimal(qty, max_decimals=4),
                        unit_price=_clean_decimal(unit_price, max_decimals=2),
                    ))
                else:
                    pending_qty_price = (
                        _clean_decimal(qty, max_decimals=4),
                        _clean_decimal(unit_price, max_decimals=2),
                    )
            continue

        # 2. Línea combinada "PRODUCTO CANT x PRECIO [TOTAL]"
        prod_qp = _PRODUCT_THEN_QTY_PRICE_RE.match(line)
        if prod_qp:
            name = _clean_product_name(prod_qp.group(1))
            qty = _parse_receipt_decimal(prod_qp.group(2), is_quantity=True)
            unit_price = _parse_receipt_decimal(prod_qp.group(3), is_quantity=False)
            if _is_valid_product_name(name) and qty is not None and unit_price is not None:
                flush_pending_candidate()
                pending_qty_price = None
                items.append(ReceiptItem(
                    product=name,
                    quantity=_clean_decimal(qty, max_decimals=4),
                    unit_price=_clean_decimal(unit_price, max_decimals=2),
                ))
                continue

        # 3. Línea combinada inversa "CANT x PRECIO PRODUCTO [TOTAL]"
        qp_prod = _QTY_PRICE_THEN_PRODUCT_RE.match(line)
        if qp_prod:
            qty = _parse_receipt_decimal(qp_prod.group(1), is_quantity=True)
            unit_price = _parse_receipt_decimal(qp_prod.group(2), is_quantity=False)
            raw_name = qp_prod.group(3)
            trailing = _TRAILING_DECIMAL_PRICE_RE.match(raw_name)
            if trailing:
                raw_name = trailing.group(1)
            name = _clean_product_name(raw_name)
            if _is_valid_product_name(name) and qty is not None and unit_price is not None:
                flush_pending_candidate()
                pending_qty_price = None
                items.append(ReceiptItem(
                    product=name,
                    quantity=_clean_decimal(qty, max_decimals=4),
                    unit_price=_clean_decimal(unit_price, max_decimals=2),
                ))
                continue

        # 4. Línea candidata a producto (con o sin precio decimal al final)
        trailing = _TRAILING_DECIMAL_PRICE_RE.match(line)
        if trailing:
            raw_name, raw_price = trailing.group(1), trailing.group(2)
            # Ignorar líneas negativas (descuentos, devoluciones)
            if raw_price.startswith("-"):
                flush_pending_candidate()
                pending_qty_price = None
                continue
            name = _clean_product_name(raw_name)
            price = _parse_receipt_decimal(raw_price, is_quantity=False)
            if _is_valid_product_name(name) and price is not None:
                if pending_qty_price is not None:
                    qty, unit_price = pending_qty_price
                    pending_qty_price = None
                    items.append(ReceiptItem(product=name, quantity=qty, unit_price=unit_price))
                else:
                    flush_pending_candidate()
                    pending_candidate = (name, price)
                continue

        # Línea sin precio: solo se conserva como candidata si parece nombre de producto
        # (por si OCR perdió el total a la derecha en un ítem de 2 líneas).
        candidate_name = _clean_product_name(line)
        if _is_valid_product_name(candidate_name):
            if pending_qty_price is not None:
                qty, unit_price = pending_qty_price
                pending_qty_price = None
                items.append(ReceiptItem(product=candidate_name, quantity=qty, unit_price=unit_price))
            else:
                flush_pending_candidate()
                pending_candidate = (candidate_name, None)
        else:
            flush_pending_candidate()
            pending_qty_price = None

    flush_pending_candidate()
    return ParsedReceipt(items=items, receipt_date=receipt_date)


def _resolve_tesseract_cmd(tesseract_cmd: str = "") -> str:
    if tesseract_cmd:
        return tesseract_cmd
    env_cmd = os.getenv("TESSERACT_CMD", "").strip()
    if env_cmd:
        return env_cmd
    found = shutil.which("tesseract")
    if found:
        return found
    if os.path.exists("/usr/bin/tesseract"):
        return "/usr/bin/tesseract"
    return "tesseract"


def _resolve_tesseract_lang(pytesseract_mod, explicit_lang: str = "") -> str:
    global _DETECTED_LANG
    if explicit_lang:
        return explicit_lang
    env_lang = os.getenv("OCR_LANG", "").strip()
    if env_lang:
        return env_lang
    if _DETECTED_LANG is not None:
        return _DETECTED_LANG
    try:
        available = set(pytesseract_mod.get_languages(config=""))
    except Exception:  # noqa: BLE001
        available = set()
    if "spa" in available and "eng" in available:
        _DETECTED_LANG = "spa+eng"
    elif "spa" in available:
        _DETECTED_LANG = "spa"
    else:
        _DETECTED_LANG = "eng"
    return _DETECTED_LANG


def preprocess_receipt_image(image_bytes: bytes):
    """Preprocesa la foto con Pillow (orientación EXIF, escala de grises, contraste y nitidez)."""
    try:
        from PIL import Image, ImageFilter, ImageOps
    except ImportError as exc:
        raise OcrError("Falta instalar Pillow (pip install -r requirements.txt).") from exc
    try:
        image = Image.open(io.BytesIO(image_bytes))
        image = ImageOps.exif_transpose(image)
        image = image.convert("L")
    except Exception as exc:  # noqa: BLE001
        raise OcrError("No pude abrir la imagen recibida.") from exc

    width, height = image.size
    if 0 < width < 1200:
        scale = 1600 / width
        image = image.resize((int(width * scale), int(height * scale)), Image.Resampling.LANCZOS)
    elif width > 2400:
        scale = 2000 / width
        image = image.resize((int(width * scale), int(height * scale)), Image.Resampling.LANCZOS)

    image = ImageOps.autocontrast(image, cutoff=2)
    image = image.filter(ImageFilter.SHARPEN)
    return image


def extract_text_from_image(
    image_bytes: bytes,
    *,
    lang: str = "",
    tesseract_cmd: str = "",
) -> str:
    """Ejecuta Tesseract OCR localmente sobre los bytes de una foto de ticket."""
    try:
        import pytesseract
    except ImportError as exc:
        raise OcrError("Falta instalar pytesseract (pip install -r requirements.txt).") from exc

    pytesseract.pytesseract.tesseract_cmd = _resolve_tesseract_cmd(tesseract_cmd)
    image = preprocess_receipt_image(image_bytes)
    selected_lang = _resolve_tesseract_lang(pytesseract, explicit_lang=lang)
    try:
        return pytesseract.image_to_string(image, lang=selected_lang, config="--oem 3 --psm 6")
    except pytesseract.TesseractNotFoundError as exc:
        raise OcrError(
            "Tesseract OCR no está instalado en este sistema. "
            "Instalalo (ej. sudo apt install tesseract-ocr tesseract-ocr-spa) o configurá TESSERACT_CMD."
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise OcrError(f"Error al ejecutar Tesseract OCR ({type(exc).__name__}).") from exc
