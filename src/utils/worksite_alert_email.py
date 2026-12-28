"""Worksite address alert: its own email, separate from the pipeline alerts and digest."""

from __future__ import annotations

from datetime import date
from html import escape
from typing import Any, Optional, Sequence

from utils.alert_email import ALERT_RECIPIENTS, _send

# Cara is added once Andy has approved how the email looks.
SEND_TO_CLIENT = False
CLIENT_RECIPIENTS = ["cara.griffin@proxidocs.com"]
WORKSITE_ALERT_RECIPIENTS = ALERT_RECIPIENTS + (CLIENT_RECIPIENTS if SEND_TO_CLIENT else [])
WORKSITE_ALERT_AUDIENCE = "client" if SEND_TO_CLIENT else "internal"

_RED, _AMBER = "#b42318", "#b54708"


def _dates(ds: Sequence[str]) -> str:
    out = [f"{d:%a, %b} {d.day}" for d in sorted({date.fromisoformat(x[:10]) for x in ds})]
    return ", ".join(out[:6]) + (f" and {len(out) - 6} more" if len(out) > 6 else "")


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _place(name: Optional[str], street: Optional[str]) -> str:
    return ", ".join(x for x in ((name or "").replace("Aspen Dental - ", ""), street) if x) or "No worksite"


def _card(x: dict, iu: str, color: str, problem: str, lines: list[tuple[str, str]], steps: list[str]) -> tuple[str, str]:
    """One item: what is wrong, the addresses to compare, then numbered steps."""
    meta = " · ".join(v for v in (x.get("job_name"), x.get("placement"), x.get("status")) if v)
    url = f"{iu.rstrip('/')}/{x['sf_job_id']}"
    rows = "".join(
        f'<div style="margin-top:8px"><div style="font-size:13px;color:#475467">{escape(k)}</div>'
        f'<div style="font-size:15px;color:#101828;font-weight:600">{escape(v)}</div></div>'
        for k, v in lines
    )
    todo = "".join(f'<li style="margin:0 0 6px">{escape(t)}</li>' for t in steps)
    html = (
        f'<div style="border:1px solid #e4e7ec;border-left:4px solid {color};border-radius:6px;'
        f'padding:14px 16px;margin:0 0 16px">'
        f'<div style="font-size:17px;font-weight:700;color:#101828">{escape(x["practice_value"] or "")}</div>'
        f'<div style="font-size:13px;margin-top:2px"><a href="{escape(url)}" style="color:#175cd3">{escape(meta)}</a></div>'
        f'<div style="font-size:15px;color:{color};font-weight:600;margin-top:10px;line-height:1.4">{escape(problem)}</div>{rows}'
        f'<div style="background:#f2f4f7;border-radius:6px;padding:12px 14px 6px;margin-top:14px">'
        f'<div style="font-size:14px;font-weight:700;color:#101828;margin-bottom:6px">What to do</div>'
        f'<ol style="margin:0;padding-left:20px;font-size:15px;color:#101828;line-height:1.45">{todo}</ol></div></div>'
    )
    text = "\n".join([
        x["practice_value"] or "", meta, problem, *(f"{k}: {v}" for k, v in lines),
        "What to do:", *(f"{n}. {t}" for n, t in enumerate(steps, 1)), url, "",
    ])
    return html, text


