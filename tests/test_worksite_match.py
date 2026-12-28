"""Worksites are matched by street address, never by city alone."""
import pytest

from utils import worksite_resolve as wr
from utils.worksite_alert_email import build_worksite_alert
from utils.worksite_match import (
    CONFLICT, CREATE, HOLD, KEEP, MATCH, MOVE, SIMILAR, UNKNOWN,
    client_codes_conflict, compare_streets, decide_worksite,
)


def acc(i, name, street, city, state, created="2022-01-01"):
    return {"Id": i, "Name": name, "ShippingStreet": street, "ShippingCity": city,
            "ShippingState": state, "CreatedDate": created}


SPRINGDALE = acc("SPR", "Aspen Dental - Cincinnati (Springdale), OH", "34 East Kemper Road", "Cincinnati", "OH")
OAKLEY = acc("OAK", "Aspen Dental - Cincinnati (Oakley), OH", "4820 Ridge Avenue", "Cincinnati", "Ohio")
TOMBALL_DUP = acc("DUP", "Aspen Dental - Houston (Tomball)", "12651 Tomball Pkwy", "Houston", "Texas", "2026-05-08")
INWOOD = acc("INW", "Aspen Dental - Houston (Inwood North)", "12651 Tomball Parkway", "Houston", "Texas")
WEST_OAKS = acc("WOK", "Aspen Dental - Houston (West Oaks), TX", "13325 Westheimer Rd", "Houston", "TX")
ROGERS = acc("ROG", "Aspen Dental - Chicago (Rogers Park), IL", "7537 North Clark Street", "Chicago", "Illinois")
OKEMOS = acc("OKE", "Aspen Dental - Okemos, MI", "2085 West Grand River Ave", "Okemos", "MI")
LANSING = acc("LAN", "Aspen Dental - Lansing (West), MI", "5139 West Saginaw Highway", "Lansing", "MI")
BAXTER = acc("BAX", "Aspen Dental - Baxter, MN", "14199 Edgewood Dr", "Baxter", "MN")
ALL = [SPRINGDALE, OAKLEY, TOMBALL_DUP, INWOOD, WEST_OAKS, ROGERS, OKEMOS, LANSING, BAXTER]


def decide(address, city, state, cur=None, accounts=ALL, **k):
    return decide_worksite(address=address, city=city, state=state, current_id=cur,
                           accounts=accounts, automation_ids={"DUP"}, **k)


@pytest.mark.parametrize("a,b,want", [
    ("4820 Ridge Ave, Cincinnati, OH", "4820 Ridge Avenue", MATCH),
    ("1005 W 71ST St, Tulsa OK", "1005 West 71st Street South", MATCH),
    ("7213 Mideral Point Road, Madison WI", "7213 Mineral Point Road", MATCH),
    ("14119 Edgewood Dr", "14199 Edgewood Dr", SIMILAR),
    ("4820 Ridge Ave", "34 East Kemper Road", CONFLICT),
    ("100 N Main St", "100 S Main St", CONFLICT),
    ("500 Route 31", "500 Route 37", CONFLICT),
    ("Interstate 10", "100 Main St", UNKNOWN),
    (None, "100 Main St", UNKNOWN),
])
def test_compare_streets(a, b, want):
    assert compare_streets(a, b) == want == compare_streets(b, a)


def test_reported_oakley_case_moves_back_and_stays():
    d = decide("4820 Ridge Ave, Cincinnati, OH", "Cincinnati", "OH", "SPR")
    assert (d.action, d.worksite_id) == (MOVE, "OAK")
    assert decide("4820 Ridge Ave, Cincinnati, OH", "Cincinnati", "OH", "OAK").action == KEEP


def test_houston_west_oaks_is_never_switched_to_tomball():
    d = decide("13325 Westheimer Rd, Houston TX", "Houston", "TX", "WOK")
    assert (d.action, d.worksite_id) == (KEEP, "WOK")


def test_original_beats_automation_duplicate():
    d = decide("12651 Tomball Pkwy, Houston TX", "Houston", "TX", "DUP")
    assert (d.action, d.worksite_id) == (MOVE, "INW")


def test_office_filed_under_neighbouring_city():
    d = decide("2085 West Grand River Ave, Lansing MI", "Lansing", "MI", "LAN")
    assert (d.action, d.worksite_id) == (MOVE, "OKE")


def test_new_office_in_a_city_with_worksites_is_added():
    d = decide("4100 Colerain Ave, Cincinnati OH", "Cincinnati", "OH")
    assert (d.action, d.reason) == (CREATE, "new_office_in_city")


