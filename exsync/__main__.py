"""Kommandozeile: python -m exsync keygen | export | plan | sync | show"""

import argparse
import contextlib
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import ExsyncError, __version__
from .config import DEFAULT_TITLES, load_config, read_secret
from .plan import Copy
from .policy import Decision
from .snapshot import decrypt, encrypt, new_key, parse_key, write_private


def print_table(counts):
    columns = list(Decision)
    print(f"{'Status':<22}" + "".join(f"{d.value:>16}" for d in columns) + f"{'Summe':>8}")
    extra = sorted({str(s) for s, _ in counts} - set(DEFAULT_TITLES))
    for status in [*DEFAULT_TITLES, *extra]:
        row = [sum(n for (s, d), n in counts.items() if str(s) == status and d is c)
               for c in columns]
        print(f"{DEFAULT_TITLES.get(status, status):<22}"
              + "".join(f"{n:>16}" for n in row) + f"{sum(row):>8}")
    row = [sum(n for (_, d), n in counts.items() if d is c) for c in columns]
    print(f"{'Summe':<22}" + "".join(f"{n:>16}" for n in row) + f"{sum(row):>8}")


def cmd_keygen(args):
    try:
        write_private(args.file, (new_key() + "\n").encode(), overwrite=False)
    except FileExistsError:
        raise ExsyncError(f"{args.file} gibt es schon und wird nicht überschrieben") from None
    print(f"Schlüssel geschrieben: {args.file}")


MAX_LOGIN_FAILURES = 3


class LoginGuard:
    """Nach mehreren abgelehnten Anmeldungen pausieren. Sonst sperrt der Timer
    nach einer Passwortänderung das Konto."""

    def __init__(self, cfg):
        self.password_file = cfg.password_file
        self.file = Path(cfg.snapshot_file).with_suffix(".login")

    def _failures(self):
        try:
            if self.file.stat().st_mtime < Path(self.password_file).stat().st_mtime:
                return 0    # Passwortdatei seither erneuert
            return int(self.file.read_text() or 0)
        except (OSError, ValueError):
            return 0

    def check(self):
        if self._failures() >= MAX_LOGIN_FAILURES:
            raise ExsyncError(f"Pause nach {MAX_LOGIN_FAILURES} abgelehnten Anmeldungen. Passwort in "
                              f"{self.password_file} erneuern, bei richtigem Passwort: "
                              f"touch {self.password_file}")

    def failed(self):
        write_private(self.file, str(self._failures() + 1).encode())

    def succeeded(self):
        self.file.unlink(missing_ok=True)


@contextlib.contextmanager
def single_run(cfg):
    """Gleichzeitige Läufe verhindern (Timer und Handaufruf)."""
    try:
        import fcntl
    except ImportError:     # Windows
        yield
        return
    path = Path(cfg.snapshot_file).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ExsyncError("Ein anderer Lauf ist noch aktiv") from None
        yield


def read_exchange(cfg):
    """Kalender lesen. Liefert (Snapshot-Daten, Zähler, Warnungen, Termine, Zeitraum, Konto)."""
    import requests
    from exchangelib.errors import EWSError, UnauthorizedError

    from .export import build_snapshot, connect, read_calendar

    password = read_secret(cfg.password_file)
    guard = LoginGuard(cfg)
    guard.check()
    try:
        account = connect(cfg, password)
        items, start, end = read_calendar(cfg, account)
        guard.succeeded()
        return *build_snapshot(cfg, account, items, start, end), items, (start, end), account
    except UnauthorizedError:
        guard.failed()
        raise ExsyncError("Anmeldung abgelehnt (401). Nicht oft wiederholen, "
                          "sonst droht eine Kontosperre.") from None
    except (EWSError, requests.exceptions.RequestException) as exc:
        hint = " (TLS: ca_file setzen?)" if "CERTIFICATE_VERIFY_FAILED" in str(exc) else ""
        raise ExsyncError(f"Exchange-Abfrage fehlgeschlagen{hint}: "
                          f"{type(exc).__name__}: {str(exc)[:300]}") from None