def _cards(d: dict[str, Any]) -> list[tuple[str, str]]:
    iu = d["instance_url"]
    urgent: list[tuple[str, tuple[str, str]]] = []
    later: list[tuple[str, str]] = []

    def add(x: dict, *args) -> None:
        if x["shift_dates"]:
            urgent.append((min(x["shift_dates"]), _card(x, iu, _RED, *args)))
        else:
            later.append(_card(x, iu, _AMBER, *args))

    def shifts(x: dict) -> list[tuple[str, str]]:
        return [("Upcoming shifts", _dates(x["shift_dates"]))] if x["shift_dates"] else []

    # A letter only matters when someone is booked.
    def letter(x: dict) -> list[str]:
        return [
            "Check the last letter sent for these shifts. If its address is wrong, send a new one after "
            "the correction is confirmed."
        ] if x["shift_dates"] else []

    for x in d["bookings"]:
        add(x, "The booking and the job have different addresses. The letter prints the job's address.", [
            *shifts(x),
            ("Booked at", _place(x["booked_name"], x["booked_street"])),
            ("Letter will show", _place(x["worksite_name"], x["worksite_street"])),
            ("Kimedics says", x["kimedics_address"] or "No address"),
        ], ["Check which address the dentist should go to.", "Reply to this email with that address.", *letter(x)])
    for x in d["corrected"]:
        if not x["shift_dates"]:
            continue  # nothing left for anyone to do
        add(x, "The job's address was wrong and is now corrected. A letter already sent may show the old one.", [
            *shifts(x),
            ("Old address (wrong)", _place(x["from_name"], x["from_street"])),
            ("Correct address", _place(x["to_name"], x["to_street"])),
        ], ["Open the last letter sent for these shifts and check the address.",
            "If it shows the old address, send a new letter and tell the dentist.",
            "If it shows the correct address, there is nothing else to do."])
    for x in d["overrides"]:
        add(x, "Someone changed this job's worksite by hand, and it doesn't match Kimedics.", [
            *shifts(x),
            ("Salesforce has", _place(x["from_name"], x["from_street"])),
            ("Kimedics says", x["kimedics_address"] or "No address"),
        ], ["Check which address is right.",
            "If Kimedics is right, reply to this email with \"Use Kimedics\". If Salesforce is right, "
            "there is nothing else to do.", *letter(x)])
    for x in d["review"]:
        if x["kind"] == "missing":
            add(x, "This job has no worksite, because the address doesn't clearly match one in Salesforce.", [
                *shifts(x), ("Kimedics says", x["kimedics_address"] or "No address"),
                *([("Closest in Salesforce", _place(x["closest"]["name"], x["closest"]["street"]))]
                  if x.get("closest") else []),
            ], (["Check whether the closest one in Salesforce is the same office.",
                 "If it is, reply \"Same office\" and the job will be linked to it. If not, reply with the "
                 "office's full address, including the zip code."] if x.get("closest") else
                ["Check the office's full address, including the zip code.",
                 "Reply to this email with it, and the worksite will be linked or added."]) + letter(x))
        else:
            add(x, "The street number is different in Kimedics and Salesforce." if x["kind"] == "number"
                else "Kimedics and Salesforce have different addresses for this office.", [
                *shifts(x),
                ("Kimedics says", x["kimedics_address"] or "No address"),
                ("Salesforce has", _place(x["worksite_name"], x["worksite_street"])),
            ], ["Check which address is right for this office.", "Reply to this email with the right one.", *letter(x)])
    return [c for _, c in sorted(urgent, key=lambda t: t[0])] + later


def build_worksite_alert(d: dict[str, Any]) -> tuple[str, str, str]:
    """(subject, html, text). Only items someone has to act on, soonest shift first."""
    cards = _cards(d)
    subject = f"Action needed: {_n(len(cards), 'Aspen worksite address', 'Aspen worksite addresses')} to check"
    intro = "Please follow the steps under each one. You don't need to change any worksites in Salesforce."
    foot = "You only get this email when something new needs a check."
    if d.get("still_open"):
        foot += f" {_n(d['still_open'], 'item', 'items')} from earlier emails still open."
    html = (
        '<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;background:#f2f4f7;font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Arial,sans-serif">'
        '<div style="max-width:620px;margin:0 auto;background:#ffffff;padding:24px 20px">'
        f'<h1 style="font-size:22px;line-height:1.3;color:#101828;margin:0 0 6px">{escape(subject)}</h1>'
        f'<div style="font-size:15px;color:#344054;line-height:1.5;margin-bottom:18px">{escape(intro)}</div>'
        + "".join(c[0] for c in cards) +
        f'<div style="font-size:13px;color:#475467;border-top:1px solid #e4e7ec;margin-top:22px;padding-top:12px">{escape(foot)}</div>'
        '</div></body></html>'
    )
    return subject, html, "\n".join([subject, "", intro, "", *(c[1] for c in cards), foot])


def send_owner_note(added: list[dict], failed: list[str], instance_url: str) -> bool:
    """Internal only: worksites added in a city that already had one, and anything that failed."""
    lines = [
        f"Added: {e.get('display_label')}, {e.get('street')} (Kimedics: {e.get('practice_value')})\n"
        f"{instance_url.rstrip('/')}/{e.get('salesforce_account_id')}"
        for e in added
    ] + [f"Failed: {f}" for f in failed]
    subject = (
        f"Worksite check: {len(added)} added automatically" + (f", {len(failed)} failed" if failed else "")
    )
    text = "\n\n".join([
        "Added because Kimedics has a full address that matches no existing worksite. "
        "If one looks wrong, fix it in Salesforce." if added else "These need a look.", *lines,
    ])
    html = "".join(f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in text.split("\n\n"))
    return _send(subject, html, text, recipients=ALERT_RECIPIENTS)


def send_worksite_alert(d: dict[str, Any], recipients: Optional[Sequence[str]] = None) -> bool:
    subject, html, text = build_worksite_alert(d)
    return _send(subject, html, text, recipients=recipients or WORKSITE_ALERT_RECIPIENTS)
