"""Kopien im Exchange-Hauptkalender anlegen, ändern und löschen."""

from datetime import date, datetime, timedelta

import requests
from exchangelib import CalendarItem, EWSDate, EWSDateTime, EWSTimeZone
from exchangelib.errors import EWSError
from exchangelib.items import SEND_TO_NONE


def _when(t, tz):
    """Beginn und Ende so, wie exchangelib sie erwartet."""
    if t["all_day"]:
        # exchangelib erwartet den letzten Tag, nicht den Tag danach.
        return (EWSDate.from_date(date.fromisoformat(t["start"])),
                EWSDate.from_date(date.fromisoformat(t["end"]) - timedelta(days=1)))
    return tuple(EWSDateTime(*datetime.fromisoformat(t[k]).utctimetuple()[:6],
                             tzinfo=EWSTimeZone("UTC")).astimezone(tz) for k in ("start", "end"))


class ExchangeWriter:
    errors = (EWSError, requests.exceptions.RequestException, ValueError)

    def __init__(self, account):
        self.account = account

    def _fields(self, t):
        start, end = _when(t, self.account.default_timezone)
        return {
            "subject": t["subject"], "location": t["location"] or None, "body": t["body"],
            "start": start, "end": end, "is_all_day": t["all_day"],
            "legacy_free_busy_status": t["status"], "sensitivity": t["sensitivity"],
            "categories": t["categories"] or None, "reminder_is_set": False,
            "exsync_source_id": t["id"], "exsync_fingerprint": t["fingerprint"],
            # Diese Markierung kennt exchange-mirror. Läuft es versehentlich noch,
            # hält es unsere Kopien so nicht für Originale und löscht sie nicht.
            "mirror_source_id": f"exsync::{t['id']}",
        }

    def create(self, t):
        CalendarItem(account=self.account, folder=self.account.calendar, **self._fields(t)).save(
            send_meeting_invitations=SEND_TO_NONE)

    def update(self, copy, t):
        self._check(copy)
        values = self._fields(t)
        for name, value in values.items():
            setattr(copy.item, name, value)
        copy.item.save(update_fields=list(values), send_meeting_invitations=SEND_TO_NONE)

    def delete(self, copy):
        self._check(copy)
        copy.item.move_to_trash(send_meeting_cancellations=SEND_TO_NONE)

    @staticmethod
    def _check(copy):
        # Letzte Sicherung: niemals einen Originaltermin anfassen.
        if not (copy.item.exsync_source_id or copy.item.mirror_source_id):
            raise ValueError("Termin trägt keine Kopie-Markierung")


class FeedWriter(ExchangeWriter):
    """Schreibt Stundenplantermine. Kategorien und Erinnerungen, die du selbst
    gesetzt hast (z. B. DoNotSync), bleiben beim Ändern erhalten."""

    def __init__(self, account, category):
        super().__init__(account)
        self.category = category

    def _base(self, t):
        start, end = _when(t, self.account.default_timezone)
        return {
            "subject": t["subject"], "location": t["location"] or None, "body": t["body"],
            "start": start, "end": end, "is_all_day": t["all_day"],
            "legacy_free_busy_status": t["status"],
            "exsync_feed_id": t["id"], "exsync_fingerprint": t["fingerprint"],
        }

    def _fields(self, t):
        return self._base(t) | {"reminder_is_set": False,
                                "categories": [self.category] if self.category else None}

    def update(self, copy, t):
        self._check(copy)
        values = self._base(t)
        wanted = {*(copy.item.categories or ()), self.category} - {""}
        if wanted != set(copy.item.categories or ()):
            values["categories"] = sorted(wanted)
        for name, value in values.items():
            setattr(copy.item, name, value)
        copy.item.save(update_fields=list(values), send_meeting_invitations=SEND_TO_NONE)

    def delete(self, copy):
        if not copy.item.exsync_feed_id:
            raise ValueError("Termin gehört nicht zum Stundenplan")
        copy.item.move_to_trash(send_meeting_cancellations=SEND_TO_NONE)

    @staticmethod
    def _check(copy):
        if not (copy.item.exsync_feed_id or copy.item.ics_import_key):
            raise ValueError("Termin gehört nicht zum Stundenplan")
