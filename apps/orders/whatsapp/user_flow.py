import json
import logging
import re
from datetime import time as dtime
from decimal import Decimal

from django.core.cache import cache
from django.http import HttpResponse
from django.utils import timezone

from .cache import (
    clear_merge_offer,
    clear_pending_clarification,
    DecimalEncoder,
    get_merge_offer, save_modification_offer, get_modification_offer, clear_modification_offer,
    save_cancel_offer, get_cancel_offer, clear_cancel_offer,
    clear_decline_reason_request, get_decline_reason_request, save_decline_reason_request,
    get_pending_clarification,
    save_merge_offer,
    MINIMUM_GRACE_SECONDS,
    MINIMUM_GRACE_TTL,
    save_draft_order,
    save_pending_clarification,
    save_pending_order,
    SESSION_TTL,
)
from .delivery_flow import _handle_delivery_flow
from .fallback_flow import _handle_fallback_approval, _handle_reroute_grace_topup
from apps.orders import hours
from apps.orders.services import NOT_ADDED_REASONS
from . import validators
from .voice import heard_suffix

logger = logging.getLogger(__name__)

# Ends a message to a supplier that waits for its answer; left out when buttons carry the answer.
CONFIRM_PROMPT = "\nאנא ענה *אישור* לאישור."
REDUCTION_PROMPT = "\nאנא ענה *אישור* לאישור ההפחתה, או *לא* להשאיר את ההזמנה כמו שהיא."
# Typed instructions that buttons replace (see validators.send_with_buttons).
MERGE_PROMPT = "ענה *כן* להוספה או *לא* כדי לא להוסיף כלום. "
ORDER_PROMPT = "ענה *אישור* לאישור, או *שינוי* כדי לתקן כמויות או להוסיף מוצר. "

# A bare "yes" with no offer waiting means the offer expired (SESSION_TTL) or
# never existed. Better to say so than to parse "אישור" as a new order.
_CONFIRM_WORDS = {"אישור", "אשר", "מאשר", "אני מאשר", "כן", "אוקי", "אוקיי", "ok", "okay"}
_DECLINE_WORDS = {"לא", "לא תודה", "no", "ביטול", "בטל"}
# What confirms an order offer waiting for the customer. Anything else is NOT a confirmation:
# "אני לא מרוצה מהספק" used to place the order, because any reply was taken as yes.
_CONFIRM_ORDER_WORDS = _CONFIRM_WORDS | {
    "מאושר", "אישרתי", "אשר את ההזמנה", "בסדר", "סבבה", "יאללה", "מסכים", "אני מסכים", "שלח", "תשלח", "שלחו",
    "👍", "👍🏻", "👍🏼", "👍🏽",
    "א",  # from the time the offer had options א / ב: customers still answer it
}
ASK_REASON_TEXT = "בסדר, ההזמנה בוטלה. אפשר לכתוב מה לא התאים (ספק, כמות, מחיר או משהו אחר)? זה עוזר לנו לתקן. אפשר לדלג, ואפשר לשלוח הזמנה חדשה בכל זמן."
_SKIP_REASON_WORDS = {"דלג", "אין", "אין סיבה", "לא משנה", "skip", "לא", "לא תודה", "תודה"}
UNCLEAR_REPLY_TEXT = (
    "לא הבנתי אם לאשר את ההזמנה. ההצעה עדיין פתוחה: ענה *אישור* כדי לשלוח אותה לספקים, "
    "או *לא* כדי לבטל."
)


def _offer_validity_text(seconds: int) -> str:
    if seconds == 3600:
        return "לשעה"
    if seconds == 7200:
        return "לשעתיים"
    return f"ל-{seconds // 60} דקות"


def _normalized_reply(body: str) -> str:
    return body.strip().strip("!.").strip().casefold()


def _is_bare_confirmation(body: str) -> bool:
    return _normalized_reply(body) in _CONFIRM_WORDS


def _offer_merge(phone: str, user, batch, products: list, region: str, note: str = "") -> None:
    """
    The customer already has an open order today and just tried to start
    another one: ask before adding anything ("לא" adds nothing at all).
    products: [{"product": Product, "quantity": Decimal}].
    """
    from apps.orders.models import OrderRequest, OrderRequestProduct

    save_merge_offer(
        phone, batch.id, user.id, region,
        [{"product_id": p["product"].id, "quantity": str(p["quantity"])} for p in products],
    )
    lines = ["📦 יש לך כבר הזמנה פתוחה מהיום:"]
    existing = (
        OrderRequestProduct.objects
        .filter(order_request__batch=batch)
        .exclude(order_request__status=OrderRequest.Status.CANCELLED)
        .select_related("product", "supplier")
        .order_by("order_request_id", "id")
    )
    for item in existing:
        lines.append(
            f"  • {item.product.name} x{item.quantity} {item.product.get_unit_display()} — {item.supplier.name}"
        )
    lines.append("\nלהוסיף אליה גם:")
    for p in products:
        lines.append(f"  • {p['product'].name} x{p['quantity']} {p['product'].get_unit_display()}")
    if note:
        lines.append(f"\n{note}")
    lines.append("\n" + MERGE_PROMPT + f"אפשר להוסיף עד {hours.label(hours.customer_window()[1])}.")
    validators.send_with_buttons(phone, "\n".join(lines), "yesno", strip=(MERGE_PROMPT,))


def _handle_merge_offer_reply(phone: str, body: str):
    """Answer to _offer_merge's question. Returns None when no such question is waiting."""
    from django.contrib.auth import get_user_model
    from apps.catalog.models import Product
    from apps.orders.services import add_items_to_batch, checkout_lock, get_open_batch
    from .supplier_flow import notify_supplier_of_items

    offer = get_merge_offer(phone)
    if not offer:
        return None

    reply = _normalized_reply(body)
    if reply in _DECLINE_WORDS:
        clear_merge_offer(phone)
        validators.send_whatsapp_message(phone, "בסדר, לא הוספנו כלום. ההזמנה הפתוחה נשארת כמו שהיא.")
        return HttpResponse(status=200)
    if reply not in _CONFIRM_WORDS:
        validators.send_whatsapp_message(phone, "ענה *כן* כדי להוסיף להזמנה הפתוחה, או *לא* כדי לא להוסיף כלום.")
        return HttpResponse(status=200)

    clear_merge_offer(phone)
    user = get_user_model().objects.filter(id=offer["user_id"]).first()
    products_by_id = Product.objects.in_bulk([i["product_id"] for i in offer["items"]])
    items = [
        {"product": products_by_id[i["product_id"]], "quantity": Decimal(i["quantity"])}
        for i in offer["items"] if i["product_id"] in products_by_id
    ]

    batch = None
    if user:
        with checkout_lock(user):
            batch = get_open_batch(user)
            if batch is not None and batch.id == offer["batch_id"]:
                changes, not_added = add_items_to_batch(batch, items, offer["region"])
            else:
                batch = None
    if batch is None:
        validators.send_whatsapp_message(
            phone,
            f"⏰ ההזמנה הפתוחה כבר נסגרה להוספות (אפשר להוסיף עד {hours.label(hours.customer_window()[1])}). "
            "שלח את המוצרים מחדש כהזמנה חדשה.",
        )
        return HttpResponse(status=200)

    for change in changes:
        notify_supplier_of_items(
            change["order"], change["items"], created=change["created"], reopened=change["reopened"],
        )
    validators.send_whatsapp_message(phone, _format_additions(changes, not_added))
    return HttpResponse(status=200)


def _format_additions(changes: list, not_added: list) -> str:
    lines = []
    if changes:
        lines.append("📨 התוספת נשלחה לספקים לאישור; נעדכן אותך כשהספק יאשר:")
        for change in changes:
            for item in change["items"]:
                lines.append(
                    f"  • {item.product.name} x{item.quantity} {item.product.get_unit_display()} "
                    f"— {item.supplier.name} (הזמנה #{change['order'].id})"
                )
    if not_added:
        if lines:
            lines.append("")
        lines.append("⚠️ לא נוספו:")
        for miss in not_added:
            lines.append(f"  • {miss['product'].name} — {NOT_ADDED_REASONS.get(miss['reason'], miss['reason'])}")
    return "\n".join(lines) or "לא נוסף שום מוצר."