def test_job_with_a_worksite_never_triggers_an_add():
    d = decide("4100 Colerain Ave, Cincinnati OH", "Cincinnati", "OH", cur="OAK")
    assert (d.action, d.worksite_id) == (HOLD, "OAK")


@pytest.mark.parametrize("address,history,reason", [
    ("Cincinnati, OH", (), "address_incomplete"),
    ("Ridge Avenue, Cincinnati OH", (), "address_incomplete"),
    ("4802 Ridge Ave, Cincinnati OH", (), "close_to_existing"),
    ("4820 Commerce Dr, Cincinnati OH", (), "same_number_other_street"),
    ("4100 Colerain Ave, Cincinnati OH", ("4820 Ridge Ave",), "office_had_other_address"),
])
def test_doubtful_addresses_are_never_added(address, history, reason):
    d = decide(address, "Cincinnati", "OH", office_addresses=history)
    assert (d.action, d.worksite_id, d.reason) == (HOLD, None, reason)


@pytest.mark.parametrize("practice,city,want", [
    ("4469 - Chicago (Burbank), IL", "Chicago", "Aspen Dental - Chicago (Burbank), IL"),
    ("1101 - Peoria, IL", "Peoria", "Aspen Dental - Peoria, IL"),
])
def test_new_worksite_name(practice, city, want):
    from utils.sf_worksite_create import worksite_name_from_practice
    assert worksite_name_from_practice(practice, city, "IL") == want


def test_office_whose_name_already_exists_is_not_added_twice():
    named = {**ALL[0], "Name": "Aspen Dental - Cincinnati (Oakley), OH", "Id": "N"}
    row = {"practice_value": "4316 - Cincinnati, OH (Oakley)", "city": "Cincinnati", "state": "OH"}
    assert wr._same_name({"accounts": [named]}, row) == "N"
    assert wr._same_name({"accounts": [named]}, {**row, "practice_value": "9 - Cincinnati, OH (Newport)"}) is None


def test_missing_worksite_with_a_close_match_asks_if_it_is_the_same_office():
    from utils.worksite_alert_email import build_worksite_alert
    x = {"kind": "missing", "practice_value": "4409 - Lake Jackson, TX", "job_name": "JN-1", "sf_job_id": "J",
         "status": "Open", "shift_dates": [], "kimedics_address": "200 East Texas - 322",
         "worksite_name": None, "worksite_street": None,
         "closest": {"name": "Aspen Dental - Lake Jackson, TX", "street": "200 Texas 332"}}
    d = {"instance_url": "https://x", "checked": 1, "bookings": [], "overrides": [], "corrected": [], "review": [x]}
    text = build_worksite_alert(d)[2]
    assert "200 Texas 332" in text and "Same office" in text and "will be added" not in text


def test_owner_note_never_goes_to_the_client(monkeypatch):
    import utils.worksite_alert_email as we
    got = []
    monkeypatch.setattr(we, "_send", lambda *a, recipients=None: got.append(recipients) or True)
    assert we.send_owner_note([{"display_label": "X", "street": "1 A St"}], [], "https://x")
    assert got == [we.ALERT_RECIPIENTS] and not any("proxidocs" in r for r in got[0])


def test_only_worksite_in_city_tolerates_a_typo():
    assert decide("14119 Edgewood Dr, Baxter, MN", "Baxter", "MN").worksite_id == "BAX"


def test_create_only_when_city_has_no_worksite():
    assert decide("1 Main St", "Boise", "ID").action == CREATE


def test_confirmed_choice_wins():
    d = decide("4820 Ridge Ave", "Cincinnati", "OH", "SPR", confirmed_id="SPR")
    assert (d.action, d.worksite_id) == (KEEP, "SPR")


def test_client_codes():
    assert client_codes_conflict("4469 - Chicago (Burbank), IL", "4238 - Chicago, IL (Rogers Park)")
    assert not client_codes_conflict("0459 - Lansing, MI", "459 - Lansing")
    assert not client_codes_conflict("419 - Georgetown, KY", "2419 - Georgetown, KY")


ROW = {"job_id": "1", "practice_value": "4316 - Cincinnati, OH (Oakley)", "city": "Cincinnati",
       "state": "OH", "address_line": "4820 Ridge Ave, Cincinnati, OH"}


@pytest.fixture
def ctx(monkeypatch):
    c = {"accounts": ALL, "automation_ids": {"DUP"}, "confirmed": []}
    events = []
    monkeypatch.setattr(wr, "load_context", lambda *a, **k: c)
    monkeypatch.setattr("utils.supabase_db.log_job_event", lambda conn, **k: events.append(k))
    c["events"] = events
    return c


