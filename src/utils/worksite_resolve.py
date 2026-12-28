"""
I/O around ``worksite_match``: load Salesforce worksites, decide, and apply to a sync payload.

Every path that puts a worksite on a job goes through here, so "by address, never by city"
and "never overwrite a person's choice" hold everywhere.

Audit events (``job_event_log``)
  worksite_corrected      automation moved a job to the worksite matching Kimedics' address
  worksite_team_override  a person's worksite disagrees with Kimedics; kept, reported once
  worksite_created        automation added a worksite; ``reason`` says why it was safe
  worksite_confirmed      a person's choice for an office + address; never overridden
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, Optional

from utils.worksite_match import (
    CREATE,
    HOLD,
    KEEP,
    MATCH,
    MOVE,
    Decision,
    client_code,
    compare_streets,
    decide_worksite,
    house_number,
)

WORKSITE_FIELD = "Job_Worksite_Location_1__c"
CREATE_FAILED = "create_failed"
_CACHE_SECONDS = 120
_cache: dict[str, Any] = {}


def _token() -> tuple[str, str]:
    from utils.sf_scrape_sync import _rest_token_from_env

    tok = _rest_token_from_env()
    if not tok:
        raise RuntimeError("no Salesforce credentials")
    return tok


def load_context(conn, *, refresh: bool = False, schema: str = "public") -> dict[str, Any]:
    """Worksite accounts, automation-created ids and team confirmations (cached briefly)."""
    if not refresh and _cache and time.monotonic() - _cache["at"] < _CACHE_SECONDS:
        return _cache
    from utils.salesforce import query_all
    from utils.sf_push_defaults import SF_ACCOUNT_ASPEN_DENTAL_MANAGEMENT_ID

    iu, at = _token()
    accounts = query_all(
        iu,
        at,
        "SELECT Id, Name, ShippingStreet, ShippingCity, ShippingState, CreatedDate FROM Account "
        f"WHERE ParentId = '{SF_ACCOUNT_ASPEN_DENTAL_MANAGEMENT_ID}'",
    )
    if not accounts:
        raise RuntimeError("Salesforce returned no worksites")  # never decide on an empty list
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT DISTINCT payload->>'salesforce_account_id' FROM {schema}.job_event_log "
            "WHERE event_type = 'worksite_created'"
        )
        automation_ids = {r[0] for r in cur.fetchall() if r[0]}
        cur.execute(
            "SELECT payload->>'client_code', payload->>'address', payload->>'salesforce_account_id' "
            f"FROM {schema}.job_event_log WHERE event_type = 'worksite_confirmed' ORDER BY created_at, id"
        )
        confirmed = [tuple(r) for r in cur.fetchall()]
    _cache.clear()
    _cache.update(
        at=time.monotonic(), accounts=accounts, automation_ids=automation_ids, confirmed=confirmed
    )
    return _cache


def _confirmed_id(ctx: dict[str, Any], row: dict) -> Optional[str]:
    code = client_code(row.get("practice_value"))
    if not code:
        return None
    for c, address, wid in reversed(ctx["confirmed"]):
        # A confirmation covers the address it was made for; if the office moves, decide again.
        same = (address or "") == (row.get("address_line") or "") or (
            compare_streets(address, row.get("address_line")) == MATCH
        )
        if c == code and same:
            return wid
    return None


def _decide(
    ctx: dict[str, Any], row: dict, current_id: Optional[str], office_addresses: Any = ()
) -> Decision:
    return decide_worksite(
        address=row.get("address_line"),
        city=row.get("city"),
        state=row.get("state"),
        current_id=current_id,
        accounts=ctx["accounts"],
        automation_ids=ctx["automation_ids"],
        confirmed_id=_confirmed_id(ctx, row),
        office_addresses=office_addresses,
    )


def _office_addresses(conn, row: dict, schema: str) -> set[str]:
    """Every address this office number has had, in Kimedics and on its Salesforce jobs."""
    from utils.salesforce import query_all

    code = client_code(row.get("practice_value"))
    if not code:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT practice_value, address_line FROM {schema}.job_current "
            "WHERE practice_value LIKE %s AND job_id <> %s",
            (f"%{code}%", str(row.get("job_id") or "")),
        )
        found = [(p, a) for p, a in cur.fetchall() if house_number(a)]
    iu, at = _token()
    for j in query_all(
        iu, at,
        "SELECT Job_Client_Job_Id__c, Job_Worksite_Location_1__r.ShippingStreet FROM Job__c "
        f"WHERE Job_Client_Job_Id__c LIKE '%{code}%' AND {WORKSITE_FIELD} != null",
    ):
        street = (j.get("Job_Worksite_Location_1__r") or {}).get("ShippingStreet")
        found.append((j.get("Job_Client_Job_Id__c"), street or ""))
    return {a for p, a in found if client_code(p) == code}


def _exists_outside_aspen_list(ctx: dict[str, Any], row: dict) -> bool:
    """An account at this address that is not under Aspen's parent account."""
    from utils.address_normalize import normalize_state
    from utils.salesforce import query_all

    num = house_number(row.get("address_line"))
    if not num:
        return False
    listed = {a["Id"] for a in ctx["accounts"]}
    iu, at = _token()
    for a in query_all(
        iu, at,
        "SELECT Id, ShippingStreet, ShippingState, BillingStreet, BillingState FROM Account "
        f"WHERE ShippingStreet LIKE '%{num}%' OR BillingStreet LIKE '%{num}%'",
    ):
        if a["Id"] in listed:
            continue
        for kind in ("Shipping", "Billing"):
            street, st = (a.get(f"{kind}Street") or ""), normalize_state(a.get(f"{kind}State"))
            at_num = street[max(street.lower().find(num), 0):]  # skip a business name in front
            if compare_streets(row.get("address_line"), at_num) == MATCH and (
                not st or st == normalize_state(row.get("state"))
            ):
                return True
    return False


