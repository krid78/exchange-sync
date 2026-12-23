"""Hauptkalender über EWS lesen und Snapshot-Daten erzeugen. Nur lesend."""

import os
import ssl
import time
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256

# requests nutzt sonst eine eigene CA-Liste statt der des Systems (wie curl).
if SYSTEM_CA := ssl.get_default_verify_paths().cafile:
    os.environ.setdefault("REQUESTS_CA_BUNDLE", SYSTEM_CA)

from exchangelib import (  # noqa: E402
    DELEGATE, NTLM, Account, CalendarItem, Configuration, Credentials,
    EWSDateTime, EWSTimeZone, ExtendedProperty,
)
from exchangelib.properties import RecurringMasterItemId  # noqa: E402
from exchangelib.winzone import MS_TIMEZONE_TO_IANA_MAP  # noqa: E402

from . import ExsyncError  # noqa: E402
from .plan import Copy  # noqa: E402
from .policy import Decision, build_event, decide  # noqa: E402
from .snapshot import FORMAT  # noqa: E402


class MirrorSourceID(ExtendedProperty):
    """Markierung der Kopien von exchange-mirror."""
    distinguished_property_set_id = "PublicStrings"
    property_name = "MirrorSourceID"
    property_type = "String"


class ExsyncSourceID(ExtendedProperty):
    """Markierung der Kopien, die exsync ab Stufe 3 selbst anlegt."""
    distinguished_property_set_id = "PublicStrings"
    property_name = "ExsyncSourceID"
    property_type = "String"


class ExsyncFingerprint(ExtendedProperty):
    """Prüfsumme des Inhalts, den exsync zuletzt in die Kopie geschrieben hat."""
    distinguished_property_set_id = "PublicStrings"
    property_name = "ExsyncFingerprint"
    property_type = "String"


class ExsyncFeedID(ExtendedProperty):
    """Markierung der Stundenplantermine. Sie gelten sonst als eigene Termine."""
    distinguished_property_set_id = "PublicStrings"
    property_name = "ExsyncFeedID"
    property_type = "String"


class IcsImportEventKey(ExtendedProperty):
    """Markierung des exchange-ics-importer."""
    distinguished_property_set_id = "PublicStrings"
    property_name = "IcsImportEventKey"
    property_type = "String"


CalendarItem.register("exsync_feed_id", ExsyncFeedID)
CalendarItem.register("ics_import_key", IcsImportEventKey)
CalendarItem.register("mirror_source_id", MirrorSourceID)
CalendarItem.register("exsync_source_id", ExsyncSourceID)
CalendarItem.register("exsync_fingerprint", ExsyncFingerprint)

UTC = EWSTimeZone("UTC")  # exchangelib verlangt den eigenen Typ

FIELDS = ["uid", "recurrence_id", "original_start", "type", "start", "end",
          "is_all_day", "legacy_free_busy_status", "categories", "subject",
          "location", "sensitivity", "mirror_source_id", "exsync_source_id",
          "exsync_fingerprint", "exsync_feed_id", "ics_import_key"]


def connect(cfg, password):
    # exchangelib rechnet an einer Stelle mit der Zeitzone des Rechners.
    os.environ["TZ"] = cfg.timezone
    if hasattr(time, "tzset"):
        time.tzset()
    # Manche Termine nennen keine oder nur eine namenlose Zeitzone. Uhrzeiten
    # kommen als UTC und sind davon unabhängig; die Zone bestimmt nur, auf
    # welchen Tag ein ganztägiger Termin fällt.
    for name in (None, "", "Customized Time Zone"):
        MS_TIMEZONE_TO_IANA_MAP[name] = cfg.timezone
    if cfg.ca_file:
        os.environ["REQUESTS_CA_BUNDLE"] = str(cfg.ca_file)
    # Ohne retry_policy: Abbruch beim ersten Fehler, schützt vor Kontosperre.
    return Account(
        cfg.email, autodiscover=False, access_type=DELEGATE,
        default_timezone=EWSTimeZone(cfg.timezone),
        config=Configuration(
            service_endpoint=f"https://{cfg.server}/EWS/Exchange.asmx",
            credentials=Credentials(cfg.user, password), auth_type=NTLM),
    )