def _format_scenario(label, s):
    lines = [f"*{label}*"]
    for p in s["products"]:
        lines.append(
            f"  • {p['product_name']} x{p['quantity']} {p.get('unit', '')} "
            f"— {p['supplier_name']} — {p['subtotal']}₪"
        )
    lines.append(f'סה"כ: {s["total_price"]}₪')
    return "\n".join(lines)


def _format_minimum_warning(issues: list) -> str:
    lines = ["⛔ מינימום הזמנה לא עומד:"]
    for issue in issues:
        lines.append(
            f"  • {issue['supplier_name']}: נדרש ₪{issue['minimum_required']}, "
            f"חסר ₪{Decimal(str(issue['missing_amount'])):.2f}"
        )
    return "\n".join(lines)


MERGE_OFFERED = "merge_offered"


def _build_and_send_confirmed_order(data: dict, phone: str = None):
    """
    Build the checkout in DB (one order per supplier, one OrderBatch) and
    send each supplier its order right now (not queued: the customer is told "sent"
    only for what WhatsApp really took). Returns (orders, failures): the orders that
    reached their supplier and [{"order_id", "supplier_name", "error"}] for the ones that
    did not (those are cancelled). Returns None on failure, or MERGE_OFFERED when the
    customer already has an open order today (e.g. just placed on the site) and was asked
    whether to add to it.
    """
    from django.contrib.auth import get_user_model
    from apps.catalog.models import Product
    from apps.orders.services import build_order, checkout_lock, get_open_batch
    from .supplier_flow import deliver_orders_now

    user_id = data.get("user_id")
    raw_products = data.get("products")
    region = data.get("region")

    if not user_id or not raw_products or not region:
        return None

    User = get_user_model()
    try:
        user = User.objects.get(id=user_id)
        products = [
            {
                "product": Product.objects.get(id=p["product_id"]),
                "quantity": Decimal(p["quantity"]),
            }
            for p in raw_products
        ]
        with checkout_lock(user):
            open_batch = get_open_batch(user)
            if open_batch is None:
                _batch, orders, _links = build_order(user, region, products)
        if open_batch is not None:
            _offer_merge(phone, user, open_batch, products, region)
            return MERGE_OFFERED
        failures = deliver_orders_now(orders)
        failed_ids = {f["order_id"] for f in failures}
        return [o for o in orders if o.id not in failed_ids], failures
    except Exception as exc:
        logger.error("Failed to build/send confirmed order for user %s: %s", user_id, exc)
        return None


def notify_customer_of_checkout(user, orders) -> None:
    """
    WhatsApp the customer the checkout they just placed on the site — each
    supplier's order number and total. (A WhatsApp checkout already gets
    this in its "✅ אושר!" reply.) Silently skipped without a phone.
    """
    profile = getattr(user, "profile", None)
    if not profile or not profile.phone:
        return
    lines = ["✅ ההזמנה שלך התקבלה ונשלחה לספקים:"]
    total = Decimal(0)
    for order in orders:
        lines.append(f"  • הזמנה #{order.id} — {order.supplier.name} — {order.total_price:.2f}₪")
        total += order.total_price
    if len(orders) > 1:
        lines.append(f'\nסה"כ: {total:.2f}₪ ({len(orders)} ספקים, הזמנה נפרדת לכל ספק)')
    lines.append("\nנעדכן אותך כשכל ספק מאשר.")
    try:
        validators.send_whatsapp_message(validators._local_to_e164(profile.phone), "\n".join(lines))
    except Exception as exc:
        logger.error("Failed to WhatsApp checkout confirmation to user %s: %s", user.id, exc)


def notify_customer_of_additions(user, changes: list, not_added: list) -> None:
    """WhatsApp the customer what a site checkout added to their open order. Skipped without a phone."""
    profile = getattr(user, "profile", None)
    if not profile or not profile.phone:
        return
    try:
        validators.send_whatsapp_message(
            validators._local_to_e164(profile.phone), _format_additions(changes, not_added),
        )
    except Exception as exc:
        logger.error("Failed to WhatsApp order additions to user %s: %s", user.id, exc)


def _resolve_profile(phone: str):
    """Look up a customer Profile by phone; try +972XXXXXXXXX and 0XXXXXXXXX."""
    from apps.users.models import Profile

    profile = Profile.objects.filter(phone=phone).select_related("user").first()
    if not profile and phone.startswith("+972"):
        profile = Profile.objects.filter(phone="0" + phone[4:]).select_related("user").first()
    return profile


def _handle_ambiguous_products(
    phone: str, ambiguous: list, resolved: list, extra: dict = None
) -> HttpResponse:
    """
    Ask which specific product was meant instead of guessing or handing an
    underspecified name to the AI. `resolved` (already-clear items from the
    same message) rides along in the cache so confirming later doesn't lose
    them. `extra` carries modification context (order id, intent, region)
    when this is a change to an existing order rather than a fresh one —
    see save_pending_clarification.
    """
    confirms = [item for item in ambiguous if item.get("confirm")]
    if confirms:
        # Names the system read loosely are checked first, one answer for all of them.
        lines = ["לא הייתי בטוח במה כתבת:"]
        for item in confirms:
            lines.append(f"  • כתבת \"{item['query']}\" — התכוונת ל*{item['candidates'][0]}*?")
        lines.append("\nענה *כן* אם הכול נכון, או *לא* ואז אשמיט אותם (אפשר לשלוח אותם שוב בשם הנכון).")
    else:
        lines = ["איזה בדיוק? יש לנו כמה סוגים:"]
        for item in ambiguous:
            options = ", ".join(c[len(item["query"]):].strip() for c in item["candidates"])
            lines.append(f"  • {item['query']} — {options}")
        lines.append("\nענה עם הסוג (למשל: אדום).")
    save_pending_clarification(phone, resolved, ambiguous, extra=extra)
    validators.send_whatsapp_message(phone, "\n".join(lines) + heard_suffix(phone))
    return HttpResponse(status=200)


def _handle_clarification_reply(phone: str, body: str, raw_state: str) -> HttpResponse:
    from apps.catalog.product_matcher import resolve_clarification

    state = json.loads(raw_state)
    confirms = [item for item in state["ambiguous"] if item.get("confirm")]
    if confirms:
        answer = _normalized_reply(body)
        if answer not in _CONFIRM_ORDER_WORDS and answer not in _DECLINE_WORDS:
            clear_pending_clarification(phone)
            return _handle_ambiguous_products(phone, state["ambiguous"], state["resolved_items"], extra={
                k: state[k] for k in ("context", "batch_id", "intent", "region") if k in state})
        rest = [item for item in state["ambiguous"] if not item.get("confirm")]
        if answer in _CONFIRM_ORDER_WORDS:
            confirmed = [{"product_name": item["candidates"][0], "quantity": item["quantity"]} for item in confirms]
            state = {**state, "ambiguous": rest, "resolved_items": state["resolved_items"] + confirmed}
        else:
            validators.send_whatsapp_message(phone, "בסדר, השמטתי: " + ", ".join(item["query"] for item in confirms))
            state = {**state, "ambiguous": rest}
        raw_state = json.dumps(state)
        if rest:
            # the family questions come next, with what is already clear riding along
            clear_pending_clarification(phone)
            return _handle_ambiguous_products(phone, rest, state["resolved_items"], extra={
                k: state[k] for k in ("context", "batch_id", "intent", "region") if k in state})
    newly_resolved, still_ambiguous = resolve_clarification(body, state["ambiguous"])
    # DecimalEncoder made quantities JSON-safe (str) going into the cache;
    # nothing decodes them back on the way out, so every quantity here is
    # currently a plain string — restore Decimal before it reaches pricing.
    all_resolved = [
        {
            "product_name": item["product_name"], "quantity": Decimal(str(item["quantity"])),
            **({"intent": item["intent"]} if item.get("intent") else {}),
        }
        for item in state["resolved_items"] + newly_resolved
    ]
    extra = {
        k: state[k] for k in ("context", "batch_id", "intent", "region") if k in state
    }

    if still_ambiguous:
        # Partial or unrecognized answer — clear first so re-asking doesn't
        # layer state from two different rounds on top of each other.
        clear_pending_clarification(phone)
        return _handle_ambiguous_products(phone, still_ambiguous, all_resolved, extra=extra)

    clear_pending_clarification(phone)

    if extra.get("context") == "modification":
        return _complete_modification_after_clarification(phone, extra, all_resolved)

    profile = _resolve_profile(phone)
    if not profile:
        validators.send_whatsapp_message(phone, "מספר הטלפון שלך לא רשום במערכת. פנה למנהל.")
        return HttpResponse(status=200)
    return _suggest_and_respond(phone, profile.user, profile, all_resolved)


