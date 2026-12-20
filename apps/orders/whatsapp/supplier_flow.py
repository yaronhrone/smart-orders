import json
import logging
import re
from collections import defaultdict
from datetime import time as dtime, timedelta
from decimal import Decimal, InvalidOperation

from django.core.cache import cache
from django.http import HttpResponse
from django.utils import timezone

from apps.catalog.product_matcher import MISSING_KEYWORDS, resolve_alias
from .cache import (
    clear_eta_request, get_eta_request, save_supplier_pending_order, CUTOFF_TTL,
)
from .fallback_flow import _handle_missing_items, _recalculate_order_total
from . import validators

logger = logging.getLogger(__name__)


# Tells a supplier whose order is approved that it can report the shipment; a button replaces it.
SHIPPED_HINT = '\n📦 כשההזמנה יוצאת אליכם לדרך, אפשר לשלוח "יצא למשלוח" ונעדכן את הלקוח.'

SUPPLIER_REPLY_INSTRUCTIONS = (
    "\nענה:\n• *אישור* — לאישור הכל\n• *חסר [שם מוצר]* — אם פריט לא זמין\n• *ביטול* — לביטול ההזמנה"
)


GRACE_SEND_LINE = "• *שלח* — לשלוח כמו שזה; הספק יאשר או יסרב"
GRACE_CANCEL_LINE = "• *ביטול* — לוותר על הפריטים האלה"
GRACE_PROMPT = GRACE_SEND_LINE + "\n" + GRACE_CANCEL_LINE + "\n"


def _company_details(order):
    profile = getattr(order.user, "profile", None)
    if not profile:
        return "", "", ""
    return profile.company_name, profile.company_address, profile.company_phone


def _save_pending_for_order(order) -> None:
    """
    Register everything in `order` the supplier hasn't confirmed yet as
    pending — not just the items in the latest message. An order can gain
    items after the first message (a redirect, a customer addition); if the
    pending state only held the newest ones, the supplier's "אישור" would
    leave the earlier ones unconfirmed forever and the order stuck on SENT.
    """
    from apps.orders.models import SupplierConfirmation

    confirmed_ids = set(
        SupplierConfirmation.objects
        .filter(order_request_product__order_request=order)
        .values_list("order_request_product_id", flat=True)
    )
    save_supplier_pending_order(
        supplier_phone=order.supplier.whatsapp_number,
        order_request_id=order.id,
        products=[
            {
                "orp_id": item.id,
                "product_name": item.product.name,
                "quantity": str(item.quantity),
                "unit": item.product.get_unit_display(),
            }
            for item in order.products.select_related("product").all()
            if item.id not in confirmed_ids
        ],
    )


def notify_suppliers_for_order(order) -> None:
    """Send the order to its supplier, save pending state, and mark it SENT.

    One order = one supplier (a checkout with several suppliers is several
    orders in one OrderBatch — see notify_suppliers_for_batch).
    """
    from apps.orders.models import OrderRequest
    from apps.orders.tasks import send_supplier_order_notification_task

    send_supplier_order_notification_task.delay(order.supplier.whatsapp_number, _order_message(order))

    _save_pending_for_order(order)
    order.transition_to(OrderRequest.Status.SENT)


def order_breakdown(order) -> str:
    """
    The order as priced, for the supplier: every line with its unit price and the total, so it
    can check the figures against its own price list and see at a glance whether it still meets
    its minimum (it may then approve a small shortfall).
    """
    items = list(order.products.select_related("product").all())
    lines = ["\n💰 פירוט ההזמנה:"]
    total = Decimal(0)
    for item in items:
        line_total = item.quantity * item.unit_price
        total += line_total
        lines.append(
            f"• {item.product.name} {fmt_qty(item.quantity)} {item.product.get_unit_display()} "
            f"× {item.unit_price:.2f}₪ = {line_total:.2f}₪"
        )
    lines.append(f'סה"כ: {total:.2f}₪')
    minimum = order.supplier.minimum_order
    if minimum and total < minimum:
        lines.append(f"⚠️ מתחת להזמנת המינימום שלך ({minimum:.2f}₪). אפשר לאשר בכל זאת.")
    return "\n".join(lines)


def _order_message(order) -> str:
    company_name, company_address, company_phone = _company_details(order)

    lines = [f"שלום, *{company_name}* מבקש להזמין (הזמנה #{order.id}):"]
    for item in order.products.select_related("product").all():
        lines.append(f"- {item.product.name} x{item.quantity} {item.product.get_unit_display()}")
    lines.append(order_breakdown(order))
    if company_address:
        lines.append(f"\n📍 *כתובת למשלוח:* {company_address}")
    if company_phone:
        lines.append(f"📞 {company_phone}")
    lines.append(SUPPLIER_REPLY_INSTRUCTIONS)
    return "\n".join(lines)


def deliver_orders_now(orders) -> list:
    """
    Send each order to its supplier right now, in this request, instead of queueing it
    (the site must only say "sent" once WhatsApp accepted the message). An order whose
    message could not be sent is cancelled, so the customer can place it again without a
    ghost order in the way. Returns [{"order_id", "supplier_name", "error"}] for the failures.
    """
    from apps.orders.models import OrderRequest

    failures = []
    for order in orders:
        try:
            validators.send_with_buttons(
                order.supplier.whatsapp_number, _order_message(order), "actions",
                strip=(SUPPLIER_REPLY_INSTRUCTIONS,),
            )
            _save_pending_for_order(order)
            order.transition_to(OrderRequest.Status.SENT)
        except Exception as exc:
            logger.error("Order %s could not be sent to %s: %s", order.id, order.supplier.name, exc)
            failures.append({"order_id": order.id, "supplier_name": order.supplier.name, "error": str(exc)})
            try:
                order.transition_to(OrderRequest.Status.CANCELLED)
            except ValueError:
                pass
    return failures


def notify_suppliers_for_batch(orders) -> None:
    for order in orders:
        notify_suppliers_for_order(order)


def _earlier_orders(order):
    """The same supplier's other live orders in this checkout (e.g. one it already approved)."""
    from apps.orders.models import OrderRequest

    return list(
        order.batch.orders
        .filter(supplier=order.supplier).exclude(id=order.id)
        .exclude(status=OrderRequest.Status.CANCELLED).order_by("id")
    )


def followup_header(order, company):
    """
    Opening line when a NEW order is opened for a supplier who already has an
    earlier order in this checkout: it is an addition to that one, not a
    brand-new order (an approved order isn't re-opened, so the extra goes in
    its own order number). None when there is no earlier order.
    """
    from apps.orders.models import OrderRequest

    earlier = _earlier_orders(order)
    if not earlier:
        return None
    ids = ", ".join(f"#{o.id}" for o in earlier)
    approved = all(o.status in (OrderRequest.Status.APPROVED, OrderRequest.Status.SHIPPED) for o in earlier)
    already = " שכבר אישרת" if approved else ""
    return f"📝 *{company}* מבקש להוסיף להזמנה {ids}{already}. התוספת, הזמנה נפרדת #{order.id}:"


def fmt_qty(value) -> str:
    """20.00 -> "20", 2.50 -> "2.5": quantities as the customer and supplier would write them."""
    d = Decimal(str(value))
    return str(d.quantize(Decimal(1))) if d == d.to_integral_value() else format(d.normalize(), "f")


