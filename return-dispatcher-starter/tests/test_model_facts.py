import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch

from app import create_app
from routing import QUESTIONS
from storage import LOCAL_MANAGER, CaseStore, _policy_snapshot
from yandex_ai import YandexAI


ROOT = Path(__file__).resolve().parents[1]
CASE = "/api/cases/RC-6001"
PARAPHRASE = "Все этикетки остались прикреплены к вещи"


class FixtureTransport:
    def __init__(self):
        self.tag_quote = PARAPHRASE
        self.supported_fields = ["tags_attached"]
        self.calls = []
        self.conflict = None
        self.unknown_fields = set()
        self.failure_mode = None
        self.failure = None

    def open(self, request, *, timeout):
        body = json.loads(request.data)
        data = json.loads(body["messages"][1]["content"])
        mode = data["mode"]
        self.calls.append(mode)
        if self.failure_mode is not None and mode == self.failure_mode:
            if self.failure == "timeout":
                raise TimeoutError("Fixture timeout")
            return BytesIO(b"invalid fixture response")
        if mode == "EXTRACT_FACTS":
            excluded = set(self.unknown_fields)
            if self.tag_quote is not None or self.conflict:
                excluded.add("tags_attached")
            facts = [fact for fact in data["candidate_facts"] if fact["field"] not in excluded]
            conflicts = []
            if self.conflict:
                conflicts = [{
                    "field": "tags_attached",
                    "quote_ids": [self.quote_id(data, text) for text in self.conflict],
                }]
            elif self.tag_quote is not None:
                facts.append({
                    "field": "tags_attached", "value": "YES",
                    "quote_id": self.quote_id(data, self.tag_quote),
                })
            addressed = {entry["field"] for entry in facts + conflicts}
            response = {
                "facts": facts,
                "unknown_fields": sorted(set(data["fields"]) - addressed),
                "conflicts": conflicts,
            }
        elif mode == "VERIFY_FACTS":
            response = {"supported_fields": self.supported_fields}
        elif mode == "SELECT_WORDING":
            response = {
                "client_phrase_id": next(iter(data["client_phrases"])),
                "question_ids": list(data["questions"]),
                "manager_finding_ids": list(data["manager_findings"]),
            }
        else:
            raise AssertionError(f"Unexpected mode: {mode}")
        return BytesIO(json.dumps({
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps(response)},
            }],
        }).encode())

    @staticmethod
    def quote_id(data, text):
        return next((key for key, quote in data["quotes"].items() if text in quote), "unknown-quote")


def fixture_model(transport):
    model = YandexAI(
        key="example-only",
        folder="fixture",
        model="fixture",
        base_url="https://ai.api.cloud.yandex.net/v1",
        temperature=0.3,
        max_tokens=6000,
        system_prompt=(ROOT / "system-prompt.md").read_text(encoding="utf-8"),
    )
    model.opener = transport
    return model