def _apply_single_modification(
    product, quantity: Decimal, intent: str, batch, region: str,
    order_changes: dict, changes_made: list, blocked: list,
) -> str:
    """
    Apply one customer request about one product to the open checkout `batch`.
    Everything is expressed as a target total of that product in the whole
    checkout (all suppliers, approved or not):

    - "add"    -> total + quantity        ("תוסיף 20", "עוד 20", "גם 20")
    - "update" -> quantity                ("תעדכן ל-50", "במקום 30 תביא 50")
    - "reduce" -> total - quantity        ("תוריד 10", "הקטן ב-10")

    More than today: the difference is added (to the supplier already holding
    the product, else one already on the order, else the cheapest that clears
    its minimum), even if that supplier already approved: it goes in its own
    order, because an approved order isn't silently re-opened. Less than
    today: taken out even after approval and the supplier is just told, unless
    that would push the supplier under its minimum order, in which case
    nothing changes and the customer is told how much more is needed.

    Appends to `order_changes` (one consolidated supplier message per order),
    `changes_made` (what the customer is told) and `blocked` (what couldn't be
    done, and why). Returns "ok", "not_found" (no supplier in the region
    carries it) or "blocked".
    """
    from apps.orders.models import OrderRequest, OrderRequestProduct, SupplierConfirmation
    from apps.orders.services import (
        addition_shortfall, get_or_reopen_supplier_order, pick_supplier_for_addition,
        product_total_in_batch, reduce_product_in_batch,
    )
    from .supplier_flow import fmt_qty, supplier_total_note

    amount = Decimal(str(quantity))
    current = product_total_in_batch(batch, product)
    unit = product.get_unit_display()
    if intent == "reduce":
        if current <= 0:
            blocked.append(f"{product.name}: אין כרגע בהזמנה")
            return "blocked"
        target = max(current - amount, Decimal(0))
    elif intent == "update":
        target = amount
    else:
        target = current + amount
    delta = target - current

    if delta == 0:
        blocked.append(f"{product.name}: כבר {fmt_qty(current)} {unit} בהזמנה, אין שינוי")
        return "blocked"

    if delta < 0:
        changes, problem = reduce_product_in_batch(batch, product, -delta)
        if problem:
            blocked.append(_describe_reduction_problem(product, problem))
            return "blocked"
        for change in changes:
            order = change["order"]
            for line in change["lines"]:
                _record_order_change(order_changes, order, created=False, line=(
                    f"🔽 {product.name}: {fmt_qty(line['old'])} → {fmt_qty(line['new'])} {unit}"
                ), needs_confirmation=change["needs_confirmation"])
            changes_made.append(
                f"הופחת: {product.name} {fmt_qty(current)}→{fmt_qty(target)} {unit} "
                f"({change['lines'][0]['supplier'].name}, הזמנה #{order.id})"
            )
        return "ok"

    supplier, price, reason = pick_supplier_for_addition(batch, product, delta, region)
    if supplier is None:
        if reason != "below_minimum":
            return "not_found"
        shortfall = addition_shortfall(batch, product, delta, region)
        if shortfall:
            blocked.append(
                f"{product.name}: אצל {shortfall[0].name} המינימום להזמנה הוא ₪{shortfall[0].minimum_order:.2f}. "
                f"חסר עוד ₪{shortfall[1]:.2f}. אפשר להוסיף עוד מוצרים בסכום הזה ולשלוח שוב"
            )
        else:
            blocked.append(f"{product.name}: מתחת למינימום של הספק")
        return "blocked"

    order, created, reopened = get_or_reopen_supplier_order(batch, supplier)
    orp, item_created = OrderRequestProduct.objects.get_or_create(
        order_request=order, product=product, supplier=supplier,
        defaults={"quantity": delta, "unit_price": price},
    )
    if not item_created:
        orp.quantity += delta
        orp.save(update_fields=["quantity"])
        SupplierConfirmation.objects.filter(order_request_product=orp).delete()
    _recalc_order_total(order)
    _record_order_change(order_changes, order, created=created, reopened=reopened, line=(
        f"➕ {product.name} x{fmt_qty(delta)} {unit}{supplier_total_note(order, product, delta)}"
    ))
    if intent == "update" and current > 0:
        changes_made.append(
            f"עודכן: {product.name} {fmt_qty(current)}→{fmt_qty(target)} {unit}, נוספו {fmt_qty(delta)} "
            f"({supplier.name}, הזמנה #{order.id})"
        )
    else:
        changes_made.append(f"נוסף: {product.name} x{fmt_qty(delta)} {unit} ({supplier.name}, הזמנה #{order.id})")
    return "ok"


def _describe_reduction_problem(product, problem: dict) -> str:
    reason = problem["reason"]
    if reason == "below_minimum":
        return (
            f"{product.name} לא הופחת: ההזמנה אצל {problem['supplier'].name} תרד ל-₪{problem['after']:.2f}, "
            f"מתחת למינימום של ₪{problem['minimum']:.2f}. חסר עוד ₪{problem['missing']:.2f}. "
            "אפשר להוסיף עוד מוצרים בסכום הזה (או יותר) ולנסות שוב"
        )
    if reason == "would_empty":
        return (
            f"{product.name}: ההפחתה תרוקן לגמרי את ההזמנה אצל {problem['supplier'].name}. "
            "לביטול הזמנה שלמה פנה אלינו"
        )
    return f"{product.name}: אין כרגע בהזמנה"


def _recalc_order_total(order) -> None:
    order.total_price = sum(p.quantity * p.unit_price for p in order.products.all())
    order.save(update_fields=["total_price"])


def _record_order_change(
    order_changes: dict, order, created: bool, line: str, needs_confirmation: bool = True,
    reopened: bool = False,
) -> None:
    entry = order_changes.setdefault(
        order.id,
        {"order": order, "created": created, "reopened": False, "lines": [], "needs_confirmation": False},
    )
    entry["created"] = entry["created"] or created
    entry["reopened"] = entry["reopened"] or reopened
    entry["needs_confirmation"] = entry["needs_confirmation"] or needs_confirmation
    entry["lines"].append(line)


def _dispatch_modification_batches(order_changes: dict, company: str, address: str) -> None:
    """
    One consolidated message per changed order (= per supplier). When
    something in it still needs the supplier's answer, everything still
    unconfirmed in that order is re-registered as pending (not just the
    changed lines, or the supplier's "אישור" would leave the rest of the order
    unconfirmed forever). A pure reduction of what the supplier already
    approved only informs it: no question, and its pending reply (one slot per
    phone, maybe for another order) is left alone.
    """
    from apps.orders.models import OrderRequest
    from .cache import clear_supplier_pending_for_order
    from .supplier_flow import _save_pending_for_order, followup_header, order_breakdown, reopened_header

    for entry in order_changes.values():
        order = entry["order"]
        if order.status == OrderRequest.Status.CANCELLED:
            # Everything in it was reduced away (an addition the customer took back).
            validators.send_whatsapp_message(
                order.supplier.whatsapp_number,
                f"❌ *{company}* ביטל את הזמנה #{order.id}. אין צורך לספק אותה.",
            )
            clear_supplier_pending_for_order(order.supplier.whatsapp_number, order.id)
            continue
        needs_confirmation = entry["needs_confirmation"]
        if entry["reopened"]:
            msg_lines = [reopened_header(order, company)]
        elif entry["created"]:
            msg_lines = [followup_header(order, company) or f"שלום, *{company}* מבקש להזמין (הזמנה #{order.id}):"]
        else:
            msg_lines = [f"📝 *{company}* עדכן הזמנה #{order.id}:"]
        msg_lines += entry["lines"]
        msg_lines.append(order_breakdown(order))
        if needs_confirmation:
            if address:
                msg_lines.append(f"📍 {address}")
            # The buttons fit the situation: a new order may be cancelled as a whole; a change to an
            # order can only be approved or, for an addition, reported as missing; a reduction is
            # approved or refused.
            if entry["created"]:
                prompt, kind = CONFIRM_PROMPT, "actions"
            elif all(line.startswith("🔽") for line in entry["lines"]):
                prompt, kind = REDUCTION_PROMPT, "reduction"
            else:
                prompt, kind = CONFIRM_PROMPT, "addition"
            msg_lines.append(prompt)
            validators.send_with_buttons(
                order.supplier.whatsapp_number, "\n".join(msg_lines), kind, strip=(prompt,),
            )
        else:
            msg_lines.append("\nאין צורך באישור נוסף. זו הקטנה של מה שכבר אישרת.")
            validators.send_whatsapp_message(order.supplier.whatsapp_number, "\n".join(msg_lines))
        if needs_confirmation:
            _save_pending_for_order(order)


