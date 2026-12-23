"""Konfiguration (TOML) sowie Passwort- und Schlüsseldateien lesen."""

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from zoneinfo import ZoneInfo

from . import ExsyncError

# Schlüssel sind die Statuswerte von EWS (LegacyFreeBusyStatus).
DEFAULT_TITLES = {
    "Free": "Frei",
    "Tentative": "Vorbehaltlich",
    "Busy": "Gebucht",
    "OOF": "Abwesend",
    "WorkingElsewhere": "An anderem Ort tätig",
}


@dataclass(frozen=True)
class Storage:
    url: str
    password_file: Path
    user: str = ""
    ca_file: Path | None = None

    @property
    def endpoints(self):
        """Mögliche (Adresse, Benutzer). Ein Nextcloud-Freigabelink ist nur eine
        Webseite; Dateien nimmt derselbe Server unter anderen Adressen an."""
        link = re.fullmatch(r"(https://.+?)(?:/index\.php)?/s(?:/([A-Za-z0-9_-]+))?/?", self.url)
        if not link:
            return [(self.url.rstrip("/"), self.user)]
        base, token = link[1], link[2] or self.user
        return [(f"{base}/public.php/dav/files/{token}", "anonymous"),   # ab Nextcloud 29
                (f"{base}/public.php/webdav", token)]


@dataclass(frozen=True)
class Timetable:
    url: str
    category: str = "Stundenplan"
    prefix: str = ""
    ca_file: Path | None = None


@dataclass(frozen=True)
class Ical:
    file: str = "verfuegbarkeit.ics"
    name: str = "Verfügbarkeit"
    show_location: bool = True


@dataclass(frozen=True)
class Config:
    site: str
    server: str
    email: str
    user: str
    password_file: Path
    key_file: Path
    snapshot_file: Path
    ca_file: Path | None = None
    timezone: str = "Europe/Berlin"
    past_days: int = 7
    future_days: int = 60
    anonymize_all: bool = False
    include_body: bool = True
    do_not_sync_category: str = "DoNotSync"
    secret_category: str = "Secret"
    peer: str = ""
    max_age_minutes: int = 90
    copy_prefix: str = "[Mirror] "
    copy_category: str = "Mirrored"
    storage: Storage | None = None
    timetable: Timetable | None = None
    ical: Ical | None = None
    titles: dict = field(default_factory=lambda: dict(DEFAULT_TITLES))


_PATHS = {"password_file", "key_file", "snapshot_file", "ca_file"}
_REQUIRED = {"site", "server", "email", "user", "password_file", "key_file", "snapshot_file"}


def _load_storage(raw, base):
    """Abschnitt [storage]: WebDAV-Adresse und Zugang zum Share."""
    names = {f.name for f in fields(Storage)}
    if not isinstance(raw, dict) or set(raw) - names:
        raise ExsyncError(f"[storage] kennt nur: {', '.join(sorted(names))}")
    if any(not isinstance(v, str) for v in raw.values()):
        raise ExsyncError("[storage]: alle Werte müssen Text sein")
    if missing := {n for n in names - {"ca_file", "user"} if not raw.get(n)}:
        raise ExsyncError(f"[storage]: Einstellung fehlt: {', '.join(sorted(missing))}")
    if not raw["url"].startswith("https://"):
        raise ExsyncError("[storage] url muss mit https:// beginnen")
    paths = {n: base / Path(raw[n]).expanduser() for n in _PATHS & set(raw)}
    storage = Storage(**raw | paths)
    if not all(user for _, user in storage.endpoints):
        raise ExsyncError("[storage]: url muss der vollständige Freigabelink sein, "
                          "bei anderen Adressen wird zusätzlich user gebraucht")
    return storage


def _load_section(cls, name, raw, base):
    """Einfacher Abschnitt: bekannte Schlüssel mit den Typen der Dataclass."""
    known = {f.name: str if f.name in _PATHS else f.type for f in fields(cls)}
    if not isinstance(raw, dict) or set(raw) - set(known):
        raise ExsyncError(f"[{name}] kennt nur: {', '.join(known)}")
    if bad := [k for k, v in raw.items() if type(v) is not known[k]]:
        raise ExsyncError(f"[{name}]: falscher Wert bei {', '.join(bad)}")
    return cls(**raw | {n: base / Path(raw[n]).expanduser() for n in _PATHS & set(raw)})


