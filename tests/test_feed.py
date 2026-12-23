import unittest
from datetime import datetime
from pathlib import Path

import icalendar

from exsync import ExsyncError
from exsync.config import Config, Ical, Timetable
from exsync.feed import parse_feed, plan_feed
from exsync.ical import build_ical, public_location
from exsync.plan import Copy
from tests.test_plan import TZ, event, snap

P = Path("x")
CFG = Config(site="hsmw", server="s", email="e", user="u", password_file=P, key_file=P,
             snapshot_file=P, timetable=Timetable(url="https://x"), ical=Ical())
WINDOW = datetime(2027, 1, 1, tzinfo=TZ), datetime(2027, 2, 1, tzinfo=TZ)


def feed(*events):
    body = "".join("BEGIN:VEVENT\r\n" + e.strip().replace("\n", "\r\n") + "\r\nEND:VEVENT\r\n" for e in events)
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\n{body}END:VCALENDAR"


def lecture(uid="a", day="05", extra="", title="CPS"):
    return (f"UID:{uid}\nDTSTART:202701{day}T080000\nDTEND:202701{day}T093000\n"
            f"SUMMARY:{title}\nLOCATION:5-210\n{extra}")


def own(t, **kw):
    keys = ("id", "start", "end", "all_day", "status", "subject", "fingerprint")
    return Copy(**{k: t[k] for k in keys} | kw)


class ParseTest(unittest.TestCase):
    def parse(self, *events):
        return parse_feed(CFG, feed(*events), WINDOW)

    def test_local_time_and_fields(self):
        t, = self.parse(lecture())
        self.assertEqual((t["start"], t["end"], t["status"], t["subject"], t["location"]),
                         ("2027-01-05T07:00:00Z", "2027-01-05T08:30:00Z", "Busy", "CPS", "5-210"))

    def test_series_with_exdate(self):
        r = self.parse(lecture(extra="RRULE:FREQ=WEEKLY;COUNT=20\nEXDATE:20270112T080000"))
        self.assertEqual([t["start"][:10] for t in r], ["2027-01-05", "2027-01-19", "2027-01-26"])
        self.assertEqual(len({t["id"] for t in r}), 3)

    def test_status_cancelled_duplicates(self):
        r = self.parse(lecture("a", extra="TRANSP:TRANSPARENT"), lecture("b", "06", "STATUS:TENTATIVE"),
                       lecture("c", "07", "STATUS:CANCELLED"), lecture("d", "08"), lecture("e", "08"))
        self.assertEqual([t["status"] for t in r], ["Free", "Tentative", "Busy"])

    def test_invalid(self):
        with self.assertRaises(ExsyncError):
            parse_feed(CFG, "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nEND:VCALENDAR", WINDOW)


class PlanFeedTest(unittest.TestCase):
    def setUp(self):
        self.a, self.b = parse_feed(CFG, feed(lecture("a"), lecture("b", "06")), WINDOW)

    def test_new_uids_do_not_cause_changes(self):
        p = plan_feed([self.a, self.b], [own(self.a, id="alt1"), own(self.b, id="alt2")], [])
        self.assertEqual((p.unchanged, p.create, p.update, p.delete), (2, [], [], []))

    def test_moved_lecture_is_updated(self):
        p = plan_feed([self.a], [own(self.a, start="2027-01-04T07:00:00Z")], [])
        self.assertEqual((len(p.update), p.create, p.delete), (1, [], []))

    def test_importer_items_are_adopted_not_deleted(self):
        p = plan_feed([self.a], [], [own(self.a, id=None, fingerprint=None, subject="CPS alt"),
                                     own(self.b, id=None, fingerprint=None)])
        self.assertEqual((len(p.update), p.create, p.delete, p.kept), (1, [], [], 1))

    def test_empty_feed_is_blocked(self):
        self.assertTrue(plan_feed([], [own(self.a)], []).blocked)
        self.assertIsNone(plan_feed([self.b], [own(self.a), own(self.b)], []).blocked)


class IcalTest(unittest.TestCase):
    def test_contains_only_status_and_location(self):
        a = event("geheim1", location="Raum 5; https://teams.example/x?pwd=1", body="Inhalt",
                  categories=["Kat"], status="Free")
        b = event("geheim2", start="2027-01-06", end="2027-01-08", all_day=True, status="OOF")
        a["id"], b["id"] = "h1", "h2"
        raw = build_ical(CFG, [snap([a]), snap([b])])
        for secret in (b"geheim", b"Inhalt", b"Kat", b"teams", b"pwd", b"hsmw"):
            self.assertNotIn(secret, raw)
        x, y = icalendar.Calendar.from_ical(raw).walk("VEVENT")
        self.assertEqual((str(x["SUMMARY"]), str(x["LOCATION"]), str(x["TRANSP"])),
                         ("Frei", "Raum 5", "TRANSPARENT"))
        self.assertEqual((str(y["SUMMARY"]), str(y["DTEND"].dt), "LOCATION" in y),
                         ("Abwesend", "2027-01-08", False))

    def test_location(self):
        self.assertEqual(public_location("https://x.de/a"), "")
        self.assertEqual(public_location("Microsoft Teams-Besprechung"), "Microsoft Teams-Besprechung")


if __name__ == "__main__":
    unittest.main()