def _utc(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slot(item, tz):
    """Ursprünglicher Platz in der Serie. Bleibt gleich, wenn der Einzeltermin
    verschoben wird. None, wenn er sich nicht bestimmen lässt."""
    if item.type not in ("Occurrence", "Exception"):
        return ""
    slot = item.recurrence_id or item.original_start
    if slot is None and item.type == "Occurrence":
        slot = item.start
    if slot is None:
        return None
    if not isinstance(slot, datetime):
        slot = EWSDateTime(slot.year, slot.month, slot.day, tzinfo=tz)
    return _utc(slot)


def _hash(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


def _series_categories(account, items):
    """Kategorien je Serie (UID). None, wenn eine Serie nicht lesbar ist."""
    sample = {}
    for item in items:
        if item.type in ("Occurrence", "Exception") and item.uid:
            sample.setdefault(item.uid, item)
    ids = [RecurringMasterItemId(id=i.id, changekey=i.changekey) for i in sample.values()]
    result = dict.fromkeys(sample)
    masters = account.fetch(ids, folder=account.calendar, only_fields=["uid", "type", "categories"])
    for uid, master in zip(sample, masters, strict=True):
        if (not isinstance(master, Exception) and master.uid == uid
                and master.type == "RecurringMaster"):
            result[uid] = tuple(master.categories or ())
    return result


def _times(item):
    """Beginn und Ende im Snapshot-Format, bei Ganztagsterminen als Datum."""
    if item.is_all_day:
        # exchangelib liefert den letzten Tag, im Snapshot steht der Tag danach.
        return item.start.isoformat(), (item.end + timedelta(days=1)).isoformat()
    return _utc(item.start), _utc(item.end)


def read_calendar(cfg, account, now=None):
    """Alle Termine des Zeitraums lesen. Liefert (Termine, Beginn, Ende)."""
    tz = account.default_timezone
    today = (now or datetime.now(tz)).astimezone(tz).date()

    def midnight(day):
        return EWSDateTime(day.year, day.month, day.day, tzinfo=tz)

    start = midnight(today - timedelta(days=cfg.past_days))
    end = midnight(today + timedelta(days=cfg.future_days + 1))
    wanted = FIELDS + (["text_body"] if cfg.include_body else [])
    items = list(account.calendar.view(start=start, end=end).only(*wanted))
    # Ein unvollständiger Snapshot sähe auf der Gegenseite wie Löschungen aus.
    if failed := sum(isinstance(i, Exception) for i in items):
        raise ExsyncError(f"{failed} Termine nicht lesbar, kein Snapshot geschrieben")

    return items, start, end


def _copy(item, id):
    first, last = _times(item)
    return Copy(id=id, start=first, end=last, all_day=bool(item.is_all_day),
                status=item.legacy_free_busy_status, subject=item.subject or "",
                fingerprint=item.exsync_fingerprint, item=item)


def _is_copy(item):
    return bool(item.mirror_source_id or item.exsync_source_id)


def find_copies(items):
    """Kopien, die exchange-mirror oder exsync hier angelegt haben."""
    return [_copy(i, i.exsync_source_id) for i in items if _is_copy(i)]


def find_feed_items(items):
    """(Stundenplantermine von exsync, Termine des exchange-ics-importer)."""
    originals = [i for i in items if not _is_copy(i)]
    return ([_copy(i, i.exsync_feed_id) for i in originals if i.exsync_feed_id],
            [_copy(i, None) for i in originals if i.ics_import_key and not i.exsync_feed_id])


def build_snapshot(cfg, account, items, start, end):
    """Liefert (Snapshot-Daten, Zähler (Status, Entscheidung), Warnungen)."""
    tz = account.default_timezone
    originals = [i for i in items if not (i.mirror_source_id or i.exsync_source_id)]
    series = _series_categories(account, originals)

    keys = {}
    for item in originals:
        slot = _slot(item, tz)
        keys[item.id] = None if slot is None else (item.uid or item.id, slot)
    duplicates = Counter(keys.values())

    counts = Counter()
    events, withheld, warnings = [], [], []
    for item in items:
        status = item.legacy_free_busy_status
        if item.id not in keys:
            counts[status, Decision.COPY] += 1
            continue
        in_series = item.type in ("Occurrence", "Exception")
        decision = decide(cfg, item.categories, series.get(item.uid) if in_series else ())
        reason = "Serie nicht lesbar" if decision is Decision.WITHHELD else None
        if decision is not Decision.EXCLUDE:
            if keys[item.id] is None:
                reason = "ursprünglicher Serientermin unbekannt"
            elif status not in cfg.titles:
                reason = f"unbekannter Status {status}"
        if reason:
            decision = Decision.WITHHELD
        counts[status, decision] += 1
        if decision is Decision.EXCLUDE:
            continue

        key = keys[item.id]
        if key is None:
            event_id = None
        elif duplicates[key] > 1:
            event_id = _hash(cfg.site, *key, item.id)
        else:
            event_id = _hash(cfg.site, *key)
        if decision is Decision.WITHHELD:
            # Der Gegenseite mitteilen, damit sie eine vorhandene Kopie nicht löscht.
            withheld.append({"id": event_id, "reason": reason})
            warnings.append(f"Termin am {item.start:%d.%m.%Y} zurückgehalten: {reason}")
            continue

        first, last = _times(item)

        def details(item=item):
            return {
                "subject": item.subject or "",
                "location": item.location or "",
                "body": (item.text_body or "") if cfg.include_body else "",
                "categories": sorted(item.categories or ()),
                "sensitivity": item.sensitivity or "Normal",
            }

        events.append(build_event(
            cfg, decision, event_id=event_id, start=first, end=last,
            all_day=bool(item.is_all_day), status=status, details=details))

    data = {
        "format": FORMAT, "site": cfg.site, "created": _utc(datetime.now(UTC)),
        "window": {"start": _utc(start), "end": _utc(end)},
        "events": sorted(events, key=lambda e: (e["start"], e["id"])),
        "withheld": withheld,
    }
    return data, counts, warnings


def collect(cfg, account, now=None):
    return build_snapshot(cfg, account, *read_calendar(cfg, account, now))