def load_config(path):
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except OSError as exc:
        raise ExsyncError(f"Konfiguration nicht lesbar: {path} ({exc.strerror})") from None
    except tomllib.TOMLDecodeError as exc:
        raise ExsyncError(f"Konfiguration fehlerhaft: {exc}") from None

    # Tippfehler nicht übergehen: "anonymise_all" darf nicht still wirkungslos sein.
    if unknown := set(raw) - {f.name for f in fields(Config)}:
        raise ExsyncError(f"Unbekannte Einstellung: {', '.join(sorted(unknown))}")
    if missing := {k for k in _REQUIRED if not raw.get(k)}:
        raise ExsyncError(f"Einstellung fehlt: {', '.join(sorted(missing))}")

    titles = raw.pop("titles", {})
    if not isinstance(titles, dict) or set(titles) - set(DEFAULT_TITLES):
        raise ExsyncError(f"[titles] kennt nur: {', '.join(DEFAULT_TITLES)}")
    if any(not isinstance(t, str) or not t.strip() for t in titles.values()):
        raise ExsyncError("[titles]: Titel müssen nichtleerer Text sein")

    storage = raw.pop("storage", None)
    timetable = raw.pop("timetable", None)
    if timetable is not None:
        timetable = _load_section(Timetable, "timetable", {"url": ""} | timetable, Path(path).resolve().parent)
        if not timetable.url.startswith("https://"):
            raise ExsyncError("[timetable] url fehlt oder beginnt nicht mit https://")
    ical = raw.pop("ical", None)
    if ical is not None:
        ical = _load_section(Ical, "ical", ical, Path(path).resolve().parent)
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.ics", ical.file):
            raise ExsyncError("[ical] file: einfacher Dateiname mit der Endung .ics")
    for f in fields(Config):
        if f.name not in raw:
            continue
        expected = str if f.name in _PATHS else f.type
        if expected in (str, int, bool) and type(raw[f.name]) is not expected:
            raise ExsyncError(f"Einstellung {f.name}: erwartet wird {expected.__name__}")
    base = Path(path).resolve().parent
    for name in _PATHS & set(raw):
        raw[name] = base / Path(raw[name]).expanduser()

    cfg = Config(**raw, timetable=timetable, ical=ical, titles=DEFAULT_TITLES | titles,
                 storage=None if storage is None else _load_storage(storage, base))
    for name in filter(None, (cfg.site, cfg.peer)):
        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise ExsyncError("site und peer: nur Kleinbuchstaben, Ziffern und -")
    if cfg.site == cfg.peer:
        raise ExsyncError("site und peer müssen verschieden sein")
    if cfg.max_age_minutes < 1:
        raise ExsyncError("max_age_minutes muss mindestens 1 sein")
    if "/" in cfg.server:
        raise ExsyncError("server: nur den Hostnamen angeben, ohne https:// und Pfad")
    if cfg.past_days < 0 or cfg.future_days < 0:
        raise ExsyncError("past_days und future_days dürfen nicht negativ sein")
    names = [cfg.do_not_sync_category.strip(), cfg.secret_category.strip()]
    if not all(names) or names[0].casefold() == names[1].casefold():
        raise ExsyncError("Die beiden Kategorien müssen verschieden und nichtleer sein")
    try:
        ZoneInfo(cfg.timezone)
    except Exception:
        raise ExsyncError(f"Unbekannte Zeitzone: {cfg.timezone}") from None
    return cfg


def read_secret(path):
    """Geheimnis lesen; ablehnen, wenn andere Benutzer die Datei lesen können."""
    try:
        if os.name == "posix" and stat.S_IMODE(os.stat(path).st_mode) & 0o077:
            raise ExsyncError(f"Datei ist für andere lesbar, bitte: chmod 600 {path}")
        value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        raise ExsyncError(f"Datei nicht lesbar: {path} ({exc.strerror})") from None
    if not value:
        raise ExsyncError(f"Datei ist leer: {path}")
    return value
