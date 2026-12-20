import logging

from django.core.cache import cache as _cache
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt

from .cache import (
    CUTOFF_TTL,
    DecimalEncoder,
    DELIVERY_TTL,
    FALLBACK_TTL,
    SESSION_TTL,
    SUPPLIER_SESSION_TTL,
    _clear_delivery_state,
    _clear_fallback_state,
    _get_delivery_state,
    _get_fallback_state,
    _save_delivery_state,
    _save_fallback_state,
    save_pending_order,
    save_supplier_pending_order,
)
from .delivery_flow import _handle_delivery_flow
from .fallback_flow import (
    _auto_transfer_remaining,
    _execute_fallback_redirect,
    _handle_fallback_approval,
    _handle_missing_items,
    _recalculate_order_total,
    _remove_missing_items,
)
from .supplier_flow import (
    MISSING_KEYWORDS,
    _handle_supplier_button,
    _handle_supplier_flow,
    _handle_supplier_flow_inner,
    _handle_supplier_price_update,
    _parse_delivery_eta,
    _parse_supplier_cutoff,
    _parse_supplier_reply,
    notify_supplier_of_items,
    notify_suppliers_for_batch,
    notify_suppliers_for_order,
    send_order_to_supplier,
)
from .user_flow import (
    _build_and_send_confirmed_order,
    _format_minimum_warning,
    _format_scenario,
    _handle_new_order,
    _handle_order_modification,
    _handle_user_flow,
    notify_customer_of_additions,
    notify_customer_of_checkout,
)
from .validators import _normalize_phone, _validate_twilio_signature, send_whatsapp_message
from .documents import accept_document_message, document_media
from .voice import accept_voice_message, forget_transcript, voice_media

logger = logging.getLogger(__name__)

SUPPLIER_BUTTON_IDS = {"אישור": "confirm", "חסר": "missing", "ביטול": "cancel", "יצא למשלוח": "shipped"}
PRICE_BUTTON_WORDS = {"prices_confirm": "אישור", "prices_change": "שינוי"}
CUSTOMER_BUTTON_WORDS = {"yes": "כן", "no": "לא", "confirm": "אישור", "cancel": "ביטול", "send": "שלח", "received": "קיבלתי", "cancel_order": "בטל את ההזמנה", "order_change": "שינוי"}


@csrf_exempt
def whatsapp_webhook(request):
    if request.method != "POST":
        return HttpResponse(status=405)

    if not _validate_twilio_signature(request):
        logger.warning("Rejected request with invalid Twilio signature")
        return HttpResponse(status=403)

    message_sid = request.POST.get("MessageSid", "")
    if message_sid:
        dedup_key = f"twilio_msg:{message_sid}"
        if not _cache.add(dedup_key, 1, timeout=3600):
            return HttpResponse(status=200)

    body = request.POST.get("Body", "").strip()
    from_raw = request.POST.get("From", "")
    phone = _normalize_phone(from_raw.replace("whatsapp:", ""))

    try:
        from apps.catalog.models import Supplier
        supplier = Supplier.objects.filter(whatsapp_number=phone).first()

        # A voice message: only for orders and price updates, transcribed by a worker (see voice.py).
        voice = voice_media(request.POST)
        if voice:
            return accept_voice_message(phone, supplier, *voice)

        # The admin answering a supplier's new-product request ("אישור 7" / "דחה 7").
        from apps.catalog.product_requests import handle_admin_reply, is_admin_phone
        if is_admin_phone(phone):
            admin_answer = handle_admin_reply(body)
            if admin_answer:
                from . import validators
                validators.send_whatsapp_message(phone, admin_answer)
                return HttpResponse(status=200)

        # A picture or PDF: a price list or an order list, read by a worker (see documents.py).
        document = document_media(request.POST)
        if document:
            return accept_document_message(phone, supplier, *document)

        if supplier:
            payload = request.POST.get("ButtonPayload", "")
            button_text = request.POST.get("ButtonText", "")
            if payload or button_text:
                logger.info(
                    "Supplier %s tapped a button: payload=%r text=%r body=%r", supplier.id, payload, button_text, body,
                )
                # The payload is the button's id; if Twilio doesn't send it, the button's title is as good.
                payload = payload or SUPPLIER_BUTTON_IDS.get(button_text or body, "")
            if payload in PRICE_BUTTON_WORDS:  # the price list preview: the same as typing the word
                return _handle_supplier_flow(phone, supplier, PRICE_BUTTON_WORDS[payload])
            if payload:
                return _handle_supplier_button(phone, supplier, payload, body)
            return _handle_supplier_flow(phone, supplier, body)

        # A customer's tap on a button: the same as typing its word.
        body = CUSTOMER_BUTTON_WORDS.get(request.POST.get("ButtonPayload", ""), body)
        forget_transcript(phone)  # a typed message: an earlier "what I heard" no longer applies
        return _handle_user_flow(phone, body)
    except Exception:
        # An unhandled exception here (most often the outbound Twilio send
        # itself failing — rate limit, transient network error) used to
        # surface as a bare 500 with *no* log line at all: everything up to
        # send_whatsapp_message's own logger.info happens fine, so nothing
        # printed made it look like the request vanished before reaching
        # Django at all, sending a debugging session down the wrong path.
        # Log the full traceback and still return 200: Twilio treats a
        # non-2xx as delivery failure and retries, which would only repeat
        # whatever just failed rather than surface it once, clearly.
        logger.exception(
            "Unhandled error processing WhatsApp message from %s: %r", phone, body
        )
        return HttpResponse(status=200)
