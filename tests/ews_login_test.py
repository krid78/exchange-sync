#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["exchangelib>=5.6.1"]
# ///
"""Testet die EWS-Anmeldung (NTLM) an einem Exchange-Server.

Nur lesend: Es wird nichts angelegt, geändert oder gelöscht. Ausgegeben werden
nur Anzahlen, keine Betreffzeilen oder anderen Termininhalte.

Beispiel:
    python ews_login_test.py --server mail.example.org \
        --email vorname.nachname@example.org --user 'DOMAENE\\kennung'

Rückgabewerte: 0 = in Ordnung, 1 = Anmeldung oder Zugriff fehlgeschlagen,
2 = Server nicht erreichbar oder TLS-Problem, 3 = anderer Fehler.
"""

import argparse
import getpass
import os
import ssl
import sys
from collections import Counter
from datetime import datetime, timedelta

# requests bringt eine eigene CA-Liste mit. Interne Zertifikate stehen meist nur
# im Systemspeicher, den auch curl nutzt. Deshalb diesen als Vorgabe setzen.
_system_ca = ssl.get_default_verify_paths().cafile
if _system_ca:
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _system_ca)

try:
    import requests
    from exchangelib import (
        DELEGATE, NTLM, Account, CalendarItem, Configuration, Credentials,
        EWSTimeZone, ExtendedProperty,
    )
    from exchangelib.errors import (
        ErrorAccessDenied, ErrorNonExistentMailbox, EWSError, TransportError,
        UnauthorizedError,
    )
except ImportError as exc:
    sys.exit(f"Paket fehlt ({exc.name}). Bitte installieren: pip install exchangelib")


class MirrorSourceID(ExtendedProperty):
    """Markierung, die exchange-mirror an seinen Kopien hinterlegt."""

    distinguished_property_set_id = "PublicStrings"
    property_name = "MirrorSourceID"
    property_type = "String"


CalendarItem.register("mirror_source_id", MirrorSourceID)

STATUS = {
    "Free": "frei",
    "Tentative": "vorbehaltlich",
    "Busy": "gebucht",
    "OOF": "abwesend",
    "WorkingElsewhere": "an anderem Ort tätig",
    "NoData": "ohne Angabe",
}


def parse_args():
    p = argparse.ArgumentParser(description="EWS-Anmeldung testen (nur lesend)")
    p.add_argument("--server", required=True, help="Hostname ohne https:// und Pfad")
    p.add_argument("--email", required=True, help="primäre Mailadresse des Postfachs")
    p.add_argument("--user", help=r"DOMAENE\kennung oder UPN (Vorgabe: Mailadresse)")
    p.add_argument("--past", type=int, default=7, metavar="TAGE")
    p.add_argument("--future", type=int, default=60, metavar="TAGE")
    p.add_argument("--ca-file", help="eigene CA-Datei (PEM)")
    return p.parse_args()


def run(args):
    password = getpass.getpass(f"Passwort für {args.user or args.email}: ")
    if not password:
        print("Abbruch: kein Passwort eingegeben.")
        return 1

    # Ohne retry_policy bricht exchangelib beim ersten Fehler ab. Das vermeidet
    # Kontosperren durch wiederholte Fehlversuche.
    config = Configuration(
        service_endpoint=f"https://{args.server}/EWS/Exchange.asmx",
        credentials=Credentials(args.user or args.email, password),
        auth_type=NTLM,
    )
    tz = EWSTimeZone("Europe/Berlin")
    account = Account(
        args.email, config=config, autodiscover=False,
        access_type=DELEGATE, default_timezone=tz,
    )

    calendar = account.calendar
    print("[OK] Anmeldung per NTLM")
    print(f"     Serverversion: {account.version.build}")
    print(f"[OK] Hauptkalender gefunden: {calendar.name}")

    rights = calendar.effective_rights
    if rights is None:
        print("[??] Schreibrechte: vom Server nicht gemeldet")
    else:
        ok = rights.create_contents
        print(f"[{'OK' if ok else '!!'}] Termine anlegen laut Server "
              f"{'erlaubt' if ok else 'NICHT erlaubt'} (nicht ausprobiert)")

    now = datetime.now(tz)
    start, end = now - timedelta(days=args.past), now + timedelta(days=args.future)
    items = list(calendar.view(start=start, end=end).only(
        "legacy_free_busy_status", "type", "categories", "mirror_source_id"))
    if errors := [i for i in items if isinstance(i, Exception)]:
        raise errors[0]

    print(f"[OK] {len(items)} Termine von {start:%d.%m.%Y} bis {end:%d.%m.%Y}")
    counts = Counter(i.legacy_free_busy_status for i in items)
    for key, label in STATUS.items():
        if counts[key] or key != "NoData":
            print(f"     {label:<22}{counts[key]:>5}")

    def with_category(name):
        return sum(name.casefold() in (c.casefold() for c in i.categories or ())
                   for i in items)

    print("     ---")
    print(f"     {'Serientermine':<22}"
          f"{sum(i.type in ('Occurrence', 'Exception') for i in items):>5}")
    print(f"     {'exchange-mirror-Kopien':<22}"
          f"{sum(bool(i.mirror_source_id) for i in items):>5}")
    print(f"     {'Kategorie DoNotSync':<22}{with_category('DoNotSync'):>5}")
    print(f"     {'Kategorie Secret':<22}{with_category('Secret'):>5}")
    return 0


def main():
    args = parse_args()
    if "/" in args.server:
        sys.exit("--server bitte nur als Hostname angeben, ohne https:// und Pfad")
    if args.ca_file:
        os.environ["REQUESTS_CA_BUNDLE"] = args.ca_file
    try:
        return run(args)
    except UnauthorizedError:
        print("[FEHLER] Anmeldung abgelehnt (401). Schreibweise des Benutzernamens\n"
              r"         prüfen: DOMAENE\kennung oder kennung@domäne." "\n"
              "         Nicht oft wiederholen, sonst droht eine Kontosperre.")
        return 1
    except ErrorNonExistentMailbox:
        print("[FEHLER] Angemeldet, aber kein Postfach zu dieser Mailadresse gefunden.")
        return 1
    except ErrorAccessDenied as exc:
        print(f"[FEHLER] Angemeldet, aber Zugriff verweigert: {exc}")
        return 1
    except (requests.exceptions.RequestException, TransportError) as exc:
        # exchangelib verpackt TLS-Fehler, daher zusätzlich den Text prüfen.
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            print("[FEHLER] TLS-Zertifikat nicht akzeptiert. Mit --ca-file die passende\n"
                  f"         CA-Datei angeben. Details: {exc}")
            return 2
        print(f"[FEHLER] Server nicht erreichbar oder unerwartete Antwort: {exc}")
        return 2
    except EWSError as exc:
        print(f"[FEHLER] {type(exc).__name__}: {exc}")
        return 3
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        return 3


if __name__ == "__main__":
    sys.exit(main())
