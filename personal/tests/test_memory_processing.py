"""Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from conversations import SCHEMA
from dream_work import DreamWork
from memories import InputError
from memory_processing import MAX_CLAIMS, MemoryProcessing, _claims, _outcomes
from openai_provider import OpenAICompatible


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

    def test_unapproved_destination_runs_and_approve_records_the_preference(self):
        card = self.presets.assigned
        self.models.external.add(card)  # destination would require consent
        self.configure()
        self.assertFalse(self.processing.settings(self.scope)["roles"]["writer"]["approved"])
        turn = self.enqueue()
        self.assertEqual(self.state(turn), "queued")
        self.processing._job(self.scope)
        # Consent is a recorded preference, not a gate: the exchange still runs.
        self.assertEqual(self.state(turn), "ready")
        self.assertEqual(self.models.calls, [("writer", card)])

        settings = self.processing.approve(self.scope)
        self.assertTrue(settings["roles"]["writer"]["approved"])
        self.assertEqual(settings["roles"]["writer"]["binding"], card)
        self.assertGreaterEqual(settings["revision"], 1)

        # A fresh enqueue after consent lands queued (not blocked).
        fresh = self.enqueue()
        self.assertEqual(self.state(fresh), "queued")

    def test_configure_persists_a_matching_submitted_approval(self):
        card = self.presets.assigned
        self.models.external.add(card)
        self.configure()
        settings = self.configure(approvals={"writer": card})
        self.assertTrue(settings["roles"]["writer"]["approved"])

    def test_configure_quietly_drops_a_stale_submitted_approval(self):
        card = self.presets.assigned
        self.models.external.add(card)
        self.configure()
        # A submitted approval whose binding no longer matches is simply not
        # persisted -- the save succeeds instead of refusing the destination.
        settings = self.configure(approvals={"writer": uuid4().hex})
        self.assertFalse(settings["roles"]["writer"]["approved"])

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

        # A card whose destination would require consent no longer gates: the
        # pending exchange runs against its own binding.
        external = self.presets.assigned = uuid4().hex
        self.models.external.add(external)
        pending = self.enqueue()
        self.processing._job(self.scope)
        self.assertEqual(self.state(pending), "ready")
        self.assertEqual(self.models.calls, [("writer", new), ("writer", external)])
        self.processing._job(self.scope)  # Older exchange remains bound to its original card.
        self.assertEqual(self.state(queued), "blocked")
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



class _DreamStore:
    def __init__(self, connection):
        self.db = connection

    def recall(self, memory):
        return memory


class _DreamConversations:
    """The audit pass is patched out, so the history connection only has to open."""

    @contextmanager
    def db(self, scope):
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.row_factory = sqlite3.Row
            yield db


class _DreamLibrary:
    def __init__(self, root, scope, store, plan, texts):
        self.root = root
        self._scope = scope
        self._store = store
        self._plan = plan
        self._texts = texts

    def personal_ai(self):
        return {"id": self._scope}

    @contextmanager
    def open(self, scope):
        yield self._store

    def entry(self, store, reference):
        return {"text": self._texts[reference]}

    def state_path(self, scope, kind):
        return self._plan


class DreamWorkBudgetTest(unittest.TestCase):
    """A configured dream budget changes what the semantic pass samples."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.scope = uuid4().hex
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE TABLE memories(id TEXT, cluster TEXT, added_time TEXT)")
        self.ids = [uuid4().hex for _ in range(8)]
        self.texts = {}
        for i, key in enumerate(self.ids):
            connection.execute("INSERT INTO memories VALUES (?,?,?)", (key, key, f"{i:04d}"))
            self.texts[key] = f"memory {i}" * 2
        library = _DreamLibrary(self.root, self.scope, _DreamStore(connection),
                                self.root / "dream-plan.json", self.texts)
        self.work = DreamWork(SimpleNamespace(library=library, conversations=_DreamConversations()))

    def _sampled(self):
        with patch("dream_work.audit", return_value={"unverified": [], "messageIssues": [],
                                                     "verifiedMessages": [], "messageParts": []}), \
                patch.object(DreamWork, "busy", return_value=False), \
                patch.object(DreamWork, "resolve", return_value=("https://core.test/v1", "k", "m")), \
                patch("dream_work.propose") as proposal:
            proposal.return_value = ({"groups": []}, {})
            self.work.run({"structural": False, "semantic": True, "associative": False, "cardId": "a" * 32},
                          lambda: False)
        return json.loads(proposal.call_args.args[-1].split("Data: ", 1)[1])

    def test_configured_sample_count_changes_how_many_are_sent(self):
        with patch.dict(os.environ, {"CONTROL_ROOM_DREAM_SEMANTIC_SAMPLES": "3"}):
            self.assertEqual(len(self._sampled()), 3)
        with patch.dict(os.environ, {"CONTROL_ROOM_DREAM_SEMANTIC_SAMPLES": "6"}):
            self.assertEqual(len(self._sampled()), 6)

    def test_configured_candidate_limit_bounds_the_scan(self):
        with patch.dict(os.environ, {"CONTROL_ROOM_DREAM_SEMANTIC_CANDIDATES": "4",
                                     "CONTROL_ROOM_DREAM_SEMANTIC_SAMPLES": "8"}):
            self.assertEqual(len(self._sampled()), 4)

    def test_configured_character_cap_skips_long_entries(self):
        self.texts[self.ids[0]] = "x" * 400
        with patch.dict(os.environ, {"CONTROL_ROOM_DREAM_SEMANTIC_CHARS": "100",
                                     "CONTROL_ROOM_DREAM_SEMANTIC_SAMPLES": "8"}):
            sampled = self._sampled()
        self.assertNotIn(self.ids[0], sampled)
        self.assertEqual(len(sampled), 7)


class DreamWorkResolveTest(unittest.TestCase):
    def test_a_card_with_no_remembered_destination_still_resolves(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = OpenAICompatible(Path(directory.name))
        provider_id = store.configure({"name": "Local", "baseUrl": "https://openrouter.ai/api/v1",
                                       "apiKey": "sk-test"})["id"]
        card = {"id": uuid4().hex, "endpoint": provider_id, "model": "m1", "cli": "oh-my-pi"}
        agents = Mock()
        agents.card_runtime.side_effect = AssertionError("resolve must not require remembered access")
        server = SimpleNamespace(presets=SimpleNamespace(get=lambda _: card),
                                 openai_providers=store, agents=agents)
        endpoint, key, model = DreamWork(server).resolve(card["id"])
        self.assertEqual((endpoint, key, model), ("https://openrouter.ai/api/v1", "sk-test", "m1"))
        agents.card_runtime.assert_not_called()


class ClaimsTest(unittest.TestCase):
    EXCHANGE = {"user": "u", "assistant": "a"}

    def test_preserves_writer_output_beyond_a_single_batch(self):
        result = {"claims": [{"role": "assistant", "text": f"note {i}"} for i in range(MAX_CLAIMS + 40)]}
        self.assertEqual(len(_claims(result, self.EXCHANGE)), MAX_CLAIMS + 40)

    def test_preserves_writer_output_past_the_old_ceiling(self):
        # The reviewer paginates publication, so a writer's overflow is batched,
        # never silently sliced away.
        total = MAX_CLAIMS * 8 + 100
        result = {"claims": [{"role": "user", "text": f"note {i}"} for i in range(total)]}
        self.assertEqual(len(_claims(result, self.EXCHANGE)), total)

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
