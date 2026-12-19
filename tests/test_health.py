"""Running unattended (map ticket 13): the canary tells 'no trains' from 'operator broken', the Owner hears about
3 failing runs and the recovery, a dead Worker, the Monday self-check and the token expiry."""
import json
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from trainwatcher import check, model, run, store
from trainwatcher.offers import BLOCKED, BROKEN, EMPTY, OK, Offer, SearchResult
from trainwatcher.operators import trenitalia

NOW = datetime(2026, 10, 6, 12, 0)
UNIT = ("T", "milano-tutte", "roma-termini", date(2026, 11, 10), "adult", None)
CANARY_IDS = (830001700, 830008409)
OFFER = Offer("trenitalia", "9607", "FR", "2026-11-11T07:00", "2026-11-11T10:00", "a", "b", "Standard", "Base", 99.0, None, False)


def fake_search(canary_ok):
    def search(a, b, day, *args, **kw):
        if (a, b) == CANARY_IDS:
            return SearchResult(OK, [OFFER]) if canary_ok else SearchResult(BROKEN)
        return SearchResult(EMPTY)
    return search


class Canary(unittest.TestCase):
    def test_empty_with_healthy_canary_is_really_empty(self):
        db = store.connect(":memory:")
        with mock.patch.object(trenitalia, "search", fake_search(True)):
            statuses, failing = check.fetch_and_record(db, [UNIT], NOW, session=object())
        self.assertEqual((statuses[UNIT], failing), (EMPTY, set()))

    def test_empty_with_failing_canary_is_broken_and_not_stored(self):
        db = store.connect(":memory:")
        store.record(db, UNIT, [OFFER], NOW - timedelta(hours=1))
        with mock.patch.object(trenitalia, "search", fake_search(False)):
            statuses, failing = check.fetch_and_record(db, [UNIT], NOW, session=object())
        self.assertEqual((statuses[UNIT], failing), (BROKEN, {"T"}))
        self.assertEqual(len(store.current_offers(db, UNIT)), 1)  # the last good prices stay
        self.assertEqual(json.loads(store.meta_get(db, "fail_detail:T"))["status"], BROKEN)  # what the canary got

    def test_a_failing_operator_records_what_went_wrong(self):
        db = store.connect(":memory:")
        with mock.patch.object(trenitalia, "search", lambda *a, **kw: SearchResult(BLOCKED, detail="http 403")):
            check.fetch_and_record(db, [UNIT, UNIT[:3] + (date(2026, 11, 11),) + UNIT[4:]], NOW, session=object())
        self.assertEqual(json.loads(store.meta_get(db, "fail_detail:T")), {"status": BLOCKED, "detail": "http 403", "bad": 2, "of": 2})