def supplier_total_note(order, product, added) -> str:
    """What the supplier has of `product` across this whole checkout, as " (בסך הכול N unit)", when that is more than the `added` amount in the message."""
    from django.db.models import Sum
    from apps.orders.models import OrderRequest, OrderRequestProduct

    total = (
        OrderRequestProduct.objects
        .filter(order_request__batch=order.batch, order_request__supplier=order.supplier, product=product)
        .exclude(order_request__status=OrderRequest.Status.CANCELLED)
        .aggregate(total=Sum("quantity"))["total"]
    )
    if total is None or total == added:
        return ""
    return f" (בסך הכול {fmt_qty(total)} {product.get_unit_display()})"


def reopened_header(order, company) -> str:
    return f"📝 *{company}* מבקש להוסיף להזמנה #{order.id} שכבר אישרת:"


def notify_supplier_of_items(order, items, *, created: bool, reopened: bool = False, note: str = "") -> None:
    """
    Tell `order`'s supplier about items that just landed in it (a reroute, a
    redirect, a customer addition) and re-register the order's pending state.
    `created` — the order itself is new (first message to this supplier for
    it) vs. items added to an order they already have open. `reopened` — the
    order was already approved and goes back to waiting for their confirmation
    of the new total. `note` — an extra
    line for the supplier (e.g. sent below their minimum at the customer's
    request).
    """
    company, address, company_phone = _company_details(order)
    if reopened:
        msg_lines = [reopened_header(order, company)]
    elif created:
        msg_lines = [followup_header(order, company) or f"שלום, *{company}* מבקש להזמין (הזמנה #{order.id}):"]
    else:
        msg_lines = [f"שלום, *{company}* מבקש להוסיף להזמנה #{order.id}:"]
    for item in items:
        msg_lines.append(
            f"- {item.product.name} x{fmt_qty(item.quantity)} {item.product.get_unit_display()}"
            f"{supplier_total_note(order, item.product, item.quantity)}"
        )
    msg_lines.append(order_breakdown(order))
    if note:
        msg_lines.append(f"\n{note}")
    if address:
        msg_lines.append(f"\n📍 *כתובת למשלוח:* {address}")
    if company_phone:
        msg_lines.append(f"📞 {company_phone}")
    msg_lines.append(SUPPLIER_REPLY_INSTRUCTIONS)
    validators.send_with_buttons(
        order.supplier.whatsapp_number, "\n".join(msg_lines), "actions", strip=(SUPPLIER_REPLY_INSTRUCTIONS,),
    )
    _save_pending_for_order(order)


# Customer replies to a held reroute (see process_reroute's grace branch).
GRACE_SEND_WORDS = ["שלח", "שלח בכל זאת", "תשלח", "send"]
GRACE_CANCEL_WORDS = ["ביטול", "בטל", "לבטל", "cancel"]


def _move_and_notify(assignments: list, minimum_problems: list = ()) -> list:
    """
    Move each item into its new supplier's order in the same batch (an open
    sibling, or a new order) and notify each of those suppliers once.
    `minimum_problems` — suppliers this is being sent to below their
    minimum (customer said "שלח"); they're told so in their message.
    Returns [{"order", "items"}] per touched order, for the customer message.
    """
    from apps.orders.services import move_item, refresh_order_after_changes

    short_by_supplier = {p["supplier_id"]: p for p in minimum_problems}
    touched = {}
    for a in assignments:
        target, item, created, reopened = move_item(a["orp"], a["supplier"], a["unit_price"])
        entry = touched.setdefault(
            target.id, {"order": target, "items_by_id": {}, "created": created, "reopened": reopened},
        )
        entry["items_by_id"][item.id] = item  # keyed by id: a later merge into the same
        # line (two assignments landing on the same product+supplier) must
        # replace, not duplicate, the earlier reference — item always
        # carries the up-to-date cumulative quantity.

    for entry in touched.values():
        entry["items"] = list(entry["items_by_id"].values())
        refresh_order_after_changes(entry["order"].id)
        short = short_by_supplier.get(entry["order"].supplier_id)
        note = (
            f"⚠️ שים לב: ההזמנה מתחת להזמנת המינימום שלך "
            f"({short['current_total']:.2f}₪ מתוך {short['minimum_required']:.2f}₪) — "
            "הלקוח ביקש לשלוח בכל זאת. אפשר לאשר, או לענות *ביטול*."
        ) if short else ""
        notify_supplier_of_items(
            entry["order"], entry["items"], created=entry["created"], reopened=entry.get("reopened", False), note=note,
        )
    return list(touched.values())


def _describe_moved(entries: list) -> list:
    lines = []
    for entry in entries:
        order = entry["order"]
        lines.append(f"*{order.supplier.name}* (הזמנה #{order.id}):")
        for item in entry["items"]:
            lines.append(f"  • {item.product.name} x{item.quantity} — {item.unit_price}₪")
    return lines


def _cancel_source(order_request_id: int) -> None:
    from apps.orders.models import OrderRequest
    from apps.orders.services import refresh_order_after_changes

    source = refresh_order_after_changes(order_request_id)
    if source and source.status not in (OrderRequest.Status.CANCELLED, OrderRequest.Status.DELIVERED):
        source.transition_to(OrderRequest.Status.CANCELLED)


def _maybe_send_batch_approved_summary(order_request_id: int, customer_phone: str | None) -> None:
    """
    `order_request_id` just got APPROVED. If it was the last order in its
    checkout still waiting on a supplier, the customer gets one consolidated
    "your whole order is confirmed" summary — across every supplier, on top
    of the per-supplier "✅ X אישר" message they already got for each one.
    Requested explicitly for the case where a cancellation/reroute left part
    of a checkout stuck below minimum: once that's resolved and every
    supplier involved has cleared it, the customer should hear that the
    WHOLE thing finally went through, not just piece by piece.

    Fires at most once per checkout: only called when THIS confirmation is
    what just moved order_request_id out of PENDING/SENT, and only sends
    anything if no sibling order is still PENDING/SENT at that moment — an
    order that was already APPROVED earlier can't retrigger this later.
    """
    if not customer_phone:
        return
    from apps.orders.models import OrderRequest

    order = OrderRequest.objects.select_related("batch").get(id=order_request_id)
    live = list(
        order.batch.orders
        .exclude(status=OrderRequest.Status.CANCELLED)
        .select_related("supplier")
    )
    if len(live) < 2:
        return  # single-supplier checkout — the per-supplier message already said it all
    if any(o.status in (OrderRequest.Status.PENDING, OrderRequest.Status.SENT) for o in live):
        return  # someone else in this checkout hasn't confirmed yet

    total = sum((o.total_price for o in live), Decimal(0))
    lines = ["🎉 כל ההזמנה שלך אושרה על ידי כל הספקים:"]
    for o in live:
        lines.append(f"  • {o.supplier.name} (הזמנה #{o.id}) — {o.total_price:.2f}₪")
    lines.append(f'\nסה"כ: {total:.2f}₪')
    validators.send_whatsapp_message(customer_phone, "\n".join(lines))