def apply(cur, desired=None):
    desired = desired if desired is not None else {}
    change = wr.apply_worksite_decision(object(), dict(ROW), desired, {wr.WORKSITE_FIELD: cur}, sf_job_id="J")
    return desired, change


def test_sync_corrects_a_wrong_worksite(ctx, monkeypatch):
    monkeypatch.setattr(wr, "_last_automation_worksite", lambda *a: "SPR")
    desired, change = apply("SPR")
    assert desired == {wr.WORKSITE_FIELD: "OAK"} and change["from_id"] == "SPR"


def test_sync_drops_a_stale_worksite_from_the_payload(ctx, monkeypatch):
    monkeypatch.setattr(wr, "_last_automation_worksite", lambda *a: "OAK")
    assert apply("OAK", {wr.WORKSITE_FIELD: "SPR"}) == ({}, None)


def test_sync_never_overwrites_a_persons_choice(ctx, monkeypatch):
    monkeypatch.setattr(wr, "_last_automation_worksite", lambda *a: "OAK")
    assert apply("SPR") == ({}, None)
    assert [e["event_type"] for e in ctx["events"]] == ["worksite_confirmed", "worksite_team_override"]


def test_lookup_failure_leaves_salesforce_alone(ctx, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(wr, "load_context", boom)
    assert apply("SPR", {wr.WORKSITE_FIELD: "OAK"}) == ({}, None)


def test_stray_duplicate_is_named_and_counts_as_same_address(monkeypatch):
    monkeypatch.setattr(wr, "describe_unlisted", lambda wid: {
        "id": wid, "name": "Stray", "street": "4820 Ridge Ave", "city": "Cincinnati"})
    p = wr.change_payload({"accounts": ALL}, dict(ROW), "J", "STRAY", "OAK", "address_match")
    assert p["from_name"] == "Stray" and p["same_address"]


def test_alert_never_tells_staff_to_edit_worksites():
    item = {"job_name": "JN-1", "sf_job_id": "J", "status": "Open", "practice_value": "1 - X", "shift_dates": [],
            "kimedics_address": "1 A St", "worksite_name": "X", "worksite_street": "2 A St"}
    for kind in ("missing", "number", "different"):
        text = build_worksite_alert({"instance_url": "https://x", "checked": 1, "bookings": [], "overrides": [],
                                     "corrected": [], "review": [{**item, "kind": kind}]})[2]
        assert "What to do:\n1. " in text and "Reply to this email" in text and "Pick the" not in text
        assert "letter" not in text  # nobody is booked


FIXED = {"job_name": "JN-1", "sf_job_id": "J", "status": "Closed", "practice_value": "4316 - Cincinnati",
         "from_name": "A", "from_street": "1 A St", "to_name": "B", "to_street": "2 B St"}


@pytest.mark.parametrize("fixed_shifts,emails", [([], 0), (["2026-12-31"], 1)])
def test_only_corrections_with_upcoming_shifts_are_emailed(monkeypatch, fixed_shifts, emails):
    from unittest.mock import MagicMock
    from utils import worksite_check as wc

    sent, logged = [], []
    monkeypatch.setattr(wc, "collect", lambda *a, **k: {
        "instance_url": "https://x", "checked": 380, "failed": [], "bookings": [], "review": [], "overrides": [],
        "corrected": [{**FIXED, "key": "quiet", "shift_dates": []},
                      {**FIXED, "key": "k", "shift_dates": fixed_shifts}]})
    monkeypatch.setattr(wc, "sent_keys", lambda *a: set())
    monkeypatch.setattr(wc, "_note_to_owner", lambda *a: None)
    monkeypatch.setattr("utils.pipeline_watchdog.record_heartbeat", lambda *a: None)
    monkeypatch.setattr("utils.supabase_db.log_job_event", lambda conn, **k: logged.append(k["payload"]))
    monkeypatch.setattr("utils.worksite_alert_email.send_worksite_alert", lambda d: sent.append(d) or True)
    wc.run_worksite_check(MagicMock(), force_send=True)
    assert len(sent) == emails
    assert logged[0]["audience"] == "none" and "quiet" in logged[0]["keys"]
    if emails:
        subject, _, text = build_worksite_alert(sent[0])
        assert subject.startswith("Action needed: 1 ") and "Thu, Dec 31" in text and text.count("JN-1") == 1
