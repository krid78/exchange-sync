"""Anonymer Verfügbarkeitskalender als .ics, z. B. zum Abonnieren auf dem iPhone."""

import re
from datetime import date, datetime, timedelta

import icalendar

_LINK = re.compile(r"(?:https?://|www\.)\S+", re.I)


def public_location(text):
    """Ort ohne Einwahllinks: Die Datei ist ohne Passwort abrufbar."""
    return " ".join(_LINK.sub("", text).split()).strip(" ;,|-")


def build_ical(cfg, snapshots):
    """Alle Termine beider Seiten, nur mit Zeit, Status und Ort."""
    cal = icalendar.Calendar()
    cal.add("PRODID", "-//exsync//DE")
    cal.add("VERSION", "2.0")
    cal.add("METHOD", "PUBLISH")
    cal.add("X-WR-CALNAME", cfg.ical.name)
    cal.add("REFRESH-INTERVAL", timedelta(minutes=15), parameters={"VALUE": "DURATION"})
    cal.add("X-PUBLISHED-TTL", "PT15M")
    for data in snapshots:
        stamp = datetime.fromisoformat(data["created"])
        for e in data["events"]:
            parse = date.fromisoformat if e["all_day"] else datetime.fromisoformat
            event = icalendar.Event()
            event.add("UID", f"{e['id']}@exsync")
            event.add("DTSTAMP", stamp)
            event.add("DTSTART", parse(e["start"]))
            event.add("DTEND", parse(e["end"]))
            event.add("SUMMARY", cfg.titles[e["status"]])
            # Geheime Termine haben im Snapshot keinen Ort, hier also auch nicht.
            if cfg.ical.show_location and (place := public_location(e.get("location", ""))):
                event.add("LOCATION", place)
            event.add("TRANSP", "TRANSPARENT" if e["status"] == "Free" else "OPAQUE")
            event.add("STATUS", "TENTATIVE" if e["status"] == "Tentative" else "CONFIRMED")
            event.add("X-MICROSOFT-CDO-BUSYSTATUS", e["status"].upper())
            cal.add_component(event)
    return cal.to_ical()
