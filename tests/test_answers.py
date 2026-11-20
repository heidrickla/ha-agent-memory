"""Standing answers: written once in the background, read for nothing, and known to be stale.

Two properties carry the feature. Reading must never retrieve or call a model, or it is just
`project_context` with extra steps. And a stale answer must announce itself, because an answer that
reads current and is not is worse than no answer at all.
"""

from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import mcp as mcp_mod
import store as store_mod
from enrich import ANSWER_CHARS, ANSWER_INSTRUCTIONS, ANSWER_SENTENCES, NOTHING_KNOWN, Worker
from store import Store

NS = "gitea/example/ha-management"
OPTIONS = {"github_owner": "heidrickla", "forge_owner": "example", "forge_hosts": ["forge.example"], "project_links": []}
QUESTION = "which host carries the HA VM"


class FakeOllama:
    """Records what it was asked. The worker must not call it when there is nothing to summarise."""

    model = "fake-model"

    def __init__(self, reply="The HA VM runs on ESXi-Prod-5."):
        self.reply, self.calls = reply, []

    def available(self) -> bool:
        return True

    def answer(self, question, records, model=""):
        self.calls.append({"question": question, "records": records})
        return self.reply


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "m.db"))


def record(store, title, content):
    return store.store({"namespace": NS, "title": title, "content": content, "type": "repository-fact"}, "desk")["id"]


def drain(store, ollama) -> int:
    w = Worker(store, OPTIONS, ollama=ollama, poll_s=0.01)
    done = 0
    while w.step():
        done += 1
        if done > 20:
            raise AssertionError("worker did not settle")
    return done


def test_a_question_starts_unanswered_and_stale(store):
    q = store.add_question(NS, QUESTION, "desk")
    assert q["answered_at"] is None and q["answer"] == ""
    assert q["stale"] is True, "never answered is stale, so the worker picks it up"


def test_the_worker_writes_an_answer_and_cites_its_sources(store):
    rid = record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM and it returns there.")
    store.add_question(NS, QUESTION, "desk")
    ollama = FakeOllama()
    assert drain(store, ollama) >= 1
    q = store.find_question([NS], QUESTION)
    assert q["answer"] == "The HA VM runs on ESXi-Prod-5."
    assert rid in q["source_ids"], "an answer nobody can trace back to records is an assertion"
    assert q["model"] == "ollama:fake-model" and q["answered_at"]
    assert q["stale"] is False


def test_reading_an_answer_calls_no_model_and_runs_no_search(store):
    """The whole point: a settled answer costs a database read."""
    record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    drain(store, FakeOllama())

    mem = mcp_mod.Memory(store, OPTIONS)
    calls = []
    real_search = store.search
    store.search = lambda *a, **k: calls.append(a) or real_search(*a, **k)
    out = mem.answer(NS, "Which host carries the HA VM?")
    store.search = real_search
    assert out["answered"] is True and "Prod-5" in out["answer"]
    # basis_for runs one search to judge freshness; retrieval to BUILD the answer must not happen
    assert len(calls) <= 1, f"reading should not retrieve for content, saw {len(calls)} searches"


def test_an_edited_source_makes_the_answer_stale_without_a_model(store):
    rid = record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    drain(store, FakeOllama())
    assert store.find_question([NS], QUESTION)["stale"] is False

    store.update(rid, {"content": "The HA VM was moved to ESXi-Prod-3."}, "desk", store.get(rid)["revision"])
    q = store.find_question([NS], QUESTION)
    assert q["stale"] is True, "an edited source must move the basis"
    assert q["answer"], "the old answer is still readable; it is labelled, not deleted"