def process_reroute(
    order_request_id: int, customer_phone: str | None, header_lines: list,
    *, force: bool = False, start_grace: bool = True,
) -> str:
    """
    Reroute a cancelled supplier's order (its supplier is order.supplier —
    one order = one supplier) and act on the result, in this order:

    1. Items a supplier already in this checkout carries go straight into
       that supplier's open order — right away, whatever happens with the rest.
    2. The rest goes to the cheapest replacement(s) — dispatched if every one
       clears its minimum, or if `force` (the customer answered "שלח").
    3. Otherwise the rest is held open (grace): the customer can add more,
       answer "שלח" to send as-is, or "ביטול" to drop it
       (fallback_flow._handle_reroute_grace_topup). `start_grace=False` when
       already in grace (a top-up), so the timeout isn't restarted.
    4. Nothing reroutable at all → the order is cancelled.

    Sends the customer ONE message (header_lines + what happened). Returns
    "dispatched" | "grace" | "cancelled".
    """
    from apps.orders.models import OrderRequest
    from apps.orders.services import _check_missing_minimum, find_reroute_for_cancelled_supplier
    from .cache import MINIMUM_GRACE_SECONDS, _save_reroute_grace_state

    order = OrderRequest.objects.get(id=order_request_id)
    reroute = find_reroute_for_cancelled_supplier(order_request_id, order.supplier_id)
    assignments = reroute["assignments"]
    preferred = [a for a in assignments if a.get("preferred")]
    others = [a for a in assignments if not a.get("preferred")]
    problems = _check_missing_minimum(others, reroute["existing_totals"]) if others else []

    lines = list(header_lines)
    if preferred:
        lines.append("\n✅ הועבר לספק שכבר בהזמנה שלך:")
        lines += _describe_moved(_move_and_notify(preferred))

    if others and (not problems or force):
        lines.append("\n✅ הועבר לספק חלופי:")
        lines += _describe_moved(_move_and_notify(others, problems if force else []))
        _cancel_source(order_request_id)
        outcome = "dispatched"
    elif others and customer_phone:
        if start_grace:
            _save_reroute_grace_state(customer_phone, order_request_id, order.supplier_id)
        lines.append("\n⚠️ לשאר הפריטים מצאנו ספק, אבל זה לא עומד בהזמנת המינימום שלו:")
        for problem in problems:
            lines.append(
                f"  • {problem['supplier_name']}: חסר {problem['missing_amount']:.2f}₪ "
                f"(סה\"כ {problem['current_total']:.2f}₪ מתוך {problem['minimum_required']:.2f}₪)"
            )
        lines += [
            f"\nמה לעשות? (יש לך {MINIMUM_GRACE_SECONDS // 3600} שעות)",
            "• להוסיף מוצרים/כמות — פשוט שלח אותם (למשל: עוד 10 מלפפון)",
            GRACE_SEND_LINE,
            GRACE_CANCEL_LINE,
            "אם לא תענה — הפריטים האלה יבוטלו אוטומטית.",
        ]
        outcome = "grace"
    elif others:
        # Can't ask the customer — never silently dispatch under minimum.
        _cancel_source(order_request_id)
        outcome = "cancelled"
    elif preferred:
        _cancel_source(order_request_id)
        outcome = "dispatched"
    else:
        _cancel_source(order_request_id)
        lines.append("\nלא נמצא ספק חלופי. ניתן ליצור הזמנה חדשה דרך המערכת.")
        outcome = "cancelled"

    if reroute["unavailable"]:
        lines.append(f"\n❌ אין ספק חלופי עבור: {', '.join(reroute['unavailable'])}")
    if customer_phone:
        if outcome == "grace":
            validators.send_with_buttons(customer_phone, "\n".join(lines), "send", strip=(GRACE_PROMPT,))
        else:
            validators.send_whatsapp_message(customer_phone, "\n".join(lines))
    return outcome


def _notify_admin_supplier_cancelled(supplier, order_request_id: int) -> None:
    """Alert the admin that a supplier cancelled an order, so someone can
    find out why — routine reroute already ran by the time this fires,
    this is just so a pattern (or something unusual) doesn't go unnoticed."""
    from django.conf import settings
    admin_number = getattr(settings, "ADMIN_WHATSAPP_NUMBER", "")
    if not admin_number:
        logger.warning("ADMIN_WHATSAPP_NUMBER לא מוגדר — לא נשלחה התראה על ביטול ספק")
        return
    try:
        from apps.orders.models import OrderRequest

        order = OrderRequest.objects.filter(id=order_request_id).first()
        total = order.total_price if order else None
        detail = ""
        if total is not None and supplier.minimum_order:
            under = " (מתחת למינימום שלו)" if total < supplier.minimum_order else ""
            detail = f"\nסכום ההזמנה: {total:.2f}₪, מינימום הספק: {supplier.minimum_order:.2f}₪{under}"
        validators.send_whatsapp_message(
            admin_number,
            f"⚠️ *{supplier.name}* ביטל את הזמנה #{order_request_id}.\n"
            f"📞 {supplier.phone}{detail}\n"
            "הספק לא נחסם אוטומטית. כדאי לברר למה, ואם צריך לחסום אותו אפשר בדף הספקים.",
        )
    except Exception as exc:
        logger.error("שגיאה בשליחת התראה לאדמין על ביטול ספק %s: %s", supplier.id, exc)


def send_order_to_supplier(supplier, assignments: list) -> str:
    lines = ["שלום, ברצוני להזמין:"]
    for a in assignments:
        lines.append(
            f"- {a['product'].name} x{a['quantity']} {a['product'].get_unit_display()}"
        )
    lines.append("תודה!")
    body = "\n".join(lines)
    return validators.send_whatsapp_message(supplier.whatsapp_number, body)


def _parse_supplier_cutoff(body: str):
    """
    Detect cutoff time from supplier message, e.g. 'ניתן לשנות עד 10:00'.
    Returns a time object or None.
    """
    pattern = re.compile(
        r"(?:ניתן|אפשר|בסדר|עד)\s+(?:לשנות\s+)?עד\s+(\d{1,2}:\d{2})",
        re.IGNORECASE,
    )
    m = pattern.search(body)
    if not m:
        return None
    try:
        h, mi = m.group(1).split(":")
        return dtime(int(h), int(mi))
    except (ValueError, AttributeError):
        return None


# Requires an explicit arrival verb, never bare "עד HH:MM" — that phrasing
# already means something else entirely in _parse_supplier_cutoff ("changes
# accepted until HH:MM"), and a supplier confirming with both in one message
# ("אישור, ניתן לשנות עד 14:00") must not have the cutoff time misread as a
# delivery ETA.
_ETA_ABSOLUTE_RE = re.compile(r"(?:יגיע|יגיעו|מגיע|תגיע|הגעה|משלוח)\D{0,15}?(\d{1,2}:\d{2})")
_ETA_RELATIVE_RE = re.compile(r"תוך\s+(שעה|שעתיים|\d+\s*שעות)")
_ETA_RELATIVE_HOURS = {"שעה": 1, "שעתיים": 2}


def _parse_delivery_eta(body: str):
    """
    Best-effort extraction of a delivery ETA from a supplier's own
    confirmation message — e.g. "אישור, יגיע עד 14:00" or "אישור, תוך שעתיים".
    Optional: most confirmations won't mention one at all. Returns a
    datetime.time (today, local) or None.
    """
    m = _ETA_ABSOLUTE_RE.search(body)
    if m:
        try:
            h, mi = m.group(1).split(":")
            return dtime(int(h), int(mi))
        except ValueError:
            return None

    m = _ETA_RELATIVE_RE.search(body)
    if m:
        token = m.group(1)
        hours = _ETA_RELATIVE_HOURS.get(token) or int(re.search(r"\d+", token).group())
        return (timezone.localtime() + timedelta(hours=hours)).time()

    return None