def print_warnings(warnings):
    for warning in warnings:
        print(f"WARNUNG: {warning}", file=sys.stderr)


def cmd_export(args):
    cfg = load_config(args.config)
    key = parse_key(read_secret(cfg.key_file))
    data, counts, warnings, *_ = read_exchange(cfg)
    print_table(counts)
    print_warnings(warnings)
    if args.dry_run:
        print("Testlauf: kein Snapshot geschrieben.")
        return
    blob = encrypt(data, key, cfg.site)
    write_private(cfg.snapshot_file, blob)
    print(f"{len(data['events'])} Termine verschlüsselt gespeichert: "
          f"{cfg.snapshot_file} ({len(blob) / 1024:.1f} KiB)")


def when(cfg, start, all_day):
    if all_day:
        return f"{date.fromisoformat(start):%d.%m.%Y} ganztägig"
    return f"{datetime.fromisoformat(start).astimezone(ZoneInfo(cfg.timezone)):%d.%m.%Y %H:%M}"


def update_timetable(cfg, items, window, account, *, write, allow_deletions):
    """Stundenplan in den Hauptkalender übernehmen. True, wenn sich etwas geändert hat.
    Fehler sind nur eine Warnung: Der übrige Abgleich soll weiterlaufen."""
    from .apply import execute
    from .export import SYSTEM_CA, find_feed_items
    from .feed import fetch_feed, in_window, parse_feed, plan_feed
    from .writer import FeedWriter

    try:
        text = fetch_feed(cfg.timetable.url, cfg.timetable.ca_file or SYSTEM_CA)
        tz = ZoneInfo(cfg.timezone)
        own, imported = ([c for c in group if in_window(c, window, tz)]
                         for group in find_feed_items(items))
        plan = plan_feed([t for t in parse_feed(cfg, text, window) if in_window(
            Copy(None, t["start"], t["end"], t["all_day"], t["status"], ""), window, tz)], own, imported)
    except ExsyncError as exc:
        print_warnings([f"{exc}. Stundenplantermine bleiben unverändert."])
        return False
    adopted = sum(c.id is None for c, _ in plan.update)
    print(f"Stundenplan: anlegen {len(plan.create)}, ändern {len(plan.update) - adopted}, "
          f"vom ICS-Importer übernehmen {adopted}, löschen {len(plan.delete)}, "
          f"unverändert {plan.unchanged}" + ("" if write else " (nur geplant)"))
    if plan.kept:
        print(f"  {plan.kept} Importer-Termine ohne Entsprechung im Feed bleiben unangetastet")
    if plan.blocked and not allow_deletions:
        print_warnings([f"{plan.blocked} Erzwingen: 'sync --allow-deletions'"])
        return False
    if not write or not (plan.create or plan.update or plan.delete):
        return False
    result = execute(plan, FeedWriter(account, cfg.timetable.category), allow_blocked=True)
    if result.errors:
        print_warnings(["Stundenplan nicht vollständig übernommen: "
                        + ", ".join(sorted(set(result.errors)))])
    return True