def test_an_edit_after_sources_are_read_leaves_the_answer_stale(store, monkeypatch):
    rid = record(store, "The HA VM host", "The HA VM runs on Prod-5.")
    q = store.add_question(NS, QUESTION, "desk")
    store.enqueue("answer", NS, {"question_id": q["id"]})
    model = FakeOllama("On Prod-5.")
    worker = Worker(store, OPTIONS, ollama=model)
    sources_for = store.sources_for
    reads = 0

    def edit_after_read(namespace, question):
        nonlocal reads
        sources = sources_for(namespace, question)
        reads += 1
        if reads == 2:  # After reading the records for the model, following get_question's freshness check.
            store.update(rid, {"content": "The HA VM now runs on Prod-3."}, "desk", store.get(rid)["revision"])
        return sources

    monkeypatch.setattr(store, "sources_for", edit_after_read)
    assert worker.step() is True
    assert "Prod-5" in model.calls[0]["records"]
    assert store.get_question(q["id"])["stale"] is True


def test_a_new_matching_record_also_makes_it_stale(store):
    record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    drain(store, FakeOllama())
    record(store, "HA VM host note", "The HA VM has a second disk on Prod-5.")
    assert store.find_question([NS], QUESTION)["stale"] is True


def test_a_stale_answer_says_so_when_read(store):
    rid = record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    drain(store, FakeOllama())
    store.update(rid, {"content": "Moved to Prod-3."}, "desk", store.get(rid)["revision"])
    out = mcp_mod.Memory(store, OPTIONS).answer(NS, QUESTION)
    assert out["stale"] is True
    assert "changed since" in out["why"]


def test_the_worker_rewrites_a_stale_answer(store):
    rid = record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    drain(store, FakeOllama("On Prod-5."))
    store.update(rid, {"content": "Moved to ESXi-Prod-3 on 2026-09-22."}, "desk", store.get(rid)["revision"])
    drain(store, FakeOllama("On Prod-3."))
    q = store.find_question([NS], QUESTION)
    assert q["answer"] == "On Prod-3." and q["stale"] is False


def test_the_worker_refreshes_a_stale_answer_behind_older_fresh_answers(store):
    older = [store.add_question(NS, f"Which shed contains mower {i}?", "desk") for i in range(10, 14)]
    rid = record(store, "The HA VM host", "The HA VM runs on Prod-5.")
    target = store.add_question(NS, QUESTION, "desk")
    for q in older:
        store.set_answer(q["id"], NOTHING_KNOWN, "", [], store.basis_for(NS, q["question"]))
        store.db.execute("update questions set updated_at=? where id=?", ("2026-09-01T00:00:00Z", q["id"]))
    store.set_answer(target["id"], "On Prod-5.", "", [rid], store.basis_for(NS, QUESTION))
    store.update(rid, {"content": "The HA VM now runs on Prod-3."}, "desk", store.get(rid)["revision"])

    worker = Worker(store, OPTIONS, ollama=FakeOllama("On Prod-3."))
    assert worker.step() is True
    answer = store.get_question(target["id"])
    assert answer["answer"] == "On Prod-3." and answer["stale"] is False


def test_nothing_to_summarise_is_answered_without_calling_the_model(store):
    """A question no record answers gets the honest reply, not an invented one."""
    store.add_question(NS, "what colour is the garage door opener", "desk")
    ollama = FakeOllama()
    drain(store, ollama)
    q = store.find_question([NS], "what colour is the garage door opener")
    assert q["answer"] == NOTHING_KNOWN
    assert ollama.calls == [], "the model must not be asked to summarise nothing"


def test_an_answer_carrying_a_secret_is_refused(store):
    record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    w = Worker(store, OPTIONS, ollama=FakeOllama("the token is ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"), poll_s=0.01)
    w.step()
    q = store.find_question([NS], QUESTION)
    assert q["answer"] == "", "model output goes through the same secret screen as a record"


def test_a_long_answer_is_cut_to_the_cap(store):
    """The prompt asks for brevity and this enforces it. A model that ignores the sentence cap is
    cut rather than stored at whatever length it chose."""
    record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    drain(store, FakeOllama("Prod-5. " * 800))
    assert len(store.find_question([NS], QUESTION)["answer"]) <= ANSWER_CHARS


