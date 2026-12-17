"""
Pictures and PDFs on WhatsApp: a supplier's price list, a customer's order list. Read into text lines
(core/vision.py) and then handled like a typed message, with the same confirmation step:
  - a customer's file becomes the usual order offer (prices and אישור), with a line saying what was read;
  - a supplier's file shows what was read, with the previous price next to each new one, and nothing is
    written until the supplier answers אישור (see supplier_flow.preview_document_prices).

Same road as a voice message (voice.py): webhook -> accept_document_message (cheap checks, in the request)
-> Celery task -> process_document_message (download, read, then the handlers). Files stay in memory only.
"""
import logging
import os

from django.core.cache import cache
from django.http import HttpResponse

from core import vision

from . import validators
from .voice import closed_hours_text, customer_waiting_for_answer, download_media, supplier_waiting_for_answer

logger = logging.getLogger(__name__)

DOC_READ_TTL = 600
DEFAULT_PER_HOUR = 10

NOT_FOR_DOCUMENTS = "לשאלה הזו ענה בכפתור או בכתב. קבצים מתאימים להזמנות ולמחירונים."
COULD_NOT_READ = "לא הצלחתי לקרוא את הקובץ. אפשר לשלוח תמונה ברורה יותר, או לכתוב."
TRY_AGAIN = "לא הצלחתי לעבד את הקובץ כרגע. אפשר לכתוב, או לנסות שוב בעוד רגע."
NO_ORDER_IN_FILE = "לא זיהיתי הזמנה בקובץ. אפשר לשלוח תמונה ברורה יותר, או לכתוב את ההזמנה."
NO_PRICES_IN_FILE = "לא זיהיתי מחירים בקובץ. אפשר לשלוח תמונה ברורה יותר, או לכתוב את המחירים."


def _too_large_text() -> str:
    return f"הקובץ גדול מדי (עד {vision.max_bytes() // (1024 * 1024)}MB). אפשר לצלם שוב קטן יותר, או לכתוב."


def per_hour_limit() -> int:
    try:
        return int(os.environ.get("DOC_PER_HOUR", DEFAULT_PER_HOUR))
    except ValueError:
        return DEFAULT_PER_HOUR


def document_media(post):
    """(url, content_type, count) of the first readable file (picture, PDF, Excel, CSV, Word, text) Twilio attached, or None. count = how many there were."""
    try:
        total = int(post.get("NumMedia", "0") or 0)
    except ValueError:
        return None
    found = []
    for index in range(total):
        content_type = (post.get(f"MediaContentType{index}") or "").lower()
        url = post.get(f"MediaUrl{index}") or ""
        if url and vision.kind_of(content_type):
            found.append((url, content_type))
    return (*found[0], len(found)) if found else None


def doc_read_key(phone: str) -> str:
    return f"doc_read:{phone}"


def read_text_for(phone: str):
    """What was read from this customer's last file (kept a few minutes, for the order offer), or None."""
    return cache.get(doc_read_key(phone))


def forget_read_text(phone: str) -> None:
    cache.delete(doc_read_key(phone))


def _under_hourly_limit(phone: str) -> bool:
    key = f"doc_count:{phone}"
    cache.add(key, 0, timeout=3600)
    try:
        return cache.incr(key) <= per_hour_limit()
    except ValueError:
        return True


def accept_document_message(phone: str, supplier, media_url: str, content_type: str, count: int = 1) -> HttpResponse:
    """Called by the webhook for a message with a picture or PDF: cheap checks, then a worker does the reading."""
    from .user_flow import _resolve_profile

    profile = None if supplier else _resolve_profile(phone)
    if supplier is None and profile is None:
        validators.send_whatsapp_message(phone, "מספר הטלפון שלך לא רשום במערכת. פנה למנהל.")
        return HttpResponse(status=200)

    waiting = supplier_waiting_for_answer(phone) if supplier else customer_waiting_for_answer(phone)
    if waiting:
        validators.send_whatsapp_message(phone, NOT_FOR_DOCUMENTS)
        return HttpResponse(status=200)

    closed = closed_hours_text(supplier, profile)
    if closed:
        validators.send_whatsapp_message(phone, closed)
        return HttpResponse(status=200)

    if not _under_hourly_limit(phone):
        logger.warning("Document limit reached for %s", phone)
        validators.send_whatsapp_message(phone, "יותר מדי קבצים בשעה האחרונה. אפשר לכתוב.")
        return HttpResponse(status=200)

    if count > 1:
        validators.send_whatsapp_message(phone, "קיבלתי כמה קבצים. אני קורא רק את הראשון, את השאר אפשר לשלוח בהודעה נפרדת.")
    try:
        from apps.orders.tasks import process_document_message_task
        process_document_message_task.delay(phone, supplier.id if supplier else None, media_url, content_type)
    except Exception as exc:
        logger.error("Could not schedule document processing for %s: %s", phone, exc)
        validators.send_whatsapp_message(phone, TRY_AGAIN)
    return HttpResponse(status=200)


def process_document_message(phone: str, supplier_id, media_url: str, content_type: str) -> None:
    """Download, read, and hand the text to the supplier's price preview or the customer's order flow."""
    from apps.catalog.models import Product, Supplier

    try:
        data = download_media(media_url, limit=vision.max_bytes())
    except ValueError as exc:
        logger.warning("Document from %s refused: %s", phone, exc)
        validators.send_whatsapp_message(phone, _too_large_text() if "large" in str(exc) else COULD_NOT_READ)
        return
    except Exception as exc:
        logger.error("Could not download document from %s: %s", phone, exc)
        validators.send_whatsapp_message(phone, COULD_NOT_READ)
        return

    supplier = None
    if supplier_id is not None:
        supplier = Supplier.objects.filter(id=supplier_id).first()
        if supplier is None:
            return

    try:
        text = vision.extract_text(
            data, content_type, "prices" if supplier else "order",
            product_names=list(Product.objects.values_list("name", flat=True)),
        )
    except vision.DocumentError as exc:
        logger.error("Reading a document from %s failed: %s", phone, exc)
        validators.send_whatsapp_message(phone, _too_large_text() if "too large" in str(exc) else TRY_AGAIN)
        return
    if not text.strip():
        validators.send_whatsapp_message(phone, NO_PRICES_IN_FILE if supplier else NO_ORDER_IN_FILE)
        return

    # The seconds it took may have changed things: a question may have been asked, or the hour may have struck.
    waiting = supplier_waiting_for_answer(phone) if supplier else customer_waiting_for_answer(phone)
    if waiting:
        validators.send_whatsapp_message(phone, NOT_FOR_DOCUMENTS)
        return
    if supplier is None:
        from .user_flow import _resolve_profile
        closed = closed_hours_text(None, _resolve_profile(phone))
        if closed:
            validators.send_whatsapp_message(phone, closed)
            return
    elif closed_hours_text(supplier, None):
        validators.send_whatsapp_message(phone, closed_hours_text(supplier, None))
        return

    logger.info("Document from %s read: %d chars", phone, len(text))
    try:
        if supplier:
            from .supplier_flow import preview_document_prices
            preview_document_prices(phone, supplier, text)
        else:
            from .user_flow import _handle_order_text
            cache.set(doc_read_key(phone), text, timeout=DOC_READ_TTL)
            _handle_order_text(phone, text)
    except Exception:
        logger.exception("Unhandled error processing a document from %s", phone)
        try:
            validators.send_whatsapp_message(phone, TRY_AGAIN)
        except Exception:
            pass
