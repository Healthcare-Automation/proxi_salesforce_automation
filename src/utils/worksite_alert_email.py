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

_RED, _AMBER, _GREEN = "#b42318", "#b54708", "#067647"


def _dates(ds: Sequence[str]) -> str:
    out = [f"{d:%a, %b} {d.day}" for d in sorted({date.fromisoformat(x[:10]) for x in ds})]
    return ", ".join(out[:6]) + (f" and {len(out) - 6} more" if len(out) > 6 else "")


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _place(name: Optional[str], street: Optional[str]) -> str:
    return ", ".join(x for x in ((name or "").replace("Aspen Dental - ", ""), street) if x) or "No worksite"


def _card(x: dict, iu: str, color: str, lines: list[tuple[str, str]], action: str) -> tuple[str, str]:
    meta = " · ".join(v for v in (x.get("job_name"), x.get("placement"), x.get("status")) if v)
    url = f"{iu.rstrip('/')}/{x['sf_job_id']}"
    rows = "".join(
        f'<div style="margin-top:8px"><div style="font-size:12px;color:#667085">{escape(k)}</div>'
        f'<div style="font-size:15px;color:#101828;font-weight:600">{escape(v)}</div></div>'
        for k, v in lines
    )
    html = (
        f'<div style="border:1px solid #e4e7ec;border-left:4px solid {color};border-radius:6px;'
        f'padding:14px 16px;margin:0 0 12px">'
        f'<div style="font-size:16px;font-weight:700;color:#101828">{escape(x["practice_value"] or "")}</div>'
        f'<div style="font-size:13px;margin-top:2px"><a href="{escape(url)}" style="color:#175cd3">{escape(meta)}</a></div>'
        f'{rows}<div style="font-size:14px;color:#344054;margin-top:10px;line-height:1.5">{escape(action)}</div></div>'
    )
    text = "\n".join([x["practice_value"] or "", meta, *(f"{k}: {v}" for k, v in lines), action, url, ""])
    return html, text