def test_the_prompt_forbids_the_padding_it_was_written_for(store):
    """Named because both habits were observed from qwen3.5:9b under v1, whose only brevity rule was
    a word ceiling it treated as a target."""
    lowered = ANSWER_INSTRUCTIONS.lower()
    assert "the records say" in lowered, "the source-narration habit must be named, not implied"
    assert "already written" in lowered, "the restatement habit must be named, not implied"
    assert "sentences" in lowered and str(ANSWER_SENTENCES) in ANSWER_INSTRUCTIONS
    # "in other words" is fine; a numeric word ceiling is not, because v1 read one as a target.
    assert re.search(r"\d+\s+words", lowered) is None, "the cap belongs in sentences, not words"


def test_the_same_question_twice_is_one_question(store):
    a = store.add_question(NS, "which host carries the HA VM", "desk")
    b = store.add_question(NS, "which host carries the HA VM", "desk")
    assert a["id"] == b["id"]


def test_standing_questions_keep_distinct_single_digit_numbers(store):
    first = store.add_question(NS, "Which shed contains mower number 1?", "desk")
    assert store.find_question([NS], "Which shed contains mower number 2?") is None
    second = store.add_question(NS, "Which shed contains mower number 2?", "desk")
    assert first["id"] != second["id"]
    assert store.find_question([NS], "WHICH SHED CONTAINS MOWER NUMBER 2!")["id"] == second["id"]


@pytest.mark.parametrize(("first", "second"), [("prod-5", "prod-6"), ("v2", "v3"), ("3 hosts", "4 hosts")])
def test_standing_question_identity_uses_the_whole_text(store, first, second):
    question = f"Is the backup running with {first} today?"
    other = f"Is the backup running with {second} today?"
    saved = store.add_question(NS, question, "desk")
    assert store.find_question([NS], other) is None
    assert store.add_question(NS, other, "desk")["id"] != saved["id"]
    assert store.find_question([NS], f"Is the backup not running with {first} today?") is None
    variant = f"  IS  the backup running with {first.upper()}   today!  "
    assert store.add_question(NS, variant, "desk")["id"] == saved["id"]
    assert store.find_question([NS], variant)["id"] == saved["id"]


