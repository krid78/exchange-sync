import os
import tempfile
import time
import unittest
from pathlib import Path

from exsync import ExsyncError
from exsync.__main__ import LoginGuard, single_run
from exsync.apply import MAX_ERRORS, execute
from exsync.config import Config
from exsync.plan import make_plan, target
from tests.test_plan import CFG, WINDOW, copy, event, snap


class Writer:
    errors = (OSError,)

    def __init__(self, fail=()):
        self.log, self.fail = [], fail

    def _do(self, kind, id):
        if (kind, id) in self.fail or kind in self.fail:
            raise OSError("geheimer Text")
        self.log.append((kind, id))

    def create(self, t):
        self._do("create", t["id"])

    def update(self, c, t):
        self._do("update", t["id"])

    def delete(self, c):
        self._do("delete", c.id or c.subject)


def old(e, **kw):
    return copy(e, id=None, fingerprint=None, **kw)


class ExecuteTest(unittest.TestCase):
    def run_plan(self, events, copies, fail=(), withheld=(), **kw):
        w = Writer(fail)
        return execute(make_plan(CFG, snap(events, withheld), copies, WINDOW), w, **kw), w.log

    def test_creates_before_deleting(self):
        a, b, gone = event("a"), event("b", 6), event("g", 9)
        r, log = self.run_plan([a, b], [old(a), old(a), copy(gone)])
        self.assertEqual([k for k, _ in log], ["create"] * 2 + ["delete"] * 3)
        self.assertEqual((r.created, r.replaced, r.deleted, r.errors), (2, 2, 1, []))

    def test_limit_replaces_only_its_own_slot(self):
        a, b, x = event("a"), event("b", 6), event("x", 9)
        r, log = self.run_plan([a, b], [old(a), old(b), old(x), copy(event("g", 10))], limit=1)
        self.assertEqual(log, [("create", "a"), ("delete", "[Mirror] a")])
        self.assertEqual(r.remaining, 1)

    def test_same_slot_waits_for_all(self):
        a, b = event("a"), event("b")
        _, log = self.run_plan([a, b], [old(a), old(b)], limit=1)
        self.assertEqual(log, [("create", "a")])

    def test_failed_create_keeps_old_copy(self):
        a, b = event("a"), event("b", 6)
        r, log = self.run_plan([a, b], [old(a), old(b), copy(event("g", 9))], fail={("create", "a")})
        self.assertEqual(log, [("create", "b"), ("delete", "[Mirror] b"), ("delete", "g")])
        self.assertEqual(r.errors, ["create: OSError"])

    def test_stops_after_repeated_errors(self):
        r, log = self.run_plan([event(str(i), i) for i in range(1, 20)], [], fail={"create"})
        self.assertEqual((len(r.errors), log), (MAX_ERRORS, []))

    def test_withheld_keeps_unmatched_old_copies(self):
        _, log = self.run_plan([], [old(event("a"))], withheld=["w"])
        self.assertEqual(log, [])

    def test_blocked(self):
        copies = [copy(event(str(i), i)) for i in range(1, 21)]
        r, log = self.run_plan([], copies)
        self.assertEqual((r.errors, log), (["gesperrt"], []))
        r, _ = self.run_plan([], copies, allow_blocked=True)
        self.assertEqual(r.deleted, 20)

    def test_long_subject_is_stable(self):
        e = event("a", subject="x" * 300 + " \n y")
        self.assertEqual(len(target(CFG, e)["subject"]), 255)
        self.assertEqual(make_plan(CFG, snap([e]), [copy(e)], WINDOW).unchanged, 1)


class GuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        (d / "pw").write_text("x")
        os.utime(d / "pw", (time.time() - 60,) * 2)
        self.cfg = Config(site="a", server="s", email="e", user="u", password_file=d / "pw",
                          key_file=d, snapshot_file=d / "a.snapshot")

    def test_pauses_until_password_is_renewed(self):
        guard = LoginGuard(self.cfg)
        for _ in range(3):
            guard.check()
            guard.failed()
        with self.assertRaises(ExsyncError):
            guard.check()
        future = time.time() + 5
        os.utime(self.cfg.password_file, (future, future))
        guard.check()

    def test_success_resets(self):
        guard = LoginGuard(self.cfg)
        guard.failed()
        guard.succeeded()
        self.assertFalse(guard.file.exists())

    def test_single_run(self):
        with single_run(self.cfg):
            with self.assertRaises(ExsyncError), single_run(self.cfg):
                pass
        with single_run(self.cfg):
            pass


if __name__ == "__main__":
    unittest.main()
