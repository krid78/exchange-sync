import http.server
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from exsync import ExsyncError
from exsync.config import Config
from exsync.plan import Copy, check_age, make_plan, target
from exsync.storage import WebDav

TZ = ZoneInfo("Europe/Berlin")
P = Path("x")
CFG = Config(site="enas", server="s", email="e", user="u", password_file=P, key_file=P,
             snapshot_file=P, peer="hsmw")
WINDOW = datetime(2027, 1, 1, tzinfo=TZ), datetime(2027, 2, 1, tzinfo=TZ)


def event(id, day=5, **kw):
    return {"id": id, "start": f"2027-01-{day:02}T08:00:00Z", "end": f"2027-01-{day:02}T09:00:00Z",
            "all_day": False, "status": "Busy", "anonymized": False, "subject": id} | kw


def snap(events, withheld=(), start="2026-12-31T23:00:00Z", end="2027-01-31T23:00:00Z"):
    return {"site": "hsmw", "created": "2027-01-04T10:00:00Z", "events": events,
            "withheld": [{"id": w} for w in withheld], "window": {"start": start, "end": end}}


def copy(e, **kw):
    t = target(CFG, e)
    return Copy(**{k: t[k] for k in ("id", "start", "end", "all_day", "status", "subject",
                                     "fingerprint")} | kw)


class PlanTest(unittest.TestCase):
    def plan(self, data, copies):
        return make_plan(CFG, data, copies, WINDOW)

    def test_create_update_delete_unchanged(self):
        a, b, c = event("a"), event("b", 6), event("c", 7)
        p = self.plan(snap([a, b | {"status": "Free"}, event("n", 8)]), [copy(a), copy(b), copy(c)])
        self.assertEqual([t["id"] for t in p.create], ["n"])
        self.assertEqual([(c.id, t["status"]) for c, t in p.update], [("b", "Free")])
        self.assertEqual([c.id for c in p.delete], ["c"])
        self.assertEqual(p.unchanged, 1)

    def test_body_change_and_local_edit_trigger_update(self):
        a = event("a")
        self.assertEqual(len(self.plan(snap([a | {"body": "neu"}]), [copy(a)]).update), 1)
        self.assertEqual(len(self.plan(snap([a]), [copy(a, subject="lokal")]).update), 1)

    def test_newly_secret_event_updates_copy(self):
        a = event("a", location="R1", body="x")
        anon = {k: a[k] for k in ("id", "start", "end", "all_day", "status")} | {
            "anonymized": True, "subject": "Gebucht"}
        (_, t), = self.plan(snap([anon]), [copy(a)]).update
        self.assertEqual((t["subject"], t["location"], t["body"]), ("[Mirror] Gebucht", "", ""))

    def test_withheld_is_kept(self):
        self.assertEqual(self.plan(snap([], ["a"]), [copy(event("a"))]).kept, 1)
        p = self.plan(snap([], [None]), [copy(event("a"))])
        self.assertEqual((p.kept, p.delete), (1, []))

    def test_outside_common_window_is_ignored(self):
        data = snap([event("n", 20)], end="2027-01-10T23:00:00Z")
        p = self.plan(data, [copy(event("a", 15))])
        self.assertEqual((p.create, p.delete), ([], []))

    def test_moved_out_of_window_deletes_copy(self):
        p = self.plan(snap([]), [copy(event("a"))])
        self.assertEqual(len(p.delete), 1)

    def test_all_day_on_first_day(self):
        e = event("a", start="2027-01-01", end="2027-01-02", all_day=True)
        gone = event("b", start="2026-12-31", end="2027-01-01", all_day=True)
        self.assertEqual([t["id"] for t in self.plan(snap([e, gone]), []).create], ["a"])

    def test_duplicate_copy_is_deleted(self):
        a = event("a")
        p = self.plan(snap([a]), [copy(a), copy(a)])
        self.assertEqual((p.unchanged, len(p.delete)), (1, 1))

    def test_mass_deletion_is_blocked(self):
        copies = [copy(event(str(i), i)) for i in range(1, 21)]
        self.assertTrue(self.plan(snap([]), copies).blocked)
        self.assertIsNone(self.plan(snap([]), copies[:5]).blocked)

    def test_legacy_comparison(self):
        a, b = event("a"), event("b", 6)
        old = [copy(a, id=None), copy(event("x", 9), id=None)]
        p = self.plan(snap([a, b]), old)
        self.assertEqual((p.legacy_matched, [c.subject for c in p.legacy_only],
                          [t["id"] for t in p.new_only]), (1, ["[Mirror] x"], ["b"]))
        self.assertEqual(p.delete, [])

    def test_age(self):
        t = datetime(2027, 1, 4, 11, tzinfo=TZ)     # entspricht 10:00 UTC
        check_age(CFG, snap([]), t + timedelta(minutes=80))
        for bad in (t + timedelta(minutes=91), t - timedelta(minutes=11)):
            with self.assertRaises(ExsyncError):
                check_age(CFG, snap([]), bad)


class StorageTest(unittest.TestCase):
    def setUp(self):
        files = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body=b""):
                self.send_response(code)
                if code == 302:
                    self.send_header("Location", "/anders")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self):
                if self.path.startswith("/neu"):
                    self.rfile.read(int(self.headers["Content-Length"]))
                    return self.reply(404)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers["Authorization"] != "Basic dG9rOnB3":
                    return self.reply(401)
                files[self.path] = body
                self.reply(201)

            def do_GET(self):
                if self.path.endswith("weiter"):
                    return self.reply(302)
                self.reply(200, files[self.path]) if self.path in files else self.reply(404)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

    def test_roundtrip_and_errors(self):
        store = WebDav([(self.url + "dav", "tok")], "pw", None)
        store.session.trust_env = False
        self.assertIsNone(store.get("a"))
        store.put("a", b"\0x")
        self.assertEqual(store.get("a"), b"\0x")
        with self.assertRaises(ExsyncError):
            store.get("weiter")
        bad = WebDav([(self.url + "dav", "tok")], "falsch", None)
        bad.session.trust_env = False
        with self.assertRaisesRegex(ExsyncError, "401"):
            bad.put("a", b"")

    def test_falls_back_to_old_address(self):
        store = WebDav([(self.url + "neu", "anonymous"), (self.url + "dav", "tok")], "pw", None)
        store.session.trust_env = False
        store.put("a", b"x")
        self.assertEqual(store.get("a"), b"x")


if __name__ == "__main__":
    unittest.main()