def _modification_header(order_changes: dict) -> str:
    """How the customer is told their changes went out."""
    if any(entry["needs_confirmation"] for entry in order_changes.values()):
        return "📨 השינויים נשלחו לספקים לאישור; נעדכן אותך כשהספק יאשר:"
    return "📨 עדכנו את הספקים:"


def _complete_modification_after_clarification(phone: str, extra: dict, resolved_items: list) -> HttpResponse:
    """
    The customer just answered "which one did you mean" for a change to an existing
    order. Everything is now clear: show the whole change and ask for כן / לא.
    """
    from apps.orders.models import OrderBatch

    try:
        batch = OrderBatch.objects.select_related("user__profile").get(id=extra["batch_id"])
    except (OrderBatch.DoesNotExist, KeyError):
        validators.send_whatsapp_message(phone, "לא מצאתי את ההזמנה. נסה שוב.")
        return HttpResponse(status=200)

    return _offer_modification(phone, batch, extra.get("region", "center"), resolved_items, extra.get("intent", "add"))


def _suggest_and_respond(
    phone: str, user, profile, parsed_items: list, is_grace_retry: bool = False
) -> HttpResponse:
    """
    Given fully-resolved {product_name, quantity} items (no ambiguity left to
    ask about), look them up, price the order, and send the scenario/
    confirmation message. Shared by a fresh order and by one whose product
    ambiguity was just cleared up.

    `is_grace_retry` marks the one re-entry that isn't a customer message: the
    MINIMUM_GRACE_SECONDS follow-up scheduled after a basket first failed
    every supplier's minimum (see the cheapest_issues branch below). It decides what happens if the basket *still* doesn't clear a
    minimum — start a fresh grace window (first time) vs. give up and drop it
    (second time), so a customer who never tops up doesn't get held forever.
    """
    from apps.catalog.models import Product
    from apps.orders.services import get_open_batch, suggest_order

    if not hours.customers_open() and not user.is_staff:
        # A basket held for a top-up (or a message still in its window) that comes due after
        # closing is not priced or offered: an offer made now could be confirmed after hours.
        validators.send_whatsapp_message(
            phone, "⏰ " + hours.customer_closed_text() + "\nההזמנה שלא הושלמה לא נשמרה.",
        )
        return HttpResponse(status=200)

    all_products_map = {p.name: p for p in Product.objects.all()}
    products = []
    unrecognized = []
    unrecognized_items = []
    by_name = {}
    for item in parsed_items:
        quantity = Decimal(str(item["quantity"]))
        if quantity == quantity.to_integral_value():
            quantity = quantity.quantize(Decimal(1))  # "15.0" -> 15
        product = all_products_map.get(item["product_name"])
        if product and product.name in by_name:
            by_name[product.name]["quantity"] += quantity  # the same product on two lines is one line
        elif product:
            by_name[product.name] = {"product": product, "quantity": quantity}
            products.append(by_name[product.name])
        else:
            unrecognized.append(item["product_name"])
            unrecognized_items.append({"product_name": item["product_name"], "quantity": str(quantity)})

    if not products:
        validators.send_whatsapp_message(
            phone,
            f"לא זיהיתי מוצרים ידועים בהזמנה.\nלא זוהה: {', '.join(unrecognized)}" + heard_suffix(phone),
        )
        return HttpResponse(status=200)

    # Ordered on the site (or confirmed another offer) while this message was
    # still in its debounce window: ask to add to that order, don't price a second one.
    open_batch = get_open_batch(user)
    if open_batch is not None:
        note = f"⚠️ לא זוהה: {', '.join(unrecognized)}" if unrecognized else ""
        _offer_merge(phone, user, open_batch, products, profile.region, note=note)
        return HttpResponse(status=200)

    try:
        result = suggest_order(user=user, region=profile.region, products=products)
    except ValueError as exc:
        validators.send_whatsapp_message(phone, f"שגיאה בעיבוד ההזמנה: {exc}")
        return HttpResponse(status=200)

    cheapest = result["cheapest"]
    minimum_issues = result.get("minimum_issues", {})
    unavailable_products = result.get("unavailable_products", [])
    cheapest_issues = minimum_issues.get("cheapest", [])
    # One option only: the cheapest basket, if its suppliers all clear their
    # minimum (see services.pick_recommended_scenario).
    from apps.orders.services import pick_recommended_scenario
    recommended = pick_recommended_scenario(result)

    # A product with no supplier at all doesn't kill the rest of a perfectly
    # orderable basket — suggest_order already dropped it from the
    # basket; drop it here too so a later "אישור" doesn't try to build an
    # order against a product no supplier can actually fulfill.
    if unavailable_products:
        products = [p for p in products if p["product"].name not in unavailable_products]

    pending_kwargs = dict(
        products=[{"product_id": p["product"].id, "quantity": str(p["quantity"])} for p in products],
        user_id=user.id,
        region=profile.region,
        minimum_issues=minimum_issues,
        unrecognized=unrecognized_items,
    )

    if recommended:
        save_pending_order(phone, cheapest, **pending_kwargs)
        msg = _format_scenario("ההזמנה שלך", cheapest)
        msg += (
            "\n\n" + ORDER_PROMPT +
            f"ההצעה תקפה {_offer_validity_text(SESSION_TTL)}; אחרי זה צריך לשלוח את ההזמנה מחדש."
        )
    else:
        # Nothing clears the suppliers' minimums — nothing valid to offer yet.
        shortfalls = (
            "⛔ ההזמנה לא עומדת במינימום הזמנה של הספקים:\n\n"
            + _format_scenario("ההזמנה שלך", cheapest)
            + "\n" + _format_minimum_warning(cheapest_issues)
        )
        if is_grace_retry:
            # Already got one grace window and still doesn't clear a minimum —
            # stop holding it open. clear_draft_order isn't needed here: the
            # dispatch task that called us already cleared this generation's
            # draft before calling _suggest_and_respond.
            msg = shortfalls + "\n\nההזמנה בוטלה. שלח הזמנה חדשה כדי לנסות שוב."
        else:
            # Instead of dropping the basket and making the customer start
            # over, hold it as a draft for MINIMUM_GRACE_SECONDS — a follow-up
            # message ("גם 5 חסה") merges into it via the same debounce path a
            # brand-new order uses (save_draft_order), so topping up the
            # quantity or adding a product is enough to clear the minimum
            # without retyping everything already sent.
            generation = save_draft_order(
                phone,
                [{"product_name": p["product"].name, "quantity": p["quantity"]} for p in products],
                ttl=MINIMUM_GRACE_TTL,
            )
            _schedule_draft_dispatch(phone, generation, MINIMUM_GRACE_SECONDS, is_grace_retry=True)
            grace_hours = MINIMUM_GRACE_SECONDS // 3600
            msg = (
                shortfalls
                + f"\n\nההזמנה נשמרת — יש לך {grace_hours} שעות להוסיף עוד מוצרים או כמות כדי "
                "לעמוד במינימום (שלח הודעה נוספת, היא תתווסף להזמנה זו). "
                "אם לא תעדכן, ההזמנה תבוטל אוטומטית."
            )

    unit_notes = cache.get(f"whatsapp_unit_notes:{phone}")
    if unit_notes:
        cache.delete(f"whatsapp_unit_notes:{phone}")
        msg += "\n\n" + "\n".join(unit_notes)
    if unrecognized:
        msg += (f"\n\n⚠️ לא זוהה: {', '.join(unrecognized)}"
                "\n(לא נמצא בקטלוג. אם התכוונת למוצר אחר, ענה *שינוי* וכתוב אותו שוב.)") + heard_suffix(phone)
    if unavailable_products:
        msg += f"\n\n⚠️ אין ספק שיכול לספק: {', '.join(unavailable_products)} (לא נכלל בהזמנה)"

    from .documents import forget_read_text, read_text_for
    read_from_file = read_text_for(phone)
    if read_from_file:
        # The order came from a picture or PDF: say what was read, so a misread line is seen before אישור.
        msg += f"\n\n📷 קראתי מהקובץ:\n{read_from_file}"
        forget_read_text(phone)

    if recommended:
        from django.conf import settings
        # the offer template has a שינוי button; until it is created the old אישור / ביטול one is used
        kind = "offer" if getattr(settings, "WHATSAPP_CONTENT_SID_OFFER", "") else "confirm"
        validators.send_with_buttons(phone, msg, kind, strip=(ORDER_PROMPT,))
    elif not is_grace_retry and "נשמרת" in msg:
        # held under a supplier's minimum: the customer may add products, or cancel it here
        validators.send_with_buttons(phone, msg, "cancelorder")
    else:
        validators.send_whatsapp_message(phone, msg)
    return HttpResponse(status=200)


