"""
Pictures, PDFs, Excel/CSV/Word/text files from WhatsApp (a supplier's price list, a customer's order list) turned into plain
text lines, which then go down the same road as a typed message (dictionary first, then the AI parsers).

    LLM_PROVIDER=openai | anthropic   the model that reads pictures (see core/llm.py; deepseek cannot)
    DOC_MAX_BYTES=8388608             largest file accepted
    DOC_MAX_PAGES=5                   pages read from a PDF

A PDF that has a text layer is read as text, at no cost; a scanned one is read from the pictures inside
it. The file is never stored: it is downloaded into memory, read and dropped.
"""
import io
import logging
import os
import re

from core import llm

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_PAGES = 5
# A PDF with fewer characters than this has no usable text layer (a scan): its pictures are read instead.
MIN_TEXT_CHARS = 30
HINT_MAX_CHARS = 900
NOTHING = "NONE"

IMAGE_TYPES = ("image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif")
PDF_TYPE = "application/pdf"
SHEET_TYPES = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel.sheet.macroenabled.12",
    "application/vnd.ms-excel",  # also what some phones call a .csv
)
CSV_TYPES = ("text/csv", "text/comma-separated-values", "application/csv")
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEXT_TYPES = ("text/plain",)
# Spreadsheets and Word files are read as text, at no AI cost; these keep a huge file from flooding the parsers.
MAX_SHEETS = 3
MAX_ROWS = 300
MAX_TEXT_CHARS = 8000


class DocumentError(Exception):
    """The file could not be read (too big, not readable, the model is down)."""


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def max_bytes() -> int:
    return _int_env("DOC_MAX_BYTES", DEFAULT_MAX_BYTES)


def max_pages() -> int:
    return _int_env("DOC_MAX_PAGES", DEFAULT_MAX_PAGES)


def kind_of(content_type: str):
    """"image", "pdf", "sheet" (Excel), "csv", "docx", "text", or None for anything else (audio is voice.py's)."""
    base = (content_type or "").split(";")[0].strip().lower()
    if base in IMAGE_TYPES:
        return "image"
    if base == PDF_TYPE:
        return "pdf"
    if base in SHEET_TYPES:
        return "sheet"
    if base in CSV_TYPES:
        return "csv"
    if base == DOCX_TYPE:
        return "docx"
    if base in TEXT_TYPES:
        return "text"
    return None


def _hint(product_names) -> str:
    names, total = [], 0
    for name in product_names or []:
        total += len(name) + 2
        if total > HINT_MAX_CHARS:
            break
        names.append(name)
    return ("Product names in the catalog (use these spellings when the text matches): " + ", ".join(names) + "\n") if names else ""


def _prompt(purpose: str, hint: str) -> str:
    if purpose == "prices":
        task = (
            "This is a price list from a vegetable/fruit supplier in Israel (a photo, a screenshot or a scan). "
            "Write it out as plain text, one product per line, as: <product name> <price>. "
            "Keep the product names as written (Hebrew). Write the price exactly as printed, digits only, "
            "with a decimal point. If a product is marked as out of stock, write <product name> אזל. "
            "Skip headers, dates, phone numbers and anything that is not a product with a price."
        )
    else:
        task = (
            "This is a customer's order list for vegetables/fruit (a photo of a written list, a screenshot or a scan). "
            "Write it out as plain text, one item per line, as: <quantity> <unit if written> <product name>. "
            "Keep the product names as written (Hebrew). Skip everything that is not an item to order."
        )
    return (
        f"{task}\n{hint}Do not guess: if a digit or a word is unreadable, leave that line out. "
        f"Reply with the lines only, no commentary. If the picture holds no such list, reply with exactly {NOTHING}."
    )


