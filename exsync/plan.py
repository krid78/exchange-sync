"""Abgleich planen: Snapshot der Gegenseite gegen die Kopien im eigenen Kalender.

Reine Berechnung ohne Netz- oder Kalenderzugriff.
"""

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from . import ExsyncError

CLOCK_SKEW = timedelta(minutes=10)
# Mehr Löschungen als beide Grenzen erlauben, deuten auf einen Fehler hin.
MAX_DELETIONS = 10
MAX_DELETION_SHARE = 0.5


@dataclass(frozen=True)
class Copy:
    """Vorhandene Kopie. id ist None bei Kopien von exchange-mirror."""
    id: str | None
    start: str
    end: str
    all_day: bool
    status: str
    subject: str
    fingerprint: str | None = None
    item: object = field(default=None, compare=False, repr=False)


@dataclass
class Plan:
    create: list = field(default_factory=list)
    update: list = field(default_factory=list)      # (Kopie, Ziel)
    delete: list = field(default_factory=list)
    unchanged: int = 0
    kept: int = 0                                   # Original zurückgehalten
    blocked: str | None = None
    has_withheld: bool = False
    targets: list = field(default_factory=list)
    legacy: list = field(default_factory=list)
    legacy_matched: int = 0
    legacy_only: list = field(default_factory=list)
    new_only: list = field(default_factory=list)


def check_age(cfg, data, now=None):
    created = datetime.fromisoformat(data["created"])
    age = (now or datetime.now(UTC)) - created
    if age > timedelta(minutes=cfg.max_age_minutes):
        raise ExsyncError(f"Snapshot von {data['site']} ist veraltet (erstellt "
                          f"{data['created']}). Es wird nichts abgeglichen.")
    if age < -CLOCK_SKEW:
        raise ExsyncError(f"Snapshot von {data['site']} liegt in der Zukunft. "
                          "Bitte die Uhrzeit beider Rechner prüfen.")


def slot(x):
    """Beginn, Ende und Status einer Kopie oder eines Ziels."""
    if isinstance(x, Copy):
        return x.start, x.end, x.status
    return x["start"], x["end"], x["status"]


def one_line(text):
    """So speichert Exchange kurze Textfelder: einzeilig, höchstens 255 Zeichen."""
    return " ".join(text.split())[:255].rstrip()


def target(cfg, event):
    """So soll die Kopie im eigenen Kalender aussehen."""
    result = {
        "id": event["id"], "start": event["start"], "end": event["end"],
        "all_day": event["all_day"], "status": event["status"],
        "subject": one_line(cfg.copy_prefix + event["subject"]),
        "location": one_line(event.get("location", "")), "body": event.get("body", ""),
        "sensitivity": event.get("sensitivity", "Normal"),
        "categories": sorted({*event.get("categories", ()), cfg.copy_category} - {""}),
    }
    text = json.dumps(result, sort_keys=True, ensure_ascii=False)
    return result | {"fingerprint": sha256(text.encode()).hexdigest()}


def _instant(value, tz):
    if len(value) == 10:
        return datetime.combine(datetime.fromisoformat(value), time(), tzinfo=tz)
    return datetime.fromisoformat(value)


def make_plan(cfg, data, copies, window):
    """window: (Beginn, Ende) des eigenen Zeitraums, mit Zeitzone."""
    tz = ZoneInfo(cfg.timezone)
    # Nur vergleichen, was beide Seiten gelesen haben. Um Mitternacht sind die
    # Zeiträume kurz verschieden, sonst entstünden falsche Löschungen.
    lo = max(window[0], datetime.fromisoformat(data["window"]["start"]))
    hi = min(window[1], datetime.fromisoformat(data["window"]["end"]))

    def inside(start, end):
        first, last = _instant(start, tz), _instant(end, tz)
        return first < hi and (last > lo or first == last >= lo)

    events = [e for e in data["events"] if inside(e["start"], e["end"])]
    copies = [c for c in copies if inside(c.start, c.end)]
    known = {e["id"] for e in data["events"]}
    withheld = {w["id"] for w in data["withheld"]}
    # Ohne ID lässt sich nicht sagen, welche Kopie gemeint ist.
    no_deletion = None in withheld

    plan = Plan(has_withheld=bool(withheld))
    own = {}
    for c in copies:
        if c.id is None:
            continue
        if c.id in own:
            plan.delete.append(c)   # doppelte Kopie
        else:
            own[c.id] = c

    targets = [target(cfg, e) for e in events]
    for t in targets:
        c = own.get(t["id"])
        if c is None:
            plan.create.append(t)
        elif (c.fingerprint != t["fingerprint"]
              or one_line(c.subject) != t["subject"]
              or any(getattr(c, k) != t[k] for k in ("start", "end", "all_day", "status"))):
            plan.update.append((c, t))
        else:
            plan.unchanged += 1
    for c in own.values():
        if c.id in known:
            continue
        if c.id in withheld or no_deletion:
            plan.kept += 1
        else:
            plan.delete.append(c)

    plan.targets = targets
    plan.legacy = [c for c in copies if c.id is None]
    if len(plan.delete) > max(MAX_DELETIONS, MAX_DELETION_SHARE * len(own)):
        plan.blocked = (f"{len(plan.delete)} von {len(own)} Kopien würden gelöscht. "
                        "Das ist ungewöhnlich viel und wird nicht ausgeführt.")

    # Gegenprobe: Entsprechen die neuen Kopien denen von exchange-mirror?
    pool = Counter(slot(c) for c in plan.legacy)
    for t in targets:
        key = slot(t)
        if pool[key]:
            pool[key] -= 1
            plan.legacy_matched += 1
        else:
            plan.new_only.append(t)
    for c in plan.legacy:
        key = slot(c)
        if pool[key]:
            pool[key] -= 1
            plan.legacy_only.append(c)
    if (not plan.blocked and len(plan.legacy_only)
            > max(MAX_DELETIONS, MAX_DELETION_SHARE * len(plan.legacy))):
        plan.blocked = (f"{len(plan.legacy_only)} alte Kopien von exchange-mirror haben keine "
                        "Entsprechung. Das ist ungewöhnlich viel und wird nicht ausgeführt.")
    return plan
