"""
Before a supplier's price list read from a file is shown for אישור, every name the system is not sure of is
asked about, one question at a time, the way a customer is asked "איזה פלפל?":

  family   "פלפל 9"      a family root with no kind (פלפל, בצל): which one? (never guessed)
  confirm  "חסא 4"       a name the system matched loosely: did you mean "חסה"?
  new      "תפוז 6"      nothing like it in the catalog: is it a new product? (yes → the admin must approve it)

The answers change the pending list (cache supplier_doc_prices:{phone}); nothing is written to the
catalog or to prices until the supplier's final אישור, and a new product only after the admin approves it.
"""
import difflib
import re
from decimal import Decimal, InvalidOperation

from apps.catalog.product_matcher import _match_candidate, _normalize, list_ambiguous_families

_YES = {"כן", "נכון", "בטח", "yes", "כן כן", "👍"}
_NO = {"לא", "no", "ממש לא"}
_SKIP = {"דלג", "דלג עליו", "ביטול", "בטל", "תדלג"}
_UNIT_WORDS = {"קג", "ק", "ג", "קילו", "לקג", "ליחידה", "יחידה", "לאגודה", "אגודה", "ארגז", "גרם", "חבילה", "שח", "ש", "ח"}
_CLOSE_CUTOFF = 0.6


def _words(text: str) -> list:
    return [w for w in re.findall(r"[א-תa-z]+", _normalize(text or "")) if w not in _UNIT_WORDS]


def clean_name(original: str) -> str:
    """The supplier's own text for a product, without its price and unit."""
    return " ".join(_words(original))


def _is_bare_root(original: str, root: str) -> bool:
    text = " ".join(_words(original))
    base = _normalize(root)
    return text in {base, base + "ים", base + "ות", "ה" + base}


def _valid_price(value) -> bool:
    try:
        return Decimal(str(value).strip()) > 0
    except (InvalidOperation, ValueError):
        return False


def _price_from_message(original: str, message: str):
    """The model sometimes loses the price of a line it could not match: read it back from the text."""
    if not original or not message:
        return ""
    found = re.search(re.escape(original.strip()) + r"[^\d\n,]{0,8}(\d+(?:[.,]\d+)?)", message)
    return found.group(1).replace(",", ".") if found else ""


def build_questions(resolved: dict, product_names, message: str = "") -> tuple:
    """
    (resolved without the unsure names, questions). Every item whose name is a guess, a bare family root or not
    in the catalog becomes a question; an unmatched line with a close catalog name asks "did you mean?" first.
    """
    names = list(product_names)
    known = set(names)
    families = list_ambiguous_families(names)
    root_of = {variant: root for root, variants in families.items() for variant in variants}

    items, questions = [], []
    unmatched = list(resolved.get("unmatched", []))
    for item in resolved["items"]:
        name = item.get("product_name", "")
        original = item.get("original") or name
        if name not in known:
            unmatched.append({"original": original, "price": item.get("price", "")})
            continue
        # a variant ("פלפל אדום") or a generic item named like its own family ("חסה" beside "חסה קיסר"...)
        root = root_of.get(name) or (name if name in families else None)
        if root and _is_bare_root(original, root):
            questions.append({"kind": "family", "item": len(items), "root": root, "candidates": families[root],
                              "original": original, "price": item.get("price", "")})
        elif item.get("confidence") == "fuzzy" and _normalize(clean_name(original)) != _normalize(name):
            questions.append({"kind": "confirm", "item": len(items), "name": name, "original": original})
        items.append(dict(item))

    no_price = []
    for entry in unmatched:
        original = entry.get("original", "")
        price = entry.get("price", "")
        if not _valid_price(price):
            price = _price_from_message(clean_name(original) or original, message)
        if not _valid_price(price):
            # a header or a line without a price: nothing to update or to ask the admin about. A line with
            # digits is shown as not understood; a plain header ("מוצר מחיר") is left out.
            if re.search(r"\d", original):
                no_price.append(entry)
            continue
        guess = difflib.get_close_matches(clean_name(original), names, n=1, cutoff=_CLOSE_CUTOFF)
        if guess:
            questions.append({"kind": "confirm_unmatched", "name": guess[0], "original": original, "price": price})
        else:
            questions.append({"kind": "new", "original": original, "price": price})

    return {**resolved, "items": items, "unmatched": no_price}, questions


def question_text(q: dict) -> str:
    original = q.get("original", "")
    if q["kind"] == "family":
        options = ", ".join(c[len(q["root"]):].strip() for c in q["candidates"])
        return (f"כתוב \"{original}\" ({q['price']}₪). איזה {q['root']} זה? {options}\n"
                "ענה עם הסוג, או *דלג* כדי לא לעדכן אותו.")
    if q["kind"] in ("confirm", "confirm_unmatched"):
        return f"כתוב \"{original}\". התכוונת ל*{q['name']}*? ענה *כן* או *לא*."
    return (f"\"{original}\" ({q['price']}₪) לא נמצא אצלנו בקטלוג. זה הירק שרצית באמת?\n"
            "אם זה מוצר חדש ענה *כן* — הוא יועבר לאישור המנהל, והמחיר יתעדכן אחרי שיאשר. "
            "ענה *לא* כדי לדלג עליו.")


def answer(state: dict, reply: str):
    """
    Applies the supplier's reply to the first open question. Returns True when it was answered (the question is
    removed), False when the reply was not an answer to it.
    """
    q = state["questions"][0]
    text = _normalize(reply.strip().strip("!.").strip())
    items = state["resolved"]["items"]
    done = True

    if q["kind"] == "family":
        if text in _SKIP or text in _NO:
            items[q["item"]]["skip"] = True
        else:
            match = _match_candidate({"query": q["root"], "candidates": q["candidates"]}, text)
            if match is None:
                return False
            items[q["item"]]["product_name"] = match
            items[q["item"]]["confidence"] = "exact"
    elif q["kind"] == "confirm":
        if text in _YES:
            items[q["item"]]["confidence"] = "exact"
        elif text in _NO:
            items[q["item"]]["skip"] = True
            state["questions"].insert(1, {"kind": "new", "original": q["original"],
                                          "price": items[q["item"]].get("price", "")})
        else:
            return False
    elif q["kind"] == "confirm_unmatched":
        if text in _YES:
            items.append({"product_name": q["name"], "price": q["price"], "original": q["original"], "confidence": "exact"})
        elif text in _NO:
            state["questions"].insert(1, {"kind": "new", "original": q["original"], "price": q["price"]})
        else:
            return False
    else:  # new
        if text in _YES:
            state.setdefault("new_products", []).append({"name": clean_name(q["original"]) or q["original"], "price": q["price"]})
        elif text not in _NO and text not in _SKIP:
            return False
    state["questions"].pop(0)
    return done