def _handle_new_order(phone: str, body: str) -> HttpResponse:
    """
    Handle an incoming message that has no pending order — treat as a new
    customer order. Doesn't price or offer anything itself: merges the
    parsed items into a short-lived draft and (re)schedules the debounced
    dispatch, so "20 עגבנייה" followed a moment later by "גם 5 חסה" become
    one order instead of the second message landing on an already-cached
    scenario-choice and getting silently dropped.
    """
    from apps.catalog.models import Product
    from apps.orders.order_parser import AmbiguousProductError, parse_customer_order
    from .cache import DRAFT_DEBOUNCE_SECONDS

    profile = _resolve_profile(phone)
    if not profile:
        validators.send_whatsapp_message(phone, "מספר הטלפון שלך לא רשום במערכת. פנה למנהל.")
        return HttpResponse(status=200)

    product_names = list(Product.objects.values_list("name", flat=True))

    try:
        parsed_items = parse_customer_order(body, product_names)
        _remember_unit_notes(phone, parsed_items, body, product_names)
    except AmbiguousProductError as exc:
        _remember_unit_notes(phone, exc.resolved, body, product_names, exc.ambiguous)
        # Used to answer this immediately, outside the draft/debounce
        # mechanism entirely — but that meant a message sent moments before
        # or after, in the same debounce window, landed in a SEPARATE draft
        # and became a second order. Merge what already resolved into the
        # draft same as usual, stash the ambiguous part alongside it, and
        # let the same debounce dispatch ask about it once the window
        # closes — against the fully-merged basket, not just this message.
        generation = save_draft_order(phone, exc.resolved, ambiguous=exc.ambiguous)
        _schedule_draft_dispatch(phone, generation, DRAFT_DEBOUNCE_SECONDS)
        return HttpResponse(status=200)
    except ValueError:
        validators.send_whatsapp_message(
            phone,
            "לא הצלחתי להבין את ההזמנה.\nנסה לשלוח כגון: 5 קילו עגבניות, 10 קילו גזר" + heard_suffix(phone),
        )
        return HttpResponse(status=200)

    generation = save_draft_order(phone, parsed_items)
    _schedule_draft_dispatch(phone, generation, DRAFT_DEBOUNCE_SECONDS)
    return HttpResponse(status=200)


def _schedule_draft_dispatch(phone: str, generation: int, countdown: int, is_grace_retry: bool = False):
    try:
        from apps.orders.tasks import dispatch_draft_order_task
        if countdown <= 0:
            # No window: price and answer now, inside this request (also no dependence on Celery).
            dispatch_draft_order_task(phone, generation, is_grace_retry=is_grace_retry)
            return
        dispatch_draft_order_task.apply_async(
            args=[phone, generation], kwargs={"is_grace_retry": is_grace_retry}, countdown=countdown,
        )
    except Exception as exc:
        logger.warning("Could not schedule draft dispatch task: %s", exc)


def _handle_order_modification(phone: str, body: str, user, batch) -> HttpResponse:
    """
    A change to the customer's open checkout (OrderBatch): add, set a total, or reduce.
    Nothing is applied here: the customer is shown what was understood and must answer
    כן first (see _offer_modification / _handle_modification_offer_reply).
    """
    from apps.catalog.models import Product
    from apps.catalog.product_matcher import find_ambiguous_group, resolve_alias
    from apps.orders.order_parser import parse_modification_intent

    product_names = list(Product.objects.values_list("name", flat=True))
    parsed = parse_modification_intent(body, product_names)
    intent = parsed["intent"]
    items = parsed["items"]

    if intent == "none" or not items:
        return _handle_new_order(phone, body)

    profile = getattr(user, "profile", None)
    region = profile.region if profile else "center"

    clear, ambiguous, errors = [], [], []
    for item in items:
        product = Product.objects.filter(name=item["product_name"]).first()
        if product is None:
            # The AI does not always hand back the exact catalog name: "עגבניות" for
            # "עגבנייה", or just "בצל" for a customer who wrote "בצל סגול". Fix that here,
            # from the dictionary and from what the customer actually wrote, before
            # reporting "not found" or asking which one.
            fixed = _variant_written_in(item["product_name"], product_names, body)
            if fixed is None and not find_ambiguous_group(item["product_name"], product_names):
                # (a bare family root such as "בצל" is never guessed through an alias: it is asked about)
                fixed = resolve_alias(item["product_name"], product_names)
            if fixed:
                product = Product.objects.filter(name=fixed).first()
        if product:
            clear.append({
                "product_name": product.name, "quantity": item["quantity"], "intent": item.get("intent") or intent,
            })
            continue
        # "בצל" alone isn't a catalog product, only "בצל יבש"/"בצל סגול"/...: ask which one.
        group = find_ambiguous_group(item["product_name"], product_names)
        if group:
            ambiguous.append({"query": item["product_name"], "quantity": item["quantity"], "candidates": group})
        else:
            errors.append(item["product_name"])

    if errors:
        validators.send_whatsapp_message(phone, f"⚠️ לא נמצאו: {', '.join(errors)}" + heard_suffix(phone))
    if ambiguous:
        # The clear items ride along; everything is shown for confirmation once the variant is known.
        return _handle_ambiguous_products(
            phone, ambiguous, clear,
            extra={"context": "modification", "batch_id": batch.id, "intent": intent, "region": region},
        )
    if not clear:
        if not errors:
            validators.send_whatsapp_message(phone, "לא הצלחתי לזהות שינוי בהזמנה. נסה שוב.")
        return HttpResponse(status=200)
    return _offer_modification(phone, batch, region, clear, intent)


def _variant_written_in(name: str, product_names: list, body: str):
    """`name` is the root of several products ("בצל": בצל סגול, בצל ירוק...). If the customer's own
    message names exactly one of them in full, that is the product they meant; otherwise None."""
    from apps.catalog.product_matcher import find_ambiguous_group

    group = find_ambiguous_group(name, product_names)
    if not group:
        return None
    named = [variant for variant in group if variant in body]
    return named[0] if len(named) == 1 else None


MODIFY_PROMPT = "ענה *כן* לביצוע או *לא* כדי לא לשנות כלום."


def _offer_modification(phone: str, batch, region: str, items: list, default_intent: str) -> HttpResponse:
    """Show the customer the change that was understood and wait for כן / לא (buttons)."""
    from apps.catalog.models import Product
    from .supplier_flow import fmt_qty

    products = {p.name: p for p in Product.objects.filter(name__in=[i["product_name"] for i in items])}
    lines = ["זה השינוי שהבנתי בהזמנה הפתוחה שלך:"]
    saved = []
    for item in items:
        product = products.get(item["product_name"])
        intent = item.get("intent") or default_intent
        quantity = Decimal(str(item["quantity"]))
        unit = product.get_unit_display() if product else ""
        if intent == "update":
            lines.append(f"  ✏️ {item['product_name']} — בסך הכול {fmt_qty(quantity)} {unit}")
        elif intent == "reduce":
            lines.append(f"  🔽 {item['product_name']} — פחות {fmt_qty(quantity)} {unit}")
        else:
            lines.append(f"  ➕ {item['product_name']} — עוד {fmt_qty(quantity)} {unit}")
        saved.append({"product_name": item["product_name"], "quantity": quantity, "intent": intent})
    lines.append("\n" + MODIFY_PROMPT)
    save_modification_offer(phone, batch.id, region, saved)
    validators.send_with_buttons(phone, "\n".join(lines), "yesno", strip=(MODIFY_PROMPT,))
    return HttpResponse(status=200)


