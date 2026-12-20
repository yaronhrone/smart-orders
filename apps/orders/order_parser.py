import logging
import re
from decimal import Decimal, InvalidOperation

from apps.catalog.product_matcher import (
    _normalize, aliases_of, find_ambiguous_group, list_ambiguous_families, match_order_items, resolve_alias,
)
from core import llm

logger = logging.getLogger(__name__)

def _get_client():
    """The OpenAI-SDK client (OpenAI or DeepSeek); unused when LLM_PROVIDER=anthropic. See core/llm.py."""
    return llm.openai_client()


class AmbiguousProductError(Exception):
    """
    Raised instead of guessing (or asking the AI to guess) when a segment
    names a product family rather than a specific catalog item — "תפוח אדמה"
    when only "תפוח אדמה אדום"/"תפוח אדمה לבן" exist. Carries both what
    couldn't be resolved and what already was, so the caller can ask about
    just the ambiguous part without losing the rest of the order.
    """
    def __init__(self, ambiguous: list, resolved: list):
        self.ambiguous = ambiguous
        self.resolved = resolved
        super().__init__(f"{len(ambiguous)} ambiguous product(s)")


def _to_decimal_items(raw_items: list) -> list:
    """{'product_name', 'quantity': str} -> same, quantity parsed to Decimal. Drops unparsable/non-positive entries."""
    result = []
    for entry in raw_items:
        name = str(entry.get("product_name", "")).strip()
        qty_raw = str(entry.get("quantity", "")).strip()
        if not name or not qty_raw:
            continue
        try:
            qty = Decimal(qty_raw)
            if qty <= 0:
                continue
        except InvalidOperation:
            continue
        item = {"product_name": name, "quantity": qty}
        if entry.get("unit"):
            item["unit"] = str(entry["unit"]).strip()
        result.append(item)
    return result


# Words that mean a change is NOT a plain addition ("set the total", "take away"): only the AI
# reads those reliably. Words that mean "more" can be dropped: a bare quantity is an addition.
_CHANGE_CUES = (
    "תעדכן", "עדכן", "שנה", "תשנה", "תהפוך", "תקטין", "הקטן", "תוריד", "הורד", "תפחית", "הפחת",
    "פחות", "במקום", "תגדיל", "הגדל", "ל-", "בטל",
)
_ADD_CUES = ("תוסיף", "תוסיפו", "הוסף", "הוסיפו", "בבקשה", "גם", "עוד")


def _modification_from_dictionary(message: str, product_names: list):
    """
    The cheap first pass for a change to an open order: when every part of the message is a
    quantity next to a name the dictionary knows (exact name or alias), and nothing says
    "update the total" or "reduce", it is a plain addition and needs no AI. Returns the
    parsed dict, or None when the AI is needed.
    """
    if any(cue in message for cue in _CHANGE_CUES):
        return None
    cleaned = message
    for cue in _ADD_CUES:
        cleaned = re.sub(rf"(?<![\u0590-\u05FF]){cue}(?![\u0590-\u05FF])", " ", cleaned)
    resolved, ambiguous, remaining = match_order_items(cleaned, product_names)
    if remaining or not (resolved or ambiguous):
        return None
    items = []
    for entry in resolved:
        items.append({"product_name": entry["product_name"], "quantity": Decimal(str(entry["quantity"])), "intent": "add"})
    for entry in ambiguous:  # a family root: the caller asks which one
        items.append({"product_name": entry["query"], "quantity": Decimal(str(entry["quantity"])), "intent": "add"})
    return {"intent": "add", "items": items} if items else None


