"""Kommandozeile: python -m exsync keygen | export | plan | show"""

import argparse
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import ExsyncError, __version__
from .config import DEFAULT_TITLES, load_config, read_secret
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


def read_exchange(cfg):
    """Kalender lesen. Liefert (Snapshot-Daten, Zähler, Warnungen, Termine, Zeitraum)."""
    import requests
    from exchangelib.errors import EWSError, UnauthorizedError

    from .export import build_snapshot, connect, read_calendar

    password = read_secret(cfg.password_file)
    try:
        account = connect(cfg, password)
        items, start, end = read_calendar(cfg, account)
        return *build_snapshot(cfg, account, items, start, end), items, (start, end)
    except UnauthorizedError:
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


def cmd_plan(args):
    from .export import SYSTEM_CA, find_copies
    from .plan import check_age, make_plan
    from .storage import WebDav

    cfg = load_config(args.config)
    if not cfg.peer:
        raise ExsyncError("In der Konfiguration fehlt peer (Name der Gegenseite). Die Zeile "
                          "muss oberhalb des ersten Abschnitts in [Klammern] stehen.")
    if not cfg.storage:
        raise ExsyncError("In der Konfiguration fehlt der Abschnitt [storage]")
    key = parse_key(read_secret(cfg.key_file))
    store = WebDav(cfg.storage.url, cfg.storage.user, read_secret(cfg.storage.password_file),
                   cfg.storage.ca_file or SYSTEM_CA)

    data, _, warnings, items, window = read_exchange(cfg)
    print_warnings(warnings)
    blob = encrypt(data, key, cfg.site)
    write_private(cfg.snapshot_file, blob)
    store.put(f"{cfg.site}.snapshot", blob)
    print(f"Hochgeladen: {cfg.site}.snapshot mit {len(data['events'])} Terminen")

    blob = store.get(f"{cfg.peer}.snapshot")
    if blob is None:
        print(f"Von {cfg.peer} liegt noch kein Snapshot vor. Bitte dort 'plan' "
              "ausführen und danach hier wiederholen.")
        return
    peer = decrypt(blob, key, cfg.peer)
    check_age(cfg, peer)
    print(f"Geladen: {cfg.peer}.snapshot mit {len(peer['events'])} Terminen, "
          f"erstellt {when(cfg, peer['created'], False)}")

    plan = make_plan(cfg, peer, find_copies(items), window)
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