class ModelFactsTests(unittest.TestCase):
    def setUp(self):
        runtime = ROOT / "data" / "runtime"
        runtime.mkdir(exist_ok=True)
        directory = self.enterContext(TemporaryDirectory(prefix="model-facts-", dir=runtime))
        self.database = Path(directory) / "returns.sqlite3"
        self.transport = FixtureTransport()
        model = fixture_model(self.transport)
        self.app = create_app(self.database, model_factory=lambda: model)
        self.app.testing = True
        self.client = self.app.test_client()
        self.client.post("/api/session", json={"role": "manager"})
        self.replace_letter("Ярлыки на месте", PARAPHRASE)
        self.client.get(CASE)

    def replace_letter(self, old, new):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                UPDATE cases SET source_json = json_set(
                    source_json, '$.letter', replace(json_extract(source_json, '$.letter'), ?, ?)
                ) WHERE case_id = 'RC-6001'
            """, (old, new))

    def database_dump(self):
        with closing(sqlite3.connect(self.database)) as db:
            return list(db.iterdump())

    def analyze(self):
        response = self.client.post(CASE + "/analyze", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        return self.client.get(CASE).get_json()

    def confirm(self, card):
        return self.client.post(CASE + "/confirm", json={
            "version": card["case"]["version"], "outcome": "APPROVE",
        })

    def test_confirmed_paraphrase_supplies_fact_and_removes_question(self):
        baseline = CaseStore(self.database).analyze("RC-6001", actor=LOCAL_MANAGER)
        self.assertEqual(baseline["route"], "NEED_MORE_INFORMATION")
        previous = self.client.get(CASE).get_json()["analysis"]
        self.assertIn(QUESTIONS["tags_attached"], previous["client_draft"])

        card = self.analyze()
        analysis = card["analysis"]
        evidence = analysis["evidence"]
        tags = evidence["facts"]["tags_attached"]
        self.assertIs(tags["value"], True)
        self.assertEqual(tags["source"], "client")
        self.assertIn(PARAPHRASE, tags["quote"])
        self.assertIn(tags["quote"], card["case"]["letter"])
        self.assertEqual(evidence["model"]["facts"]["tags_attached"], tags)
        self.assertEqual(analysis["route"], "RECOMMEND_APPROVE")
        self.assertNotIn(QUESTIONS["tags_attached"], analysis["client_draft"])
        self.assertIsNone(card["decision"])
        self.assertEqual(self.transport.calls, ["EXTRACT_FACTS", "VERIFY_FACTS", "SELECT_WORDING"])

        approval = self.confirm(card)
        self.assertEqual(approval.status_code, 200, approval.get_json())
        self.assertEqual(approval.get_json()["outcome"], "APPROVE")

    def test_unrelated_quote_leaves_field_unknown(self):
        self.transport.tag_quote = "Добрый день"
        self.transport.supported_fields = []
        card = self.analyze()
        analysis = card["analysis"]
        self.assertEqual(analysis["route"], "NEED_MORE_INFORMATION")
        self.assertIn(QUESTIONS["tags_attached"], analysis["client_draft"])
        self.assertNotIn("tags_attached", analysis["evidence"]["facts"])
        self.assertIn("tags_attached", analysis["evidence"]["model"]["unverified_fields"])

    def test_quote_from_manager_reply_keeps_its_source(self):
        self.replace_letter(PARAPHRASE + ", ", "")
        baseline = CaseStore(self.database).analyze("RC-6001", actor=LOCAL_MANAGER)
        response = self.client.post(CASE + "/reply", json={
            "version": baseline["version"], "text": PARAPHRASE + ".",
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        card = self.analyze()
        tags = card["analysis"]["evidence"]["facts"]["tags_attached"]
        self.assertEqual(tags["source"], "manager")
        self.assertEqual(tags["quote"], PARAPHRASE + ".")

    def test_fabricated_quote_is_rejected_without_writes(self):
        self.transport.tag_quote = "Такой фразы в письме нет"
        before = self.database_dump()
        response = self.client.post(CASE + "/analyze", json={})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"error": "AI_INVALID_RESPONSE"})
        self.assertEqual(self.database_dump(), before)

    def test_unknown_fields_and_reported_conflicts_are_distinct(self):
        initial = CaseStore(self.database).analyze("RC-6001", actor=LOCAL_MANAGER)
        reply = self.client.post(CASE + "/reply", json={"version": initial["version"], "text": "Бирки срезала."})
        self.assertEqual(reply.status_code, 200, reply.get_json())
        self.transport.conflict = (PARAPHRASE, "Бирки срезала.")
        self.transport.unknown_fields = {"complete"}
        card = self.analyze()
        analysis = card["analysis"]
        evidence = analysis["evidence"]
        extraction = evidence["model"]
        self.assertEqual(extraction["unverified_fields"], ["complete"])
        [conflict] = extraction["conflicts"]
        self.assertEqual(conflict["field"], "tags_attached")
        self.assertIn(PARAPHRASE, conflict["quotes"][0])
        self.assertIn("Бирки срезала.", conflict["quotes"][1])
        self.assertNotIn("tags_attached", extraction["facts"])
        self.assertNotIn("tags_attached", evidence["facts"])
        self.assertEqual(evidence["conflicts"][0]["origins"], ["письмо клиента", "уточнение менеджера"])
        self.assertEqual(analysis["route"], "MANUAL_REVIEW")
        for text in (PARAPHRASE, "Бирки срезала.", "письмо клиента", "уточнение менеджера"):
            self.assertIn(text, analysis["manager_draft"])
            self.assertNotIn(text, analysis["client_draft"])
        self.assertIsNone(card["decision"])
        self.assertEqual(self.confirm(card).get_json(), {"error": "OUTCOME_NOT_ALLOWED"})

    def test_unknown_required_facts_cannot_be_filled_from_local_hints(self):
        self.replace_letter(PARAPHRASE, "Ярлыки на месте")
        local = CaseStore(self.database).analyze("RC-6001", actor=LOCAL_MANAGER)
        self.assertEqual(local["route"], "RECOMMEND_APPROVE")
        self.transport.tag_quote = None
        self.transport.unknown_fields = {"reason", "worn", "tags_attached", "complete"}
        card = self.analyze()
        analysis = card["analysis"]
        self.assertEqual(analysis["route"], "NEED_MORE_INFORMATION")
        self.assertEqual(card["case"]["status"], "AWAITING_INFORMATION")
        self.assertEqual(analysis["evidence"]["facts"], {})
        self.assertEqual(set(analysis["client_draft"].splitlines()),
                         {QUESTIONS[field] for field in self.transport.unknown_fields})
        self.assertIsNone(card["decision"])
        before = self.database_dump()
        response = self.confirm(card)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {"error": "INVALID_TRANSITION"})
        self.assertEqual(self.database_dump(), before)

    def test_client_only_sees_question_for_missing_fact(self):
        self.replace_letter(PARAPHRASE, "Ярлыки на месте")
        self.transport.tag_quote = None
        self.transport.unknown_fields = {"complete"}
        card = self.analyze()
        self.assertEqual(card["analysis"]["evidence"]["missing_fields"], ["complete"])
        self.assertEqual(card["analysis"]["client_draft"], QUESTIONS["complete"])
        self.assertIn(QUESTIONS["complete"], card["analysis"]["manager_draft"])

        response = self.client.post("/api/session", json={"role": "client", "case_id": "RC-6001"})
        self.assertEqual(response.status_code, 200)
        public = self.client.get(CASE).get_json()
        self.assertEqual(public["client_draft"], QUESTIONS["complete"])
        self.assertNotIn("analysis", public)

    def test_duplicate_requires_extracted_reason(self):
        case = "/api/cases/RC-6005"
        local = CaseStore(self.database).analyze("RC-6005", actor=LOCAL_MANAGER)
        self.assertEqual(local["route"], "DUPLICATE_OR_PROCESSED")
        self.transport.tag_quote = None
        self.transport.unknown_fields = {"reason"}
        self.client.get(case)
        response = self.client.post(case + "/analyze", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        card = self.client.get(case).get_json()
        self.assertEqual(card["analysis"]["route"], "NEED_MORE_INFORMATION")
        self.assertEqual(card["analysis"]["evidence"]["matching_history_record_ids"], [])
        self.assertIn(QUESTIONS["reason"], card["analysis"]["client_draft"])

    def test_damage_quote_also_confirms_no_installation_marks(self):
        case = "/api/cases/RC-6008"
        self.transport.tag_quote = None
        self.transport.unknown_fields = {"installed"}
        self.client.get(case)

        response = self.client.post(case + "/analyze", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        analysis = self.client.get(case).get_json()["analysis"]
        self.assertEqual(analysis["route"], "RECOMMEND_APPROVE")
        installed = analysis["evidence"]["facts"]["installed"]
        self.assertIs(installed["value"], False)
        self.assertEqual(installed["quote"], "следов установки нет")
        self.assertNotIn(QUESTIONS["installed"], analysis["client_draft"])

    def test_quote_only_about_scratches_leaves_installation_unknown(self):
        case = "/api/cases/RC-6008"
        self.transport.tag_quote = None
        self.transport.unknown_fields = {"installed"}
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                UPDATE cases SET source_json = json_set(
                    source_json, '$.letter',
                    replace(json_extract(source_json, '$.letter'), 'царапин и следов установки нет', 'царапин нет')
                ) WHERE case_id = 'RC-6008'
            """)
        self.client.get(case)
        response = self.client.post(case + "/analyze", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        analysis = self.client.get(case).get_json()["analysis"]
        self.assertEqual(analysis["route"], "NEED_MORE_INFORMATION")
        self.assertEqual(analysis["client_draft"], QUESTIONS["installed"])

    def test_changed_letter_invalidates_the_verification(self):
        card = self.analyze()
        self.replace_letter("Прошу оформить возврат.", "Уточнение поступит позже.")
        before = self.database_dump()
        response = self.confirm(card)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {"error": "STALE_ANALYSIS"})
        self.assertEqual(self.database_dump(), before)

    def test_legacy_model_analysis_requires_fresh_extraction(self):
        self.replace_letter(PARAPHRASE, "Ярлыки на месте")
        CaseStore(self.database).analyze("RC-6001", actor=LOCAL_MANAGER)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                UPDATE analyses SET evidence_json = json_set(evidence_json, '$.model', json(?))
                WHERE case_id = 'RC-6001'
            """, (json.dumps({"source": "yandex_ai_studio", "unverified_fields": ["tags_attached"]}),))
        card = self.client.get(CASE).get_json()
        self.assertEqual(card["analysis"]["route"], "RECOMMEND_APPROVE")
        before = self.database_dump()
        response = self.confirm(card)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {"error": "STALE_ANALYSIS"})
        self.assertEqual(self.database_dump(), before)


class ConfirmationTests(unittest.TestCase):
    endpoint = "/api/cases/RC-6016"

    def setUp(self):
        runtime = ROOT / "data" / "runtime"
        runtime.mkdir(exist_ok=True)
        directory = self.enterContext(TemporaryDirectory(prefix="confirmation-", dir=runtime))
        self.database = Path(directory) / "returns.sqlite3"
        self.transport = FixtureTransport()
        self.transport.tag_quote = None
        model = fixture_model(self.transport)
        self.app = create_app(self.database, model_factory=lambda: model)
        self.app.testing = True
        self.client = self.manager_client()

        response = self.client.post(self.endpoint + "/analyze", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.card = self.client.get(self.endpoint).get_json()
        self.version = self.card["case"]["version"]
        self.assertEqual(self.card["analysis"]["route"], "RECOMMEND_APPROVE")
        self.assertEqual(self.card["analysis"]["evidence"]["order_line_ids"], ["1", "2"])
        self.assertIsNone(self.card["decision"])

    def manager_client(self):
        client = self.app.test_client()
        self.assertEqual(client.post("/api/session", json={"role": "manager"}).status_code, 200)
        self.assertEqual(client.get(self.endpoint).status_code, 200)
        return client

    def database_dump(self):
        with closing(sqlite3.connect(self.database)) as db:
            return list(db.iterdump())

    def confirm(self, client, **extra):
        return client.post(self.endpoint + "/confirm", json={"version": self.version, "outcome": "APPROVE", **extra})

    def assert_rejected(self, call, status, code):
        before = self.database_dump()
        response = call()
        self.assertEqual((response.status_code, response.get_json()), (status, {"error": code}))
        self.assertEqual(self.database_dump(), before)

    def test_role_scope_and_client_projection(self):
        other_case = "/api/cases/RC-6001"
        self.assert_rejected(
            lambda: self.client.post(other_case + "/confirm", json={"version": self.version, "outcome": "APPROVE"}),
            403, "FORBIDDEN",
        )
        self.assertEqual(self.client.post(
            "/api/session", json={"role": "client", "case_id": "RC-6016"},
        ).status_code, 200)
        public = self.client.get(self.endpoint).get_json()
        self.assertEqual(set(public), {"case", "replies", "client_draft", "decision"})
        self.assertIsNone(public["client_draft"])
        self.assertIsNone(public["decision"])
        self.assertEqual(self.client.get(other_case).status_code, 403)
        self.assert_rejected(lambda: self.confirm(self.client), 403, "FORBIDDEN")
        self.assert_rejected(lambda: self.confirm(self.client, role="manager"), 403, "FORBIDDEN")

    def test_role_change_before_write_revokes_pending_confirmation(self):
        delayed_client = self.app.test_client()
        delayed_client.set_cookie("session", self.client.get_cookie("session").value)
        arrived = Event()
        proceed = Event()
        original_confirm = CaseStore.confirm

        def delayed_confirm(store, *args, **kwargs):
            arrived.set()
            if not proceed.wait(5):
                raise AssertionError("Confirmation was not released")
            return original_confirm(store, *args, **kwargs)

        before = self.database_dump()
        with patch.object(CaseStore, "confirm", delayed_confirm), ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(self.confirm, delayed_client)
            try:
                self.assertTrue(arrived.wait(5))
                self.assertEqual(self.client.post(
                    "/api/session", json={"role": "client", "case_id": "RC-6016"},
                ).status_code, 200)
            finally:
                proceed.set()
            response = request.result(timeout=5)
        self.assertEqual((response.status_code, response.get_json()), (403, {"error": "FORBIDDEN"}))
        self.assertEqual(self.database_dump(), before)

    def test_old_version_after_draft_edit_is_rejected(self):
        response = self.client.post(self.endpoint + "/drafts", json={
            "version": self.version, "client_draft": "Проверенный клиентский черновик.",
            "manager_draft": "Проверенная заметка менеджера.",
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertGreater(response.get_json()["version"], self.version)
        self.assert_rejected(lambda: self.confirm(self.client), 409, "STALE_VERSION")

    def test_policy_change_invalidates_analysis(self):
        new_policy = {**_policy_snapshot(), "policy_digest": "changed-policy-fixture"}
        with patch("storage._policy_snapshot", return_value=new_policy):
            self.assert_rejected(lambda: self.confirm(self.client), 409, "STALE_ANALYSIS")

    def test_existing_authorization_for_one_line_blocks_both(self):
        order = self.card["case"]["order_number"]
        record = {"record_id": "RH-TEST", "order_number": order, "status": "RETURN_AUTHORIZED",
                  "line_id": "2", "reason_code": "DID_NOT_FIT", "authorization_reference": "RA-TEST"}
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO return_history VALUES (?, ?, ?)", ("RH-TEST", order, json.dumps(record)))
        self.assert_rejected(lambda: self.confirm(self.client), 409, "STALE_ANALYSIS")

    def test_eight_concurrent_confirmations_write_one_decision(self):
        clients = [self.manager_client() for _ in range(8)]
        barrier = Barrier(len(clients), timeout=5)

        def approve(client):
            barrier.wait()
            response = self.confirm(client)
            return response.status_code, response.get_json()

        model_calls = list(self.transport.calls)
        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            responses = list(pool.map(approve, clients))
        status, decision = responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(responses, [(200, decision)] * len(clients))
        self.assertEqual(decision["authorization_reference"], f"RA-RC-6016-{self.version}")
        self.assertEqual(self.transport.calls, model_calls)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM decisions").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT line_id, authorized FROM decision_items ORDER BY line_id").fetchall(),
                             [("1", 1), ("2", 1)])
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM audit_events WHERE event='DECISION_CONFIRMED'").fetchone(), (1,),
            )
        before = self.database_dump()
        self.assertEqual(self.confirm(self.client).get_json(), decision)
        self.assertEqual(self.database_dump(), before)

    def test_audit_failure_rolls_back_confirmation_and_both_items(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TRIGGER reject_test_confirmation BEFORE INSERT ON audit_events
                WHEN NEW.event = 'DECISION_CONFIRMED' BEGIN
                    SELECT RAISE(ABORT, 'fixture audit failure');
                END
            """)
        self.assert_rejected(lambda: self.confirm(self.client), 500, "STORAGE_ERROR")

    def test_api_failures_preserve_previous_analysis_and_allow_review(self):
        for mode, failure, status, code in (
            ("EXTRACT_FACTS", "timeout", 504, "AI_TIMEOUT"),
            ("SELECT_WORDING", "invalid", 502, "AI_INVALID_RESPONSE"),
        ):
            with self.subTest(mode=mode):
                self.transport.failure_mode = mode
                self.transport.failure = failure
                self.assert_rejected(lambda: self.client.post(self.endpoint + "/analyze", json={}), status, code)
                self.assertEqual(self.client.get(self.endpoint).get_json(), self.card)
        calls = list(self.transport.calls)
        response = self.client.post(self.endpoint + "/review", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["status"], "AWAITING_MANUAL_REVIEW")
        self.assertEqual(self.transport.calls, calls)
        self.assertIsNone(self.client.get(self.endpoint).get_json()["decision"])


if __name__ == "__main__":
    unittest.main()
