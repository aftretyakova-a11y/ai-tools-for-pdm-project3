import argparse
import json
import secrets
import sqlite3
import sys
from pathlib import Path

from flask import Flask, render_template, request, session

from storage import DEFAULT_DATABASE, LOCAL_MANAGER, Actor, CaseStore, StorageError
from yandex_ai import ModelError, YandexAI


API_ERRORS = {
    "FORBIDDEN": 403,
    "CASE_NOT_FOUND": 404,
    "INVALID_PAYLOAD": 400,
    "EMPTY_DRAFT": 400,
    "EMPTY_REPLY": 400,
    "INVALID_OUTCOME": 400,
    "INVALID_NOTE": 400,
    "MANAGER_NOTE_REQUIRED": 400,
    "STALE_VERSION": 409,
    "STALE_ANALYSIS": 409,
    "INVALID_TRANSITION": 409,
    "OUTCOME_NOT_ALLOWED": 409,
    "ANALYSIS_REQUIRED": 409,
    "MODEL_POLICY_MISMATCH": 502,
}
MODEL_ERRORS = {
    "AI_CONFIG_MISSING": 503,
    "AI_CONFIG_INVALID": 503,
    "AI_AUTH_FAILED": 502,
    "AI_REQUEST_REJECTED": 502,
    "AI_RATE_LIMIT": 503,
    "AI_UNAVAILABLE": 503,
    "AI_TIMEOUT": 504,
    "AI_INVALID_RESPONSE": 502,
}


