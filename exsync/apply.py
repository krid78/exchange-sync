"""Plan ausführen. Reihenfolge: erst ändern und anlegen, dann löschen, damit in
der Verfügbarkeit nie eine Lücke entsteht."""

from collections import Counter
from dataclasses import dataclass, field

from .plan import slot

MAX_ERRORS = 5


@dataclass
class Result:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    replaced: int = 0       # alte Kopien von exchange-mirror entfernt
    remaining: int = 0      # wegen --limit nicht ausgeführt
    errors: list = field(default_factory=list)


def execute(plan, writer, *, allow_blocked=False, limit=None):
    """writer: create(ziel), update(kopie, ziel), delete(kopie)."""
    result = Result()
    if plan.blocked and not allow_blocked:
        result.errors.append("gesperrt")
        return result

    failures_before = 0

    def attempt(action, *args):
        if len(result.errors) - failures_before >= MAX_ERRORS:
            return False
        try:
            action(*args)
            return True
        except writer.errors as exc:
            # Nur die Fehlerart, der Text könnte Termininhalte enthalten.
            result.errors.append(f"{action.__name__}: {type(exc).__name__}")
            return False

    missing = {t["id"] for t in plan.create}
    jobs = [("update", c, t) for c, t in plan.update] + [("create", None, t) for t in plan.create]
    if limit is not None:
        result.remaining = max(0, len(jobs) - limit)
        jobs = jobs[:limit]
    for kind, copy, t in jobs:
        if kind == "update":
            result.updated += attempt(writer.update, copy, t)
        elif attempt(writer.create, t):
            result.created += 1
            missing.discard(t["id"])

    # Eigene Fehlergrenze: Ein Termin, der sich dauerhaft nicht anlegen lässt,
    # darf das Löschen der übrigen nicht blockieren.
    failures_before = len(result.errors)

    # Alte Kopie nur entfernen, wenn alle Termine an dieser Stelle ersetzt sind.
    wanted = Counter(slot(t) for t in plan.targets)
    open_slots = {slot(t) for t in plan.targets if t["id"] in missing}
    for c in plan.legacy:
        if slot(c) in wanted:
            ready = slot(c) not in open_slots
        else:
            # Ohne Entsprechung: überholt. Bei zurückgehaltenen Originalen ist
            # aber unklar, ob die Kopie noch gebraucht wird.
            ready = not (result.remaining or plan.has_withheld)
        if ready:
            result.replaced += attempt(writer.delete, c)
    if not result.remaining:
        for c in plan.delete:
            result.deleted += attempt(writer.delete, c)
    return result