def _parse_supplier_reply(body: str, products: list) -> tuple[dict, list]:
    """
    Returns (confirmed: {orp_id: Decimal}, missing: [product_dict]).

    Handles:
    - "אישור" → all products confirmed
    - "חסר עגבניות, שאר אישור" → tomatoes missing, rest confirmed
    - "עגבניות 40, מלפפון 25" → explicit quantities
    - "עגבניות 40, מלפפון חסר" → mixed
    """
    body_lower = body.strip().lower()

    # Step 1: detect which products the supplier flagged as missing
    _HEB = r"[֐-׿]+"
    missing_mentions: set[str] = set()
    for kw in MISSING_KEYWORDS:
        for m in re.finditer(rf"{re.escape(kw)}\s+({_HEB}(?:\s+{_HEB})?)", body_lower):
            missing_mentions.add(m.group(1).strip())
        for m in re.finditer(rf"({_HEB})\s+{re.escape(kw)}", body_lower):
            missing_mentions.add(m.group(1).strip())

    # Resolve mentions through the alias dictionary first — it already maps the
    # plural/spelling variants a supplier actually types ("עגבניות" → "עגבנייה").
    # The prefix heuristic below is only a fallback: dropping one character does
    # not bridge a two-letter suffix ("עגבנייה"[:-1] never matches "עגבניות"),
    # which silently confirmed items the supplier had just declared missing.
    catalog_names = {p["product_name"] for p in products}
    resolved_missing = {
        resolve_alias(mention, catalog_names) for mention in missing_mentions
    } - {None}

    missing = []
    remaining = []
    for p in products:
        name_lower = p["product_name"].lower()
        # Prefix to handle Hebrew pluralization: עגבניה → עגבני (matches עגבניות)
        match_name = name_lower[:-1] if len(name_lower) > 4 else name_lower
        is_missing = p["product_name"] in resolved_missing or any(
            mention.startswith(match_name) or match_name in mention
            for mention in missing_mentions
        )
        if is_missing:
            missing.append(p)
        else:
            remaining.append(p)

    # Step 2: parse confirmed quantities for non-missing products
    confirm_words = ["אישור", "אוקי", "כן", "ok", "yes", "בסדר", "מאושר", "✅", "👍", "שאר", "הכל"]
    has_general_confirm = any(w in body_lower for w in confirm_words)

    confirmed = {}
    if has_general_confirm:
        for p in remaining:
            confirmed[p["orp_id"]] = Decimal(str(p["quantity"]))
    else:
        for p in remaining:
            pattern = re.compile(re.escape(p["product_name"]) + r"[:\s]+(\d+(?:\.\d+)?)", re.IGNORECASE)
            m = pattern.search(body)
            if m:
                try:
                    confirmed[p["orp_id"]] = Decimal(m.group(1))
                except InvalidOperation:
                    pass

        if not confirmed and len(remaining) == 1:
            numbers = re.findall(r"\d+(?:\.\d+)?", body)
            if numbers:
                try:
                    confirmed[remaining[0]["orp_id"]] = Decimal(numbers[0])
                except InvalidOperation:
                    pass

    return confirmed, missing


def _handle_supplier_price_update(phone: str, supplier, body: str) -> HttpResponse:
    """
    Supplier sent a price list (typed or spoken; no pending order). Nothing is written: unsure names are asked
    about, then the supplier is shown what was understood and the prices change only after his אישור.
    """
    from apps.orders import hours

    if not hours.suppliers_open():
        # Nothing is parsed or saved: prices change only inside the suppliers' hours.
        validators.send_whatsapp_message(phone, "⏰ " + hours.supplier_closed_text())
        return HttpResponse(status=200)

    preview_document_prices(phone, supplier, body, source="message")
    return HttpResponse(status=200)


def _reply_price_result(phone: str, result: dict) -> HttpResponse:
    """Tell the supplier what an update did (shared by a typed list and a list read from a file)."""
    updated = result["updated"]
    removed = result["removed"]
    skipped = result["skipped"]

    if not updated and not removed and not skipped:
        from .voice import heard_suffix
        validators.send_whatsapp_message(
            phone, "לא זיהיתי מחירים בהודעה. נסה לשלוח כגון:\nעגבניות 3.50, מלפפון 2.00" + heard_suffix(phone),
        )
        return HttpResponse(status=200)

    existing = [u for u in updated if not u.get("is_new")]
    new_products = [u for u in updated if u.get("is_new")]

    lines = []
    if existing:
        lines.append("✅ מחירים עודכנו:")
        for u in existing:
            unit = u.get("unit", 'ק"ג')
            lines.append(f"  • {u['product_name']}: {u['price']}₪/{unit}")

    if new_products:
        lines.append("\n🆕 מוצרים חדשים נוספו לקטלוג:")
        for u in new_products:
            unit = u.get("unit", 'ק"ג')
            lines.append(f"  • {u['product_name']}: {u['price']}₪/{unit}")

    if removed:
        lines.append("\n🚫 סומנו כלא זמינים (לא יוצעו בהזמנות חדשות עד עדכון מחיר):")
        for r in removed:
            lines.append(f"  • {r['product_name']}")

    if skipped:
        lines.append("\n⚠️ לא זוהה:")
        for s in skipped:
            lines.append(f"  • {s['product_name']} — {s['reason']}")

    total = len(existing) + len(new_products) + len(removed)
    parts = []
    if existing:
        parts.append(f"{len(existing)} עודכנו")
    if new_products:
        parts.append(f"{len(new_products)} חדשים נוספו")
    if removed:
        parts.append(f"{len(removed)} סומנו לא זמינים")
    if skipped:
        parts.append(f"{len(skipped)} לא זוהו")
    lines.append(f"\nסה\"כ: {', '.join(parts)} ({total} מוצרים)")

    from .voice import heard_suffix
    # What was heard goes only on a reply that says something was not recognized.
    validators.send_whatsapp_message(phone, "\n".join(lines) + (heard_suffix(phone) if skipped else ""))
    return HttpResponse(status=200)


DOC_CHANGE_WARN = Decimal("0.30")  # a price that moves more than this is flagged ⚠️ in the preview
_DOC_CONFIRM = {"אישור", "אשר", "מאשר", "אני מאשר", "כן", "אוקי", "אוקיי", "ok", "okay", "👍"}
CHANGE_HELP = (
    "כתוב רק את השורות שרוצים לשנות, למשל: *חסה קיסר 3.5*. כל שאר המחירים ברשימה נשארים כמו שהם, "
    "ואשלח לך את הרשימה המעודכנת לאישור. ענה *אישור* כשהכול נכון, או *לא* כדי לא לעדכן כלום."
)
PRICES_PROMPT = "ענה *אישור* לעדכון המחירים, *שינוי* כדי לתקן ולשלוח מחדש, או *לא* כדי לא לעדכן כלום."
_DOC_CHANGE = {"שינוי", "שנה", "תיקון", "לתקן"}
_DOC_DECLINE = {"לא", "לא תודה", "no", "ביטול", "בטל"}


