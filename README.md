# exsync – Stufe 1: Export

Liest den Exchange-Hauptkalender über EWS (NTLM) und legt einen verschlüsselten
Snapshot lokal ab. Schreibt nichts in den Kalender und lädt nichts hoch.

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

## Benutzen

```bash
.venv/bin/python -m exsync export --dry-run   # nur zählen
.venv/bin/python -m exsync export             # Snapshot schreiben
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

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```