def parse_modification_intent(message: str, product_names: list) -> dict:
    """
    Detects if message is a modification to an existing order.
    Returns {"intent": "add"|"update"|"none", "items": [{"product_name": str, "quantity": Decimal}]}.
    The dictionary is tried first (see _modification_from_dictionary); the AI only reads what it cannot.
    """
    from_dictionary = _modification_from_dictionary(message, product_names)
    if from_dictionary is not None:
        llm.note_parse("modification_parse", used_ai=False, items=len(from_dictionary["items"]))
        return from_dictionary
    llm.note_parse("modification_parse", used_ai=True)
    known = ", ".join(product_names) if product_names else "—"

    # "פלפל" isn't itself a catalog product — only "פלפל אדום"/"פלפל ירוק"/...
    # are (same family-root ambiguity parse_customer_order asks about for a
    # fresh order, via find_ambiguous_group). Told only to match against known
    # names, the model used to just pick a variant on its own — spell the
    # families out and require it to hand back the bare root instead, so the
    # caller's own find_ambiguous_group check (which only fires when the
    # returned name ISN'T an existing product) actually gets a chance to ask.
    families = list_ambiguous_families(product_names)
    families_note = ""
    if families:
        family_lines = "\n".join(
            f"  - \"{root}\" could mean: {', '.join(variants)}" for root, variants in families.items()
        )
        families_note = (
            "\nSome names above are ambiguous family roots covering several specific variants:\n"
            f"{family_lines}\n"
            "If the customer used one of these root terms WITHOUT naming a specific variant, "
            "return the root text itself as product_name — do NOT guess or default to one of "
            "the variants.\n"
        )

    prompt = (
        "You are an order-modification parser for a Hebrew vegetable ordering system.\n"
        "The customer already has an open order. For EACH product they mention, decide the action "
        "and what the quantity means:\n"
        "1. 'add' — MORE of it on top of what they already have. quantity = the amount to ADD. "
        "Cues: תוסיף, הוסף, עוד, גם, תביא עוד, תגדיל ב-X. A product with a quantity and NO other cue "
        "(for example 'עגבניות 20' or '50 עגבניות') is ALWAYS 'add', whatever the number: when unsure, "
        "choose 'add', which never removes anything the customer already has.\n"
        "2. 'update' — change the TOTAL. quantity = the NEW TOTAL. "
        "Cues: תעדכן ל-X, שנה ל-X, תהפוך ל-X, תקטין ל-X, במקום 30 תביא 50 (total 50).\n"
        "3. 'reduce' — LESS of it. quantity = the amount to REMOVE. "
        "Cues: תוריד X, תפחית X, תקטין ב-X, X פחות.\n"
        "4. 'none' (top-level only) — the message is not a request to change the order "
        "(a question, thanks, a greeting).\n"
        "Examples (product known as עגבניה):\n"
        '  "תוסיף 20 קילו עגבניות" -> add 20\n'
        '  "גם 20 עגבניות" -> add 20\n'
        '  "עגבניות 20" -> add 20\n'
        '  "50 עגבניות" -> add 50\n'
        '  "תגדיל את העגבניות ב-10" -> add 10\n'
        '  "תעדכן עגבניות ל-50" -> update 50\n'
        '  "במקום 30 עגבניות תביא 50" -> update 50\n'
        '  "תקטין את העגבניות ל-20" -> update 20\n'
        '  "תוריד 10 קילו עגבניות" -> reduce 10\n'
        '  "תוסיף 20 עגבניות ותעדכן מלפפונים ל-15" -> add עגבניה 20 AND update מלפפון 15\n'
        "Match product names to known products using fuzzy Hebrew matching, but always return "
        "the exact known product name from the list above, never a paraphrase or synonym — "
        "the caller looks it up by exact string match against the known list.\n"
        f"{families_note}"
        "Return ONLY JSON: "
        '{"intent": "add"|"update"|"reduce"|"none", "items": '
        '[{"product_name": "...", "quantity": "5.0", "action": "add"|"update"|"reduce"}]}\n'
        f"Message: {message}"
    )
    try:
        data = llm.complete_json(prompt, _get_client, kind="modification_parse", message=message)
    except Exception as exc:
        logger.error("AI modification parsing failed: %s", exc)
        return {"intent": "none", "items": []}

    actions = ("add", "update", "reduce")
    intent = data.get("intent", "none")
    raw_items = data.get("items", [])
    items = []
    for entry in raw_items:
        name = entry.get("product_name", "").strip()
        qty_raw = str(entry.get("quantity", "")).strip()
        if not name or not qty_raw:
            continue
        try:
            qty = Decimal(qty_raw)
        except InvalidOperation:
            continue
        if qty > 0:
            # Each product carries its own action (a message can mix "add X" and
            # "update Y to N"); fall back to the message-level intent, then "add".
            action = entry.get("action") if entry.get("action") in actions else (intent if intent in actions else "add")
            items.append({"product_name": name, "quantity": qty, "intent": action})

    if intent not in actions:
        intent = "none"
    elif items:
        intent = items[0]["intent"]
    return {"intent": intent, "items": items}


