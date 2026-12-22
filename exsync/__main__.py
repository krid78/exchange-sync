"""Kommandozeile: python -m exsync keygen | export | show"""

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


def cmd_export(args):
    import requests
    from exchangelib.errors import EWSError, UnauthorizedError

    from .export import collect, connect

    cfg = load_config(args.config)
    key = parse_key(read_secret(cfg.key_file))
    password = read_secret(cfg.password_file)
    try:
        data, counts, warnings = collect(cfg, connect(cfg, password))
    except UnauthorizedError:
        raise ExsyncError("Anmeldung abgelehnt (401). Nicht oft wiederholen, "
                          "sonst droht eine Kontosperre.") from None
    except (EWSError, requests.exceptions.RequestException) as exc:
        hint = " (TLS: ca_file setzen?)" if "CERTIFICATE_VERIFY_FAILED" in str(exc) else ""
        raise ExsyncError(f"Exchange-Abfrage fehlgeschlagen{hint}: "
                          f"{type(exc).__name__}: {str(exc)[:300]}") from None

    print_table(counts)
    for warning in warnings:
        print(f"WARNUNG: {warning}", file=sys.stderr)
    if args.dry_run:
        print("Testlauf: kein Snapshot geschrieben.")
        return
    blob = encrypt(data, key, cfg.site)
    write_private(cfg.snapshot_file, blob)
    print(f"{len(data['events'])} Termine verschlüsselt gespeichert: "
          f"{cfg.snapshot_file} ({len(blob) / 1024:.1f} KiB)")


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
    tz = ZoneInfo(cfg.timezone)
    for e in data["events"]:
        if e["all_day"]:
            when = f"{date.fromisoformat(e['start']):%d.%m.%Y} ganztägig"
        else:
            when = f"{datetime.fromisoformat(e['start']).astimezone(tz):%d.%m.%Y %H:%M}"
        mark = "anonym" if e["anonymized"] else ""
        print(f"{when:<21} {cfg.titles[e['status']]:<21} {mark:<7} {e['subject']}")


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
