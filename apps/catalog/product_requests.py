"""
A supplier's new product, waiting for the admin. The admin gets a WhatsApp message and answers
"אישור 7" / "דחה 7" (the number is the request's id; with a single request waiting the number can be left
out). "אישור 7 חסה אדומה" approves it under another name, "אישור 7 אגודה" sets the unit.
Approving adds the product to the catalog and sets the supplier's price; the supplier is told either way.
"""
import logging
import re
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from .models import Product, ProductAlias, ProductRequest, SupplierProduct, Unit

logger = logging.getLogger(__name__)

UNIT_WORDS = {
    'ק"ג': Unit.KG, "קג": Unit.KG, "קילו": Unit.KG, "גרם": Unit.GRAM, "יחידה": Unit.UNIT, "יחידות": Unit.UNIT,
    "ארגז": Unit.BOX, "אגודה": Unit.BUNDLE, "חבילה": Unit.PACK,
}
_APPROVE = {"אישור", "אשר", "מאשר", "כן"}
_REJECT = {"דחה", "דחייה", "דחיה", "לא", "דחי"}
_COMMAND = re.compile(r"^\s*(\S+)(?:\s+(\d+))?(?:\s+(.*))?$")


def admin_number() -> str:
    from apps.orders.whatsapp.validators import _normalize_phone

    raw = (getattr(settings, "ADMIN_WHATSAPP_NUMBER", "") or "").replace("whatsapp:", "").strip()
    return _normalize_phone(raw) if raw else ""


def is_admin_phone(phone: str) -> bool:
    number = admin_number()
    return bool(number) and phone == number


def create_requests(supplier, entries: list) -> list:
    """One pending request per new product ({"name", "price", "unit"?}); the admin is told once."""
    requests = []
    for entry in entries:
        try:
            price = Decimal(str(entry["price"]))
        except Exception:
            continue
        if price <= 0 or not entry.get("name"):
            continue
        requests.append(ProductRequest.objects.create(
            supplier=supplier, name=entry["name"][:100], price=price, unit=entry.get("unit") or Unit.KG,
        ))
    if requests:
        _notify_admin(supplier, requests)
    return requests


def _notify_admin(supplier, requests: list) -> None:
    number = admin_number()
    if not number:
        logger.warning("ADMIN_WHATSAPP_NUMBER לא מוגדר — לא נשלחה בקשה למוצר חדש")
        return
    from apps.orders.whatsapp import validators

    lines = [f"🆕 *בקשה למוצר חדש מהספק {supplier.name}*", ""]
    for r in requests:
        lines.append(f"#{r.id} — {r.name}: ₪{r.price} ל{r.get_unit_display()}")
    lines += [
        "",
        "ענה *אישור <מספר>* להוספה לקטלוג, או *דחה <מספר>*.",
        "אפשר לתקן שם או יחידה: *אישור 7 חסה אדומה*, *אישור 7 אגודה*.",
    ]
    try:
        validators.send_whatsapp_message(number, "\n".join(lines))
    except Exception as exc:
        logger.error("Failed to send the new-product request to the admin: %s", exc)


def _tell_supplier(request: ProductRequest, text: str) -> None:
    from apps.orders.whatsapp import validators

    try:
        validators.send_whatsapp_message(request.supplier.whatsapp_number, text)
    except Exception as exc:
        logger.error("Failed to tell supplier %s about product request %s: %s", request.supplier_id, request.id, exc)


def decide(request: ProductRequest, approve: bool, name: str = "", unit: str = "") -> str:
    """Approve (adding the product and the supplier's price) or reject; returns what to tell the admin."""
    request.decided_at = timezone.now()
    if not approve:
        request.status = ProductRequest.Status.REJECTED
        request.save()
        _tell_supplier(request, f"המוצר החדש \"{request.name}\" לא אושר ולכן לא נוסף. המחיר שלו לא עודכן.")
        return f"נדחה: {request.name}"
    final = (name or request.name).strip()
    product, created = Product.objects.get_or_create(name=final, defaults={"unit": unit or request.unit})
    SupplierProduct.objects.update_or_create(
        supplier=request.supplier, product=product, defaults={"price_per_unit": request.price},
    )
    if final != request.name and not ProductAlias.objects.filter(alias=request.name).exists():
        ProductAlias.objects.create(product=product, alias=request.name)  # next time the supplier's spelling just works
    request.status = ProductRequest.Status.APPROVED
    request.final_name = final
    request.save()
    _tell_supplier(request, f"✅ המוצר החדש אושר ונוסף: {final}, מחיר {request.price}₪.")
    return f"אושר: {final} ({'נוסף לקטלוג' if created else 'כבר היה בקטלוג, רק המחיר עודכן'})"


def handle_admin_reply(body: str):
    """The admin's answer to a product request. Returns the text to send back, or None when it is not one."""
    match = _COMMAND.match(body or "")
    if not match:
        return None
    word, number, rest = match.group(1).strip("!.").casefold(), match.group(2), (match.group(3) or "").strip()
    if word in _APPROVE:
        approve = True
    elif word in _REJECT:
        approve = False
    else:
        return None
    pending = ProductRequest.objects.filter(status=ProductRequest.Status.PENDING)
    if number:
        request = pending.filter(id=int(number)).first()
        if request is None:
            return f"אין בקשה ממתינה מספר {number}." if pending.exists() else None
    else:
        waiting = list(pending[:2])
        if not waiting:
            return None
        if len(waiting) > 1:
            return "יש כמה בקשות ממתינות. כתוב עם המספר, למשל: *אישור 7*."
        request = waiting[0]
    unit = ""
    words = rest.split()
    if words and words[-1] in UNIT_WORDS:
        unit, rest = UNIT_WORDS[words[-1]], " ".join(words[:-1]).strip()
    return decide(request, approve, name=rest, unit=unit)