def preview_document_prices(phone: str, supplier, text: str, source: str = "file") -> None:
    """
    A price list read from a picture, PDF or file: nothing is written. Names the system is not sure of are asked
    about first (see doc_questions.py); then the supplier is shown what was read, with the previous price next
    to each new one (⚠️ when it moved a lot, which usually means a digit was misread), and answers אישור.
    """
    from apps.catalog.models import Product
    from apps.catalog.price_parser import resolve_price_message
    from .doc_questions import build_questions

    try:
        resolved = resolve_price_message(text)
    except ValueError as exc:
        validators.send_whatsapp_message(phone, f"שגיאה בעיבוד המחירים: {exc}")
        return
    if not resolved["items"] and not resolved["unavailable"] and not resolved["unmatched"]:
        if source == "file":
            validators.send_whatsapp_message(
                phone, "לא זיהיתי מחירים של מוצרים מהקטלוג בקובץ. אפשר לשלוח תמונה ברורה יותר, או לכתוב את המחירים.",
            )
        else:
            from .voice import heard_suffix
            validators.send_whatsapp_message(
                phone, "לא זיהיתי מחירים בהודעה. נסה לשלוח כגון:\nעגבניות 3.50, מלפפון 2.00" + heard_suffix(phone),
            )
        return
    resolved, questions = build_questions(resolved, Product.objects.values_list("name", flat=True), text)
    state = {"resolved": resolved, "message": text, "questions": questions, "new_products": [], "source": source}
    _continue_document_prices(phone, supplier, state)


def _continue_document_prices(phone: str, supplier, state: dict) -> None:
    """Ask the next open question, or show the preview when there are none left."""
    from .cache import save_document_prices
    from .doc_questions import question_text

    save_document_prices(phone, state)
    if state["questions"]:
        remaining = len(state["questions"])
        suffix = f"\n({remaining} שאלות נוספות אחריה)" if remaining > 1 else ""
        validators.send_whatsapp_message(phone, "❓ " + question_text(state["questions"][0]) + suffix)
        return
    _send_document_preview(phone, supplier, state)


def _send_document_preview(phone: str, supplier, state: dict) -> None:
    from apps.catalog.price_parser import previous_prices
    from .cache import clear_document_prices

    resolved = state["resolved"]
    items = [i for i in resolved["items"] if not i.get("skip")]
    unavailable, new_products = resolved["unavailable"], state.get("new_products", [])
    if not items and not unavailable and not new_products:
        clear_document_prices(phone)
        validators.send_whatsapp_message(phone, "לא נשאר מה לעדכן, לא עודכן כלום.")
        return

    before = previous_prices(supplier, [i.get("product_name", "") for i in items])
    lines = ["📄 קראתי מהקובץ:" if state.get("source", "file") == "file" else "📋 הבנתי מההודעה:"]
    for item in items:
        name = item.get("product_name", "")
        try:
            price = Decimal(str(item.get("price", "")).strip())
            if price <= 0:
                raise InvalidOperation
        except InvalidOperation:
            lines.append(f"  ⚠️ {name}: מחיר לא תקין ({item.get('price')}), לא יעודכן")
            continue
        old = before.get(name)
        if old is None:
            lines.append(f"  • {name}: {fmt_qty(price)}₪ (חדש אצלך)")
        else:
            moved = abs(price - old) / old if old else Decimal(0)
            mark = "⚠️ " if moved > DOC_CHANGE_WARN else ""
            note = f", שינוי של {int(moved * 100)}%" if mark else ""
            lines.append(f"  • {mark}{name}: {fmt_qty(price)}₪ (היה {fmt_qty(old)}₪{note})")
    for entry in unavailable:
        lines.append(f"  🚫 {entry.get('product_name', '')}: לא זמין")
    for entry in resolved.get("unmatched", []):
        lines.append(f"  ❓ לא הבנתי: {entry.get('original', '')} (בלי מחיר ברור, לא יעודכן)")
    for entry in new_products:
        lines.append(f"  🆕 {entry['name']}: {fmt_qty(Decimal(str(entry['price'])))}₪ — מוצר חדש, יתעדכן אחרי אישור המנהל")
    lines.append("\n⚠️ מסמן שינוי חריג: כדאי לבדוק שהמספר נקרא נכון.")
    lines.append(PRICES_PROMPT)
    state["questions"] = []
    from .cache import save_document_prices
    save_document_prices(phone, state)
    validators.send_with_buttons(phone, "\n".join(lines), "prices", strip=("\n" + PRICES_PROMPT,))


def _merge_into_document_prices(phone: str, supplier, state: dict, body: str):
    """Lines the supplier wrote to correct a waiting list: read like any price message, then merged into it."""
    from apps.catalog.models import Product
    from apps.catalog.price_parser import resolve_price_message
    from .doc_questions import build_questions

    try:
        resolved = resolve_price_message(body)
    except ValueError as exc:
        validators.send_whatsapp_message(phone, f"שגיאה בעיבוד המחירים: {exc}")
        return HttpResponse(status=200)
    if not resolved["items"] and not resolved["unavailable"] and not resolved["unmatched"]:
        validators.send_whatsapp_message(phone, "לא הבנתי איזה מחיר לשנות. " + CHANGE_HELP)
        return HttpResponse(status=200)
    new, new_questions = build_questions(resolved, Product.objects.values_list("name", flat=True), body)

    current = state["resolved"]
    items = current["items"]
    index_of = {}  # the new list's item number -> its place in the waiting list
    for number, item in enumerate(new["items"]):
        place = next((i for i, old in enumerate(items) if old.get("product_name") == item.get("product_name")), None)
        item = {k: v for k, v in item.items() if k != "skip"}
        if place is None:
            items.append(item)
            place = len(items) - 1
        else:
            items[place] = item
        index_of[number] = place
    for question in new_questions:
        if "item" in question:
            question["item"] = index_of[question["item"]]
    # a product the supplier now prices is no longer "unavailable"; one now unavailable has no price
    now_unavailable = {u["product_name"] for u in new["unavailable"]}
    for item in items:
        if item.get("product_name") in now_unavailable:
            item["skip"] = True
    priced = {i.get("product_name") for i in items}
    current["unavailable"] = [u for u in current["unavailable"] if u["product_name"] not in priced] + [
        u for u in new["unavailable"] if u["product_name"] not in {x["product_name"] for x in current["unavailable"]}
    ]
    current["unmatched"] = list(current.get("unmatched", [])) + list(new.get("unmatched", []))
    state["message"] = f"{state.get('message', '')}\n{body}"
    state["questions"] = list(state.get("questions", [])) + new_questions
    _continue_document_prices(phone, supplier, state)
    return HttpResponse(status=200)