class Notices(unittest.TestCase):
    def setUp(self):
        self.db, self.sent = store.connect(":memory:"), []
        patches = [mock.patch.dict(os.environ, {"OWNER_CHAT_ID": "7"}),
                   mock.patch.object(run, "send", lambda uid, tk, local, silent=None: self.sent.append((tk[0], silent, uid)))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def texts(self):
        return [t for t, *_ in self.sent]

    def add(self, uid):
        w = model.from_payload({"v": 1, "from": "milano-tutte", "to": "roma-termini", "out": {"d": ["2026-11-10"], "w": None}},
                               uid, {"milano-tutte", "roma-termini"}, date(2026, 10, 6))
        return store.add_watch(self.db, w, NOW)

    def test_three_failing_runs_then_recovery(self):
        for _ in range(4):
            run.op_health(self.db, NOW, NOW, {"T"}, {"T"})
        run.op_health(self.db, NOW, NOW, set(), {"I"})  # a run without Trenitalia units doesn't reset it
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Trenitalia", self.sent[0][0])
        w = type("W", (), {"operators": ["T", "I"]})()
        self.assertEqual(run.stale_since(self.db, w), None)  # never worked yet: no "prices from"
        run.op_health(self.db, NOW, NOW, set(), {"T"})
        self.assertIn("working again", self.texts()[-1])
        run.op_health(self.db, NOW + timedelta(minutes=5), NOW, {"T"}, {"T"})
        self.assertEqual(run.stale_since(self.db, w), run.to_local(NOW))

    def test_the_failure_notice_says_whose_side_it_is_and_what_failed(self):
        cases = {(BLOCKED, "http 403"): "Trenitalia is refusing requests from GitHub's servers (http 403)",
                 (BROKEN, "http 503"): "Trenitalia's servers are failing (http 503)",
                 (BROKEN, "network: TimeoutError"): "Trenitalia can't be reached from GitHub's servers",
                 (BROKEN, "schema: KeyError"): "The bot needs an update",
                 (BROKEN, "http 404"): "The bot needs an update",
                 (EMPTY, ""): "no trains even on the Milano → Roma test route",
                 (BROKEN, "ValueError"): "a bug in the bot's Trenitalia connector (ValueError)"}
        for (status, detail), words in cases.items():
            self.sent.clear()
            store.meta_set(self.db, "fail_runs:T", 2)
            store.meta_set(self.db, "fail_detail:T", json.dumps({"status": status, "detail": detail, "bad": 2, "of": 3}))
            run.op_health(self.db, NOW, NOW, {"T"}, {"T"})
            self.assertIn(words, self.texts()[0])
            self.assertIn("2 of 3 searches failed", self.texts()[0])

    def test_dead_worker_once_then_recovered(self):
        h = lambda event, ok=True, overdue=False: run.health(self.db, NOW, NOW, set(), {}, ok, event, overdue)
        self.add(7)
        h("schedule")                     # hourly fallback runs, nothing due, all fine
        h("schedule", ok=False)           # Worker unreachable
        h("schedule", ok=False)
        h("workflow_dispatch")            # the Worker started a run again
        h("schedule", overdue=True)       # a watch long overdue: the Worker stopped starting runs
        h("schedule")                     # nothing overdue in a fallback run doesn't prove it's back
        h("workflow_dispatch")
        self.assertEqual(["down" if t.startswith("⚠️") else "back" for t in self.texts()], ["down", "back", "down", "back"])
        self.assertIn("Cloudflare", self.sent[0][0])

    def test_no_active_watches_no_dead_worker_notice(self):  # nothing depends on the runs, so nothing to fix
        run.health(self.db, NOW, NOW, set(), {}, False, "schedule")
        self.assertEqual(self.sent, [])
        self.add(7)
        run.health(self.db, NOW, NOW, set(), {}, False, "schedule")
        self.assertIn("Cloudflare", self.texts()[0])

    def test_next_due(self):
        self.assertIsNone(run.next_due(self.db))  # no watches: the Worker starts no runs
        w = model.from_payload({"v": 1, "from": "milano-tutte", "to": "roma-termini", "out": {"d": ["2026-11-10"], "w": None}},
                               7, {"milano-tutte", "roma-termini"}, date(2026, 10, 6))
        store.add_watch(self.db, w, NOW)          # a new watch is due at once
        self.assertEqual(run.next_due(self.db), int(NOW.replace(tzinfo=timezone.utc).timestamp() * 1000))

    def test_monday_self_check_is_silent_and_weekly(self):
        monday = datetime(2026, 10, 12, 9, 5)
        self.add(7)
        run.health(self.db, NOW, datetime(2026, 10, 11, 20, 0), {"T"}, {7: 4}, True, "")
        run.health(self.db, NOW, monday, set(), {7: 2}, True, "")
        run.health(self.db, NOW, monday + timedelta(minutes=5), set(), {7: 2}, True, "")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1], True)
        self.assertIn("checks: 6 · failed runs this week: 1", self.sent[0][0])

    def test_each_chat_gets_its_own_weekly_report(self):
        self.add(7), self.add(7), self.add(8)                          # the Owner's two, a friend's one...
        store.set_status(self.db, self.add(9), "past")                 # ...and a friend whose watch has ended
        monday = datetime(2026, 10, 12, 9, 5)
        run.health(self.db, NOW, datetime(2026, 10, 11, 20, 0), {"T"}, {7: 3, 8: 2}, True, "")
        run.health(self.db, NOW, monday, set(), {7: 1, 8: 1}, True, "")
        got = {uid: text for text, _, uid in self.sent}
        self.assertEqual(sorted(got), [7, 8])
        self.assertIn("active watches: 2 · checks: 4 · failed runs this week: 1", got[7])
        self.assertIn("active watches: 1 · checks: 3", got[8])
        self.assertNotIn("failed", got[8])                             # maintenance news is the Owner's only
        self.assertTrue(all(silent for _, silent, _ in self.sent))

    def test_no_active_watches_no_monday_message(self):  # failed runs or not: those have their own notices
        monday = datetime(2026, 10, 12, 9, 5)
        store.set_status(self.db, self.add(7), "past")
        run.health(self.db, NOW, monday, {"T"}, {}, True, "")
        self.assertEqual(self.sent, [])
        self.assertEqual(store.meta_get(self.db, "weekly_sent"), "2026-W42")  # still done for this week

    def test_runs_that_never_finished_count_as_failed(self):
        run.count_unfinished(self.db, 100)                  # first run ever: nothing to compare with
        store.meta_set(self.db, "last_ok_run", 100)
        run.count_unfinished(self.db, 101)                  # the next run: no gap...
        store.meta_set(self.db, "last_ok_run", 101)         # ...and it finished (main() records that at the end)
        run.count_unfinished(self.db, 104)                  # runs 102 and 103 crashed or couldn't save
        self.assertEqual(store.meta_get(self.db, "week_fails"), "2")
        self.add(7)
        run.health(self.db, NOW, datetime(2026, 10, 12, 9, 5), set(), {}, True, "")
        self.assertIn("failed runs this week: 2", self.sent[0][0])

    def test_token_reminder_14_days_before_once(self):
        day = datetime.combine(run.GH_TOKEN_EXPIRES - timedelta(days=15), datetime.min.time()).replace(hour=12)
        tokens = []
        for d in (0, 1, 2):
            run.health(self.db, NOW, day + timedelta(days=d), set(), {}, True, "")
            tokens.append(sum("token" in t for t in self.texts()))
        self.assertEqual(tokens, [0, 1, 1])


if __name__ == "__main__":
    unittest.main()