def create_app(database_path=DEFAULT_DATABASE, *, model_factory=YandexAI.from_environment):
    app = Flask(__name__, static_folder=None)
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_SAMESITE="Strict",
        TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"],
    )
    app.json.ensure_ascii = False
    store = CaseStore(database_path)
    store.import_sources()
    role_sessions = {}

    def role_context():
        return role_sessions.get(session.get("browser_session"), {})

    def active_actor(*, focused=False):
        context = role_context()
        role = context.get("role")
        if role == "manager":
            case_id = (context.get("case_id") or "") if focused else None
            return Actor("manager", LOCAL_MANAGER.principal, case_id)
        if role == "client":
            return Actor("client", "demo-client", context.get("case_id"))
        raise StorageError("FORBIDDEN")

    def require_current_manager(context, case_id):
        if role_context() is not context:
            raise StorageError("FORBIDDEN")
        active_actor(focused=True).require_manager(case_id)

    def payload(*required, optional=()):
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data).difference((*required, *optional)) or not all(
            key in data for key in required
        ):
            raise StorageError("INVALID_PAYLOAD")
        return data

    @app.after_request
    def prevent_cached_role_data(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.errorhandler(StorageError)
    def storage_error(error):
        code = str(error).partition(":")[0]
        return {"error": code}, API_ERRORS.get(code, 500)

    @app.errorhandler(ModelError)
    def model_error(error):
        code = str(error)
        app.logger.warning("Yandex AI Studio: %s", code)
        return {"error": code}, MODEL_ERRORS.get(code, 502)

    @app.errorhandler(sqlite3.Error)
    @app.errorhandler(OSError)
    def unavailable_storage(_error):
        return {"error": "STORAGE_ERROR"}, 500

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/session")
    def current_session():
        context = role_context()
        return {"role": context.get("role"), "case_id": context.get("case_id")}

    @app.post("/api/session")
    def choose_role():
        data = payload("role", optional=("case_id",))
        case_id = role_context().get("case_id")
        if data["role"] == "client":
            actor = active_actor()
            candidate = data.get("case_id")
            if actor.role != "manager" or not isinstance(candidate, str) or case_id != candidate:
                raise StorageError("FORBIDDEN")
        elif data["role"] != "manager" or "case_id" in data:
            raise StorageError("INVALID_PAYLOAD")
        if "browser_session" not in session:
            session["browser_session"] = secrets.token_urlsafe(24)
        role_sessions[session["browser_session"]] = {"role": data["role"], "case_id": case_id}
        return current_session()

    @app.get("/api/cases")
    def queue():
        return store.queue(actor=active_actor())

    @app.get("/api/cases/<case_id>")
    def card(case_id):
        context = role_context()
        actor = active_actor()
        result = store.case(case_id, actor=actor)
        if role_context() is not context:
            raise StorageError("FORBIDDEN")
        if actor.role == "manager":
            context["case_id"] = case_id
        return result

    @app.post("/api/cases/<case_id>/analyze")
    def analyze(case_id):
        context = role_context()
        actor = active_actor(focused=True)
        actor.require_manager(case_id)
        payload()

        return store.analyze_with_model(
            case_id, actor=actor, model_factory=model_factory,
            check_role=lambda: require_current_manager(context, case_id),
        )

    @app.post("/api/cases/<case_id>/review")
    def review(case_id):
        actor = active_actor(focused=True)
        actor.require_manager(case_id)
        payload()
        return store.start_manual_review(case_id, actor=actor)

    @app.post("/api/cases/<case_id>/reply")
    def reply(case_id):
        actor = active_actor(focused=True)
        actor.require_access(case_id)
        data = payload("version", "text")
        return store.add_reply(case_id, data["version"], data["text"], actor=actor)

    @app.post("/api/cases/<case_id>/drafts")
    def drafts(case_id):
        actor = active_actor(focused=True)
        actor.require_manager(case_id)
        data = payload("version", "client_draft", "manager_draft")
        return store.save_drafts(
            case_id, data["version"], data["client_draft"], data["manager_draft"], actor=actor,
        )

    @app.post("/api/cases/<case_id>/confirm")
    def confirm(case_id):
        context = role_context()
        actor = active_actor(focused=True)
        actor.require_manager(case_id)
        data = payload("version", "outcome", optional=("note",))
        return store.confirm(
            case_id, data["version"], data["outcome"], actor=actor, note=data.get("note"),
            check_role=lambda: require_current_manager(context, case_id),
        )

    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description="Локальный серверный контур «Клевер Маркет».")
    parser.add_argument("--db", type=Path, default=DEFAULT_DATABASE, help="Путь к SQLite-базе.")
    parser.add_argument("--role", choices=("manager", "client"), default="manager", help="Роль.")
    parser.add_argument("--case-scope", help="Дело клиента.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("import", help="Импортировать стартовые записи.")
    commands.add_parser("reset", help="Заново загрузить стартовые записи и очистить рабочие разборы.")
    commands.add_parser("queue", help="Показать очередь и текущие статусы.")
    commands.add_parser("events", help="Показать служебный журнал.")
    commands.add_parser("show", help="Показать дело и его источники.").add_argument("case_id")
    commands.add_parser("review", help="Взять дело на ручную проверку.").add_argument("case_id")
    analyze = commands.add_parser("analyze", help="Сохранить серверный разбор.")
    analyze.add_argument("case_id")
    analyze.add_argument("--with-model", action="store_true", help="Подключить Yandex AI Studio.")
    reply = commands.add_parser("reply", help="Добавить ответ на уточнение.")
    reply.add_argument("case_id")
    reply.add_argument("version", type=int)
    reply.add_argument("text")
    confirm = commands.add_parser("confirm", help="Явно подтвердить допустимый итог в роли менеджера.")
    confirm.add_argument("case_id")
    confirm.add_argument("version", type=int)
    confirm.add_argument("outcome", choices=("APPROVE", "DENY", "LINK"))
    confirm.add_argument("--note", help="Основание менеджера при изменении итога или ручной проверке.")
    serve = commands.add_parser("serve", help="Запустить локальный Flask API и интерфейс.")
    serve.add_argument("--port", type=int, default=5055)
    arguments = parser.parse_args(argv)
    if arguments.command == "serve" and not 1 <= arguments.port <= 65535:
        parser.error("Номер порта должен быть от 1 до 65535.")
    store = CaseStore(arguments.db)
    actor = (
        LOCAL_MANAGER if arguments.role == "manager"
        else Actor("client", "demo-client", arguments.case_scope)
    )

    try:
        match arguments.command:
            case "import" | "reset":
                actor.require_manager()
                result = store.import_sources(reset=arguments.command == "reset")
            case "queue":
                result = store.queue(actor=actor)
            case "show":
                result = store.case(arguments.case_id, actor=actor)
            case "review":
                result = store.start_manual_review(arguments.case_id, actor=actor)
            case "events":
                result = store.audit_events(actor=actor)
            case "analyze":
                if arguments.with_model:
                    result = store.analyze_with_model(
                        arguments.case_id, actor=actor, model_factory=YandexAI.from_environment,
                    )
                else:
                    result = store.analyze(arguments.case_id, actor=actor)
            case "reply":
                result = store.add_reply(arguments.case_id, arguments.version, arguments.text, actor=actor)
            case "confirm":
                result = store.confirm(
                    arguments.case_id, arguments.version, arguments.outcome, actor=actor, note=arguments.note
                )
            case "serve":
                create_app(arguments.db).run(host="127.0.0.1", port=arguments.port, load_dotenv=False)
                return 0
    except (StorageError, ModelError) as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("STORAGE_ERROR", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