def _was_named(variant: str, root: str, haystack: str) -> bool:
    """The customer's own words point at this variant: its distinguishing part, or an alias for it."""
    return _normalize(variant[len(root):]) in haystack or any(alias in haystack for alias in aliases_of(variant))


_FINAL_LETTERS = str.maketrans("ןםץףך", "נמצפכ")


def _stems(text: str) -> set:
    """Words of a name without plural/feminine endings and final letters: עגבניות == עגבנייה, לימונים == לימון."""
    words = []
    for word in _normalize(text).translate(_FINAL_LETTERS).split():
        stem = re.sub(r"(ים|ות|ה|י)+$", "", word)
        words.append(stem or word)
    return set(words)


def _is_the_same_name(written: str, name: str, known) -> bool:
    """
    What the customer wrote is the product's own name, an alias chosen for it, the same words with a plural ending,
    or the name plus a describing word ("גזר רגיל"). Anything else ("מלפפן") is a loose reading worth asking about.
    """
    if _normalize(written) == _normalize(name) or resolve_alias(written, known) == name:
        return True
    written_stems, name_stems = _stems(written), _stems(name)
    return bool(written_stems) and (name_stems <= written_stems or written_stems <= name_stems)


def _ask_instead_of_guess(ai_items: list, product_names: list, message: str):
    """
    The AI does not always leave a family question alone. A customer who says "חסה" or
    "תפוחי אדמה" named a family, not a product, and the AI either hands back the bare root (not a
    catalog product, so the order would end with "not recognized") or picks a variant nobody
    named ("תפוחי אדמה" -> "תפוח אדמה לבן", silently ordering the wrong potato). Both become the
    same question a family root gets from the dictionary: which one?
    A variant counts as named when its distinguishing part ("לבן") appears in the message, or when the
    customer used an alias chosen for exactly that product ("תפוחי אדמה" is white potato in the
    alias list: the same answer the dictionary gives to a written order).
    Returns (items to keep, ambiguous entries); entries with a bad quantity are dropped, as before.
    """
    families = list_ambiguous_families(product_names)
    root_of = {variant: root for root, variants in families.items() for variant in variants}
    haystack = _normalize(message)
    known = set(product_names)
    kept, ambiguous = [], []
    for entry in ai_items:
        name = str(entry.get("product_name", "")).strip()
        try:
            quantity = Decimal(str(entry.get("quantity", "")).strip())
        except InvalidOperation:
            continue
        if not name or quantity <= 0:
            continue
        query, candidates = name, None
        if name in known:
            root = root_of.get(name)
            if root and not _was_named(name, root, haystack):
                query, candidates = root, families[root]  # a variant nobody named: the AI guessed
        else:
            candidates = find_ambiguous_group(name, product_names)  # the bare root, asked about as written
        written = str(entry.get("written", "")).strip()
        if candidates and not (name in known) and written:
            # the AI handed back the bare root, but the customer's own words name one variant ("תפוח אדמה לבן")
            named = [v for v in candidates if _normalize(v[len(name):]) and _normalize(v[len(name):]) in _normalize(written)]
            if len(named) == 1:
                kept.append({"product_name": named[0], "quantity": quantity})
                continue
        if candidates:
            ambiguous.append({"query": query, "quantity": quantity, "candidates": candidates,
                              "unit": str(entry.get("unit", "") or "").strip()})
        elif name in known and written and not _is_the_same_name(written, name, known):
            # the AI read a misspelling (or something else) as this product: the customer is asked, not assumed
            ambiguous.append({"query": written, "quantity": quantity, "candidates": [name], "confirm": True})
        else:
            kept.append({"product_name": name, "quantity": quantity, "unit": str(entry.get("unit", "") or "").strip()})
    return kept, ambiguous


