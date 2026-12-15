import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from routing import CLIENT_INTRO, QUESTIONS, analyze_sources


ROOT = Path(__file__).resolve().parent
DEFAULT_DATABASE = ROOT / "data" / "runtime" / "returns.sqlite3"
POLICY_FILES = ("return-policy.md", "category-rules.md")
POLICY_VERSION = "2.4"
SCHEMA_VERSION = 1
CONFIRM_OUTCOMES = {
    "RECOMMEND_APPROVE": ("APPROVE", "DENY"),
    "RECOMMEND_DENY": ("DENY",),
    "DUPLICATE_OR_PROCESSED": ("LINK",),
    "MANUAL_REVIEW": ("DENY",),
}


class StorageError(Exception):
    """An error code suitable for the local command output."""


@dataclass(frozen=True)
class Actor:
    """The role and case scope selected by the local caller or server session."""

    role: str
    principal: str
    case_id: str | None = None

    def require_access(self, case_id):
        if not self.principal:
            raise StorageError("FORBIDDEN")
        if self.role == "manager" and self.case_id in (None, case_id):
            return
        if self.role == "client" and self.case_id == case_id and case_id is not None:
            return
        raise StorageError("FORBIDDEN")

    def require_manager(self, case_id=None):
        if self.role != "manager" or not self.principal or self.case_id not in (None, case_id):
            raise StorageError("FORBIDDEN")


LOCAL_MANAGER = Actor("manager", "demo-manager")