def _same_name(ctx: dict[str, Any], row: dict) -> Optional[str]:
    from utils.sf_worksite_create import worksite_name_from_practice

    def key(name: Optional[str]) -> str:
        return "".join(ch for ch in (name or "").lower() if ch.isalnum())

    want = key(worksite_name_from_practice(row.get("practice_value"), row.get("city") or "", row.get("state") or ""))
    return next((a["Id"] for a in ctx["accounts"] if key(a.get("Name")) == want), None)


def vet_create(conn, row: dict, *, schema: str = "public") -> Decision:
    """CREATE only when nothing in Salesforce or this office's history says otherwise. No writes."""
    ctx = load_context(conn, refresh=True, schema=schema)
    decision = _decide(ctx, row, None)
    if decision.action != CREATE:
        return decision
    if not client_code(row.get("practice_value")):
        return Decision(HOLD, None, "no_office_number")
    decision = _decide(ctx, row, None, _office_addresses(conn, row, schema))
    same_name = _same_name(ctx, row)
    if decision.action == CREATE and same_name:
        # That office is already here, so the Kimedics address is probably the wrong part.
        return Decision(HOLD, None, "office_name_exists", (same_name,))
    if decision.action == CREATE and _exists_outside_aspen_list(ctx, row):
        return Decision(HOLD, None, "exists_outside_aspen_list")
    return decision


def _create(conn, row: dict, *, schema: str, run_id: Optional[int]) -> Decision:
    """Looks like a new office: re-check against fresh data and its history, then create one."""
    from utils.sf_worksite_create import create_worksite_account

    with conn.cursor() as cur:  # one creator at a time, or two runs could add the same office
        cur.execute("SELECT pg_try_advisory_xact_lock(hashtext('proxi_worksite_create'))")
        if not cur.fetchone()[0]:
            return Decision(HOLD, None, CREATE_FAILED)
    decision = vet_create(conn, row, schema=schema)
    if decision.action != CREATE:
        return decision
    iu, at = _token()
    wid = create_worksite_account(
        conn,
        row.get("city") or "",
        row.get("state") or "",
        instance_url=iu,
        access_token=at,
        address_line=(row.get("address_line") or "").strip() or None,
        schema=schema,
        run_id=run_id,
        job_id_for_log=(row.get("job_id") or "").strip() or None,
        practice_value=row.get("practice_value"),
        reason=decision.reason,
    )
    if not wid:
        # The job is still created, with a blank worksite; the 30-minute check tries again.
        return Decision(HOLD, None, CREATE_FAILED)
    _cache.clear()
    return Decision(MOVE, wid, "created")


def resolve_worksite_for_row(
    conn,
    row: dict,
    *,
    create: bool = True,
    refresh: bool = False,
    schema: str = "public",
    run_id: Optional[int] = None,
) -> Decision:
    """Worksite for a Kimedics row that has none yet."""
    decision = _decide(load_context(conn, refresh=refresh, schema=schema), row, None)
    if decision.action == CREATE and create:
        return _create(conn, row, schema=schema, run_id=run_id)
    return decision


def _last_automation_worksite(conn, sf_job_id: str, schema: str) -> Optional[str]:
    """The worksite this job had after our last write or compare."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT COALESCE(payload->'next'->>'{WORKSITE_FIELD}', payload->>'to_id')
            FROM {schema}.job_event_log
            WHERE job_id IN (SELECT job_id FROM {schema}.job_current WHERE sf_job_id = %s)
              AND event_type IN ('sf_scrape_fields_patched', 'sf_scrape_fields_skip', 'worksite_corrected')
              AND payload->>'sf_job_id' = %s
              AND COALESCE(payload->>'reason', '') <> 'dry_run'
              AND COALESCE(payload->'next'->>'{WORKSITE_FIELD}', payload->>'to_id') IS NOT NULL
            ORDER BY created_at DESC, id DESC LIMIT 1
            """,
            (sf_job_id, sf_job_id),
        )
        r = cur.fetchone()
    return r[0] if r else None


