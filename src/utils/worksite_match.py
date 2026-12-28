"""
Pick the Salesforce worksite for a Kimedics job by STREET ADDRESS, never by city alone.

A city can hold several offices, so (city, state) is not an identity. Pure functions, no I/O.

Order of trust in :func:`decide_worksite`:
  1. a worksite a person confirmed for this client ID
  2. the worksite already on the job, when its address agrees with Kimedics
  3. exactly one worksite in the state with the same street address
  4. the only worksite in the city, when the address is a near miss or cannot be compared
  5. no worksite on the job: create one, when the city has none or the address is clearly a
     new office there (see :func:`new_office_blocker`)
  6. otherwise leave whatever is there and flag it
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Collection, Mapping, Optional, Sequence

from utils.address_normalize import normalize_state

MATCH, SIMILAR, CONFLICT, UNKNOWN = "match", "similar", "conflict", "unknown"
KEEP, MOVE, HOLD, CREATE = "keep", "move", "hold", "create"

_WORDS = {
    "road": "rd", "street": "st", "avenue": "ave", "av": "ave", "boulevard": "blvd",
    "drive": "dr", "parkway": "pkwy", "highway": "hwy", "hw": "hwy", "lane": "ln",
    "court": "ct", "place": "pl", "circle": "cir", "expressway": "expy", "freeway": "fwy",
    "turnpike": "tpke", "trail": "trl", "square": "sq", "plaza": "plz", "center": "ctr",
    "bypass": "byp", "route": "rt", "rte": "rt", "township": "twp",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}
# Dropped before comparing: street types and the state/route words written inconsistently.
_GENERIC = {
    "rd", "st", "ave", "blvd", "dr", "pkwy", "hwy", "ln", "ct", "pl", "cir", "expy", "fwy",
    "tpke", "trl", "sq", "plz", "byp", "rt", "way", "state", "us", "nys", "ny", "nj", "new",
    "york", "jersey", "il", "county", "cr", "oregon", "toll",
}
_DIRS = {"n", "s", "e", "w", "ne", "nw", "se", "sw"}
_OPPOSITE = (("n", "s"), ("e", "w"))


def client_code(practice_value: Optional[str]) -> str:
    """Kimedics office number: ``"0459 - Lansing, MI"`` -> ``"459"``."""
    m = re.match(r"\s*0*(\d{2,5})(?!\d)", practice_value or "")
    return m[1] if m else ""


def client_codes_conflict(a: Optional[str], b: Optional[str]) -> bool:
    """True when both carry an office number and they are different offices.

    A truncated scrape ("419" for "2419") is not a conflict.
    """
    x, y = client_code(a), client_code(b)
    if not x or not y or x == y:
        return False
    short, long_ = sorted((x, y), key=len)
    return not (len(short) >= 3 and len(short) < len(long_) and long_.endswith(short))


def _parse(street: Optional[str]) -> Optional[tuple[str, list[str], set[str]]]:
    s = re.sub(r"\(.*?\)", " ", (street or "").lower().replace("\n", " "))
    s = re.sub(r"\bm\.?\s*l\.?\s*k(?:ing)?\b\.?", "martin luther king", s)
    s = re.sub(r"[.'’#]", "", s)
    # The house number must come first: "Interstate 10" and "West 7th Ave" have none.
    m = re.match(r"\s*(w\d+n\d+|\d+)(?:-?[a-c])?\b", s)
    if not m:
        return None
    rest = re.split(r",|\b(?:suite|ste|unit|bldg)\b", s[m.end():].lstrip(" ,"))[0]
    toks = [_WORDS.get(t, t) for t in re.findall(r"\d+(?:st|nd|rd|th)?|[a-z]+", rest)]
    dirs = {t for t in toks if t in _DIRS}
    core = (
        [t for t in toks if t not in _DIRS and t not in _GENERIC]
        or [t for t in toks if t not in _DIRS]
        or toks
    )
    return (m[1], core, dirs) if core else None


def house_number(street: Optional[str]) -> Optional[str]:
    p = _parse(street)
    return p[0] if p else None


def compare_streets(a: Optional[str], b: Optional[str]) -> str:
    """MATCH same number and street; SIMILAR same street, other number; else CONFLICT / UNKNOWN."""
    pa, pb = _parse(a), _parse(b)
    if not pa or not pb:
        return UNKNOWN
    (na, ca, da), (nb, cb, db) = pa, pb
    for p, q in _OPPOSITE:
        if (p in da and p not in db and q in db and q not in da) or (
            q in da and q not in db and p in db and p not in da
        ):
            return CONFLICT
    # Numbered streets and routes must agree exactly: "31" is not "37".
    digits_a = {re.sub(r"\D", "", t) for t in ca if t[0].isdigit()}
    digits_b = {re.sub(r"\D", "", t) for t in cb if t[0].isdigit()}
    if digits_a and digits_b and not digits_a & digits_b:
        return CONFLICT
    x, y, n = "".join(ca), "".join(cb), min(len(ca), len(cb))
    same = (
        SequenceMatcher(None, x, y).ratio() >= 0.8
        or (min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x)))
        or SequenceMatcher(None, "".join(ca[:n]), "".join(cb[:n])).ratio() >= 0.85
    )
    if not same:
        return CONFLICT
    return MATCH if na == nb else SIMILAR


def _city(value: Optional[str]) -> str:
    c = re.sub(r"\s*\(.*?\)", "", value or "").strip().lower().replace(".", "").replace("'", "")
    for short, full in (("ft ", "fort "), ("mt ", "mount "), ("st ", "saint ")):
        if c.startswith(short):
            c = full + c[len(short):]
    return re.sub(r"\s+", " ", c)


@dataclass(frozen=True)
class Decision:
    action: str                      # keep | move | hold | create
    worksite_id: Optional[str]       # id to have on the job afterwards (None = leave blank)
    reason: str
    candidate_ids: tuple[str, ...] = ()

    @property
    def needs_review(self) -> bool:
        return self.action == HOLD


def _place(a: Mapping[str, Any]) -> tuple[str, str]:
    """(city, state) of a worksite; falls back to its name when shipping fields are blank."""
    m = re.match(r"\s*aspen dental\s*-\s*(.+?),\s*([A-Za-z]{2})\b", a.get("Name") or "", re.I)
    city = a.get("ShippingCity") or (m[1] if m else "")
    state = a.get("ShippingState") or (m[2] if m else "")
    return _city(city), normalize_state(state) or ""


def _same_number_same_city(address: Optional[str], city: Optional[str], a: Mapping[str, Any]) -> bool:
    """Same house number in the same city: one place written two ways (Route 3 / Arsenal St)."""
    p = _parse(address)
    return bool(
        p and len(p[0]) >= 3 and _city(city) and _place(a)[0] == _city(city)
        and p[0] in re.findall(r"\w+", (a.get("ShippingStreet") or "").lower())
    )


def _one_place(accounts: Sequence[Mapping[str, Any]]) -> bool:
    first = accounts[0].get("ShippingStreet")
    return all(compare_streets(first, a.get("ShippingStreet")) == MATCH for a in accounts[1:])


def _numbers_close(a: str, b: str) -> bool:
    """One digit changed, dropped, added or swapped: "912" / "92", "296" / "269"."""
    if a == b or sorted(a) == sorted(b):
        return True
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = sorted((a, b), key=len)
    return len(long_) - len(short) == 1 and any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _could_be(a: Optional[str], b: Optional[str]) -> bool:
    rel = compare_streets(a, b)
    if rel != SIMILAR:
        return rel in (MATCH, UNKNOWN)
    return _numbers_close(_parse(a)[0], _parse(b)[0])  # type: ignore[index]


def new_office_blocker(
    address: Optional[str],
    city: Optional[str],
    in_state: Sequence[Mapping[str, Any]],
    office_addresses: Collection[str] = (),
) -> Optional[tuple[str, Optional[str]]]:
    """(why this address is NOT safe to add as a new worksite, closest worksite id), or None.

    ``office_addresses``: every address this Kimedics office number has had before.
    A wrong "add" makes a duplicate worksite; a wrong "don't" only asks a person.
    """
    p = _parse(address)
    if not p:
        return "address_incomplete", None
    for known in office_addresses:
        if compare_streets(address, known) != MATCH:
            return "office_had_other_address", None
    for a in in_state:
        rel = compare_streets(address, a.get("ShippingStreet"))
        same_city = _place(a)[0] == _city(city)
        q = _parse(a.get("ShippingStreet"))
        if rel == MATCH:
            return "already_exists", a["Id"]
        if same_city and rel in (SIMILAR, UNKNOWN):
            return "close_to_existing", a["Id"]
        if not q:
            continue
        if p[0] == q[0] and len(p[0]) >= 3:
            return "same_number_other_street", a["Id"]  # one place written two ways, or a neighbouring city
        if _numbers_close(p[0], q[0]) and (rel == SIMILAR or (same_city and len(p[0]) >= 4)):
            return "close_to_existing", a["Id"]
    return None


def decide_worksite(
    *,
    address: Optional[str],
    city: Optional[str],
    state: Optional[str],
    current_id: Optional[str],
    accounts: Sequence[Mapping[str, Any]],
    automation_ids: Collection[str] = (),
    confirmed_id: Optional[str] = None,
    office_addresses: Collection[str] = (),
) -> Decision:
    by_id = {a["Id"]: a for a in accounts if a.get("Id")}
    cur = (current_id or "").strip() or None

    def go(wid: str, reason: str) -> Decision:
        return Decision(KEEP if wid == cur else MOVE, wid, reason)

    if confirmed_id and confirmed_id in by_id:
        return go(confirmed_id, "confirmed_by_team")

    st = normalize_state(state)
    in_state = [a for a in by_id.values() if st and _place(a)[1] == st]
    hits = [a for a in in_state if compare_streets(address, a.get("ShippingStreet")) == MATCH]
    originals = [a for a in hits if a["Id"] not in automation_ids]

    if cur in by_id and compare_streets(address, by_id[cur].get("ShippingStreet")) == MATCH:
        if cur in automation_ids and len(originals) == 1:
            return go(originals[0]["Id"], "team_original_over_duplicate")
        return Decision(KEEP, cur, "address_match")
    if cur in by_id and _same_number_same_city(address, city, by_id[cur]):
        return Decision(KEEP, cur, "same_number_same_city")
    if len(hits) == 1:
        return go(hits[0]["Id"], "address_match")
    if len(originals) == 1:
        return go(originals[0]["Id"], "address_match_team_original")
    if hits:
        # Duplicate records of one physical office: any of them prints the right address.
        # Take the oldest so every job lands on the same one.
        pool = originals or hits
        first = min(pool, key=lambda a: (a.get("CreatedDate") or "9999", a["Id"]))
        return go(first["Id"], "address_match_oldest_duplicate")

    local = [a for a in in_state if _city(city) and _place(a)[0] == _city(city)]
    local_ids = tuple(a["Id"] for a in local)
    if not local:
        if cur:
            return Decision(HOLD, cur, "address_not_found")
        if not _city(city) or not st:
            return Decision(HOLD, None, "missing_city_or_state")
    elif _one_place(local):
        # Same road, very different number: could be a second office, so not "the only one".
        if all(_could_be(address, a.get("ShippingStreet")) for a in local) or (
            cur in local_ids and all(compare_streets(address, a.get("ShippingStreet")) != CONFLICT for a in local)
        ):
            local_orig = [a for a in local if a["Id"] not in automation_ids]
            if cur in local_ids and (cur not in automation_ids or not local_orig):
                return Decision(KEEP, cur, "only_worksite_in_city")
            if len(local) == 1 or len(local_orig) == 1:
                return go((local_orig or local)[0]["Id"], "only_worksite_in_city")
    if cur:
        # Never add one for a job that already has a worksite: Kimedics may have the typo.
        return Decision(HOLD, cur, "address_not_found", local_ids)
    blocker = new_office_blocker(address, city, in_state, office_addresses)
    if blocker:
        reason, closest = blocker
        return Decision(HOLD, None, reason, (closest,) if closest else ())
    return Decision(CREATE, None, "new_office_in_city" if local else "no_worksite_in_city", local_ids)
