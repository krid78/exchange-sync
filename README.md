# exsync

Liest den Exchange-Hauptkalender über EWS (NTLM), tauscht verschlüsselte
Snapshots über ein Nextcloud-Share aus und pflegt die Termine der Gegenseite als
Kopien im eigenen Hauptkalender. `plan` zeigt nur an, `sync` ändert den Kalender.

## Einrichten (je Server, Python ab 3.12)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.toml config.toml      # anpassen

# Passwort ohne Spur in der Shell-History ablegen
( umask 077; read -rs pw; printf '%s\n' "$pw" > password )

# Nur auf EINEM Server erzeugen, dann sicher auf den anderen kopieren
.venv/bin/python -m exsync keygen sync.key
```

### Share

Einen leeren Ordner in tuc.cloud per Link freigeben: mit Passwort und dem Recht,
Dateien hochzuladen, zu ändern und zu lesen. Den Link als `url` in `[storage]` eintragen.

```bash
( umask 077; read -rs pw; printf '%s\n' "$pw" > share-password )
```

## Benutzen

```bash
.venv/bin/python -m exsync export --dry-run   # nur zählen
.venv/bin/python -m exsync export             # Snapshot schreiben
.venv/bin/python -m exsync plan               # austauschen, Änderungen anzeigen
.venv/bin/python -m exsync plan --titles      # dasselbe mit Titeln
.venv/bin/python -m exsync sync --limit 1     # einen einzigen Termin schreiben
.venv/bin/python -m exsync sync               # alles abgleichen
.venv/bin/python -m exsync show               # Inhalt prüfen, zeigt Titel im Klartext
```

## Regeln

| Termin | Ergebnis |
|---|---|
| `DoNotSync` am Termin oder an der Serie | nicht exportiert |
| Kopie von `exchange-mirror` oder `exsync` | nicht exportiert |
| `Secret` am Termin oder an der Serie, oder `anonymize_all` | nur Zeit, Status und Ersatztitel |
| Serie nicht lesbar | zurückgehalten, mit Warnung |
| sonst | Titel, Ort, Beschreibung, Kategorien, Vertraulichkeit |

Teilnehmer und Anhänge werden nie exportiert. Ist auch nur ein Termin nicht
lesbar, bleibt der alte Snapshot unverändert.

`plan` gleicht nichts ab, wenn der Snapshot der Gegenseite fehlt, veraltet oder
nicht prüfbar ist. Auffällig viele Löschungen werden gesperrt.

`sync` ändert und löscht nur Termine mit der Markierung von `exsync` oder
`exchange-mirror`. Gelöschtes landet in „Gelöschte Elemente“. Alte Kopien von
`exchange-mirror` im Zeitraum werden erst entfernt, wenn ihr Ersatz angelegt ist.
**`exchange-mirror` darf nicht parallel laufen.**

Nach drei abgelehnten Anmeldungen pausiert `exsync`, bis die Datei `password`
erneuert wurde. Das schützt vor einer Kontosperre.

## Stundenplan

`[timetable]` auf dem HSMW-Server übernimmt den Stundenplan in den Hauptkalender.
Von dort geht er wie jeder eigene Termin an die Gegenseite. Eine Vorlesung mit
`DoNotSync` bleibt nur an der HSMW, die Kategorie bleibt beim Aktualisieren
erhalten. Termine des `exchange-ics-importer` mit gleicher Zeit werden übernommen.

## Kalender fürs iPhone

`[ical]` legt bei jedem `sync` eine `.ics` mit allen Terminen beider Seiten in den
Share: nur Zeit, Status und Ort, ohne Links im Ort. `DoNotSync`-Termine fehlen,
`Secret`-Termine haben keinen Ort. Für das Abo in der Nextcloud **nur diese
Datei** zusätzlich per Link freigeben, ohne Passwort und nur zum Lesen:
`https://tuc.cloud/index.php/s/TOKEN/download`

## Automatisch alle 10 Minuten

Der Abgleich braucht zwei Läufe, einen je Seite. Mit 10 Minuten bleiben Änderungen
unter 30 Minuten. Im Projektordner:

```bash
mkdir -p ~/.config/systemd/user
sed "s|@DIR@|$PWD|" deploy/exsync.service > ~/.config/systemd/user/exsync.service
cp deploy/exsync.timer ~/.config/systemd/user/
loginctl enable-linger                        # läuft auch ohne Anmeldung
systemctl --user daemon-reload
systemctl --user enable --now exsync.timer

journalctl --user -u exsync -n 30             # Protokoll, enthält keine Titel
systemctl --user disable --now exsync.timer   # anhalten
```

## Tests

```bash
.venv/bin/python -m unittest
```