def _describe(ctx: dict[str, Any], wid: Optional[str]) -> dict[str, Optional[str]]:
    a = next((x for x in ctx["accounts"] if x["Id"] == wid), None) or {}
    return {"id": wid, "name": a.get("Name"), "street": a.get("ShippingStreet"), "city": a.get("ShippingCity")}


def describe_unlisted(wid: str) -> dict[str, Optional[str]]:
    """An account that is not under Aspen's parent account (usually a stray duplicate)."""
    from utils.salesforce import query_all

    iu, at = _token()
    found = query_all(
        iu, at,
        "SELECT Name, ShippingStreet, ShippingCity, BillingStreet FROM Account "
        f"WHERE Id = '{wid}'",
    )
    a = found[0] if found else {}
    return {
        "id": wid, "name": a.get("Name"), "city": a.get("ShippingCity"),
        "street": a.get("ShippingStreet") or a.get("BillingStreet"),
    }


def change_payload(ctx: dict[str, Any], row: dict, sf_job_id: str, old: Optional[str], new: Optional[str], reason: str) -> dict:
    a, b = _describe(ctx, old), _describe(ctx, new)
    if old and not a["name"]:
        try:
            a = describe_unlisted(old)
        except Exception as exc:
            print(f"[worksite] could not read previous worksite {old}: {exc}")
    return {
        "sf_job_id": sf_job_id,
        "practice_value": row.get("practice_value"),
        "kimedics_address": row.get("address_line"),
        "from_id": old,
        "from_name": a["name"],
        "from_street": a["street"],
        "to_id": new,
        "to_name": b["name"],
        "to_street": b["street"],
        "reason": reason,
        # Duplicate records of one office: the printed address does not really change.
        "same_address": bool(old) and compare_streets(a["street"], b["street"]) == MATCH,
    }


def decide_for_salesforce_job(
    conn,
    row: dict,
    *,
    sf_job_id: str,
    current_id: Optional[str],
    schema: str = "public",
    run_id: Optional[int] = None,
    dry_run: bool = False,
) -> Decision:
    """Decide for an existing Job__c, keeping any worksite a person put there."""
    from utils.supabase_db import log_job_event

    ctx = load_context(conn, schema=schema)
    cur = (current_id or "").strip() or None
    decision = _decide(ctx, row, cur)
    if not cur or decision.action == KEEP:
        return decision
    ours = _last_automation_worksite(conn, sf_job_id, schema)
    if not ours or ours == cur:
        return decision

    # Someone changed it since our last write. Their choice stands.
    jid = (row.get("job_id") or "").strip()
    if not dry_run:
        code = client_code(row.get("practice_value"))
        if code:
            log_job_event(
                conn, job_id=jid, event_type="worksite_confirmed", schema=schema, run_id=run_id,
                payload={
                    "client_code": code, "address": row.get("address_line"),
                    "salesforce_account_id": cur, "sf_job_id": sf_job_id, "source": "changed_in_salesforce",
                },
            )
            ctx["confirmed"].append((code, row.get("address_line"), cur))
        if decision.action == MOVE:
            payload = change_payload(ctx, row, sf_job_id, cur, decision.worksite_id, "changed_by_team")
            if not payload["same_address"]:
                log_job_event(
                    conn, job_id=jid, event_type="worksite_team_override", schema=schema,
                    run_id=run_id, payload=payload,
                )
    return replace(decision, action=KEEP, worksite_id=cur, reason="changed_by_team")


def apply_worksite_decision(
    conn,
    job_row: dict,
    desired: dict[str, Any],
    current: dict[str, Any],
    *,
    sf_job_id: str,
    schema: str = "public",
    run_id: Optional[int] = None,
    dry_run: bool = False,
) -> Optional[dict]:
    """
    Set or remove the worksite in ``desired``. Returns the audit payload when it will change.

    Any doubt or failure removes the field, which leaves Salesforce exactly as it is.
    """
    desired.pop(WORKSITE_FIELD, None)
    if conn is None:
        return None
    cur = (str(current.get(WORKSITE_FIELD) or "")).strip() or None
    try:
        decision = decide_for_salesforce_job(
            conn, job_row, sf_job_id=sf_job_id, current_id=cur, schema=schema, run_id=run_id, dry_run=dry_run
        )
        if decision.action == CREATE and not dry_run:
            decision = _create(conn, job_row, schema=schema, run_id=run_id)
        if decision.action != MOVE or not decision.worksite_id or decision.worksite_id == cur:
            return None
        ctx = load_context(conn, schema=schema)
    except Exception as exc:
        print(f"[worksite] left unchanged for {job_row.get('job_id')}: {type(exc).__name__}: {exc}")
        return None
    desired[WORKSITE_FIELD] = decision.worksite_id
    return change_payload(ctx, job_row, sf_job_id, cur, decision.worksite_id, decision.reason)