def _handle_modification_offer_reply(phone: str, body: str):
    """Answer to _offer_modification. Returns None when nothing is waiting, or when the
    reply is neither כן nor לא (the waiting change is dropped and the message handled afresh)."""
    from apps.orders.models import OrderBatch
    from apps.orders.services import before_update_cutoff

    offer = get_modification_offer(phone)
    if not offer:
        return None

    reply = _normalized_reply(body)
    if reply in _DECLINE_WORDS:
        clear_modification_offer(phone)
        validators.send_whatsapp_message(phone, "בסדר, לא שיניתי כלום. ההזמנה הפתוחה נשארת כמו שהיא.")
        return HttpResponse(status=200)
    if reply not in _CONFIRM_WORDS:
        clear_modification_offer(phone)
        return None

    clear_modification_offer(phone)
    batch = OrderBatch.objects.select_related("user__profile").filter(id=offer["batch_id"]).first()
    if batch is None or not before_update_cutoff():
        validators.send_whatsapp_message(phone, "חלון העדכון להזמנה נסגר, לא ביצעתי את השינוי.")
        return HttpResponse(status=200)
    items = [
        {"product_name": i["product_name"], "quantity": Decimal(str(i["quantity"])), "intent": i["intent"]}
        for i in offer["items"]
    ]
    return _apply_modification(phone, batch, offer["region"], items)


def _apply_modification(phone: str, batch, region: str, items: list, default_intent: str = "add") -> HttpResponse:
    """
    Apply the confirmed change to the open checkout and tell the suppliers and the customer.
    The change and the supplier messages are one unit: if a supplier cannot be told (WhatsApp
    refused the message), the change is rolled back and the customer is told it was not made,
    so the order never says something the supplier does not know.
    """
    from django.db import transaction

    profile = getattr(batch.user, "profile", None)
    company = profile.company_name if profile else ""
    address = profile.company_address if profile else ""

    changes_made, errors, blocked = [], [], []
    # One entry per changed order (= per supplier): one consolidated message per supplier,
    # registered as pending, same contract as a fresh order.
    order_changes = {}

    try:
        with transaction.atomic():
            _apply_items(phone, batch, region, items, default_intent, order_changes, changes_made, errors, blocked)
            if changes_made or errors or blocked:
                _dispatch_modification_batches(order_changes, company, address)
    except Exception as exc:
        logger.error("Change to batch %s rolled back, a supplier could not be told: %s", batch.id, exc)
        validators.send_whatsapp_message(
            phone, "❌ לא הצלחנו להודיע לספק על השינוי, ולכן לא ביצעתי אותו. ההזמנה נשארה כמו שהייתה. אפשר לנסות שוב בעוד רגע.",
        )
        return HttpResponse(status=200)

    if not changes_made and not errors and not blocked:
        validators.send_whatsapp_message(phone, "לא הצלחתי לזהות שינוי בהזמנה. נסה שוב.")
        return HttpResponse(status=200)

    reply_lines = []
    if changes_made:
        reply_lines.append(_modification_header(order_changes))
        reply_lines += [f"  • {c}" for c in changes_made]
    if errors:
        reply_lines.append(f"⚠️ לא נמצאו: {', '.join(errors)}")
    if blocked:
        reply_lines.append("⚠️ לא בוצע:")
        reply_lines += [f"  • {b}" for b in blocked]

    validators.send_whatsapp_message(phone, "\n".join(reply_lines))
    return HttpResponse(status=200)


def _apply_items(phone, batch, region, items, default_intent, order_changes, changes_made, errors, blocked) -> None:
    from apps.catalog.models import Product
    from apps.orders.models import OrderRequestProduct

    all_products_map = {p.name: p for p in Product.objects.all()}
    for item in items:
        product = all_products_map.get(item["product_name"])
        if not product:
            errors.append(item["product_name"])
            continue

        # Check the cutoff of the supplier handling this product
        existing_orp = OrderRequestProduct.objects.filter(
            order_request__batch=batch, product=product
        ).select_related("supplier").first()
        if existing_orp:
            cutoff = cache.get(f"supplier_cutoff:{existing_orp.supplier.whatsapp_number}:{existing_orp.order_request_id}")
            if cutoff:
                now = timezone.localtime().time()
                cutoff_time = dtime(*map(int, cutoff.split(":")))
                if now > cutoff_time:
                    message = (
                        f"⛔ לא ניתן לשנות את {product.name} — "
                        f"{existing_orp.supplier.name} קבע שעת הגבלה עד {cutoff}."
                    )
                    if phone:
                        validators.send_whatsapp_message(phone, message)
                    else:
                        blocked.append(message)
                    continue

        result = _apply_single_modification(
            product, item["quantity"], item.get("intent") or default_intent, batch, region,
            order_changes, changes_made, blocked,
        )
        if result == "not_found":
            errors.append(product.name)


# "בטל את ההזמנה", "ביטול הזמנה", "לבטל את כל ההזמנה": a bare "ביטול" is an answer to a question, not this.
_CANCEL_ORDER_RE = re.compile(r"(?:ב[טט]ל|בטלו|לבטל|ביטול)\s+(?:את\s+)?(?:כל\s+)?ה?הזמנה")
CANCEL_ORDER_PROMPT = "ענה *כן* לביטול או *לא* כדי להשאיר אותה. "
_CANCELLABLE = ("pending", "sent", "approved")


def _handle_cancel_order_request(phone: str, body: str):
    """The customer asks to cancel their open order. Returns None when this is not that request."""
    if not _CANCEL_ORDER_RE.search(body):
        return None
    from apps.orders.services import todays_batch

    profile = _resolve_profile(phone)
    batch = todays_batch(profile.user) if profile else None
    if batch is None:
        # Nothing was sent to a supplier yet, but an order may be waiting: held under a
        # minimum (a draft) or an offer waiting for אישור. Cancelling it needs no question.
        from .cache import clear_draft_order, get_draft_order
        if get_draft_order(phone) is not None or cache.get(f"whatsapp_order:{phone}"):
            clear_draft_order(phone)
            cache.delete(f"whatsapp_order:{phone}")
            validators.send_whatsapp_message(phone, "✅ ההזמנה בוטלה. אפשר לשלוח הזמנה חדשה בכל זמן.")
            return HttpResponse(status=200)
        validators.send_whatsapp_message(phone, "אין לך הזמנה פתוחה לביטול.")
        return HttpResponse(status=200)
    orders = list(batch.orders.exclude(status="cancelled").select_related("supplier").order_by("id"))
    cancellable = [o for o in orders if o.status in _CANCELLABLE]
    if not cancellable:
        validators.send_whatsapp_message(
            phone, "ההזמנה כבר יצאה למשלוח או נמסרה, ולכן אי אפשר לבטל אותה כאן. פנה אלינו.",
        )
        return HttpResponse(status=200)
    lines = ["לבטל את כל ההזמנה הפתוחה?"]
    lines += [f"  • הזמנה #{o.id} — {o.supplier.name} — {o.total_price:.2f}₪" for o in cancellable]
    kept = [o for o in orders if o.status not in _CANCELLABLE]
    if kept:
        lines.append("שים לב: " + ", ".join(f"#{o.id}" for o in kept) + " כבר יצאו למשלוח ולא יבוטלו.")
    lines.append(CANCEL_ORDER_PROMPT)
    save_cancel_offer(phone, batch.id)
    validators.send_with_buttons(phone, "\n".join(lines), "yesno", strip=(CANCEL_ORDER_PROMPT,))
    return HttpResponse(status=200)


def _handle_cancel_offer_reply(phone: str, body: str):
    """Answer to _handle_cancel_order_request. None when nothing is waiting or the reply is neither כן nor לא."""
    offer = get_cancel_offer(phone)
    if not offer:
        return None
    reply = _normalized_reply(body)
    if reply in _DECLINE_WORDS:
        clear_cancel_offer(phone)
        validators.send_whatsapp_message(phone, "בסדר, ההזמנה נשארת כמו שהיא.")
        return HttpResponse(status=200)
    if reply not in _CONFIRM_WORDS:
        clear_cancel_offer(phone)
        return None
    clear_cancel_offer(phone)
    return _cancel_open_order(phone, offer["batch_id"])