def _handle_document_prices_reply(phone: str, supplier, body: str):
    """The answer to a question or to the preview of preview_document_prices. None when nothing waits (or the message is something else)."""
    from apps.catalog.price_parser import apply_price_changes
    from apps.orders import hours
    from . import doc_questions
    from .cache import clear_document_prices, get_document_prices

    state = get_document_prices(phone)
    if not state:
        return None
    if cache.get(f"whatsapp_supplier_pending:{phone}"):
        # An order is waiting for this supplier's answer: its אישור must not write prices.
        clear_document_prices(phone)
        validators.send_whatsapp_message(phone, "המחירים שקראתי מהקובץ לא עודכנו כי הגיעה הזמנה לאישור. אפשר לשלוח את הקובץ שוב אחר כך.")
        return None
    reply = body.strip().strip("!.").strip().casefold()
    if re.search(r"\d", reply):
        # A line with a price ("חסה קיסר 3.5") while a list waits: a correction. It is merged into the waiting
        # list (same product replaced, a new one added); everything else stays as it was.
        return _merge_into_document_prices(phone, supplier, state, body)
    if len(reply.split()) > 3:
        clear_document_prices(phone)  # a new message of its own: what waited is dropped
        return None

    if state.get("questions"):
        if reply in {"אישור", "אשר", "מאשר", "אני מאשר"}:
            validators.send_whatsapp_message(phone, "קודם צריך לענות על השאלה:\n" + doc_questions.question_text(state["questions"][0]))
            return HttpResponse(status=200)
        if not doc_questions.answer(state, reply):
            validators.send_whatsapp_message(phone, "לא הבנתי. " + doc_questions.question_text(state["questions"][0]))
            return HttpResponse(status=200)
        _continue_document_prices(phone, supplier, state)
        return HttpResponse(status=200)

    if reply in _DOC_DECLINE:
        clear_document_prices(phone)
        validators.send_whatsapp_message(phone, "בסדר, לא עודכן כלום.")
        return HttpResponse(status=200)
    if reply in _DOC_CHANGE:
        # The list stays; the supplier writes only the lines to change and the rest is kept.
        validators.send_whatsapp_message(phone, CHANGE_HELP)
        return HttpResponse(status=200)
    if reply not in _DOC_CONFIRM:
        validators.send_whatsapp_message(phone, "ענה *אישור* לעדכון המחירים, *שינוי* כדי לתקן, או *לא* כדי לבטל.")
        return HttpResponse(status=200)
    clear_document_prices(phone)
    if not hours.suppliers_open():
        validators.send_whatsapp_message(phone, "⏰ " + hours.supplier_closed_text())
        return HttpResponse(status=200)
    # "unmatched" was already shown in the preview (and asked about); it must not be reported or sent to the admin again
    resolved = {**state["resolved"], "items": [i for i in state["resolved"]["items"] if not i.get("skip")], "unmatched": []}
    new_products = state.get("new_products", [])
    if resolved["items"] or resolved["unavailable"]:
        response = _reply_price_result(phone, apply_price_changes(supplier, resolved, state["message"]))
    else:
        response = HttpResponse(status=200)
    if new_products:
        from apps.catalog.product_requests import create_requests
        create_requests(supplier, new_products)
        validators.send_whatsapp_message(
            phone, "🆕 שלחתי למנהל בקשה לאשר מוצר חדש: " + ", ".join(p["name"] for p in new_products)
            + ". אעדכן אותך כשיאשר.",
        )
    return response


def _handle_supplier_flow(phone: str, supplier, body: str) -> HttpResponse:
    processing_key = f"whatsapp_supplier_processing:{phone}"
    if not cache.add(processing_key, 1, timeout=30):
        return HttpResponse(status=200)

    try:
        return _handle_supplier_flow_inner(phone, supplier, body)
    finally:
        cache.delete(processing_key)


# Words a supplier uses to say goods are on their way — checked only when
# they have no order awaiting confirmation, so it can never be confused with
# a reply to a pending "please confirm" message.
SHIPPING_KEYWORDS = ["יצא למשלוח", "יצאה למשלוח", "בדרך אליכם", "נשלח"]


def _handle_mark_shipped(phone: str, supplier, order, body: str = "") -> HttpResponse:
    """Supplier reports an already-approved order is out for delivery."""
    from apps.orders.models import OrderRequest

    try:
        order.transition_to(OrderRequest.Status.SHIPPED)
    except ValueError as exc:
        logger.error("Failed to mark order %s shipped: %s", order.id, exc)
        return HttpResponse(status=200)

    eta_time = _parse_delivery_eta(body)
    eta_suffix = f" צפויה להגיע עד {eta_time.strftime('%H:%M')}." if eta_time else ""
    validators.send_whatsapp_message(
        phone, f"✅ עדכנו שהזמנה #{order.id} יצאה למשלוח.{eta_suffix}"
    )

    customer_profile = getattr(order.user, "profile", None)
    customer_phone = (
        validators._local_to_e164(customer_profile.phone)
        if customer_profile and customer_profile.phone else None
    )
    if customer_phone:
        msg = f"📦 ההזמנה שלך #{order.id} יצאה למשלוח מ-{supplier.name}!"
        if eta_time:
            msg += f"\n🕐 צפויה להגיע עד השעה {eta_time.strftime('%H:%M')}"
        validators.send_with_buttons(customer_phone, msg, "received")
    return HttpResponse(status=200)


def _handle_eta_update_reply(phone: str, supplier, body: str, eta_request: dict) -> HttpResponse:
    """
    Supplier's reply to a "customer says it hasn't arrived, when will it?"
    prompt (see delivery_flow._notify_supplier_not_arrived). Takes priority
    over everything else this supplier could send — same tradeoff the
    existing whatsapp_supplier_pending confirmation state already makes,
    and for the same reason: a delivery problem is urgent, and a supplier
    who wants out can still let ETA_REQUEST_TTL lapse.
    """
    order_id = eta_request["order_id"]
    eta_time = _parse_delivery_eta(body)
    if not eta_time:
        validators.send_whatsapp_message(
            phone,
            f"מחכים לעדכון שעת הגעה להזמנה #{order_id}. "
            "השב עם שעה, לדוגמה: \"עד 16:00\" או \"תוך שעה\".",
        )
        return HttpResponse(status=200)

    clear_eta_request(phone)
    eta_str = eta_time.strftime("%H:%M")
    validators.send_whatsapp_message(
        phone, f"✅ תודה, עדכנו את הלקוח שהזמנה #{order_id} צפויה להגיע עד {eta_str}."
    )
    validators.send_with_buttons(
        eta_request["customer_phone"],
        f"🕐 עדכון מ-{supplier.name}: הזמנה #{order_id} צפויה להגיע עד {eta_str}.",
        "received",
    )
    return HttpResponse(status=200)


CANCEL_CONFIRM_TTL = 600
CANCEL_PROMPT = " ענה *כן* לביטול. כל תשובה אחרת משאירה את ההזמנה כמו שהיא."


def _refuse_change(phone: str, supplier, order_request_id: int, products: list) -> HttpResponse:
    """The supplier refuses the customer's change to an order it had approved: the order stays
    as approved (see fallback_flow._handle_refused_additions), no reroute and no block."""
    cache.delete(f"whatsapp_supplier_pending:{phone}")
    validators.send_whatsapp_message(
        phone, f"✅ קיבלנו: השינוי בהזמנה #{order_request_id} לא אושר. ההזמנה נשארת כפי שאישרת קודם.",
    )
    _handle_missing_items(supplier, products, order_request_id, refused_all=True)
    return HttpResponse(status=200)


