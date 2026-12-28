"""
Worksite check: compares every Kimedics-linked job (and its upcoming shifts) with the
address Kimedics gives for that office, corrects clear mismatches, and emails what is new.

Runs from the 30-minute watchdog. Corrections happen any time; email goes out in US office
hours, only when there is something not reported before.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from utils.worksite_match import (
    CONFLICT, CREATE, HOLD, MATCH, MOVE, SIMILAR, client_code, client_codes_conflict, compare_streets,
)
from utils.worksite_resolve import (
    CREATE_FAILED, WORKSITE_FIELD, _create, _describe, _token, change_payload, decide_for_salesforce_job, describe_unlisted, load_context,
)

HEARTBEAT = "worksite_check"
_EVENT_JOB_ID = "_worksite_check"


def _chunks(ids: list[str], n: int = 150):
    for i in range(0, len(ids), n):
        yield "','".join(ids[i:i + n])


def latest_rows_per_office(rows: list[dict]) -> list[dict]:
    """Newest Kimedics posting per office number (falls back to the practice text)."""
    def num(r):
        d = "".join(ch for ch in str(r.get("job_id") or "") if ch.isdigit())
        return int(d or 0)

    best: dict[str, dict] = {}
    for r in sorted(rows, key=num):
        best[client_code(r.get("practice_value")) or r["practice_value"]] = r
    return list(best.values())


def _load_rows(conn) -> list[dict]:
    cols = ("job_id", "practice_value", "city", "state", "address_line", "sf_job_id")
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(cols)} FROM job_current "
            "WHERE sf_job_id IS NOT NULL AND COALESCE(practice_value, '') <> ''"
        )
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _load_events(conn, event_type: str, days: int = 14) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, payload FROM job_event_log WHERE event_type = %s "
            "AND created_at > NOW() - (%s::text || ' days')::interval ORDER BY id",
            (event_type, days),
        )
        return [{**p, "key": f"{event_type}|{i}"} for i, p in cur.fetchall()]


def sent_keys(conn, audience: str) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT payload->'keys' FROM job_event_log WHERE job_id = %s "
            "AND event_type = 'worksite_alert_sent' AND payload->>'audience' IN (%s, 'none')",
            (_EVENT_JOB_ID, audience),
        )
        return {k for (keys,) in cur.fetchall() for k in (keys or [])}


def collect(conn, *, apply: bool = True) -> dict[str, Any]:
    from utils.salesforce import query_all
    from utils.sf_job_rest_minimal import update_job_record
    from utils.sf_write_flags import proxi_sf_writes_enabled
    from utils.supabase_db import log_job_event

    ctx = load_context(conn, refresh=True)
    iu, at = _token()
    rows = latest_rows_per_office(_load_rows(conn))
    jobs: dict[str, dict] = {}
    for ids in _chunks(sorted({r["sf_job_id"] for r in rows})):
        for j in query_all(
            iu, at,
            f"SELECT Id, Name, Job_Status__c, Job_Client_Job_Id__c, {WORKSITE_FIELD} "
            f"FROM Job__c WHERE Id IN ('{ids}')",
        ):
            jobs[j["Id"]] = j

    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    # Keyed by the PLACEMENT's job: that is the job whose address the letter prints. A shift's
    # own Shift_Job__c can lag behind when a placement is moved to another job.
    shifts: dict[str, list[dict]] = {}
    for ids in _chunks(sorted(jobs)):
        for s in query_all(
            iu, at,
            "SELECT Shift_Placement__r.Placement_Job__c, Shift_Date__c, Shift_Worksite_Location__c, "
            "Shift_Worksite_Location__r.Name, Shift_Worksite_Location__r.ShippingStreet, "
            "Shift_Placement__r.Name FROM Shift__c "
            f"WHERE Shift_Placement__r.Placement_Job__c IN ('{ids}') AND Shift_Date__c >= {today} "
            "AND Shift_Status__c != 'Cancelled' ORDER BY Shift_Date__c",
        ):
            shifts.setdefault(s["Shift_Placement__r"]["Placement_Job__c"], []).append(s)

    review: list[dict] = []
    bookings: list[dict] = []
    failed: list[str] = []
    checked = 0
    for r in rows:
        j = jobs.get(r["sf_job_id"])
        if not j or client_codes_conflict(r["practice_value"], j.get("Job_Client_Job_Id__c")):
            continue  # an older posting whose job now belongs to another office
        checked += 1
        cur = j.get(WORKSITE_FIELD)
        d = decide_for_salesforce_job(
            conn, r, sf_job_id=j["Id"], current_id=cur, dry_run=not apply
        )
        if d.action == CREATE and apply and proxi_sf_writes_enabled():
            try:
                d = _create(conn, r, schema="public", run_id=None)
                conn.commit()
                ctx = load_context(conn)
            except Exception as exc:
                conn.rollback()
                failed.append(f"{j['Name']}: {str(exc)[:200]}")
        if d.reason == CREATE_FAILED:
            failed.append(f"{j['Name']} ({r['practice_value']}): could not add its worksite")
        if d.action == MOVE and d.worksite_id and apply and proxi_sf_writes_enabled():
            try:
                update_job_record(iu, at, "Job__c", j["Id"], {WORKSITE_FIELD: d.worksite_id})
                log_job_event(
                    conn, job_id=r["job_id"], event_type="worksite_corrected",
                    payload=change_payload(ctx, r, j["Id"], cur, d.worksite_id, d.reason),
                )
                conn.commit()
                cur = d.worksite_id
            except Exception as exc:
                failed.append(f"{j['Name']}: {str(exc)[:200]}")
        ws = _describe(ctx, cur)
        base = {
            "job_name": j["Name"], "sf_job_id": j["Id"], "status": j.get("Job_Status__c"),
            "practice_value": r["practice_value"], "kimedics_address": r["address_line"],
            "worksite_name": ws["name"], "worksite_street": ws["street"],
            "shift_dates": [s["Shift_Date__c"] for s in shifts.get(j["Id"], [])],
        }
        rel = compare_streets(r["address_line"], ws["street"])
        if (d.action == HOLD and d.reason != CREATE_FAILED) or (d.reason == "only_worksite_in_city" and rel == SIMILAR):
            review.append({
                **base,
                "closest": _describe(ctx, d.candidate_ids[0]) if not cur and len(d.candidate_ids) == 1 else None,
                "kind": "missing" if not cur else ("number" if rel == SIMILAR else "different"),
                "key": f"review|{j['Id']}|{cur}|{r['address_line']}|{ws['street']}",
            })
        # Letters print the job's worksite, not the shift's: these must agree.
        by_place: dict[tuple, list[dict]] = {}
        for s in shifts.get(j["Id"], []):
            w = s.get("Shift_Worksite_Location__r") or {}
            if s.get("Shift_Worksite_Location__c") != cur and (
                not cur or compare_streets(w.get("ShippingStreet"), ws["street"]) in (CONFLICT, SIMILAR)
            ):
                pl = (s.get("Shift_Placement__r") or {}).get("Name")
                by_place.setdefault((pl, w.get("Name"), w.get("ShippingStreet")), []).append(s)
        for (pl, name, street), ss in by_place.items():
            bookings.append({
                **base, "placement": pl, "booked_name": name, "booked_street": street,
                "shift_dates": sorted({s["Shift_Date__c"] for s in ss}),
                "key": f"booking|{j['Id']}|{pl}|{name}|{street}|{ws['street']}",
            })
    conn.commit()

    def with_job(e: dict) -> dict:
        if e.get("from_id") and not e.get("from_name"):  # logged before unlisted records were named
            a = describe_unlisted(e["from_id"])
            e = {**e, "from_name": a["name"], "from_street": a["street"],
                 "same_address": compare_streets(a["street"], e.get("to_street")) == MATCH}
        j = jobs.get(e.get("sf_job_id")) or {}
        return {
            **e, "job_name": j.get("Name"), "status": j.get("Job_Status__c"),
            "shift_dates": sorted({s["Shift_Date__c"] for s in shifts.get(e.get("sf_job_id"), [])}),
        }

    return {
        "checked": checked,
        "instance_url": iu,
        "failed": failed,
        "corrected": [
            e for e in map(with_job, _load_events(conn, "worksite_corrected"))
            if not e.get("same_address") and e.get("from_id")
        ],
        "overrides": [with_job(e) for e in _load_events(conn, "worksite_team_override")],
        "review": review,
        "bookings": bookings,
    }


def in_office_hours(now: Optional[datetime] = None) -> bool:
    et = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    return 8 <= et.hour < 19


def _note_to_owner(conn, res: dict[str, Any]) -> None:
    """Tell Andy (never the client) about worksites added next to existing ones, and failures."""
    from utils.supabase_db import log_job_event
    from utils.worksite_alert_email import send_owner_note

    seen = sent_keys(conn, "owner")
    added = [
        e for e in _load_events(conn, "worksite_created")
        if e.get("reason") == "new_office_in_city" and e["key"] not in seen
    ]
    failed = [f for f in res["failed"] if f"failed|{f}" not in seen]
    if (added or failed) and send_owner_note(added, failed, res["instance_url"]):
        log_job_event(
            conn, job_id=_EVENT_JOB_ID, event_type="worksite_alert_sent",
            payload={"audience": "owner", "keys": [e["key"] for e in added] + [f"failed|{f}" for f in failed]},
        )
        conn.commit()


def run_worksite_check(conn, *, apply: bool = True, force_send: bool = False) -> dict[str, Any]:
    from utils.pipeline_watchdog import record_heartbeat
    from utils.supabase_db import log_job_event
    from utils.worksite_alert_email import (
        WORKSITE_ALERT_AUDIENCE, send_worksite_alert,
    )

    res = collect(conn, apply=apply)
    if apply:
        _note_to_owner(conn, res)
    record_heartbeat(conn, HEARTBEAT)
    conn.commit()
    seen = sent_keys(conn, WORKSITE_ALERT_AUDIENCE)
    groups = ("bookings", "review", "overrides", "corrected")
    new = {g: [x for x in res[g] if x["key"] not in seen] for g in groups}
    # A correction with no upcoming shifts needs nothing from anyone: never emailed. Mark it
    # handled now, so a shift booked later does not make it look like an old letter went out.
    quiet = [x["key"] for x in new["corrected"] if not x["shift_dates"]]
    new["corrected"] = [x for x in new["corrected"] if x["shift_dates"]]
    if quiet and apply:
        log_job_event(
            conn, job_id=_EVENT_JOB_ID, event_type="worksite_alert_sent",
            payload={"audience": "none", "keys": quiet},
        )
        conn.commit()
    keys = [x["key"] for g in groups for x in new[g]]
    out = {"checked": res["checked"], "failed": res["failed"], "new": len(keys), "sent": False,
           **{g: len(res[g]) for g in groups}}
    if keys and (force_send or in_office_hours()):
        still_open = sum(1 for g in ("bookings", "review") for x in res[g] if x["key"] in seen)
        out["sent"] = send_worksite_alert({**res, **new, "still_open": still_open})
        if out["sent"]:
            log_job_event(
                conn, job_id=_EVENT_JOB_ID, event_type="worksite_alert_sent",
                payload={"audience": WORKSITE_ALERT_AUDIENCE, "keys": keys},
            )
            conn.commit()
    print(f"worksite check: {out}")
    return out
