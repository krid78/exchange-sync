"""Regeln für Ausschluss und Anonymisierung. Kein Netz- oder Dateizugriff."""

from enum import Enum


class Decision(Enum):
    PLAIN = "Klartext"
    ANONYMIZE = "anonym"
    EXCLUDE = "DoNotSync"
    COPY = "Kopie"
    WITHHELD = "zurückgehalten"


def decide(cfg, categories, series_categories):
    """series_categories: Kategorien der Serie, () bei Einzelterminen,
    None wenn die Serie nicht lesbar war."""
    own = {c.strip().casefold() for c in categories or ()}
    series = {c.strip().casefold() for c in series_categories or ()}
    if cfg.do_not_sync_category.strip().casefold() in own | series:
        return Decision.EXCLUDE
    # Ohne Serie könnte ein Ausschluss unbemerkt bleiben, auch bei
    # anonymize_all. Deshalb lieber nicht exportieren.
    if series_categories is None:
        return Decision.WITHHELD
    if cfg.anonymize_all or cfg.secret_category.strip().casefold() in own | series:
        return Decision.ANONYMIZE
    return Decision.PLAIN


def build_event(cfg, decision, *, event_id, start, end, all_day, status, details):
    """Exportdatensatz bauen. details ist eine Funktion und wird bei anonymen
    Terminen gar nicht erst aufgerufen."""
    event = {
        "id": event_id, "start": start, "end": end,
        "all_day": all_day, "status": status,
    }
    if decision is Decision.ANONYMIZE:
        return event | {"anonymized": True, "subject": cfg.titles[status]}
    if decision is Decision.PLAIN:
        return event | {"anonymized": False} | details()
    raise ValueError("Dieser Termin darf nicht exportiert werden")