def build_worksite_alert(d: dict[str, Any]) -> tuple[str, str, str]:
    """(subject, html, text)"""
    iu = d["instance_url"]
    check = len(d["bookings"]) + len(d["review"]) + len(d["overrides"])
    fixed = d["corrected"]
    resend = [x for x in fixed if x["shift_dates"]]
    todo = check + len(resend)
    if todo:
        subject = f"Action needed: {_n(todo, 'Aspen worksite address', 'Aspen worksite addresses')} to check"
    else:
        subject = f"No action needed: {_n(len(fixed), 'Aspen worksite address', 'Aspen worksite addresses')} corrected"

    sections: list[tuple[str, str, list[tuple[str, str]]]] = []
    if d["bookings"]:
        sections.append((
            "Upcoming shifts: booking and job don't match",
            "The confirmation letter prints the address on the job, not the booking.",
            [_card(x, iu, _RED, [
                ("Shifts", _dates(x["shift_dates"])),
                ("Booked at", _place(x["booked_name"], x["booked_street"])),
                ("Letter will show", _place(x["worksite_name"], x["worksite_street"])),
                ("Kimedics says", x["kimedics_address"] or "No address"),
            ], "Check which one is right and fix the job or the booking. If a letter already went out "
               "with the wrong address, send a new one.") for x in d["bookings"]],
        ))
    if resend:
        sections.append((
            "Corrected, but there are upcoming shifts",
            "The job is fixed. Letters already sent still show the old address.",
            [_card(x, iu, _RED, [
                ("Shifts", _dates(x["shift_dates"])),
                ("Was", _place(x["from_name"], x["from_street"])),
                ("Now", _place(x["to_name"], x["to_street"])),
            ], "Check the last letter sent for these shifts. If it shows the old address, send a new one.")
             for x in resend],
        ))
    if d["review"] or d["overrides"]:
        cards = []
        for x in d["overrides"]:
            cards.append(_card(x, iu, _AMBER, [
                ("Kimedics says", x["kimedics_address"] or "No address"),
                ("Salesforce has", _place(x["from_name"], x["from_street"])),
                ("Matches Kimedics", _place(x["to_name"], x["to_street"])),
            ], "This worksite was changed by hand, so it was left as is. If that was intended, nothing to do."))
        for x in d["review"]:
            if x["kind"] == "missing":
                act = "No worksite matches this address, so the job has none. Pick the right worksite on the job, or add it."
            elif x["kind"] == "number":
                act = ("Same street, different number. If Kimedics is right, correct the street address on the "
                       "worksite. If Salesforce is right, reply to this email.")
            else:
                act = ("These addresses don't match. If it's the right office, correct the street address on the "
                       "worksite. If not, pick the right worksite on the job.")
            cards.append(_card(x, iu, _AMBER, [
                ("Kimedics says", x["kimedics_address"] or "No address"),
                ("Salesforce has", _place(x["worksite_name"], x["worksite_street"])),
                *([("Upcoming shifts", _dates(x["shift_dates"]))] if x["shift_dates"] else []),
            ], act))
        sections.append((
            "Please check the address",
            "These were too unclear to change automatically. Nothing was changed.", cards,
        ))
    quiet = [x for x in fixed if not x["shift_dates"]]
    if quiet:
        sections.append((
            "Corrected automatically",
            "Nothing to do. These jobs have no upcoming shifts.",
            [_card(x, iu, _GREEN, [
                ("Was", _place(x["from_name"], x["from_street"])),
                ("Now", _place(x["to_name"], x["to_street"])),
            ], "Matches the address in Kimedics.") for x in quiet],
        ))

    parts = []
    if todo:
        parts.append(f"{_n(todo, 'item needs', 'items need')} a quick check.")
    if quiet:
        parts.append(f"{_n(len(quiet), 'job was', 'jobs were')} corrected and {'needs' if len(quiet) == 1 else 'need'} nothing from you.")
    intro = " ".join(parts)
    foot = f"{d['checked']} Aspen offices checked against Kimedics."
    if d.get("still_open"):
        foot += f" {_n(d['still_open'], 'item', 'items')} from earlier emails still open."
    foot += " You only get this email when something new comes up."

    body = "".join(
        f'<h2 style="font-size:17px;color:#101828;margin:26px 0 2px">{escape(t)} ({len(cs)})</h2>'
        f'<div style="font-size:14px;color:#475467;margin:0 0 12px">{escape(sub)}</div>' + "".join(c[0] for c in cs)
        for t, sub, cs in sections
    )
    html = (
        '<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;background:#f2f4f7;font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Arial,sans-serif">'
        '<div style="max-width:620px;margin:0 auto;background:#ffffff;padding:24px 20px">'
        '<div style="font-size:13px;color:#475467">Aspen worksite address check</div>'
        f'<h1 style="font-size:22px;line-height:1.3;color:#101828;margin:4px 0 6px">{escape(subject.split(": ", 1)[1].capitalize() if not todo else subject)}</h1>'
        f'<div style="font-size:15px;color:#344054">{escape(intro)}</div>{body}'
        f'<div style="font-size:12px;color:#667085;border-top:1px solid #e4e7ec;margin-top:22px;padding-top:12px">{escape(foot)}</div>'
        '</div></body></html>'
    )
    text = "\n".join([subject, "", intro, ""] + [
        line for t, sub, cs in sections for line in (t.upper(), sub, "", *(c[1] for c in cs))
    ] + [foot])
    return subject, html, text


def send_worksite_alert(d: dict[str, Any], recipients: Optional[Sequence[str]] = None) -> bool:
    subject, html, text = build_worksite_alert(d)
    return _send(subject, html, text, recipients=recipients or WORKSITE_ALERT_RECIPIENTS)