def _handle_supplier_button(phone: str, supplier, payload: str, body: str) -> HttpResponse:
    """
    A tap on one of the buttons sent with an order message (see
    validators.send_with_buttons): "confirm" and "shipped" are the same as typing
    אישור / יצא למשלוח; "missing" asks which product, because a button can't say
    it; "cancel" asks for a second answer first, since cancelling blocks the
    supplier for 10 days and a button is easy to hit by accident.
    """
    if payload == "confirm":
        return _handle_supplier_flow(phone, supplier, "אישור")
    if payload == "shipped":
        return _handle_supplier_flow(phone, supplier, "יצא למשלוח")

    raw = cache.get(f"whatsapp_supplier_pending:{phone}")
    if payload not in ("missing", "cancel", "refuse"):
        return _handle_supplier_flow(phone, supplier, body)
    if not raw:
        validators.send_whatsapp_message(phone, "אין כרגע הזמנה שממתינה לתשובה שלך.")
        return HttpResponse(status=200)
    data = json.loads(raw)

    from apps.orders.models import OrderRequest
    from apps.orders.services import order_was_reopened
    if payload == "refuse" or (
        payload == "cancel" and order_was_reopened(OrderRequest.objects.get(id=data["order_request_id"]))
    ):
        # "Cancel" under a change to an approved order only ever means "not this change".
        return _refuse_change(phone, supplier, data["order_request_id"], data["products"])
    order_id, names = data["order_request_id"], [p["product_name"] for p in data["products"]]

    if payload == "missing":
        validators.send_whatsapp_message(
            phone,
            f"איזה מוצר חסר בהזמנה #{order_id}? שלח *חסר* ואחריו שם המוצר, למשל: *חסר {names[0] if names else 'עגבניות'}*\n"
            f"במוצרים: {', '.join(names)}",
        )
    else:
        cache.set(f"whatsapp_supplier_cancel_confirm:{phone}", order_id, timeout=CANCEL_CONFIRM_TTL)
        validators.send_with_buttons(
            phone, f"לבטל את כל הזמנה #{order_id}?" + CANCEL_PROMPT, "yesno", strip=(CANCEL_PROMPT,),
        )
    return HttpResponse(status=200)