def _unglue(text: str) -> str:
    """A PDF table's cells come out of the text layer stuck together ("עגבניה5.50"): put a space between letters and digits."""
    return re.sub(r"(?<=[א-ת])(?=\d)|(?<=\d)(?=[א-ת])", " ", text)


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    return str(value).strip()


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1255"):  # Israeli Excel saves a .csv as Windows-1255
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def _sheet_text(data: bytes) -> str:
    """Every row of the first sheets as one line, cells separated by spaces."""
    if not data.startswith(b"PK"):
        # Not an .xlsx: an old .xls cannot be read here, but a .csv saved under an Excel type can.
        text = _decode(data)
        if "\x00" in text:
            raise DocumentError("old .xls format is not supported")
        return _csv_text(data)
    from openpyxl import load_workbook

    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        lines = []
        for sheet in book.worksheets[:MAX_SHEETS]:
            for row in sheet.iter_rows(values_only=True):
                cells = [c for c in (_cell(v) for v in row) if c]
                if cells:
                    lines.append(" ".join(cells))
                if len(lines) >= MAX_ROWS:
                    break
        return "\n".join(lines)
    except Exception as exc:
        raise DocumentError(f"unreadable spreadsheet: {exc}") from exc


def _csv_text(data: bytes) -> str:
    import csv

    text = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    lines = []
    for row in csv.reader(io.StringIO(text), dialect):
        cells = [c.strip() for c in row if c.strip()]
        if cells:
            lines.append(" ".join(cells))
        if len(lines) >= MAX_ROWS:
            break
    return "\n".join(lines)


def _docx_text(data: bytes) -> str:
    import zipfile
    from xml.etree import ElementTree

    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
    except Exception as exc:
        raise DocumentError(f"unreadable Word file: {exc}") from exc
    lines = []
    for row in root.iter(f"{ns}tr"):  # a table row is one line, like a sheet's
        cells = ["".join(t.text or "" for t in cell.iter(f"{ns}t")).strip() for cell in row.iter(f"{ns}tc")]
        lines.append(" ".join(c for c in cells if c))
    in_table = {id(t) for row in root.iter(f"{ns}tr") for t in row.iter(f"{ns}t")}
    for para in root.iter(f"{ns}p"):
        ts = list(para.iter(f"{ns}t"))
        if ts and id(ts[0]) not in in_table:
            lines.append("".join(t.text or "" for t in ts).strip())
    return "\n".join(line for line in lines if line)


def _pdf_text_and_images(data: bytes):
    """(text from the PDF's text layer, the pictures inside its first pages)."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = reader.pages[: max_pages()]
        text = "\n".join((page.extract_text() or "") for page in pages).strip()
        images = []
        if len(text) < MIN_TEXT_CHARS:
            for page in pages:
                for image in page.images:
                    name = (image.name or "").lower()
                    ctype = "image/png" if name.endswith(".png") else "image/jpeg"
                    images.append((ctype, image.data))
        return text, images
    except Exception as exc:
        raise DocumentError(f"unreadable PDF: {exc}") from exc


def extract_text(data: bytes, content_type: str, purpose: str, product_names=None) -> str:
    """
    The text lines of a picture or PDF, or "" when it holds no list. `purpose` is "prices" (a supplier's
    price list) or "order" (a customer's list). Raises DocumentError when the file cannot be read.
    """
    kind = kind_of(content_type)
    if kind is None:
        raise DocumentError(f"not a readable file: {content_type!r}")
    if len(data) > max_bytes():
        raise DocumentError("file too large")

    if kind in ("sheet", "csv", "docx", "text"):
        reader = {"sheet": _sheet_text, "csv": _csv_text, "docx": _docx_text, "text": _decode}[kind]
        return _unglue(reader(data).strip())[:MAX_TEXT_CHARS]

    if kind == "pdf":
        text, images = _pdf_text_and_images(data)
        if len(text) >= MIN_TEXT_CHARS:
            return _unglue(text)
        if not images:
            raise DocumentError("PDF has no text and no pictures to read")
    else:
        images = [(content_type, data)]

    try:
        answer = llm.complete_vision(_prompt(purpose, _hint(product_names)), images[: max_pages()])
    except Exception as exc:
        raise DocumentError(str(exc)) from exc
    answer = (answer or "").strip()
    if not answer or answer.upper() == NOTHING or answer.upper().startswith(NOTHING + "\n"):
        return ""
    logger.info("Document read (%s, %s): %d chars", kind, purpose, len(answer))
    return answer