def test_schema_two_rekeys_questions_and_queries_without_changing_saved_answers(tmp_path, monkeypatch):
    path = str(tmp_path / "schema-two.db")
    store = Store(path)
    question = "Is the backup on prod-5 running today?"
    norm = " ".join(question.lower().rstrip("?").split())
    saved = store.add_question(NS, question, "desk")
    answered = store.set_answer(saved["id"], "The backup is running.", "test", [], saved["basis"])
    store.note_query(NS, "desk", "search", question, 0, 0)
    for table in ("questions", "queries"):
        store.db.execute(f"update {table} set norm='backup prod-5 running today'")
    store.db.execute("pragma user_version=2")
    store.db.close()

    normalise = store_mod.normalise
    calls = 0

    def interrupt_rekey(text):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted during rekey")
        return normalise(text)

    with monkeypatch.context() as patch:
        patch.setattr(store_mod, "normalise", interrupt_rekey)
        with pytest.raises(RuntimeError, match="interrupted during rekey"):
            Store(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("pragma user_version").fetchone()[0] == 2
        for table in ("questions", "queries"):
            assert conn.execute(f"select norm from {table}").fetchone()[0] == "backup prod-5 running today"

    upgraded = Store(path)
    assert upgraded.find_question([NS], "IS THE BACKUP ON PROD-5 RUNNING TODAY!")["id"] == saved["id"]
    assert upgraded.find_question([NS], "Is the backup on prod-6 running today?") is None
    assert upgraded.get_question(saved["id"]) == {**answered, "norm": norm}
    assert upgraded.db.execute("select norm from queries").fetchone()[0] == norm
    upgraded.db.close()

    reopened = Store(path)
    assert reopened.get_question(saved["id"]) == {**answered, "norm": norm}
    assert reopened.db.execute("select norm from queries").fetchone()[0] == norm


def test_migration_preserves_answers_for_questions_with_an_incomplete_legacy_text(tmp_path):
    path = str(tmp_path / "capped.db")
    store = Store(path)
    prefix = "Does the backup verify " + "x" * 277
    assert len(prefix) == 300
    saved = []
    for number in (5, 6):
        row = store.add_question(NS, f"{prefix} prod-{number}?", "desk")
        store.set_answer(row["id"], f"Answer for prod-{number}.", "test", [], row["basis"])
        saved.append(row["id"])
    store.db.execute("update questions set question=?", (prefix,))
    store.db.execute("pragma user_version=2")
    store.db.close()

    upgraded = Store(path)
    assert [upgraded.get_question(qid)["answer"] for qid in saved] == ["Answer for prod-5.", "Answer for prod-6."]
    assert upgraded.find_question([NS], prefix) is None
    assert upgraded.find_question([NS], f"{prefix} prod-5?") is None
    assert upgraded.stale_questions() == []

    fresh = upgraded.add_question(NS, f"{prefix} prod-5?", "desk")
    assert fresh["id"] not in saved
    assert fresh["question"].endswith("prod-5?")
    assert upgraded.find_question([NS], f"{prefix} prod-5?")["id"] == fresh["id"]
    assert upgraded.find_question([NS], f"{prefix} prod-6?") is None


def test_a_saved_answer_keeps_its_number_when_the_database_is_upgraded(tmp_path):
    path = str(tmp_path / "memory.db")
    store = Store(path)
    original = store.add_question(NS, "Which shed contains mower number 1?", "desk")
    store.db.execute("update questions set norm=?, answer=? where id=?", ("contains mower number shed", "The west shed.", original["id"]))
    store.db.execute("pragma user_version=1")
    store.db.close()

    upgraded = Store(path)
    same = upgraded.add_question(NS, original["question"], "desk")
    assert same["id"] == original["id"] and same["answer"] == "The west shed."
    assert upgraded.find_question([NS], "Which shed contains mower number 2?") is None


def test_a_question_of_filler_is_refused(store):
    with pytest.raises(ValueError):
        store.add_question(NS, "what is the", "desk")


def test_an_unknown_question_is_not_answered_with_the_nearest_one(store):
    record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    drain(store, FakeOllama())
    out = mcp_mod.Memory(store, OPTIONS).answer(NS, "what is the zigbee coordinator firmware version")
    assert out["answered"] is False
    assert "no standing question matches" in out["why"]


def test_each_job_kind_runs_its_own_handler(store):
    """`run_job` used to run every job as an extraction whatever its kind said. With two kinds in
    the queue that would answer a question with the extraction prompt and store the result as
    records, so this asserts which handler each kind reaches."""

    class Both(FakeOllama):
        def __init__(self):
            super().__init__()
            self.extracted = []

        def extract(self, namespace, notes, model=""):
            self.extracted.append(notes)
            return '{"memories": []}'

    record(store, "The HA VM lives on ESXi-Prod-5", "Prod-5 carries the HA VM.")
    store.add_question(NS, QUESTION, "desk")
    ollama = Both()
    w = Worker(store, OPTIONS, ollama=ollama, poll_s=0.01)

    store.enqueue("extract", NS, {"notes": "some session notes", "session": "s1"})
    w.step()
    assert ollama.extracted and not ollama.calls, "an extract job must reach the extraction handler"

    ollama.extracted.clear()
    w.step()  # nothing queued, so the idle sweep picks up the unanswered question
    assert ollama.calls and not ollama.extracted, "an answer job must reach the answer handler"