def _handle_supplier_flow_inner(phone: str, supplier, body: str) -> HttpResponse:
    from apps.orders.models import OrderRequestProduct, SupplierConfirmation

    eta_request = get_eta_request(phone)
    if eta_request is not None:
        return _handle_eta_update_reply(phone, supplier, body, eta_request)

    cancel_key = f"whatsapp_supplier_cancel_confirm:{phone}"
    if cache.get(cancel_key) is not None:
        cache.delete(cancel_key)
        if body.strip() in ("כן", "yes", "Yes"):
            body = "ביטול"
        elif body.strip() in ("לא", "no", "No"):
            validators.send_whatsapp_message(phone, "בסדר, ההזמנה נשארת כמו שהיא.")
            return HttpResponse(status=200)

    doc_response = _handle_document_prices_reply(phone, supplier, body)
    if doc_response is not None:
        return doc_response

    key = f"whatsapp_supplier_pending:{phone}"
    raw = cache.get(key)

    # No pending order → either a shipping notice for something already
    # approved, or (the common case) a price update.
    if not raw:
        if any(kw in body for kw in SHIPPING_KEYWORDS):
            from apps.orders.models import OrderRequest
            # One order per supplier, so this supplier's latest APPROVED
            # order is exactly what they're reporting — no shared status
            # with other suppliers to trip over.
            approved_order = (
                OrderRequest.objects
                .filter(supplier=supplier, status=OrderRequest.Status.APPROVED)
                .select_related("user__profile")
                .order_by("-created_at")
                .first()
            )
            if approved_order:
                return _handle_mark_shipped(phone, supplier, approved_order, body)
        return _handle_supplier_price_update(phone, supplier, body)

    data = json.loads(raw)
    products = data["products"]
    order_request_id = data["order_request_id"]

    confirmed, missing = _parse_supplier_reply(body, products)
    eta_time = _parse_delivery_eta(body)

    from apps.orders.models import OrderRequest
    from apps.orders.services import order_was_reopened
    reopened_order = order_was_reopened(OrderRequest.objects.get(id=order_request_id))

    CANCEL_KEYWORDS = ["ביטול", "לא מאשר", "מבטל", "cancel", "לא רוצה"]
    if reopened_order and (
        any(kw in body.strip().lower() for kw in CANCEL_KEYWORDS) or body.strip() in ("לא", "no", "No")
    ):
        # The order was already approved and only the customer's change is refused: it is
        # not a cancellation of the order, so no reroute of what was approved and no block.
        return _refuse_change(phone, supplier, order_request_id, products)

    if any(kw in body.strip().lower() for kw in CANCEL_KEYWORDS):
        cache.delete(key)
        validators.send_whatsapp_message(phone, "✅ ביטול ההזמנה התקבל.")

        try:
            from apps.orders.models import OrderRequest, OrderRequestProduct

            # Tell the admin so someone can find out why — before anything else, so it happens
            # even if the reroute below hits an error. The supplier is NOT blocked here: only an
            # admin blocks a supplier (suppliers page), the system never does it on its own.
            _notify_admin_supplier_cancelled(supplier, order_request_id)

            cancelled_order = OrderRequest.objects.select_related("user__profile").get(id=order_request_id)
            p = getattr(cancelled_order.user, "profile", None)
            customer_phone = validators._local_to_e164(p.phone) if p and p.phone else None

            if customer_phone:
                from .cache import clear_customer_questions_for_order
                clear_customer_questions_for_order(customer_phone, order_request_id)

            process_reroute(
                order_request_id, customer_phone,
                header_lines=[f"⚠️ *{supplier.name}* ביטל את הזמנה #{order_request_id}."],
            )
        except Exception as exc:
            logger.error("Failed to handle cancellation for order %s: %s", order_request_id, exc)

        return HttpResponse(status=200)

    if not confirmed and not missing and body.strip() in ("חסר", "חסרים", "חסרה"):
        names = [p["product_name"] for p in products]
        validators.send_whatsapp_message(
            phone,
            f"איזה מוצר חסר בהזמנה #{order_request_id}? שלח *חסר* ואחריו שם המוצר, למשל: *חסר {names[0]}*\n"
            f"במוצרים: {', '.join(names)}",
        )
        return HttpResponse(status=200)

    if not confirmed and not missing:
        validators.send_whatsapp_message(
            phone,
            "לא הצלחתי להבין.\nשלח *אישור* לאישור הכל, כמויות כגון:\nעגבניות 40, מלפפונים 25\nאו *חסר עגבניות* לדיווח על מוצר חסר.",
        )
        return HttpResponse(status=200)

    # Save confirmations
    for orp_id, qty in confirmed.items():
        try:
            orp = OrderRequestProduct.objects.get(id=int(orp_id))
            SupplierConfirmation.objects.update_or_create(
                order_request_product=orp,
                defaults={"confirmed_quantity": qty},
            )
        except (OrderRequestProduct.DoesNotExist, ValueError):
            pass

    # Detect partial confirmations (supplier can supply less than the requested qty)
    # Edge case 2: split ORP — reduce original to confirmed_qty, find fallback for remainder
    partial_products = []
    for p in products:
        orp_id = p["orp_id"]
        if orp_id not in confirmed:
            continue
        requested_qty = Decimal(str(p["quantity"]))
        confirmed_qty = confirmed[orp_id]
        if confirmed_qty >= requested_qty:
            continue
        remaining_qty = requested_qty - confirmed_qty
        try:
            orp = OrderRequestProduct.objects.get(id=int(orp_id))
            orp.quantity = confirmed_qty
            orp.save(update_fields=["quantity"])
            partial_products.append({
                "orp_id": orp_id,
                "product_name": p["product_name"],
                "quantity": str(remaining_qty),
                "unit": p["unit"],
            })
        except OrderRequestProduct.DoesNotExist:
            pass

    # Mark order APPROVED only if all items confirmed, none missing, none partial
    just_approved = False
    if not missing and not partial_products:
        try:
            from apps.orders.models import OrderRequest
            total_orps = OrderRequestProduct.objects.filter(order_request_id=order_request_id).count()
            confirmed_orps = SupplierConfirmation.objects.filter(
                order_request_product__order_request_id=order_request_id
            ).count()
            if total_orps > 0 and confirmed_orps >= total_orps:
                OrderRequest.objects.get(id=order_request_id).transition_to(OrderRequest.Status.APPROVED)
                just_approved = True
        except Exception as exc:
            logger.error("Failed to update order status after supplier confirmation: %s", exc)

    # A product neither confirmed nor reported missing - e.g. a shortage
    # report with no confirm word in the same message ("אין תירס ואבוקדו",
    # no "שאר אישור") - used to just vanish: has_general_confirm was False,
    # so it was never in `confirmed`, and the pending cache got cleared
    # unconditionally below regardless, leaving no way to ever confirm it
    # afterward. Found live: an order stuck on SENT forever with most of its
    # items silently unaddressed, no error, no sign anything was wrong.
    missing_ids = {p["orp_id"] for p in missing}
    unaddressed = [p for p in products if p["orp_id"] not in confirmed and p["orp_id"] not in missing_ids]
    if unaddressed:
        # Keep the pending state alive - trimmed to just what's left - so a
        # follow-up reply only needs to address the remainder, not repeat
        # confirming what's already done.
        save_supplier_pending_order(
            supplier_phone=phone, order_request_id=order_request_id, products=unaddressed,
        )
    else:
        cache.delete(key)

    # Parse optional cutoff time
    cutoff_time = _parse_supplier_cutoff(body)
    if cutoff_time:
        cutoff_str = cutoff_time.strftime("%H:%M")
        cache.set(f"supplier_cutoff:{phone}:{order_request_id}", cutoff_str, timeout=CUTOFF_TTL)

    # Acknowledge supplier. Used to open with "תודה! קיבלתי:", which read as
    # if the goods had arrived and didn't say which order was being confirmed.
    ack_lines = [f"✅ אישור הזמנה #{order_request_id} נקלט:"]
    for p in products:
        orp_id = p["orp_id"]
        if orp_id in confirmed:
            c_qty = confirmed[orp_id]
            r_qty = Decimal(str(p["quantity"]))
            if c_qty < r_qty:
                ack_lines.append(f"  ⚠️ {p['product_name']} {c_qty}/{r_qty} {p['unit']} (חלקי)")
            else:
                ack_lines.append(f"  ✅ {p['product_name']} x{c_qty} {p['unit']}")
        elif p in missing:
            ack_lines.append(f"  ❌ {p['product_name']} — חסר")
        else:
            # Neither confirmed nor reported missing — used to just vanish
            # from the ack entirely, with no way to confirm it afterward
            # (the pending cache was always cleared below regardless). See
            # the `unaddressed` handling above.
            ack_lines.append(f"  ⏳ {p['product_name']} — טרם אושר")
    if missing and not reopened_order:
        ack_lines.append(
            "\n🚫 סימנו את המוצרים החסרים כלא זמינים אצלך — הם לא יוצעו בהזמנות חדשות. "
            "שלח לנו מחיר מעודכן כשהם חוזרים למלאי."
        )
    if missing or partial_products:
        # What is left of this order after the shortage, against the supplier's own minimum:
        # the supplier decides whether to carry on.
        from apps.orders.whatsapp.fallback_flow import leftover_after_shortage
        left = leftover_after_shortage(
            OrderRequest.objects.get(id=order_request_id), missing, partial_products,
        )
        if left > 0:
            ack_lines.append(f'\n💰 סה"כ ההזמנה אחרי החוסר: {left:.2f}₪')
            if supplier.minimum_order and left < supplier.minimum_order and unaddressed:
                ack_lines.append(
                    f"⚠️ זה מתחת להזמנת המינימום שלך ({supplier.minimum_order:.2f}₪). "
                    "אפשר *לאשר* את שאר ההזמנה, או *לבטל* אותה."
                )
    if unaddressed:
        unaddressed_names = ", ".join(p["product_name"] for p in unaddressed)
        ack_lines.append(
            f"\n❓ עדיין לא ענית לגבי: {unaddressed_names}. שלח *אישור* לאישור שלהם, "
            f"או *חסר {unaddressed[0]['product_name']}* אם משהו מהם לא זמין."
        )
    if cutoff_time:
        ack_lines.append(f"\n⏰ שינויים מתקבלים עד {cutoff_time.strftime('%H:%M')}")
    if eta_time:
        ack_lines.append(f"\n🚚 עדכנו את הלקוח שההזמנה צפויה להגיע עד {eta_time.strftime('%H:%M')}")
    if not missing and not unaddressed and not partial_products:
        # Nothing left to do on this order right now — let the supplier know
        # the "shipped" update exists at all; SHIPPING_KEYWORDS is otherwise
        # a completely undocumented feature nobody would discover on their own.
        ack_lines.append(SHIPPED_HINT)
        validators.send_with_buttons(phone, "\n".join(ack_lines), "shipped", strip=(SHIPPED_HINT,))
    elif unaddressed:
        # Still waiting for its answer on part of the order: the same buttons again.
        validators.send_with_buttons(phone, "\n".join(ack_lines), "actions")
    else:
        validators.send_whatsapp_message(phone, "\n".join(ack_lines))

    # What is missing is told first, so it is not buried; then what the supplier approved.
    if missing or partial_products:
        _handle_missing_items(supplier, missing, order_request_id, partial_products=partial_products)

    # Notify customer about confirmed items
    try:
        orp = OrderRequestProduct.objects.select_related(
            "order_request__user__profile"
        ).filter(order_request_id=order_request_id).first()

        if orp and confirmed:
            customer_profile = getattr(orp.order_request.user, "profile", None)
            customer_phone = (
                validators._local_to_e164(customer_profile.phone)
                if customer_profile and customer_profile.phone else None
            )
            if customer_phone:
                customer_lines = [f"✅ *{supplier.name}* אישר:"]
                for p in products:
                    orp_id_p = p["orp_id"]
                    if orp_id_p in confirmed:
                        c_qty = confirmed[orp_id_p]
                        r_qty = Decimal(str(p["quantity"]))
                        if c_qty < r_qty:
                            customer_lines.append(f"  • {p['product_name']} {c_qty}/{r_qty} {p['unit']} (חלקי)")
                        else:
                            customer_lines.append(f"  • {p['product_name']} x{c_qty} {p['unit']}")
                if eta_time:
                    customer_lines.append(f"\n🕐 צפוי להגיע עד השעה {eta_time.strftime('%H:%M')}")
                customer_lines.append(f"\nמספר הזמנה: #{order_request_id}")
                validators.send_whatsapp_message(customer_phone, "\n".join(customer_lines))

            if just_approved:
                _maybe_send_batch_approved_summary(order_request_id, customer_phone)
    except Exception as exc:
        logger.error("Failed to notify customer after supplier confirmation: %s", exc)

    return HttpResponse(status=200)