def parse_customer_order(message: str, product_names: list) -> list:
    """
    Extracts products and quantities from a free-text customer order message.
    Returns [{"product_name": str, "quantity": Decimal}].
    Raises ValueError("no_items") if nothing extracted.
    Raises ValueError("AI parsing failed: ...") on OpenAI error.
    Raises AmbiguousProductError if a segment names a product family rather
    than a specific catalog item ("תפוח אדמה" when only the אדום/לבן variants
    exist) — asking which one is cheap and instant; guessing isn't.

    Segments that resolve via the exact/alias dictionary (data/product_aliases.json)
    skip the AI entirely — only what's left over goes to OpenAI. If everything
    resolves via the dictionary, no AI call is made at all.
    """
    dict_resolved, ambiguous, remaining_message = match_order_items(message, product_names)
    llm.note_parse(
        "order_parse", used_ai=bool(remaining_message),
        dictionary=len(dict_resolved), ambiguous=len(ambiguous),
        left_for_ai=len([s for s in remaining_message.split(",") if s.strip()]),
    )

    items = list(dict_resolved)
    if remaining_message:
        known = ", ".join(product_names) if product_names else "—"
        families = list_ambiguous_families(product_names)
        families_note = ""
        if families:
            family_lines = "\n".join(
                f'  - "{root}" could mean: {", ".join(variants)}' for root, variants in families.items()
            )
            families_note = (
                "Some names are family roots covering several specific variants:\n"
                f"{family_lines}\n"
                "If the customer used a root term (in any form: singular, plural, with a quantity word) "
                "WITHOUT naming a specific variant, return the singular root itself as product_name, "
                "exactly as written above. Do NOT guess or default to one of the variants.\n"
            )
        prompt = (
            "You are an order parser for a vegetable/fruit ordering system in Israel.\n"
            "Extract ALL products and quantities from the customer's order message.\n"
            f"Known products in the system: {known}\n"
            "Rules:\n"
            "1. Match product names to known products using fuzzy/phonetic Hebrew matching. "
            "Use the exact known name when there is a match.\n"
            "2. Default quantity is 1 if not specified.\n"
            "3. If an item matches NO known product, do not drop it and do not force a match: return it "
            "with product_name exactly as the customer wrote it, so the customer is told it was not recognized.\n"
            f"{families_note}"
            "Return ONLY a JSON object with key 'items'. "
            'Each element: {"product_name": "...", "quantity": "5.0", "written": "...", "unit": "..."}, where "written" is the '
            "product name exactly as the customer wrote it, spelling mistakes included, and \"unit\" is the unit word "
            "the customer wrote next to the quantity (ק\"ג, קילו, יחידות, אגודות...) or an empty string.\n"
            f"Message: {remaining_message}"
        )

        try:
            data = llm.complete_json(prompt, _get_client, kind="order_parse", message=remaining_message)
            if isinstance(data, dict):
                data = data.get("items", next(iter(data.values()), []))
            ai_items, ai_ambiguous = _ask_instead_of_guess(
                data if isinstance(data, list) else [], product_names, remaining_message,
            )
            items += ai_items
            ambiguous = list(ambiguous) + ai_ambiguous
        except Exception as exc:
            logger.error("AI order parsing failed: %s", exc)
            raise ValueError(f"AI parsing failed: {exc}")

    if ambiguous:
        # The customer is asked which variant they meant, but everything else in
        # the message rides along, including what only the AI could read. A segment
        # the dictionary couldn't resolve used to be dropped here without a word:
        # a customer who also wrote "בצל לבן" got an order without it, no warning,
        # and the supplier never heard of it.
        raise AmbiguousProductError(
            ambiguous=[
                {**item, "quantity": Decimal(item["quantity"])} for item in ambiguous
            ],
            resolved=_to_decimal_items(items),
        )

    result = _to_decimal_items(items)

    if not result:
        raise ValueError("no_items")

    return result
