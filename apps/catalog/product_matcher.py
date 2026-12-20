"""
Fast, non-AI product-name resolution using data/product_aliases.json.

Tries to resolve each comma/newline-separated segment of a free-text message
(supplier price list or customer order) to a canonical catalog product name via
exact/alias lookup, before falling back to the AI parser for anything left over
(grade suffixes, typos, unknown products, ambiguous defaults like bare "בצל").
"""
import json
import re
from functools import lru_cache
from pathlib import Path

ALIASES_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "product_aliases.json"

_NUMBER = r"\d+(?:\.\d+)?"
_QTY_UNIT_WORDS = r"(?:ק\"ג|קג|קילו|גרם|יחיד(?:ה|ות)|חבילות?|אגוד(?:ה|ות)|ארג(?:ז|זים))"

_ORDER_SEGMENT_RE = re.compile(rf"^(?P<number>{_NUMBER})\s*{_QTY_UNIT_WORDS}?\s+(?P<name>.+?)\s*$")
# The unit word is also allowed to trail the number here ("עגבניה 20 יחידות") —
# without this, a unit word anywhere in "name number [unit]" phrasing (not just
# "יחידות": also "קילו", "אגודות", "חבילות"...) broke the match entirely and
# fell through to the AI parser, since the old pattern required the number to
# be the very last thing in the segment.
_PRICE_SEGMENT_RE = re.compile(rf"^(?P<name>.+?)\s+(?P<number>{_NUMBER})\s*{_QTY_UNIT_WORDS}?\s*$")

# Words a supplier uses to say a product is out of stock, e.g. "עגבניות אין" or "אין עגבניות".
MISSING_KEYWORDS = ["חסר", "אין", "נגמר", "אזל", "לא קיים"]
_KEYWORD_ALT = "|".join(re.escape(k) for k in MISSING_KEYWORDS)
_AVAILABILITY_SUFFIX_RE = re.compile(rf"^(?P<name>.+?)\s+(?:{_KEYWORD_ALT})\S*\s*$")
_AVAILABILITY_PREFIX_RE = re.compile(rf"^(?:{_KEYWORD_ALT})\S*\s+(?P<name>.+?)\s*$")


def _normalize(text: str) -> str:
    return " ".join(text.strip().casefold().split())