def exchange_and_plan(cfg, *, write=False, allow_deletions=False, timetable=True):
    """Snapshots austauschen und Plan berechnen. Liefert (Plan, Gegenseite, Konto),
    oder None, wenn von der Gegenseite noch nichts vorliegt. write: auch den
    Stundenplan eintragen und den Verfügbarkeitskalender veröffentlichen."""
    from .export import SYSTEM_CA, find_copies
    from .plan import check_age, make_plan
    from .storage import WebDav

    if not cfg.peer:
        raise ExsyncError("In der Konfiguration fehlt peer (Name der Gegenseite). Die Zeile "
                          "muss oberhalb des ersten Abschnitts in [Klammern] stehen.")
    if not cfg.storage:
        raise ExsyncError("In der Konfiguration fehlt der Abschnitt [storage]")
    key = parse_key(read_secret(cfg.key_file))
    store = WebDav(cfg.storage.endpoints, read_secret(cfg.storage.password_file),
                   cfg.storage.ca_file or SYSTEM_CA)

    data, _, warnings, items, window, account = read_exchange(cfg)
    if cfg.timetable and timetable and update_timetable(
            cfg, items, window, account, write=write, allow_deletions=allow_deletions):
        data, _, warnings, items, window, account = read_exchange(cfg)
    print_warnings(warnings)
    blob = encrypt(data, key, cfg.site)
    write_private(cfg.snapshot_file, blob)
    store.put(f"{cfg.site}.snapshot", blob)
    print(f"Hochgeladen: {cfg.site}.snapshot mit {len(data['events'])} Terminen")

    blob = store.get(f"{cfg.peer}.snapshot")
    if blob is None:
        print(f"Von {cfg.peer} liegt noch kein Snapshot vor. Bitte dort 'plan' "
              "ausführen und danach hier wiederholen.")
        return None
    peer = decrypt(blob, key, cfg.peer)
    check_age(cfg, peer)
    print(f"Geladen: {cfg.peer}.snapshot mit {len(peer['events'])} Terminen, "
          f"erstellt {when(cfg, peer['created'], False)}")

    if cfg.ical and write:
        from .ical import build_ical

        store.put(cfg.ical.file, build_ical(cfg, [data, peer]))
        print(f"Hochgeladen: {cfg.ical.file} mit {len(data['events']) + len(peer['events'])} "
              "anonymen Terminen")
    return make_plan(cfg, peer, find_copies(items), window), peer, account


def cmd_plan(args):
    cfg = load_config(args.config)
    with single_run(cfg):
        found = exchange_and_plan(cfg)
    if not found:
        return
    plan = found[0]
    print(f"\nTESTMODUS: Der Kalender wird nicht verändert.\n"
          f"  anlegen          {len(plan.create):>5}\n"
          f"  ändern           {len(plan.update):>5}\n"
          f"  löschen          {len(plan.delete):>5}\n"
          f"  unverändert      {plan.unchanged:>5}\n"
          f"  beibehalten      {plan.kept:>5}   (Original zurückgehalten)")
    if plan.blocked:
        print(f"GESPERRT: {plan.blocked}")

    print(f"\nGegenprobe mit exchange-mirror (Beginn, Ende, Status):\n"
          f"  stimmt überein   {plan.legacy_matched:>5}\n"
          f"  nur alte Kopie   {len(plan.legacy_only):>5}\n"
          f"  nur neu          {len(plan.new_only):>5}")

    def line(kind, start, all_day, status, subject):
        text = f"  {kind:<16} {when(cfg, start, all_day):<21} {DEFAULT_TITLES.get(status, status):<21}"
        print(f"{text} {subject}" if args.titles else text.rstrip())

    for c in plan.legacy_only:
        line("nur alte Kopie", c.start, c.all_day, c.status, c.subject)
    for t in plan.new_only:
        line("nur neu", t["start"], t["all_day"], t["status"], t["subject"])
    for c, t in plan.update:
        line("ändern", t["start"], t["all_day"], t["status"], t["subject"])
    for c in plan.delete:
        line("löschen", c.start, c.all_day, c.status, c.subject)


