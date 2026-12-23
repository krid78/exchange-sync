import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from exchangelib import EWSDate, EWSDateTime, EWSTimeZone

from exsync import ExsyncError
from exsync.__main__ import main
from exsync.config import Config, load_config, read_secret
from exsync.export import collect, connect
from exsync.policy import Decision, decide
from exsync.snapshot import decrypt, encrypt, new_key, parse_key, write_private

TZ = EWSTimeZone("Europe/Berlin")
NOW = datetime(2026, 12, 22, 18, 0, tzinfo=TZ)
P = Path("x")


def cfg(**kw):
    return Config(**{"site": "enas", "server": "s", "email": "e", "user": "u",
                     "password_file": P, "key_file": P, "snapshot_file": P} | kw)


def at(day, hour=9):
    return EWSDateTime(2027, 1, day, hour, tzinfo=TZ)


def item(id, **kw):
    base = dict(id=id, changekey="c", uid=f"uid-{id}", recurrence_id=None, original_start=None,
                type="Single", start=at(5), end=at(5, 10), is_all_day=False,
                legacy_free_busy_status="Busy", categories=None, subject=f"Titel {id}",
                location="Raum", sensitivity="Normal", text_body="Text",
                mirror_source_id=None, exsync_source_id=None, exsync_feed_id=None,
                ics_import_key=None, exsync_fingerprint=None)
    return SimpleNamespace(**base | kw)


class Account:
    default_timezone = TZ

    def __init__(self, items, masters=None):
        self.masters = masters or {}
        self.items = items
        self.calendar = SimpleNamespace(view=self._view)

    def _view(self, start, end):
        self.window = start, end
        return SimpleNamespace(only=lambda *f: self.items)

    def fetch(self, ids, folder, only_fields):
        by_id = {i.id: i.uid for i in self.items}
        for i in ids:
            uid = by_id[i.id]
            m = self.masters.get(uid, ValueError("weg"))
            yield m if isinstance(m, Exception) else SimpleNamespace(
                uid=uid, type="RecurringMaster", categories=m)


def run(items, masters=None, **kw):
    return collect(cfg(**kw), Account(items, masters), now=NOW)


class PolicyTest(unittest.TestCase):
    def test_rules(self):
        for cats, series, all_, want in [
            ([], (), False, Decision.PLAIN),
            (["donotsync "], (), False, Decision.EXCLUDE),
            (["DoNotSyncLater"], (), False, Decision.PLAIN),
            ([], ("DoNotSync",), True, Decision.EXCLUDE),
            (["Secret", "DoNotSync"], (), False, Decision.EXCLUDE),
            ([], ("SECRET",), False, Decision.ANONYMIZE),
            ([], (), True, Decision.ANONYMIZE),
            ([], None, True, Decision.WITHHELD),
            (["DoNotSync"], None, False, Decision.EXCLUDE),
        ]:
            with self.subTest(cats=cats, series=series, all_=all_):
                self.assertIs(decide(cfg(anonymize_all=all_), cats, series), want)


class CollectTest(unittest.TestCase):
    def test_anonymized_contains_no_details(self):
        for status, title in [("Free", "Frei"), ("OOF", "Abwesend")]:
            data, _, _ = run([item("geheim", categories=["Secret"], legacy_free_busy_status=status)])
            text = json.dumps(data)
            for secret in ("Titel", "Raum", "Text", "uid-", "Secret"):
                self.assertNotIn(secret, text)
            self.assertEqual(data["events"][0]["subject"], title)
            self.assertEqual(data["events"][0]["status"], status)

    def test_free_is_exported_and_copies_are_not(self):
        data, counts, _ = run([
            item("a", legacy_free_busy_status="Free"),
            item("b", mirror_source_id="m"), item("c", exsync_source_id="n"),
            item("d", categories=["DoNotSync"])])
        self.assertEqual([e["subject"] for e in data["events"]], ["Titel a"])
        self.assertEqual(counts["Busy", Decision.COPY], 2)
        self.assertEqual(counts["Busy", Decision.EXCLUDE], 1)

    def test_series_categories(self):
        occ = [item("o1", uid="S", type="Occurrence"),
               item("o2", uid="S", type="Occurrence", start=at(12), end=at(12, 10)),
               item("p", uid="T", type="Occurrence")]
        data, _, _ = run(occ, {"S": ["Secret"], "T": ["DoNotSync"]})
        self.assertEqual([e["subject"] for e in data["events"]], ["Gebucht"] * 2)
        self.assertEqual(len({e["id"] for e in data["events"]}), 2)

    def test_unreadable_series_is_withheld(self):
        data, counts, warnings = run([item("o", uid="S", type="Occurrence")])
        self.assertEqual(data["events"], [])
        self.assertTrue(data["withheld"][0]["id"])
        self.assertEqual(counts["Busy", Decision.WITHHELD], 1)
        self.assertNotIn("Titel", warnings[0])

    def test_moved_occurrence_keeps_id(self):
        before, _, _ = run([item("o", uid="S", type="Occurrence")], {"S": None})
        after, _, _ = run([item("x", uid="S", type="Exception", start=at(6), end=at(6, 10),
                                recurrence_id=at(5))], {"S": None})
        self.assertEqual(before["events"][0]["id"], after["events"][0]["id"])

    def test_duplicate_uids_stay_distinct(self):
        data, _, _ = run([item("a", uid="S"), item("b", uid="S")])
        self.assertEqual(len({e["id"] for e in data["events"]}), 2)

    def test_all_day_end_is_exclusive(self):
        day = EWSDate(2027, 1, 5)
        data, _, _ = run([item("a", is_all_day=True, start=day, end=day)])
        self.assertEqual((data["events"][0]["start"], data["events"][0]["end"]),
                         ("2027-01-05", "2027-01-06"))

    def test_window_covers_whole_days(self):
        account = Account([])
        collect(cfg(), account, now=NOW)
        self.assertEqual([f"{d:%Y-%m-%d %H:%M}" for d in account.window],
                         ["2026-12-15 00:00", "2027-02-21 00:00"])

    def test_read_error_aborts(self):
        with self.assertRaises(ExsyncError):
            run([item("a"), ValueError("kaputt")])