def _read_records(filename, collection, *required_fields):
    try:
        content = json.loads((ROOT / "data" / filename).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise StorageError(f"INVALID_SOURCE: {filename}") from None

    records = content.get(collection) if isinstance(content, dict) else None
    if not isinstance(records, list) or not records:
        raise StorageError(f"INVALID_SOURCE: {filename}")

    identifiers = set()
    for record in records:
        if not isinstance(record, dict) or not all(
            isinstance(record.get(field), str) and record[field].strip()
            for field in required_fields
        ):
            raise StorageError(f"INVALID_SOURCE: {filename}")
        identifier = record[required_fields[0]]
        if identifier in identifiers:
            raise StorageError(f"DUPLICATE_SOURCE_ID: {filename}")
        identifiers.add(identifier)
    return records


def _policies():
    try:
        return {
            filename: (ROOT / "policy" / filename).read_text(encoding="utf-8")
            for filename in POLICY_FILES
        }
    except (OSError, UnicodeError):
        raise StorageError("POLICY_UNAVAILABLE") from None


def _policy_snapshot():
    policies = _policies()
    if f"Версия {POLICY_VERSION} " not in policies["return-policy.md"]:
        raise StorageError("POLICY_UNSUPPORTED")
    digest = sha256(json.dumps(policies, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return {"policy_version": POLICY_VERSION, "policy_digest": digest}


def _letter_digest(sources):
    messages = [sources["case"]["letter"], sources["replies"]]
    return sha256(json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _prepare_schema(database):
    version = database.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    with database:
        database.execute("BEGIN IMMEDIATE")
        version = database.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version != 0:
            raise StorageError("DATABASE_SCHEMA_UNSUPPORTED")

        old_audit = database.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'audit_events' AND type = 'table'"
        ).fetchone()
        if old_audit:
            database.execute("ALTER TABLE audit_events RENAME TO audit_events_v0")

        sql = ""
        for line in (ROOT / "schema.sql").read_text(encoding="utf-8").splitlines(keepends=True):
            sql += line
            if sqlite3.complete_statement(sql):
                database.execute(sql)
                sql = ""
        if sql.strip():
            raise StorageError("DATABASE_SCHEMA_INVALID")
        if old_audit:
            database.execute(
                """
                INSERT INTO audit_events (event_id, event, case_id, version, from_status, to_status, created_at)
                SELECT event_id, event, case_id, version, from_status, to_status, created_at
                FROM audit_events_v0
                """
            )
            database.execute("DROP TABLE audit_events_v0")
        database.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _client_status(status):
    return status if status in {"OPEN", "AWAITING_INFORMATION", "DECIDED"} else "UNDER_REVIEW"


CLIENT_DECISIONS = {
    "APPROVE": "Менеджер подтвердил возврат.",
    "DENY": "Менеджер отклонил возврат.",
    "LINK": "Менеджер связал обращение с предыдущим решением по этому возврату.",
}


class CaseStore:
    def __init__(self, path=DEFAULT_DATABASE):
        self.path = Path(path).resolve()

    def _connect(self, *, create=False):
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        elif not self.path.is_file():
            raise StorageError("DATABASE_NOT_INITIALIZED")
        mode = "rwc" if create else "rw"
        database = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True)
        try:
            database.row_factory = sqlite3.Row
            database.execute("PRAGMA foreign_keys = ON")
            _prepare_schema(database)
        except BaseException:
            database.close()
            raise
        return database

    def import_sources(self, *, reset=False):
        orders = _read_records("orders.json", "orders", "order_number")
        history = _read_records("return-history.json", "history", "record_id", "order_number")
        cases = _read_records("open-cases.json", "cases", "case_id", "opened_at")
        for order in orders:
            items = order.get("items")
            if not isinstance(items, list) or not all(
                isinstance(item, dict) and isinstance(item.get("line_id"), str)
                for item in items
            ):
                raise StorageError("INVALID_SOURCE: orders.json")
        if any(
            case.get("status") != "OPEN"
            or not isinstance(case.get("order_number"), (str, type(None)))
            for case in cases
        ):
            raise StorageError("INVALID_SOURCE: open-cases.json")

        with closing(self._connect(create=True)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            if reset:
                database.execute("DELETE FROM cases")
                database.execute("DELETE FROM return_history")
                database.execute("DELETE FROM orders")

            changes_before_import = database.total_changes
            database.executemany(
                """
                INSERT INTO orders (order_number, source_json) VALUES (?, ?)
                ON CONFLICT (order_number) DO NOTHING
                """,
                [(order["order_number"], json.dumps(order, ensure_ascii=False)) for order in orders],
            )
            database.executemany(
                """
                INSERT INTO return_history (record_id, order_number, source_json) VALUES (?, ?, ?)
                ON CONFLICT (record_id) DO NOTHING
                """,
                [
                    (
                        record["record_id"],
                        record["order_number"],
                        json.dumps(record, ensure_ascii=False),
                    )
                    for record in history
                ],
            )
            database.executemany(
                """
                INSERT INTO cases (case_id, order_number, opened_at, source_json) VALUES (?, ?, ?, ?)
                ON CONFLICT (case_id) DO NOTHING
                """,
                [
                    (
                        case["case_id"],
                        case.get("order_number"),
                        case["opened_at"],
                        json.dumps(case, ensure_ascii=False),
                    )
                    for case in cases
                ],
            )
            if reset or database.total_changes > changes_before_import:
                database.execute(
                    "INSERT INTO audit_events (event) VALUES (?)", ("RESET" if reset else "IMPORT",)
                )
            return {
                "cases": database.execute("SELECT COUNT(*) FROM cases").fetchone()[0],
                "orders": database.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
                "history": database.execute("SELECT COUNT(*) FROM return_history").fetchone()[0],
            }

    def queue(self, *, actor=LOCAL_MANAGER):
        actor.require_access(actor.case_id)
        with closing(self._connect()) as database:
            rows = database.execute(
                """
                SELECT case_id, order_number, opened_at, status, version,
                       json_extract(source_json, '$.subject') AS subject
                FROM cases
                WHERE ? IS NULL OR case_id = ?
                ORDER BY opened_at, case_id
                """,
                (actor.case_id, actor.case_id),
            )
            queue = [dict(row) for row in rows]
        if actor.role == "client":
            for entry in queue:
                entry["status"] = _client_status(entry["status"])
        return queue

    def _case_sources(self, database, case_id):
        case_row = database.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
        if case_row is None:
            raise StorageError("CASE_NOT_FOUND")

        order_number = case_row["order_number"]
        order_row = database.execute(
            "SELECT source_json FROM orders WHERE order_number = ?", (order_number,)
        ).fetchone()
        history_rows = database.execute(
            "SELECT source_json FROM return_history WHERE order_number = ? ORDER BY record_id",
            (order_number,),
        )
        history = [json.loads(row["source_json"]) for row in history_rows]
        history.extend(
            dict(row) for row in database.execute(
                """
                SELECT d.case_id AS record_id, d.outcome AS status, d.authorization_reference,
                       i.reason_code, i.line_id, d.created_at AS closed_at
                FROM decisions AS d JOIN decision_items AS i USING (case_id)
                WHERE i.order_number = ? AND d.case_id <> ?
                ORDER BY d.case_id, i.line_id
                """,
                (order_number, case_id),
            )
        )
        return {
            "case": {
                **json.loads(case_row["source_json"]),
                "status": case_row["status"],
                "version": case_row["version"],
            },
            "order": json.loads(order_row["source_json"]) if order_row else None,
            "history": history,
            "replies": [
                dict(row) for row in database.execute(
                    "SELECT author_role, text, created_at FROM replies WHERE case_id = ? ORDER BY reply_id",
                    (case_id,),
                )
            ],
        }

    def case(self, case_id, *, actor=LOCAL_MANAGER):
        actor.require_access(case_id)
        with closing(self._connect()) as database, database:
            database.execute("BEGIN")
            result = self._case_sources(database, case_id)
            analysis = database.execute(
                "SELECT * FROM analyses WHERE case_id = ? AND version = ?",
                (case_id, result["case"]["version"]),
            ).fetchone()
            result["analysis"] = dict(analysis) if analysis else None
            if analysis:
                result["analysis"]["evidence"] = json.loads(result["analysis"].pop("evidence_json"))
            decision = database.execute("SELECT * FROM decisions WHERE case_id = ?", (case_id,)).fetchone()
            result["decision"] = dict(decision) if decision else None

        if actor.role == "client":
            case = result["case"]
            public_draft = None
            if analysis and case["status"] == "AWAITING_INFORMATION":
                evidence = result["analysis"]["evidence"]
                ordered_questions = evidence.get("model", {}).get("question_ids", evidence["missing_fields"])
                public_draft = "\n".join(
                    QUESTIONS[field] for field in ordered_questions
                )
            elif analysis and case["status"] == "AWAITING_MANUAL_REVIEW":
                public_draft = CLIENT_INTRO["MANUAL_REVIEW"]
            public_decision = None
            if decision:
                message = CLIENT_DECISIONS[decision["outcome"]]
                if decision["outcome"] == "DENY" and analysis and analysis["route"] == "RECOMMEND_DENY":
                    message = " ".join((message, *result["analysis"]["evidence"]["findings"]))
                public_decision = {
                    "outcome": decision["outcome"],
                    "authorization_reference": decision["authorization_reference"],
                    "message": message,
                }
            return {
                "case": {
                    "case_id": case_id, "subject": case["subject"], "letter": case["letter"],
                    "status": _client_status(case["status"]), "version": case["version"],
                },
                "replies": [reply for reply in result["replies"] if reply["author_role"] == "client"],
                "client_draft": public_draft,
                "decision": public_decision,
            }
        result["confirmation_options"] = [
            {"outcome": outcome, "requires_note": outcome == "DENY" and analysis["route"] != "RECOMMEND_DENY"}
            for outcome in (
                CONFIRM_OUTCOMES.get(analysis["route"], ())
                if analysis and result["case"]["status"] != "DECIDED" else ()
            )
        ]
        result["policies"] = _policies()
        return result

    def _next_version(self, database, case):
        previous = database.execute(
            "SELECT MAX(version) FROM audit_events WHERE case_id = ?", (case["case_id"],)
        ).fetchone()[0]
        return max(case["version"], previous or 0) + 1

    def _save_analysis(self, database, sources, policy, *, force_manual=False, analysis=None):
        case = sources["case"]
        case_id = case["case_id"]
        if case["status"] == "DECIDED":
            return {
                "case_id": case_id, "status": case["status"], "version": case["version"],
                "decision": dict(database.execute("SELECT * FROM decisions WHERE case_id = ?", (case_id,)).fetchone()),
            }
        if analysis is None:
            analysis = analyze_sources(sources, **policy, force_manual=force_manual)
        existing = database.execute(
            "SELECT route, evidence_json FROM analyses WHERE case_id = ? AND version = ?",
            (case_id, case["version"]),
        ).fetchone()
        if (
            existing and existing["route"] == analysis.route
            and json.loads(existing["evidence_json"]) == analysis.evidence
        ):
            return {
                "case_id": case_id, "status": case["status"], "version": case["version"],
                "route": analysis.route,
            }

        version = self._next_version(database, case)
        database.execute(
            """
            INSERT INTO analyses (case_id, version, route, evidence_json, client_draft, manager_draft)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                case_id, version, analysis.route, json.dumps(analysis.evidence, ensure_ascii=False),
                analysis.client_draft, analysis.manager_draft,
            ),
        )
        database.execute(
            "UPDATE cases SET status = ?, version = ? WHERE case_id = ?",
            (analysis.status, version, case_id),
        )
        event = "MANUAL_REVIEW_STARTED" if force_manual else "ANALYSIS_SAVED"
        self._audit_transition(database, event, case, version, analysis.status)
        return {"case_id": case_id, "status": analysis.status, "version": version, "route": analysis.route}

    def _audit_transition(self, database, event, case, version, status):
        database.execute(
            """
            INSERT INTO audit_events (event, case_id, version, from_status, to_status)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event, case["case_id"], version, case["status"], status),
        )

    def analyze(self, case_id, *, actor, force_manual=False):
        actor.require_manager(case_id)
        policy = _policy_snapshot()
        with closing(self._connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            sources = self._case_sources(database, case_id)
            return self._save_analysis(database, sources, policy, force_manual=force_manual)

    def analyze_with_model(self, case_id, *, actor, model_factory, check_role=None):
        actor.require_manager(case_id)
        policy = _policy_snapshot()
        with closing(self._connect()) as database, database:
            database.execute("BEGIN")
            sources = self._case_sources(database, case_id)
            if sources["case"]["status"] == "DECIDED":
                return self._save_analysis(database, sources, policy)

        model = model_factory()
        extraction = model.extract_facts(sources)
        extraction["source_digest"] = _letter_digest(sources)
        server_analysis = analyze_sources(sources, **policy, extraction=extraction)
        analysis = model.draft(server_analysis, extraction)
        if analysis.route != server_analysis.route or {
            key: value for key, value in analysis.evidence.items() if key != "model"
        } != server_analysis.evidence:
            raise StorageError("MODEL_POLICY_MISMATCH")
        with closing(self._connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            if check_role is not None:
                check_role()
            current = self._case_sources(database, case_id)
            if current != sources or _policy_snapshot() != policy:
                raise StorageError("STALE_ANALYSIS")
            return self._save_analysis(database, current, policy, analysis=analysis)

    def start_manual_review(self, case_id, *, actor=LOCAL_MANAGER):
        result = self.analyze(case_id, actor=actor, force_manual=True)
        return {key: result[key] for key in ("case_id", "status", "version")}

    def save_drafts(self, case_id, version, client_draft, manager_draft, *, actor):
        actor.require_manager(case_id)
        if not all(isinstance(draft, str) and draft.strip() for draft in (client_draft, manager_draft)):
            raise StorageError("EMPTY_DRAFT")
        with closing(self._connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            case = self._case_sources(database, case_id)["case"]
            if type(version) is not int or version != case["version"]:
                raise StorageError("STALE_VERSION")
            if case["status"] in {"OPEN", "DECIDED"}:
                raise StorageError("INVALID_TRANSITION")
            original = database.execute(
                "SELECT * FROM analyses WHERE case_id = ? AND version = ?", (case_id, version)
            ).fetchone()
            if not original:
                raise StorageError("ANALYSIS_REQUIRED")
            drafts = (client_draft.strip(), manager_draft.strip())
            if drafts != (original["client_draft"], original["manager_draft"]):
                version = self._next_version(database, case)
                database.execute(
                    """
                    INSERT INTO analyses (case_id, version, route, evidence_json, client_draft, manager_draft)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (case_id, version, original["route"], original["evidence_json"], *drafts),
                )
                database.execute("UPDATE cases SET version = ? WHERE case_id = ?", (version, case_id))
                self._audit_transition(database, "ANALYSIS_SAVED", case, version, case["status"])
            return {"case_id": case_id, "status": case["status"], "version": version}

    def add_reply(self, case_id, version, text, *, actor):
        actor.require_access(case_id)
        if not isinstance(text, str) or not text.strip():
            raise StorageError("EMPTY_REPLY")
        with closing(self._connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            case = self._case_sources(database, case_id)["case"]
            if type(version) is not int or version != case["version"]:
                raise StorageError("STALE_VERSION")
            manual_facts = actor.role == "manager" and case["status"] == "AWAITING_MANUAL_REVIEW"
            if case["status"] != "AWAITING_INFORMATION" and not manual_facts:
                raise StorageError("INVALID_TRANSITION")
            next_version = self._next_version(database, case)
            database.execute(
                "INSERT INTO replies (case_id, author_role, text) VALUES (?, ?, ?)",
                (case_id, actor.role, text.strip()),
            )
            database.execute(
                "UPDATE cases SET status = 'OPEN', version = ? WHERE case_id = ?", (next_version, case_id)
            )
            self._audit_transition(database, "REPLY_ADDED", case, next_version, "OPEN")
            return {"case_id": case_id, "status": "OPEN", "version": next_version}

    def confirm(self, case_id, version, outcome, *, actor, note=None, check_role=None):
        actor.require_manager(case_id)
        if type(version) is not int or version < 1:
            raise StorageError("STALE_VERSION")
        if outcome not in ("APPROVE", "DENY", "LINK"):
            raise StorageError("INVALID_OUTCOME")
        if note is not None and not isinstance(note, str):
            raise StorageError("INVALID_NOTE")
        note = note.strip() if note else None

        with closing(self._connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            sources = self._case_sources(database, case_id)
            case = sources["case"]
            if version != case["version"]:
                raise StorageError("STALE_VERSION")
            if case["status"] == "DECIDED":
                decision = database.execute("SELECT * FROM decisions WHERE case_id = ?", (case_id,)).fetchone()
                if decision and decision["outcome"] == outcome:
                    if check_role is not None:
                        check_role()
                    return dict(decision)
                raise StorageError("INVALID_TRANSITION")
            if case["status"] not in ("AWAITING_MANAGER", "AWAITING_MANUAL_REVIEW"):
                raise StorageError("INVALID_TRANSITION")

            stored = database.execute(
                "SELECT route, evidence_json FROM analyses WHERE case_id = ? AND version = ?", (case_id, version)
            ).fetchone()
            if not stored:
                raise StorageError("ANALYSIS_REQUIRED")
            evidence = json.loads(stored["evidence_json"])
            extraction = evidence.pop("model", None)
            if extraction is not None and (
                "facts" not in extraction or extraction.get("source_digest") != _letter_digest(sources)
            ):
                raise StorageError("STALE_ANALYSIS")
            current = analyze_sources(
                sources, **_policy_snapshot(), force_manual=evidence.get("force_manual", False),
                extraction=extraction,
            )
            if (
                current.route != stored["route"] or current.evidence != evidence
                or current.status != case["status"]
            ):
                raise StorageError("STALE_ANALYSIS")
            if outcome not in CONFIRM_OUTCOMES.get(current.route, ()):
                raise StorageError("OUTCOME_NOT_ALLOWED")
            if outcome == "DENY" and current.route != "RECOMMEND_DENY" and not note:
                raise StorageError("MANAGER_NOTE_REQUIRED")

            if check_role is not None:
                check_role()
            reference = f"RA-{case_id}-{version}" if outcome == "APPROVE" else None
            database.execute(
                """
                INSERT INTO decisions (
                    case_id, analysis_version, outcome, manager_id, note, authorization_reference, policy_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (case_id, version, outcome, actor.principal, note, reference, evidence["policy_version"]),
            )
            if outcome != "LINK" and evidence["order_number"] and evidence["reason_code"]:
                database.executemany(
                    """
                    INSERT INTO decision_items (case_id, order_number, line_id, reason_code, authorized)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (case_id, evidence["order_number"], line_id, evidence["reason_code"], int(outcome == "APPROVE"))
                        for line_id in evidence["order_line_ids"]
                    ],
                )
            database.execute("UPDATE cases SET status = 'DECIDED' WHERE case_id = ?", (case_id,))
            self._audit_transition(database, "DECISION_CONFIRMED", case, version, "DECIDED")
            return dict(
                database.execute("SELECT * FROM decisions WHERE case_id = ?", (case_id,)).fetchone()
            )

    def audit_events(self, *, actor=LOCAL_MANAGER):
        actor.require_manager()
        with closing(self._connect()) as database:
            return [dict(row) for row in database.execute("SELECT * FROM audit_events ORDER BY event_id")]