def cmd_sync(args):
    from .apply import execute
    from .export import find_copies, read_calendar
    from .plan import make_plan
    from .writer import ExchangeWriter

    if args.limit is not None and args.limit < 1:
        raise ExsyncError("--limit muss mindestens 1 sein")
    cfg = load_config(args.config)
    with single_run(cfg):
        # Beim Probelauf mit --limit bleibt der Stundenplan außen vor.
        found = exchange_and_plan(cfg, write=True, allow_deletions=args.allow_deletions,
                                  timetable=args.limit is None)
        if not found:
            return
        plan, peer, account = found
        if plan.blocked and not args.allow_deletions:
            raise ExsyncError(f"GESPERRT: {plan.blocked} Mit 'plan --titles' prüfen. "
                              "Ist alles richtig: 'sync --allow-deletions'")
        result = execute(plan, ExchangeWriter(account), allow_blocked=args.allow_deletions,
                         limit=args.limit)
        print(f"angelegt {result.created}, geändert {result.updated}, gelöscht {result.deleted}, "
              f"alte Kopien ersetzt {result.replaced}, unverändert {plan.unchanged}")
        if result.remaining:
            print(f"Wegen --limit noch offen: {result.remaining}")
        if result.errors:
            raise ExsyncError("Nicht alles ausgeführt, der nächste Lauf versucht es erneut: "
                              + ", ".join(sorted(set(result.errors))))
        if not (result.created or result.updated or result.deleted or result.replaced):
            return
        # Kontrolle: Steht jetzt im Kalender, was dort stehen soll?
        items, start, end = read_calendar(cfg, account)
        check = make_plan(cfg, peer, find_copies(items), (start, end))
    left = len(check.create) + len(check.update)
    if not result.remaining:    # mit --limit wird noch nichts Überholtes gelöscht
        left += len(check.delete)
    if left > result.remaining:
        raise ExsyncError(f"Kontrolle: {left - result.remaining} Kopien weichen noch ab "
                          f"(anlegen {len(check.create)}, ändern {len(check.update)}, "
                          f"löschen {len(check.delete)})")
    print("Kontrolle: Kalender stimmt" + (" (bis auf die offenen)" if result.remaining else ""))


def cmd_show(args):
    cfg = load_config(args.config)
    path = args.file or cfg.snapshot_file
    try:
        blob = Path(path).read_bytes()
    except OSError as exc:
        raise ExsyncError(f"Snapshot nicht lesbar: {path} ({exc.strerror})") from None
    data = decrypt(blob, parse_key(read_secret(cfg.key_file)), args.site or cfg.site)
    print(f"Standort {data['site']}, erstellt {data['created']}, "
          f"{len(data['events'])} Termine, {len(data['withheld'])} zurückgehalten")
    for e in data["events"]:
        mark = "anonym" if e["anonymized"] else ""
        print(f"{when(cfg, e['start'], e['all_day']):<21} {DEFAULT_TITLES[e['status']]:<21} "
              f"{mark:<7} {e['subject']}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="exsync")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("keygen", help="gemeinsamen Schlüssel erzeugen")
    c.add_argument("file")
    c.set_defaults(func=cmd_keygen)
    c = sub.add_parser("export", help="Kalender lesen und Snapshot schreiben")
    c.add_argument("-c", "--config", default="config.toml")
    c.add_argument("--dry-run", action="store_true", help="nur zählen, nichts schreiben")
    c.set_defaults(func=cmd_export)
    c = sub.add_parser("plan", help="Snapshots austauschen und Änderungen anzeigen (Testmodus)")
    c.add_argument("-c", "--config", default="config.toml")
    c.add_argument("--titles", action="store_true", help="Titel mit anzeigen")
    c.set_defaults(func=cmd_plan)
    c = sub.add_parser("sync", help="Snapshots austauschen und Kalender ÄNDERN")
    c.add_argument("-c", "--config", default="config.toml")
    c.add_argument("--limit", type=int, metavar="N", help="höchstens N Termine anlegen oder ändern")
    c.add_argument("--allow-deletions", action="store_true",
                   help="auch auffällig viele Löschungen einmalig ausführen")
    c.set_defaults(func=cmd_sync)
    c = sub.add_parser("show", help="Snapshot entschlüsselt anzeigen (mit Titeln)")
    c.add_argument("-c", "--config", default="config.toml")
    c.add_argument("--file", help="andere Snapshot-Datei")
    c.add_argument("--site", help="Standort der anderen Snapshot-Datei")
    c.set_defaults(func=cmd_show)
    args = p.parse_args(argv)
    try:
        args.func(args)
    except ExsyncError as exc:
        print(f"FEHLER: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