class TimezoneTest(unittest.TestCase):
    def test_unnamed_zones_use_configured_zone(self):
        connect(cfg(email="a@example.org"), "pw")  # baut noch keine Verbindung auf
        for name in (None, "", "Customized Time Zone"):
            self.assertEqual(EWSTimeZone.from_ms_id(name).key, "Europe/Berlin")


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.key = parse_key(new_key())
        self.data = {"format": 1, "site": "enas", "events": [{"subject": "Prüfung"}]}
        self.blob = encrypt(self.data, self.key, "enas")

    def test_roundtrip(self):
        self.assertEqual(decrypt(self.blob, self.key, "enas"), self.data)

    def test_rejects_tampering_wrong_key_and_site(self):
        changed = self.blob[:-1] + bytes([self.blob[-1] ^ 1])
        for blob, key, site in [(changed, self.key, "enas"), (self.blob, self.key, "hsmw"),
                                (self.blob, parse_key(new_key()), "enas"),
                                (b"", self.key, "enas"), (self.blob[:20], self.key, "enas")]:
            with self.assertRaises(ExsyncError):
                decrypt(blob, key, site)


class FilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_secret_permissions(self):
        write_private(self.dir / "s", b"pw \n")
        self.assertEqual(read_secret(self.dir / "s"), "pw ")
        os.chmod(self.dir / "s", 0o644)
        with self.assertRaises(ExsyncError):
            read_secret(self.dir / "s")

    def test_keygen_does_not_overwrite(self):
        path = str(self.dir / "k")
        self.assertEqual(main(["keygen", path]), 0)
        first = Path(path).read_text()
        self.assertEqual(main(["keygen", path]), 1)
        self.assertEqual(Path(path).read_text(), first)

    def test_config(self):
        example = (Path(__file__).parents[1] / "config.example.toml").read_text(encoding="utf-8")
        path = self.dir / "c.toml"
        path.write_text(example, encoding="utf-8")
        loaded = load_config(path)
        self.assertEqual(loaded.user, r"DOMAENE\kennung")
        self.assertEqual(loaded.key_file, self.dir.resolve() / "sync.key")
        new = ("https://tuc.cloud/public.php/dav/files/abc", "anonymous")
        old = ("https://tuc.cloud/public.php/webdav", "abc")
        for url, user, want in [
            ("https://tuc.cloud/index.php/s/abc", "", [new, old]),
            ("https://tuc.cloud/s/abc/", "", [new, old]),
            ("https://tuc.cloud/index.php/s", "abc", [new, old]),
            ("https://tuc.cloud/public.php/webdav", "abc", [old]),
        ]:
            path.write_text(example.replace("https://tuc.cloud/index.php/s/FREIGABE-TOKEN", url)
                            .replace("[storage] ", f'[storage]\nuser = "{user}"\n#'), encoding="utf-8")
            self.assertEqual(load_config(path).storage.endpoints, want)
        for bad in [("anonymize_all", "anonymise_all"), ("= false", '= "false"'),
                    ('"Secret"', '"donotsync"'),
                    ("/s/FREIGABE-TOKEN", "/s")]:
            path.write_text(example.replace(*bad), encoding="utf-8")
            with self.assertRaises(ExsyncError):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
