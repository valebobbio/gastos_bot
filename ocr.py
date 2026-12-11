"""OCR local con Tesseract + Pillow y parser de tickets de compra."""

import io
import math
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

_DETECTED_LANGS: dict[str, str] = {}

OCR_TIMEOUT_SECONDS = 25
MAX_UPSCALE_FACTOR = 2.5
MAX_IMAGE_DIMENSION = 4000
MAX_IMAGE_PIXELS_PROCESSED = 16_000_000

_DATE_DMY_RE = re.compile(r"\b(\d{1,2})[/\-](\d{1,2})[/\-](20\d{2}|19\d{2})\b")
_DATE_YMD_RE = re.compile(r"\b(20\d{2}|19\d{2})[/\-](\d{1,2})[/\-](\d{1,2})\b")
_DATE_DMY2_RE = re.compile(r"(?<!\d)(\d{1,2})[/\-](\d{1,2})[/\-](\d{2})(?!\d)")

_UNIT_PATTERN = r"(?:KG|KGS|KILO|GR|GRS|G|UN|UNI|UNID|U|UD|LT|LTS|L|ML|CC|PAQ|PZA|CJ)"
_PRICE_PATTERN = r"(?:\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
_QTY_PATTERN = r"\d+(?:[.,]\d{1,4})?"

# Línea del estilo: "0.066 KG x 679.00" o "1.000 UN x 150.00" o "2 x 50,00"
_QTY_PRICE_LINE_RE = re.compile(
    rf"^\s*({_QTY_PATTERN})\s*(?:({_UNIT_PATTERN})\.?)?\s*[xX×*]\s*\$?\s*({_PRICE_PATTERN})"
    rf"(?:\s+\$?\s*({_PRICE_PATTERN}))?\s*$",
    re.IGNORECASE,
)
# Línea combinada: "BIZCOCHOS KG 0.066 KG x 679.00 44.81"
_PRODUCT_THEN_QTY_PRICE_RE = re.compile(
    rf"^\s*(.+?)\s+({_QTY_PATTERN})\s*(?:({_UNIT_PATTERN})\.?)?\s*[xX×*]\s*(\$?)\s*({_PRICE_PATTERN})"
    rf"(?:\s+\$?\s*({_PRICE_PATTERN}))?\s*$",
    re.IGNORECASE,
)
# Línea combinada inversa: "2 x 150.00 YERBA CAMPOCLARO 300.00"
_QTY_PRICE_THEN_PRODUCT_RE = re.compile(
    rf"^\s*({_QTY_PATTERN})\s*(?:({_UNIT_PATTERN})\.?)?\s*[xX×*]\s*\$?\s*({_PRICE_PATTERN})\s+(.+?)\s*$",
    re.IGNORECASE,
)
# Precio decimal al final de la línea (ej. "BIZCOCHOS KG 44.81", "Desc. Ley 19210 $ -3.46", "PROMO -$ 50.00", "DESC 10.00-")
_TRAILING_DECIMAL_PRICE_RE = re.compile(
    r"^(.*?)\s+(?:(-\s*\$\s*|\$\s*-\s*|\$\s*|-(?=\d)))?"
    r"(\d{1,3}(?:[.,]\d{3})*[.,]\d{2}|\d+[.,]\d{2})(-)?\s*[A-Za-z*]?\s*$"
)
_LEADING_CODE_RE = re.compile(r"^\d{5,14}\s+")

# Marcadores de fin de lista de productos en tickets.
_TOTAL_STOP_PATTERN = (
    r"total(?:\s*(?::|\$|\d|$)|"
    r"\s+(?:a\s+pagar|general|neto|bruto|uyu|usd|ars|pesos|compra|ticket|factura|items|articulos)\b)"
)
_FOOTER_STOP_RE = re.compile(
    rf"^(?:sub[\s-]*total\b|{_TOTAL_STOP_PATTERN}|pago\s+total\b|importe\s+total\b|a\s+pagar\b|"
    r"tarjeta\b|visa\b|master(?:card)?\b|maestro\b|debito\b|credito\b|"
    r"efectivo\b|cambio\b|vuelto\b|redondeo\b|desc\.?\s*ley\b|"
    r"aplica\s+devolucion\b|adenda\b|cajera?\b|gracias\b)"
)

