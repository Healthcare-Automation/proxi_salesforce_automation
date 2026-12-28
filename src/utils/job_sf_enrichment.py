"""
Fill Salesforce-oriented columns on a parsed job row using Supabase lookup tables.

Worksite Account Id:
- Matched on street address (``utils.worksite_match``); a city can hold several offices.
- Never created here. ``sf_job_supabase_resolve`` / ``sf_scrape_sync`` create one when the
  city has no worksite at all. Anything unclear is left blank and flagged.

``sf_job_id`` still comes from practice / external-id matching or the create-job path in
``sf_job_supabase_resolve``.
"""

from __future__ import annotations

from typing import Any, Optional

from utils.sf_push_defaults import (
    SF_REFERENCE_KEY_PRIMARY,
    format_worksite_display_label,
)


def enrich_cleaned_row_salesforce_fields(
    conn,
    cleaned: dict,
    *,
    schema: str = "public",
    cache: Optional[dict[str, Any]] = None,
    run_id: Optional[int] = None,
) -> None:
    """
    Mutates ``cleaned`` in place: sets sf_primary_account_id, sf_worksite_account_id,
    sf_worksite_display_label when missing and lookups succeed.

    ``cache`` is optional; reused across rows in one batch (keys: primary_id, worksite_default).
    ``run_id``: when set, ``worksite_created`` / ``worksite_create_failed`` events use this
    ``scrape_runs.id`` (pipeline link_batch). Omit for ad-hoc reads (e.g. manual SF push helpers).
    """
    if conn is None or not cleaned:
        return
    local: dict[str, Any] = {} if cache is None else cache

    try:
        from utils.supabase_db import fetch_sf_reference_account_id
    except Exception:
        return

    try:
        if "primary_id" not in local:
            local["primary_id"] = fetch_sf_reference_account_id(
                conn, SF_REFERENCE_KEY_PRIMARY, schema=schema
            )
    except Exception:
        return

    city = (cleaned.get("city") or "").strip()
    state = (cleaned.get("state") or "").strip()

    if not (cleaned.get("sf_worksite_display_label") or "").strip():
        label = format_worksite_display_label(city, state)
        if label:
            cleaned["sf_worksite_display_label"] = label

    if not (cleaned.get("sf_primary_account_id") or "").strip() and local.get("primary_id"):
        cleaned["sf_primary_account_id"] = local["primary_id"]

    # Worksite Account Id: by street address (never by city alone). For a job already in
    # Salesforce the field sync re-decides against the live record, so keep what we have.
    if not (cleaned.get("sf_worksite_account_id") or "").strip():
        try:
            from utils.worksite_resolve import resolve_worksite_for_row

            decision = resolve_worksite_for_row(
                conn, cleaned, create=False, schema=schema, run_id=run_id
            )
        except Exception as exc:
            print(f"[enrich] worksite lookup failed for {cleaned.get('job_id')}: {exc}")
            return
        if decision and decision.worksite_id:
            cleaned["sf_worksite_account_id"] = decision.worksite_id