@lru_cache(maxsize=1)
def _load_json_alias_index() -> dict:
    """normalized alias (or canonical name itself) -> canonical name. Static file, safe to cache."""
    index = {}
    try:
        with open(ALIASES_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return index
    for canonical, aliases in data.get("aliases", {}).items():
        index[_normalize(canonical)] = canonical
        for alias in aliases:
            index[_normalize(alias)] = canonical
    return index


def _load_db_alias_index() -> dict:
    """
    normalized alias -> canonical product name, from the admin-managed
    ProductAlias table. Queried fresh every time (not lru_cache'd, unlike the
    JSON file) since this is exactly the part an admin expects to take effect
    immediately after adding an alias — it's a small table, one query.
    """
    from .models import ProductAlias

    return {
        _normalize(row.alias): row.product.name
        for row in ProductAlias.objects.select_related("product").all()
    }


def resolve_alias(text: str, known_product_names) -> str | None:
    """
    Exact-match lookup only (no fuzzy matching) — this is what makes it safe to
    skip the AI for. Only returns a name that's actually in `known_product_names`,
    so a stale/out-of-sync alias file (or a DB alias for a since-deleted
    product) can't resurrect it. The admin-managed DB table is checked first
    so it can override the static file for the same alias text.
    """
    normalized = _normalize(text)
    # A product's own name always wins: a catalog item called "בצל לבן" must not be
    # redirected by an alias to some other product, nor missed because the alias
    # points at a product this catalog doesn't have (it used to fall through to
    # the AI, or to nothing at all when the same message had an ambiguous item).
    for name in known_product_names:
        if _normalize(name) == normalized:
            return name
    canonical = _load_db_alias_index().get(normalized) or _load_json_alias_index().get(normalized)
    if canonical and canonical in known_product_names:
        return canonical
    return None


def aliases_of(canonical: str) -> list:
    """
    Every normalized alias that points at this product, from the static file and the admin
    table. Lets a caller tell "the customer said it their way" (an alias an admin or the file chose
    for exactly this product) from "the AI picked it".
    """
    found = {alias for alias, name in _load_json_alias_index().items() if name == canonical}
    try:
        found |= {alias for alias, name in _load_db_alias_index().items() if name == canonical}
    except Exception:  # no database (a command run without one): the file's aliases are enough
        pass
    found.discard(_normalize(canonical))
    return sorted(found)


def _extract_name_and_number(segment: str):
    """Try 'qty [unit] name' then 'name qty' patterns. Returns (name, number) or None."""
    m = _ORDER_SEGMENT_RE.match(segment)
    if m:
        return m.group("name").strip(), m.group("number")
    m = _PRICE_SEGMENT_RE.match(segment)
    if m:
        return m.group("name").strip(), m.group("number")
    return None


_UNIT_IN_SEGMENT_RE = re.compile(rf"(?<![\u0590-\u05FF])({_QTY_UNIT_WORDS})(?![\u0590-\u05FF])")


def _written_unit(segment: str) -> str:
    """The unit word written next to the quantity ("קילו", "יחידות"), or ""."""
    found = _UNIT_IN_SEGMENT_RE.search(segment)
    return found.group(1) if found else ""


def written_units(message: str, known_product_names) -> dict:
    """product name -> the unit word the customer wrote for it, for the lines the dictionary understands."""
    known, units = set(known_product_names), {}
    for segment in _split_segments(message):
        extracted = _extract_name_and_number(segment)
        unit = _written_unit(segment)
        if not extracted or not unit:
            continue
        units[resolve_alias(extracted[0], known) or extracted[0]] = unit  # an unresolved name (a family root) by its own text
    return units


def _split_segments(message: str) -> list[str]:
    # "20 קילו בצל סגול ו-5 יחידות חסה" is two items: "ו", "ו-" or "וגם" before a number starts a new one.
    return [s.strip() for s in re.split(r"[,\n]|\s+ו-?\s*(?=\d)|\s+וגם\s+(?=\d)", message) if s.strip()]


def _extract_availability_name(segment: str) -> str | None:
    """'עגבניות אין' / 'אין עגבניות' -> 'עגבניות'. Only for segments with no number."""
    m = _AVAILABILITY_SUFFIX_RE.match(segment)
    if m:
        return m.group("name").strip()
    m = _AVAILABILITY_PREFIX_RE.match(segment)
    if m:
        return m.group("name").strip()
    return None


def match_price_items(message: str, known_product_names) -> tuple[list[dict], list[dict], str]:
    """
    Fast pre-AI pass for supplier price messages.
    Returns (resolved, unavailable, remaining_message): resolved items are ready to
    use as-is (confidence="exact"); unavailable items are products the supplier says
    are out of stock (no price); remaining_message is what's left for the AI to parse.
    """
    known = set(known_product_names)
    resolved, unavailable, leftover = [], [], []
    for segment in _split_segments(message):
        extracted = _extract_name_and_number(segment)
        if extracted:
            name_candidate, number = extracted
            canonical = resolve_alias(name_candidate, known)
            if canonical:
                resolved.append({
                    "product_name": canonical,
                    "price": number,
                    "original": name_candidate,
                    "confidence": "exact",
                })
            else:
                leftover.append(segment)
            continue

        name_candidate = _extract_availability_name(segment)
        if name_candidate:
            canonical = resolve_alias(name_candidate, known)
            if canonical:
                unavailable.append({"product_name": canonical, "original": name_candidate})
                continue

        leftover.append(segment)
    return resolved, unavailable, ", ".join(leftover)


def find_ambiguous_group(name: str, known_product_names) -> list[str] | None:
    """
    `name` didn't resolve via exact/alias match — check whether it's the
    shared root of two or more catalog products (e.g. "תפוח אדמה" is a
    prefix of both "תפוח אדמה אדום" and "תפוח אדמה לבן"). Requires a space
    right after the prefix, so "עגבני" doesn't wrongly catch "עגבנייה".
    Returns the matching canonical names (2+), or None.
    """
    norm = _normalize(name)
    matches = [p for p in known_product_names if _normalize(p).startswith(norm + " ")]
    return matches if len(matches) >= 2 else None


def list_ambiguous_families(known_product_names) -> dict[str, list[str]]:
    """
    All "family root" -> variants pairs in the catalog, e.g.
    "פלפל" -> ["פלפל אדום", "פלפל ירוק", ...] or "תפוח אדמה" -> ["תפוח אדמה
    אדום", "תפוח אדמה לבן"]. A root is a product name with its last word
    dropped; it only counts if 2+ catalog products actually share it (same
    rule as find_ambiguous_group). Used to warn an AI-based parser away from
    silently picking a variant when the customer named only the family.
    """
    known = list(known_product_names)
    families: dict[str, list[str]] = {}
    for name in known:
        words = name.split(" ")
        if len(words) < 2:
            continue
        root = " ".join(words[:-1])
        if root in families:
            continue
        group = find_ambiguous_group(root, known)
        if group:
            families[root] = sorted(group)
    return families


def _match_candidate(item: dict, normalized_haystack: str) -> str | None:
    """Which of item's candidates has its post-prefix part (e.g. "אדום") appearing in the haystack."""
    return next(
        (c for c in item["candidates"] if _normalize(c[len(item["query"]):]) in normalized_haystack),
        None,
    )


def resolve_clarification(reply: str, ambiguous_items: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Match a customer's answer to an earlier "which one did you mean" question
    against each pending ambiguous item's candidates. Returns (resolved,
    still_ambiguous).

    When the reply splits (by comma/newline) into exactly as many parts as
    there are ambiguous items, each part is matched ONLY against that one
    item's own candidates, in order — positional pairing, one answer per
    question. Without this, a multi-item reply was matched by searching the
    WHOLE reply for every item's candidates: variant words are reused across
    unrelated product families (e.g. "ירוק" is both a valid onion AND a
    valid pepper variant), so an answer meant for one question ("ירוק" for
    the onion) could get wrongly matched to a DIFFERENT question too (the
    pepper's own "פלפל ירוק"), since nothing scoped the search to the part
    of the reply actually meant for each one.

    Falls back to the old whole-reply search when the part count doesn't
    line up one-to-one with the questions (free-form phrasing that doesn't
    segment cleanly) — best effort, same as before, rather than leaving an
    otherwise-resolvable multi-item reply stuck as still-ambiguous.
    """
    norm_reply = _normalize(reply)
    parts = [p.strip() for p in re.split(r"[,\n]", reply) if p.strip()]

    resolved, still_ambiguous = [], []
    if len(parts) == len(ambiguous_items):
        for item, part in zip(ambiguous_items, parts):
            match = _match_candidate(item, _normalize(part))
            if match:
                resolved.append({"product_name": match, "quantity": item["quantity"]})
            else:
                still_ambiguous.append(item)
    else:
        for item in ambiguous_items:
            match = _match_candidate(item, norm_reply)
            if match:
                resolved.append({"product_name": match, "quantity": item["quantity"]})
            else:
                still_ambiguous.append(item)
    return resolved, still_ambiguous


def _split_run_on(segment: str) -> list[str]:
    """
    Several items typed with nothing but spaces between them:
    "120 קילו בצל סגול 40 קילו חציל" (number first: a new item starts at each number) or
    "בצל סגול 120 חציל 40" (name first: an item ends after each number [and its unit]).
    Returns [] when the text has fewer than two numbers.
    """
    tokens = segment.split()
    number_at = [i for i, t in enumerate(tokens) if re.fullmatch(_NUMBER, t)]
    if len(number_at) < 2:
        return []
    unit = re.compile(_QTY_UNIT_WORDS)
    if number_at[0] == 0:
        starts = number_at
    else:
        starts = [0]
        for i in number_at[:-1]:
            end = i + 2 if i + 1 < len(tokens) and unit.fullmatch(tokens[i + 1]) else i + 1
            starts.append(end)
    pieces = [" ".join(tokens[a:b]) for a, b in zip(starts, starts[1:] + [len(tokens)])]
    return [p for p in pieces if p]


def match_order_items(message: str, known_product_names) -> tuple[list[dict], list[dict], str]:
    """
    Fast pre-AI pass for customer order messages.
    Returns (resolved, ambiguous, remaining_message). `ambiguous` entries are
    {"query", "quantity", "candidates"} — when non-empty, the caller should
    ask the customer to pick one rather than guessing or handing it to the AI.
    """
    known = set(known_product_names)
    resolved, ambiguous, leftover = [], [], []
    def _classify(segment, resolved, ambiguous):
        """True when the segment became an item (or an ambiguity), False when it is left for the AI."""
        extracted = _extract_name_and_number(segment)
        if not extracted:
            return False
        name_candidate, number = extracted
        canonical = resolve_alias(name_candidate, known)
        if canonical:
            resolved.append({"product_name": canonical, "quantity": number})
            return True
        group = find_ambiguous_group(name_candidate, known)
        if group:
            ambiguous.append({"query": name_candidate, "quantity": number, "candidates": group})
            return True
        return False

    for segment in _split_segments(message):
        if _classify(segment, resolved, ambiguous):
            continue
        # All-or-nothing: a run-on line is read by the dictionary only if every piece is understood;
        # otherwise the AI gets the whole line as typed.
        pieces = _split_run_on(segment)
        sub_resolved, sub_ambiguous = [], []
        if pieces and all(_classify(p, sub_resolved, sub_ambiguous) for p in pieces):
            resolved.extend(sub_resolved)
            ambiguous.extend(sub_ambiguous)
        else:
            leftover.append(segment)
    return resolved, ambiguous, ", ".join(leftover)