def cancel_batch_orders(batch, phone=None) -> tuple:
    """
    Cancel every order of the checkout that has not shipped and tell the suppliers who had it.
    `phone` (the customer's WhatsApp number) is only used to forget their open questions.
    Returns (cancelled, told).
    """
    from .cache import clear_customer_questions_for_order, clear_supplier_pending_for_order

    profile = getattr(batch.user, "profile", None)
    company = profile.company_name if profile else ""
    cancelled, told = [], []
    for order in batch.orders.exclude(status="cancelled").select_related("supplier"):
        if order.status not in _CANCELLABLE:
            continue
        was_sent = order.status in ("sent", "approved")
        order.transition_to("cancelled")
        cancelled.append(order)
        if phone:
            clear_customer_questions_for_order(phone, order.id)
        clear_supplier_pending_for_order(order.supplier.whatsapp_number, order.id)
        if was_sent:
            try:
                validators.send_whatsapp_message(
                    order.supplier.whatsapp_number,
                    f"❌ *{company}* ביטל את הזמנה #{order.id}. אין צורך לספק אותה.",
                )
                told.append(order)
            except Exception as exc:
                logger.error("Could not tell %s that order %s was cancelled: %s", order.supplier.name, order.id, exc)
    if phone:
        for key in (f"whatsapp_order:{phone}", f"whatsapp_modification_offer:{phone}", f"whatsapp_merge_offer:{phone}"):
            cache.delete(key)
    return cancelled, told


def _cancel_open_order(phone: str, batch_id: int) -> HttpResponse:
    """Cancel the checkout for the customer who answered כן, and tell them."""
    from apps.orders.models import OrderBatch

    batch = OrderBatch.objects.select_related("user__profile").filter(id=batch_id).first()
    if batch is None:
        validators.send_whatsapp_message(phone, "לא מצאתי את ההזמנה. אולי היא כבר בוטלה.")
        return HttpResponse(status=200)
    cancelled, told = cancel_batch_orders(batch, phone)
    ids = ", ".join(f"#{o.id}" for o in cancelled)
    msg = f"✅ ההזמנה בוטלה ({ids})."
    if told:
        msg += " הספקים עודכנו."
    validators.send_whatsapp_message(phone, msg)
    return HttpResponse(status=200)


def _handle_order_text(phone: str, body: str) -> HttpResponse:
    """
    A message that is neither an answer to a question nor a command: a new order, or a change
    to today's open one. Shared by typed messages and transcribed voice messages (voice.py), so
    both take exactly the same road from here on.
    """
    # Today's order is open for changes until the customers' closing time (hours.py); after that
    # (or with no order today) a message starts a new order.
    from apps.orders.services import before_update_cutoff, todays_batch

    profile = _resolve_profile(phone)
    if profile:
        batch = todays_batch(profile.user)
        if batch:
            if before_update_cutoff():
                return _handle_order_modification(phone, body, profile.user, batch)
            from apps.orders.models import OrderRequest
            ids = ", ".join(
                f"#{order_id}" for order_id in batch.orders
                .exclude(status=OrderRequest.Status.CANCELLED).order_by("id").values_list("id", flat=True)
            )
            validators.send_whatsapp_message(
                phone,
                f"⏰ חלון העדכון להזמנה של היום ({ids}) נסגר ב-{hours.label(hours.customer_window()[1])}. פותח הזמנה חדשה.",
            )

    return _handle_new_order(phone, body)


def _handle_closed_hours(phone: str):
    """
    Outside the customers' hours nothing that orders, changes or confirms an order goes through:
    the customer is told when ordering is open, and whatever was waiting for their answer is
    dropped, so it cannot be confirmed later. Returns None when ordering is open, for staff, and
    for a number that is not a customer (the normal flow says it is not registered).
    Cancelling and the delivery questions are answered before this is reached.
    """
    if hours.customers_open():
        return None
    profile = _resolve_profile(phone)
    if profile is None or profile.user.is_staff:
        return None
    from .cache import clear_draft_order

    clear_modification_offer(phone)
    clear_merge_offer(phone)
    clear_pending_clarification(phone)
    clear_draft_order(phone)
    cache.delete(f"whatsapp_order:{phone}")
    validators.send_whatsapp_message(phone, "⏰ " + hours.customer_closed_text())
    return HttpResponse(status=200)


def _basket_summary(data: dict) -> str:
    """The declined basket as one line, for the note to the admin: "עגבנייה x5, גזר x10"."""
    from apps.catalog.models import Product

    rows = data.get("products") or []
    names = dict(Product.objects.filter(id__in=[r["product_id"] for r in rows]).values_list("id", "name"))
    return ", ".join(f"{names.get(r['product_id'], r['product_id'])} x{r['quantity']}" for r in rows)


def _handle_decline_reason(phone: str, body: str):
    """
    The message after "no" to an order offer: why. Thanked and passed to the admin (a complaint about a
    supplier included) - nothing is changed automatically. A message that is an order, or a skip word,
    is not a reason: the first is handled as an order, the second only closes the question.
    Returns None when no reason was asked for or the message is something else.
    """
    state = get_decline_reason_request(phone)
    if not state:
        return None
    clear_decline_reason_request(phone)
    if cache.get(f"whatsapp_order:{phone}"):
        return None  # a new offer is waiting: this message is an answer to that one
    if _normalized_reply(body) in _SKIP_REASON_WORDS:
        validators.send_whatsapp_message(phone, "בסדר. אפשר לשלוח הזמנה חדשה בכל זמן.")
        return HttpResponse(status=200)

    from apps.catalog.models import Product
    from apps.catalog.product_matcher import match_order_items

    resolved, ambiguous, _rest = match_order_items(body, list(Product.objects.values_list("name", flat=True)))
    if resolved or ambiguous or (re.search(r"\d", body) and len(body.split()) <= 4):
        return None  # a new order (or a short message with a number: most likely one), not a reason

    profile = _resolve_profile(phone)
    who = f"{profile.company_name} ({phone})" if profile else phone
    from .fallback_flow import _notify_admin
    _notify_admin(
        f"ℹ️ לקוח לא אישר הצעת הזמנה: {who}\n"
        f"ההזמנה שנדחתה: {state.get('summary') or '-'}\n"
        f"הסיבה: {body.strip()[:500]}"
    )
    validators.send_whatsapp_message(phone, "תודה, רשמתי ונעביר את זה הלאה. אפשר לשלוח הזמנה חדשה בכל זמן.")
    return HttpResponse(status=200)


_CHANGE_WORDS = {"שינוי", "שנה", "תיקון", "לתקן"}
ORDER_CHANGE_HELP = (
    "כתוב רק מה לשנות, למשל: *50 קילו מלפפון* (מחליף את הכמות) או *10 קילו חציל* (מוסיף מוצר). "
    "כל שאר ההזמנה נשארת כמו שהיא, ואשלח לך הצעה מעודכנת לאישור. *ביטול* מבטל את ההזמנה."
)


_UNIT_WORD_KIND = (
    (re.compile(r"ק\"ג|קג|קילו|גרם"), "kg"), (re.compile(r"יחיד"), "unit"),
    (re.compile(r"חבילה|חבילות"), "pack"), (re.compile(r"אגוד"), "bundle"), (re.compile(r"ארגז"), "box"),
)
_UNIT_NAMES = {"kg": 'ק"ג', "unit": "יחידות", "pack": "חבילות", "bundle": "אגודות", "box": "ארגזים", "gram": "גרם"}


def _unit_notes(items: list) -> list:
    """The customer wrote the quantity in a unit the product is not sold in ("5 קילו חסה"): say what was ordered."""
    from apps.catalog.models import Product

    notes = []
    products = {p.name: p for p in Product.objects.filter(name__in=[i["product_name"] for i in items])}
    for item in items:
        written, product = item.get("unit", ""), products.get(item["product_name"])
        kind = next((k for pattern, k in _UNIT_WORD_KIND if pattern.search(written)), None) if written else None
        if product and kind and kind != product.unit and not (kind == "kg" and product.unit == "gram"):
            qty = item["quantity"].normalize() if hasattr(item["quantity"], "normalize") else item["quantity"]
            notes.append(f"ℹ️ {item.get('label') or product.name} נמכר ב{_UNIT_NAMES.get(product.unit, product.unit)}, לא ב{_UNIT_NAMES[kind]}. "
                         f"רשמתי {qty:f} {_UNIT_NAMES.get(product.unit, product.unit)}. אם התכוונת לכמות אחרת, ענה *שינוי*.")
    return notes


