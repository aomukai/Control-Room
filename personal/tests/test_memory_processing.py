"""Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from uuid import uuid4

from conversations import SCHEMA
from memories import InputError
from memory_processing import MAX_CLAIMS, MAX_TOTAL_CLAIMS, MemoryProcessing, _claims, _outcomes


class FixtureConversations:
    def __init__(self, root):
        self.path = root / "turns.sqlite3"
        self.library = self
        self.scope = uuid4().hex
        self.wake = Event()
        with self.db(self.scope) as db:
            db.executescript(SCHEMA)

    def personal_ai(self):
        return {"id": self.scope}

    def stored_scopes(self):
        return ()  # Test one worker step at a time with real SQLite transactions.

    @contextmanager
    def db(self, scope):
        if scope != self.scope:
            raise KeyError(scope)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db


class FixtureModels:
    writer_claims: "int | None"

    def __init__(self):
        self.calls = []
        self.unavailable = set()
        self.external = set()
        self.review_error = False
        self.writer_claims = None  # None keeps the default two-claim writer; N emits N claims.
        self.approve_all = False   # Reviewer approves every claim in the batch it is sent.
        self.writer_outcomes = None

    def binding(self, preset, processing_host):
        key = preset["id"]
        if key in self.unavailable:
            raise RuntimeError("Fixture unavailable")
        return {"key": key, "label": "Fixture core", "requiresConsent": key in self.external}

    def execute(self, role, preset, payload, *, processing_host, expected_binding):
        if expected_binding != self.binding(preset, processing_host)["key"]:
            raise AssertionError("Wrong execution binding")
        self.calls.append((role, preset["id"]))
        if role == "writer":
            if self.writer_claims is not None:
                result = {"claims": [{"role": "assistant", "text": f"note {i}"} for i in range(self.writer_claims)]}
            else:
                result = {"claims": [{"role": "user", "text": "Discarded"},
                                     {"role": "assistant", "text": "Approved"}]}
            if self.writer_outcomes is not None:
                result["outcomes"] = self.writer_outcomes
            return result
        if self.review_error:
            raise RuntimeError("Fixture review failure")
        if self.approve_all:
            return {"approved": list(range(len(payload["claims"])))}
        return {"approved": [1]}


class FixturePresets:
    def __init__(self):
        self.assigned = uuid4().hex

    def assignments(self):
        return {"conversation": self.assigned}

    def get(self, key):
        return {"id": key, "name": "Fixture", "runtimeId": "fixture", "provider": "configured"}


class MemoryProcessingTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.conversations = FixtureConversations(Path(directory.name))
        self.scope = self.conversations.scope
        self.presets = FixturePresets()
        self.models = FixtureModels()
        self.start_processing()
        self.addCleanup(lambda: self.processing.close())

    def start_processing(self):
        self.processing = MemoryProcessing(self.conversations, self.presets, self.models)

    def configure(self, *, review=False, approvals=None):
        revision = self.processing.settings(self.scope)["revision"]
        return self.processing.configure(self.scope, {
            "enabled": True, "writerPresetId": None, "reviewEnabled": review,
            "reviewerPresetId": None, "processingHost": None,
            "revision": revision, "approvals": approvals or {},
        })

    def enqueue(self):
        turn, chat = uuid4().hex, uuid4().hex
        with self.conversations.db(self.scope) as db:
            db.execute("INSERT INTO chats VALUES (?, 'Fixture', '2026-01-01')", (chat,))
            db.execute("""INSERT INTO turns(id,chat,created,question,answer,core,state,capture)
                VALUES (?,?,'2026-01-01','User source','Assistant source','core','complete',1)""", (turn, chat))
            self.processing.enqueue(db, turn)
        return turn

    def state(self, turn):
        with self.conversations.db(self.scope) as db:
            return db.execute("SELECT state FROM processing_jobs WHERE turn=?", (turn,)).fetchone()[0]

    def derived(self):
        with self.conversations.db(self.scope) as db:
            rows = db.execute("SELECT role, body FROM outbox JOIN memory_derivations ON outbox.id=memory_derivations.outbox")
            return [tuple(row) for row in rows]

    def test_approve_grants_consent_so_enqueue_is_queued_not_blocked(self):
        card = self.presets.assigned
        self.models.external.add(card)  # destination requires consent
        self.configure()
        self.assertFalse(self.processing.settings(self.scope)["roles"]["writer"]["approved"])
        turn = self.enqueue()
        self.assertEqual(self.state(turn), "queued")  # enqueue does not block on consent
        self.processing._job(self.scope)
        self.assertEqual(self.state(turn), "blocked")  # without consent processing is blocked

        settings = self.processing.approve(self.scope)
        self.assertTrue(settings["roles"]["writer"]["approved"])
        self.assertEqual(settings["roles"]["writer"]["binding"], card)
        self.assertGreaterEqual(settings["revision"], 1)
        # The previously blocked turn was requeued by approve() and now completes.
        self.assertEqual(self.state(turn), "queued")
        self.processing._job(self.scope)
        self.assertEqual(self.state(turn), "ready")

        # A fresh enqueue after consent lands queued (not blocked).
        fresh = self.enqueue()
        self.assertEqual(self.state(fresh), "queued")

    def test_approve_is_idempotent_and_covers_reviewer(self):
        card = self.presets.assigned
        self.models.external.add(card)
        self.configure(review=True)
        roles = self.processing.settings(self.scope)["roles"]
        self.assertFalse(roles["writer"]["approved"])
        self.assertFalse(roles["reviewer"]["approved"])
        settings = self.processing.approve(self.scope)
        self.assertTrue(settings["roles"]["writer"]["approved"])
        self.assertTrue(settings["roles"]["reviewer"]["approved"])
        # second call keeps it approved at the same binding, bumping revision only
        again = self.processing.approve(self.scope)
        self.assertTrue(again["roles"]["writer"]["approved"])
        self.assertEqual(again["roles"]["writer"]["binding"], card)

    def test_reviewer_failure_preserves_exchange_and_retry_publishes_only_approved_note(self):
        card = self.presets.assigned
        self.configure(review=True)
        self.models.unavailable.add(card)
        turn = self.enqueue()
        self.assertEqual(self.state(turn), "queued")
        self.processing._job(self.scope)
        self.assertEqual(self.state(turn), "blocked")
        self.assertEqual(self.models.calls, [])
        self.models.unavailable.clear()

        self.processing.retry(self.scope, turn)
        self.processing._job(self.scope)
        self.assertEqual(self.state(turn), "review")
        self.assertEqual(self.derived(), [])
        self.models.review_error = True
        self.processing._job(self.scope)
        self.assertEqual(self.state(turn), "failed")
        self.assertEqual(self.derived(), [])
        with self.conversations.db(self.scope) as db:
            self.assertEqual(db.execute("SELECT answer FROM turns WHERE id=?", (turn,)).fetchone()[0], "Assistant source")

        self.processing.close()
        self.start_processing()
        self.models.review_error = False
        self.processing.retry(self.scope, turn)
        self.processing._job(self.scope)
        self.assertEqual(self.models.calls, [("writer", card), ("reviewer", card), ("reviewer", card)])
        self.assertEqual(self.derived(), [("derived-assistant", "Derived note from an assistant statement: Approved")])

    def test_inherited_card_change_only_applies_to_new_exchanges(self):
        old = self.presets.assigned
        self.configure()
        queued = self.enqueue()
        new = self.presets.assigned = uuid4().hex
        latest = self.enqueue()
        self.processing._job(self.scope)
        self.assertEqual(self.state(queued), "blocked")
        self.processing._job(self.scope)
        self.assertEqual(self.state(latest), "ready")
        self.assertEqual(self.models.calls, [("writer", new)])

        external = self.presets.assigned = uuid4().hex
        self.models.external.add(external)
        pending = self.enqueue()
        self.processing._job(self.scope)
        self.assertEqual(self.state(pending), "blocked")
        self.assertEqual(self.models.calls, [("writer", new)])
        approval = self.processing.settings(self.scope)["roles"]["writer"]["binding"]
        self.configure(approvals={"writer": approval})
        self.processing._job(self.scope)  # Older exchange remains bound to its original card.
        self.assertEqual(self.state(queued), "blocked")
        self.processing._job(self.scope)
        self.assertEqual(self.state(pending), "ready")
        self.assertEqual(self.models.calls, [("writer", new), ("writer", external)])
        self.assertNotEqual(old, external)

    def test_writer_overflow_publishes_every_claim_across_reviewer_batches(self):
        card = self.presets.assigned
        self.configure(review=True)
        total = MAX_CLAIMS + 40
        self.models.writer_claims = total
        self.models.approve_all = True
        turn = self.enqueue()

        self.processing._job(self.scope)  # Writer stores every claim, no clipping, and enters review.
        self.assertEqual(self.state(turn), "review")
        with self.conversations.db(self.scope) as db:
            stored = json.loads(db.execute("SELECT claims FROM processing_jobs WHERE turn=?", (turn,)).fetchone()[0])
        self.assertEqual(len(stored), total)

        batches = 0
        while self.state(turn) == "review":
            self.processing._job(self.scope)
            batches += 1
            self.assertLessEqual(batches, total)  # Guard against a stuck loop.
        self.assertEqual(self.state(turn), "ready")

        expected_batches = (total + MAX_CLAIMS - 1) // MAX_CLAIMS
        self.assertEqual(batches, expected_batches)
        self.assertEqual(len([call for call in self.models.calls if call == ("reviewer", card)]), expected_batches)

        published = self.derived()
        self.assertEqual(len(published), total)
        bodies = {body for _, body in published}
        self.assertEqual(len(bodies), total)  # Distinct op ids: none lost, none duplicated.
        for i in range(total):
            self.assertIn("Derived note from an assistant statement: note %d" % i, bodies)

    def test_writer_overflow_without_review_publishes_all_claims(self):
        self.configure(review=False)
        total = MAX_CLAIMS + 10
        self.models.writer_claims = total
        turn = self.enqueue()
        self.processing._job(self.scope)
        self.assertEqual(self.state(turn), "ready")
        self.assertEqual(len(self.derived()), total)
        self.assertEqual([call for call in self.models.calls if call[0] == "reviewer"], [])

    def test_reviewer_batch_payload_never_exceeds_max_claims(self):
        self.configure(review=True)
        self.models.writer_claims = MAX_CLAIMS + 5
        self.models.approve_all = True
        sizes = []
        original = self.models.execute

        def spy(role, preset, payload, *, processing_host, expected_binding):
            if role == "reviewer":
                sizes.append(len(payload["claims"]))
            return original(role, preset, payload, processing_host=processing_host,
                            expected_binding=expected_binding)

        self.models.execute = spy
        turn = self.enqueue()
        while self.state(turn) != "ready":
            self.processing._job(self.scope)
        self.assertEqual(sizes, [MAX_CLAIMS, 5])

    def test_retry_resumes_remaining_batch_without_republishing(self):
        self.configure(review=True)
        total = MAX_CLAIMS + 3
        self.models.writer_claims = total
        self.models.approve_all = True
        turn = self.enqueue()
        self.processing._job(self.scope)  # writer -> review
        self.processing._job(self.scope)  # reviewer batch 0
        self.assertEqual(self.state(turn), "review")
        with self.conversations.db(self.scope) as db:
            self.assertEqual(db.execute("SELECT batch FROM processing_jobs WHERE turn=?", (turn,)).fetchone()[0], 1)
        self.assertEqual(len(self.derived()), MAX_CLAIMS)

        self.models.review_error = True
        self.processing._job(self.scope)  # reviewer batch 1 fails
        self.assertEqual(self.state(turn), "failed")
        self.models.review_error = False
        self.processing.retry(self.scope, turn)
        self.processing._job(self.scope)  # reviewer batch 1 again, only the remaining claims
        self.assertEqual(self.state(turn), "ready")
        bodies = [body for _, body in self.derived()]
        self.assertEqual(len(bodies), total)
        self.assertEqual(len(set(bodies)), total)

        self.processing.close()
        self.start_processing()
        self.processing._job(self.scope)
        self.assertEqual(len(self.derived()), total)  # Idempotent: a finished job is not re-run.


    def test_outcome_review_records_used_and_confirmed_for_delivered_ids(self):
        self.configure()
        turn = self.enqueue()
        first, second, stray = "1" * 32, "2" * 32, "3" * 32
        self.processing._recalled = lambda scope, t: [
            {"id": first, "text": "first"}, {"id": second, "text": "second"}]
        self.models.writer_outcomes = {"used": [first], "confirmed": [second, stray]}
        self.processing._job(self.scope)
        with self.conversations.db(self.scope) as db:
            rows = [(row["memory"], row["kind"], row["channel"]) for row in db.execute(
                "SELECT memory,kind,channel FROM memory_events WHERE turn=? ORDER BY kind,memory", (turn,))]
        self.assertEqual(rows, [(second, "confirmed", "outcome_review"),
                                (first, "used", "outcome_review")])
        self.assertEqual(self.state(turn), "ready")

    def test_malformed_outcomes_do_not_block_claim_processing(self):
        self.configure()
        turn = self.enqueue()
        self.processing._recalled = lambda scope, t: [{"id": "1" * 32, "text": "x"}]
        self.models.writer_outcomes = "nonsense"
        self.processing._job(self.scope)
        self.assertEqual(self.state(turn), "ready")
        with self.conversations.db(self.scope) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memory_events WHERE turn=?", (turn,)).fetchone()[0], 0)

    def test_outcomes_without_recalled_memories_are_ignored(self):
        self.configure()
        turn = self.enqueue()
        self.models.writer_outcomes = {"used": ["1" * 32], "confirmed": []}
        self.processing._job(self.scope)
        with self.conversations.db(self.scope) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memory_events WHERE turn=?", (turn,)).fetchone()[0], 0)



class ClaimsTest(unittest.TestCase):
    EXCHANGE = {"user": "u", "assistant": "a"}

    def test_preserves_writer_output_beyond_a_single_batch(self):
        result = {"claims": [{"role": "assistant", "text": f"note {i}"} for i in range(MAX_CLAIMS + 40)]}
        self.assertEqual(len(_claims(result, self.EXCHANGE)), MAX_CLAIMS + 40)

    def test_caps_runaway_writer_output_at_the_safety_ceiling(self):
        result = {"claims": [{"role": "user", "text": f"note {i}"} for i in range(MAX_TOTAL_CLAIMS + 100)]}
        self.assertEqual(len(_claims(result, self.EXCHANGE)), MAX_TOTAL_CLAIMS)

    def test_accepts_a_full_cap(self):
        result = {"claims": [{"role": "user", "text": f"note {i}"} for i in range(MAX_CLAIMS)]}
        self.assertEqual(len(_claims(result, self.EXCHANGE)), MAX_CLAIMS)

    def test_rejects_non_list(self):
        with self.assertRaises(InputError):
            _claims({"claims": "nope"}, self.EXCHANGE)

    def test_rejects_unknown_role(self):
        with self.assertRaises(InputError):
            _claims({"claims": [{"role": "system", "text": "x"}]}, self.EXCHANGE)

    def test_accepts_and_filters_optional_outcomes(self):
        self.assertEqual(_claims({"claims": [], "outcomes": {"used": [], "confirmed": []}}, self.EXCHANGE), [])
        self.assertEqual(
            _outcomes({"outcomes": {"used": ["a" * 32, "x", "a" * 32], "confirmed": ["b" * 32]}},
                      ["a" * 32, "b" * 32]),
            {"used": ["a" * 32], "confirmed": ["b" * 32]})
        self.assertEqual(_outcomes({"outcomes": {"used": "nope"}}, ["a" * 32]),
                         {"used": [], "confirmed": []})