# Líneas que nunca son productos aunque aparezcan antes de los ítems.
_NON_PRODUCT_RE = re.compile(
    r"(?:^|\b)(?:supermercados?|disco\s+del\s+uruguay|devoto|geant|tienda\s+inglesa|"
    r"r\.?u\.?t\.?|telefonos?|tel\.?|montevideo|uruguay|sucursal|"
    r"e-?ticket|consumo\s+final|contado|moneda|uyu|usd|ars|"
    r"sub[\s-]*total|pago\s+total|tarjeta|visa|mastercard|maestro|cambio|vuelto|redondeo|"
    r"desc\.?\s*ley|descuento|bonif(?:icacion)?|"
    r"devolucion|iva|factura|adenda|puntaje|saldo|cajera|comprobante|cfe|gracias)\b"
    rf"|^disco(?:\s+s\.?a\.?|\s+local\b|\s+sucursal\b|\s*$)"
    rf"|^caja(?:\s*:|\s*#|\s*\d|\s*$)"
    rf"|^{_TOTAL_STOP_PATTERN}"
    r"|^(?:tata|pago|local|fecha|hora|trans)\b"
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
    elif "," in cleaned or "." in cleaned:
        sep = "," if "," in cleaned else "."
        parts = cleaned.split(sep)
        is_thousands_group = (
            len(parts) >= 2
            and 1 <= len(parts[0]) <= 3
            and not parts[0].startswith("0")
            and all(len(part) == 3 for part in parts[1:])
        )
        if is_thousands_group and (not is_quantity or len(parts) > 2):
            normalized = cleaned.replace(sep, "")
        elif len(parts) == 2:
            normalized = cleaned.replace(",", ".")
        else:
            return None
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


def _parse_receipt_price(raw: str) -> Decimal | None:
    value = _parse_receipt_decimal(raw, is_quantity=False)
    if value is None:
        return None
    cleaned = _clean_decimal(value, max_decimals=2)
    return cleaned if cleaned > 0 else None


def _parse_receipt_qty(raw: str) -> Decimal | None:
    value = _parse_receipt_decimal(raw, is_quantity=True)
    if value is None:
        return None
    cleaned = _clean_decimal(value, max_decimals=4)
    return cleaned if cleaned > 0 else None


def _amounts_match(expected: Decimal, actual: Decimal) -> bool:
    tolerance = max(Decimal("0.05"), actual * Decimal("0.02"))
    return abs(expected - actual) <= tolerance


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
    text = re.sub(r"[|;\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -|*.;:/")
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
    return not (
        _DATE_DMY_RE.search(name)
        or _DATE_YMD_RE.search(name)
        or _DATE_DMY2_RE.search(name)
    )


def extract_receipt_date(text: str) -> date | None:
    """Busca la primera fecha válida (prioriza 4 dígitos; cae a DD/MM/AA como respaldo)."""
    four_digit: list[tuple[int, date]] = []
    for match in _DATE_DMY_RE.finditer(text):
        day, month, year = map(int, match.groups())
        try:
            four_digit.append((match.start(), date(year, month, day)))
        except ValueError:
            continue
    for match in _DATE_YMD_RE.finditer(text):
        year, month, day = map(int, match.groups())
        try:
            four_digit.append((match.start(), date(year, month, day)))
        except ValueError:
            continue
    if four_digit:
        four_digit.sort(key=lambda item: item[0])
        return four_digit[0][1]

    two_digit: list[tuple[int, date]] = []
    for match in _DATE_DMY2_RE.finditer(text):
        day, month, short_year = map(int, match.groups())
        try:
            two_digit.append((match.start(), date(2000 + short_year, month, day)))
        except ValueError:
            continue
    if not two_digit:
        return None
    two_digit.sort(key=lambda item: item[0])
    return two_digit[0][1]


def _extract_trailing_price(line: str) -> tuple[str, Decimal | None, bool] | None:
    """Si la línea termina en precio decimal, devuelve (raw_name, precio_o_None, es_negativo)."""
    match = _TRAILING_DECIMAL_PRICE_RE.match(line)
    if not match:
        return None
    raw_name, prefix, raw_price, trailing_minus = match.groups()
    is_negative = bool(trailing_minus) or (prefix is not None and "-" in prefix)
    if is_negative:
        return raw_name, None, True
    return raw_name, _parse_receipt_price(raw_price), False


def _peek_next_product_line(lines: list[str], next_index: int) -> tuple[bool, Decimal | None]:
    """Inspecciona la línea siguiente: (parece_producto_valido, precio_si_tiene)."""
    if next_index >= len(lines):
        return False, None
    next_line = lines[next_index]
    if _FOOTER_STOP_RE.match(_normalize_ascii(next_line)):
        return False, None
    if _QTY_PRICE_LINE_RE.match(next_line):
        return False, None
    trailing = _extract_trailing_price(next_line)
    if trailing is not None:
        raw_name, price, is_negative = trailing
        if is_negative or price is None:
            return False, None
        name = _clean_product_name(raw_name)
        return (_is_valid_product_name(name), price) if _is_valid_product_name(name) else (False, None)
    candidate_name = _clean_product_name(next_line)
    return (_is_valid_product_name(candidate_name), None)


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

    for idx, line in enumerate(lines):
        norm_line = _normalize_ascii(line)
        if _FOOTER_STOP_RE.match(norm_line):
            if items or pending_candidate is not None:
                flush_pending_candidate()
                break
            continue

        # 1. Línea pura "CANT [UNIDAD] x PRECIO [TOTAL]" (formato Grupo Disco / Devoto / Géant)
        qp_match = _QTY_PRICE_LINE_RE.match(line)
        if qp_match:
            qty = _parse_receipt_qty(qp_match.group(1))
            unit_price = _parse_receipt_price(qp_match.group(3))
            raw_total = qp_match.group(4)
            total_ok = True
            if raw_total is not None and qty is not None and unit_price is not None:
                parsed_total = _parse_receipt_price(raw_total)
                total_ok = parsed_total is not None and _amounts_match(qty * unit_price, parsed_total)
            if qty is not None and unit_price is not None and total_ok:
                expected_total = qty * unit_price
                next_is_product, next_price = _peek_next_product_line(lines, idx + 1)
                next_next_is_qp = idx + 2 < len(lines) and bool(_QTY_PRICE_LINE_RE.match(lines[idx + 2]))
                if pending_candidate is not None:
                    cand_name, cand_price = pending_candidate
                    if cand_price is not None:
                        if _amounts_match(expected_total, cand_price):
                            pending_candidate = None
                            items.append(ReceiptItem(product=cand_name, quantity=qty, unit_price=unit_price))
                        elif (
                            (next_price is not None and _amounts_match(expected_total, next_price))
                            or (next_is_product and next_price is None and not next_next_is_qp)
                        ):
                            flush_pending_candidate()
                            pending_qty_price = (qty, unit_price)
                        else:
                            pending_candidate = None
                            items.append(ReceiptItem(product=cand_name, quantity=qty, unit_price=unit_price))
                    elif next_price is not None and _amounts_match(expected_total, next_price):
                        # La línea anterior sin precio era un encabezado/dirección, no un producto.
                        pending_candidate = None
                        pending_qty_price = (qty, unit_price)
                    else:
                        pending_candidate = None
                        items.append(ReceiptItem(product=cand_name, quantity=qty, unit_price=unit_price))
                else:
                    pending_qty_price = (qty, unit_price)
            continue

        # 2. Línea combinada "PRODUCTO CANT x PRECIO [TOTAL]"
        prod_qp = _PRODUCT_THEN_QTY_PRICE_RE.match(line)
        if prod_qp:
            raw_name, raw_qty, unit, currency, raw_unit_price, raw_total = prod_qp.groups()
            name = _clean_product_name(raw_name)
            qty = _parse_receipt_qty(raw_qty)
            unit_price = _parse_receipt_price(raw_unit_price)
            if _is_valid_product_name(name) and qty is not None and unit_price is not None:
                accept = False
                if raw_total is not None:
                    parsed_total = _parse_receipt_price(raw_total)
                    accept = parsed_total is not None and _amounts_match(qty * unit_price, parsed_total)
                else:
                    next_is_qp = idx + 1 < len(lines) and bool(_QTY_PRICE_LINE_RE.match(lines[idx + 1]))
                    has_price_clue = (
                        bool(unit)
                        or bool(currency)
                        or "." in raw_unit_price
                        or "," in raw_unit_price
                        or "." in raw_qty
                        or "," in raw_qty
                    )
                    accept = has_price_clue and not next_is_qp
                if accept:
                    flush_pending_candidate()
                    pending_qty_price = None
                    items.append(ReceiptItem(product=name, quantity=qty, unit_price=unit_price))
                    continue

        # 3. Línea combinada inversa "CANT x PRECIO PRODUCTO [TOTAL]"
        qp_prod = _QTY_PRICE_THEN_PRODUCT_RE.match(line)
        if qp_prod:
            qty = _parse_receipt_qty(qp_prod.group(1))
            unit_price = _parse_receipt_price(qp_prod.group(3))
            raw_name = qp_prod.group(4)
            trailing = _extract_trailing_price(raw_name)
            total_ok = True
            if trailing is not None:
                stripped_name, trailing_price, is_negative = trailing
                if is_negative:
                    total_ok = False
                elif trailing_price is not None and qty is not None and unit_price is not None:
                    if _amounts_match(qty * unit_price, trailing_price):
                        raw_name = stripped_name
                    else:
                        total_ok = False
            name = _clean_product_name(raw_name)
            if total_ok and _is_valid_product_name(name) and qty is not None and unit_price is not None:
                flush_pending_candidate()
                pending_qty_price = None
                items.append(ReceiptItem(product=name, quantity=qty, unit_price=unit_price))
                continue

        # 4. Línea candidata a producto (con o sin precio decimal al final)
        trailing = _extract_trailing_price(line)
        if trailing is not None:
            raw_name, price, is_negative = trailing
            # Ignorar líneas negativas (descuentos, devoluciones)
            if is_negative:
                flush_pending_candidate()
                pending_qty_price = None
                continue
            name = _clean_product_name(raw_name)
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


def _resolve_tesseract_lang(pytesseract_mod, explicit_lang: str = "", *, cmd_key: str = "") -> str:
    if explicit_lang:
        return explicit_lang
    env_lang = os.getenv("OCR_LANG", "").strip()
    if env_lang:
        return env_lang
    cached = _DETECTED_LANGS.get(cmd_key)
    if cached is not None:
        return cached
    try:
        available = set(pytesseract_mod.get_languages(config=""))
    except Exception:  # noqa: BLE001
        # No cachear el fallback si get_languages() falló transitoriamente.
        return "eng"
    if "spa" in available and "eng" in available:
        detected = "spa+eng"
    elif "spa" in available:
        detected = "spa"
    else:
        detected = "eng"
    _DETECTED_LANGS[cmd_key] = detected
    return detected


def preprocess_receipt_image(image_bytes: bytes):
    """Preprocesa la foto con Pillow (orientación EXIF, transparencia, escala segura, contraste y nitidez)."""
    try:
        from PIL import Image, ImageFilter, ImageOps
    except ImportError as exc:
        raise OcrError("Falta instalar Pillow (pip install -r requirements.txt).") from exc
    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            image = ImageOps.exif_transpose(opened)
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background.convert("L")
            else:
                image = image.convert("L")
    except Exception as exc:
        raise OcrError("No pude abrir la imagen recibida.") from exc

    width, height = image.size
    if width <= 0 or height <= 0:
        raise OcrError("La imagen recibida no tiene dimensiones válidas.")

    scale = 1.0
    if width < 1200:
        scale = min(MAX_UPSCALE_FACTOR, 1600 / width)
    elif width > 2400:
        scale = 2000 / width

    max_dim = max(width * scale, height * scale)
    if max_dim > MAX_IMAGE_DIMENSION:
        scale *= MAX_IMAGE_DIMENSION / max_dim
    total_pixels = (width * scale) * (height * scale)
    if total_pixels > MAX_IMAGE_PIXELS_PROCESSED:
        scale *= math.sqrt(MAX_IMAGE_PIXELS_PROCESSED / total_pixels)

    new_width = max(1, round(width * scale))
    new_height = max(1, round(height * scale))
    if (new_width, new_height) != (width, height):
        image = image.resize((new_width, new_height), Image.Resampling.LANCZOS)

    image = ImageOps.autocontrast(image, cutoff=2)
    image = image.filter(ImageFilter.SHARPEN)
    return image


def extract_text_from_image(
    image_bytes: bytes,
    *,
    lang: str = "",
    tesseract_cmd: str = "",
    timeout: int = OCR_TIMEOUT_SECONDS,
) -> str:
    """Ejecuta Tesseract OCR localmente sobre los bytes de una foto de ticket."""
    try:
        import pytesseract
    except ImportError as exc:
        raise OcrError("Falta instalar pytesseract (pip install -r requirements.txt).") from exc

    resolved_cmd = _resolve_tesseract_cmd(tesseract_cmd)
    pytesseract.pytesseract.tesseract_cmd = resolved_cmd
    image = preprocess_receipt_image(image_bytes)
    try:
        selected_lang = _resolve_tesseract_lang(pytesseract, explicit_lang=lang, cmd_key=resolved_cmd)
        return pytesseract.image_to_string(
            image,
            lang=selected_lang,
            config="--oem 3 --psm 6",
            timeout=timeout,
        )
    except pytesseract.TesseractNotFoundError as exc:
        raise OcrError(
            "Tesseract OCR no está instalado en este sistema. "
            "Instalalo (ej. sudo apt install tesseract-ocr tesseract-ocr-spa) o configurá TESSERACT_CMD."
        ) from exc
    except RuntimeError as exc:
        if "timeout" in str(exc).lower():
            raise OcrError("El OCR tardó demasiado en procesar la imagen. Probá con una foto más liviana o nítida.") from exc
        raise OcrError(f"Error al ejecutar Tesseract OCR ({type(exc).__name__}).") from exc
    except Exception as exc:
        raise OcrError(f"Error al ejecutar Tesseract OCR ({type(exc).__name__}).") from exc
    finally:
        close_fn = getattr(image, "close", None)
        if callable(close_fn):
            close_fn()
