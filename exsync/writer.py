"""Kopien im Exchange-Hauptkalender anlegen, ändern und löschen."""

from datetime import date, datetime, timedelta

import requests
from exchangelib import CalendarItem, EWSDate, EWSDateTime, EWSTimeZone
from exchangelib.errors import EWSError
from exchangelib.items import SEND_TO_NONE


class ExchangeWriter:
    errors = (EWSError, requests.exceptions.RequestException, ValueError)

    def __init__(self, account):
        self.account = account

    def _fields(self, t):
        tz = self.account.default_timezone
        if t["all_day"]:
            start = EWSDate.from_date(date.fromisoformat(t["start"]))
            # exchangelib erwartet den letzten Tag, nicht den Tag danach.
            end = EWSDate.from_date(date.fromisoformat(t["end"]) - timedelta(days=1))
        else:
            start, end = (EWSDateTime(*datetime.fromisoformat(t[k]).utctimetuple()[:6],
                                      tzinfo=EWSTimeZone("UTC")).astimezone(tz)
                          for k in ("start", "end"))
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