def _remember_unit_notes(phone: str, items: list, body: str = "", product_names=(), ambiguous=()) -> None:
    from apps.catalog.product_matcher import written_units

    units = written_units(body, product_names) if body else {}
    items = [{**item, "unit": item.get("unit") or units.get(item["product_name"], "")} for item in items]
    # a family still to be chosen ("חסה"): the unit is checked against its first variant, all are sold the same way
    items += [{"product_name": a["candidates"][0], "quantity": Decimal(str(a["quantity"])), "unit": a.get("unit") or units.get(a["query"], ""),
               "label": a["query"]} for a in ambiguous if not a.get("confirm")]
    notes = _unit_notes(items)
    if notes:
        key = f"whatsapp_unit_notes:{phone}"
        cache.set(key, list(dict.fromkeys((cache.get(key) or []) + notes)), timeout=1800)


def _handle_order_correction(phone: str, body: str, data: dict) -> HttpResponse:
    """
    The customer pressed שינוי and wrote the lines to change: they replace the same product in the waiting
    offer (or are added), everything else stays, and a new offer is made. Nothing is sent to a supplier.
    """
    from apps.catalog.models import Product
    from apps.orders.order_parser import AmbiguousProductError, parse_customer_order

    profile = _resolve_profile(phone)
    if not profile:
        validators.send_whatsapp_message(phone, "מספר הטלפון שלך לא רשום במערכת. פנה למנהל.")
        return HttpResponse(status=200)
    names = {p.id: p.name for p in Product.objects.filter(id__in=[i["product_id"] for i in data.get("products", [])])}
    base = [{"product_name": names[i["product_id"]], "quantity": Decimal(str(i["quantity"]))}
            for i in data.get("products", []) if i["product_id"] in names]
    base += [{"product_name": u["product_name"], "quantity": Decimal(str(u["quantity"]))} for u in data.get("unrecognized", [])]

    def merged(changes):
        by_name = {item["product_name"]: item for item in base}
        for change in changes:
            by_name[change["product_name"]] = {"product_name": change["product_name"], "quantity": change["quantity"]}
        return list(by_name.values())

    try:
        changes = parse_customer_order(body, list(Product.objects.values_list("name", flat=True)))
    except AmbiguousProductError as exc:
        cache.delete(f"whatsapp_order:{phone}")
        cache.delete(f"whatsapp_order_edit:{phone}")
        return _handle_ambiguous_products(phone, exc.ambiguous, merged(exc.resolved))
    except ValueError:
        validators.send_whatsapp_message(phone, "לא הבנתי מה לשנות. " + ORDER_CHANGE_HELP)
        return HttpResponse(status=200)
    cache.delete(f"whatsapp_order:{phone}")
    cache.delete(f"whatsapp_order_edit:{phone}")
    return _suggest_and_respond(phone, profile.user, profile, merged(changes))


def _handle_user_flow(phone: str, body: str) -> HttpResponse:
    delivery_response = _handle_delivery_flow(phone, body)
    if delivery_response is not None:
        return delivery_response

    cancel_offer_response = _handle_cancel_offer_reply(phone, body)
    if cancel_offer_response is not None:
        return cancel_offer_response
    cancel_request_response = _handle_cancel_order_request(phone, body)
    if cancel_request_response is not None:
        return cancel_request_response

    fallback_response = _handle_fallback_approval(phone, body)
    if fallback_response is not None:
        return fallback_response

    reroute_grace_response = _handle_reroute_grace_topup(phone, body)
    if reroute_grace_response is not None:
        return reroute_grace_response

    reason_response = _handle_decline_reason(phone, body)
    if reason_response is not None:
        return reason_response

    closed_response = _handle_closed_hours(phone)
    if closed_response is not None:
        return closed_response

    # Before the pending-offer check, so its "כן" isn't taken as confirming an offer.
    modification_response = _handle_modification_offer_reply(phone, body)
    if modification_response is not None:
        return modification_response

    merge_response = _handle_merge_offer_reply(phone, body)
    if merge_response is not None:
        return merge_response

    clarify_raw = get_pending_clarification(phone)
    if clarify_raw:
        return _handle_clarification_reply(phone, body, clarify_raw)

    key = f"whatsapp_order:{phone}"
    raw = cache.get(key)

    if not raw:
        if _is_bare_confirmation(body):
            validators.send_whatsapp_message(
                phone,
                "⏰ אין כרגע הזמנה שממתינה לאישור. "
                f"ההצעה תקפה {_offer_validity_text(SESSION_TTL)} מרגע שנשלחה, "
                "ואם עבר הזמן צריך לשלוח את ההזמנה מחדש.",
            )
            return HttpResponse(status=200)

        return _handle_order_text(phone, body)

    data = json.loads(raw)
    cheapest = data["cheapest"]

    if _normalized_reply(body) in _CHANGE_WORDS:
        cache.set(f"whatsapp_order_edit:{phone}", 1, timeout=SESSION_TTL)
        validators.send_whatsapp_message(phone, ORDER_CHANGE_HELP)
        return HttpResponse(status=200)
    if cache.get(f"whatsapp_order_edit:{phone}") and _normalized_reply(body) not in (_CONFIRM_ORDER_WORDS | _DECLINE_WORDS):
        return _handle_order_correction(phone, body, data)

    if _normalized_reply(body) in _DECLINE_WORDS:
        cache.delete(key)
        save_decline_reason_request(phone, _basket_summary(data))
        validators.send_whatsapp_message(phone, ASK_REASON_TEXT)
        return HttpResponse(status=200)

    # Only an explicit confirmation places the order. Any other text leaves the offer as it is
    # (its time is not extended) and says what the answers are: nothing is sent to a supplier.
    if _normalized_reply(body) not in _CONFIRM_ORDER_WORDS:
        validators.send_whatsapp_message(phone, UNCLEAR_REPLY_TEXT)
        return HttpResponse(status=200)

    chosen = cheapest
    label = "ההזמנה"

    minimum_issues = data.get("minimum_issues", {})
    scenario_issues = minimum_issues.get("cheapest", [])
    if scenario_issues:
        # Clear the pending order so the customer's next message (a renewed,
        # larger order — as this warning instructs them to send) is parsed as
        # a fresh order by _handle_new_order, instead of being reinterpreted
        # as a stale א/ב scenario choice against the old (too-small) totals.
        cache.delete(key)
        msg = _format_minimum_warning(scenario_issues)
        msg += "\n\nשלח הזמנה מחודשת עם כמויות גדולות יותר כדי לעמוד במינימום."
        validators.send_whatsapp_message(phone, msg)
        return HttpResponse(status=200)

    cache.delete(key)
    result = _build_and_send_confirmed_order(data, phone)
    if result == MERGE_OFFERED:
        return HttpResponse(status=200)

    orders, failures = result if result else ([], [])
    if orders:
        confirm = _format_scenario(f"✅ אושר! {label}", chosen)
        # One order per supplier — tell the customer each order number, so
        # later messages ("הזמנה #41 יצאה למשלוח") map back to something.
        confirm += "\n\nנשלח לספקים:"
        for order in orders:
            confirm += f"\n  • הזמנה #{order.id} — {order.supplier.name}"
        if failures:
            confirm += "\n\n❌ לא הצלחנו לשלוח לספקים הבאים, וההזמנה אליהם בוטלה. אפשר לשלוח אותה שוב:"
            for failure in failures:
                confirm += f"\n  • {failure['supplier_name']}"
    elif failures:
        confirm = (
            "❌ לא הצלחנו לשלוח את ההזמנה לספקים (" + ", ".join(f["supplier_name"] for f in failures)
            + "), ולכן היא לא נשמרה. אפשר לשלוח אותה שוב בעוד רגע."
        )
    else:
        confirm = "❌ אירעה שגיאה בעיבוד ההזמנה. אנא נסה שנית או פנה לתמיכה."
    if orders:
        validators.send_with_buttons(phone, confirm, "cancelorder")
    else:
        validators.send_whatsapp_message(phone, confirm)

    return HttpResponse(status=200)
