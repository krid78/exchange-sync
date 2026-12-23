"""Stundenplan (ICS-Feed) lesen und mit dem Hauptkalender abgleichen.

Die Termine werden im Hauptkalender wie eigene Termine geführt und gehen deshalb
auch an die Gegenseite. Kein Kalenderzugriff in diesem Modul.
"""

import json
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events
import requests

from . import ExsyncError
from .plan import MAX_DELETION_SHARE, MAX_DELETIONS, Copy, Plan, one_line

MAX_BYTES = 5_000_000
_BUSY = {"FREE": "Free", "TENTATIVE": "Tentative", "BUSY": "Busy", "OOF": "OOF",
         "WORKINGELSEWHERE": "WorkingElsewhere"}


def fetch_feed(url, ca_file):
    # Meldungen nie mit Adresse ausgeben: Sie enthält den persönlichen Schlüssel.
    try:
        r = requests.get(url, timeout=60, allow_redirects=False, verify=str(ca_file) if ca_file else True)
    except requests.exceptions.RequestException as exc:
        raise ExsyncError(f"Stundenplan nicht erreichbar ({type(exc).__name__})") from None
    if r.status_code != 200:
        raise ExsyncError(f"Stundenplan: Server meldet {r.status_code}")
    if len(r.content) > MAX_BYTES:
        raise ExsyncError("Stundenplan ist unerwartet groß")
    try:
        text = r.content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = r.content.decode("cp1252", errors="replace")
    text = text.strip()
    # Eine Anmeldeseite oder abgebrochene Übertragung sähe sonst wie Löschungen aus.
    if not (text.upper().startswith("BEGIN:VCALENDAR") and text.upper().endswith("END:VCALENDAR")):
        raise ExsyncError("Stundenplan: Antwort ist kein vollständiger Kalender")
    return text


def _status(event):
    busy = _BUSY.get(str(event.get("X-MICROSOFT-CDO-BUSYSTATUS", "")).upper())
    if busy:
        return busy
    if str(event.get("TRANSP", "")).upper() == "TRANSPARENT":
        return "Free"
    return "Tentative" if str(event.get("STATUS", "")).upper() == "TENTATIVE" else "Busy"


def parse_feed(cfg, text, window):
    """Zieltermine im Zeitraum, Serien in Einzeltermine aufgelöst."""
    tz = ZoneInfo(cfg.timezone)

    def stamp(value):
        if not isinstance(value, datetime):
            return value.isoformat()
        value = value if value.tzinfo else value.replace(tzinfo=tz)
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        calendar = icalendar.Calendar.from_ical(text)
        series = {str(e.get("UID", "")) for e in calendar.walk("VEVENT")
                  if any(k in e for k in ("RRULE", "RDATE", "RECURRENCE-ID"))}
        lo, hi = (datetime.fromtimestamp(w.timestamp(), tz) for w in window)
        found = recurring_ical_events.of(calendar).between(lo, hi)
        targets, seen = [], set()
        for e in found:
            if str(e.get("STATUS", "")).upper() == "CANCELLED":
                continue
            start = e["DTSTART"].dt
            all_day = not isinstance(start, datetime)
            end = e["DTEND"].dt if "DTEND" in e else start
            if all_day and end <= start:
                end = start + timedelta(days=1)
            fields = {
                "start": stamp(start), "end": stamp(end), "all_day": all_day,
                "status": _status(e),
                "subject": one_line(cfg.timetable.prefix + str(e.get("SUMMARY", ""))),
                "location": one_line(str(e.get("LOCATION", ""))),
                "body": str(e.get("DESCRIPTION", "")).strip(),
            }
            print_ = sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if print_ in seen:      # derselbe Termin steht mehrfach im Feed
                continue
            seen.add(print_)
            uid = str(e.get("UID", ""))
            slot = stamp(e["RECURRENCE-ID"].dt if "RECURRENCE-ID" in e else start) if uid in series else ""
            targets.append(fields | {"id": sha256(f"{uid}\0{slot}".encode()).hexdigest()[:32],
                                     "fingerprint": print_})
    except Exception as exc:
        raise ExsyncError(f"Stundenplan ist nicht lesbar ({type(exc).__name__})") from None
    return sorted(targets, key=lambda t: (t["start"], t["end"], t["subject"]))


def plan_feed(targets, own, imported):
    """own: von exsync gepflegte Stundenplantermine. imported: Termine des
    exchange-ics-importer. Diese werden bei gleicher Zeit übernommen statt doppelt
    angelegt, aber nie gelöscht."""
    plan = Plan(targets=targets)
    own, imported, todo = list(own), list(imported), list(targets)

    def pair(pool, key_copy, key_target):
        nonlocal todo
        rest = []
        for t in todo:
            c = next((c for c in pool if key_copy(c) == key_target(t)), None)
            if c is None:
                rest.append(t)
                continue
            pool.remove(c)
            same = (c.fingerprint == t["fingerprint"] and one_line(c.subject) == t["subject"]
                    and all(getattr(c, k) == t[k] for k in ("start", "end", "all_day", "status")))
            if same:
                plan.unchanged += 1
            else:
                plan.update.append((c, t))
        todo = rest

    # Zuerst exakt gleiche Termine: Manche Systeme vergeben bei jedem Abruf neue
    # UIDs, das darf nicht jedes Mal Änderungen auslösen.
    pair(own, lambda c: (c.start, c.end, one_line(c.subject), c.fingerprint),
         lambda t: (t["start"], t["end"], t["subject"], t["fingerprint"]))
    pair(own, lambda c: c.id, lambda t: t["id"])
    pair(own, lambda c: (c.start, c.end, one_line(c.subject)),
         lambda t: (t["start"], t["end"], t["subject"]))
    pair(imported, lambda c: (c.start, c.end), lambda t: (t["start"], t["end"]))
    plan.create = todo
    plan.delete = own
    plan.kept = len(imported)
    total = len(own) + plan.unchanged + len(plan.update)
    if own and (not targets or len(own) > max(MAX_DELETIONS, MAX_DELETION_SHARE * total)):
        plan.blocked = (f"Stundenplan: {len(own)} von {total} Terminen fehlen im Feed. "
                        "Das ist ungewöhnlich viel und wird nicht ausgeführt.")
    return plan


def in_window(item: Copy, window, tz):
    """Beginnt der Termin im Zeitraum? Nur dann darf sein Fehlen als Löschung gelten."""
    if item.all_day:
        start = datetime.combine(date.fromisoformat(item.start), time(), tzinfo=tz)
    else:
        start = datetime.fromisoformat(item.start)
    return window[0] <= start < window[1]
