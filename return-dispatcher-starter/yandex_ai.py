import json
import os
import re
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dotenv import load_dotenv

from routing import CLIENT_INTRO, QUESTIONS, REASONS, REQUIRED_BY_CATEGORY, extract_local_facts, render_analysis


ROOT = Path(__file__).resolve().parent
API_HOST = "ai.api.cloud.yandex.net"
MAX_RESPONSE_BYTES = 256 * 1024
REQUEST_TIMEOUT = 30

CLIENT_ALTERNATIVES = {
    "RECOMMEND_APPROVE": "Сведения позволяют рекомендовать возврат. Решение проверит менеджер.",
    "RECOMMEND_DENY": "По описанным обстоятельствам рекомендуем отклонить возврат.",
    "MANUAL_REVIEW": "Обращение требует проверки менеджером.",
    "DUPLICATE_OR_PROCESSED": "По этому основанию есть прежнее решение. Менеджер проверит его.",
}


class ModelError(Exception):
    """A stable error code without provider response content or credentials."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ModelError("AI_INVALID_RESPONSE")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ModelError("AI_INVALID_RESPONSE")


def _load_json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
    except (UnicodeError, ValueError, TypeError):
        raise ModelError("AI_INVALID_RESPONSE") from None


def _object(properties):
    return {
        "type": "object", "properties": properties,
        "required": list(properties), "additionalProperties": False,
    }


def _enum(values):
    return {"type": "string", "enum": list(values)} if values else {"type": "string"}


def _array(items):
    return {"type": "array", "items": items}


def _exact_keys(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ModelError("AI_INVALID_RESPONSE")


def _permutation(value, allowed):
    if (
        not isinstance(value, list) or not all(isinstance(item, str) for item in value)
        or len(value) != len(allowed) or set(value) != set(allowed)
    ):
        raise ModelError("AI_INVALID_RESPONSE")
    return value


def _redact(text, names):
    for name in names:
        if isinstance(name, str) and name.strip():
            text = re.sub(re.escape(name.strip()), "[имя скрыто]", text, flags=re.IGNORECASE)
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-zА-Яа-я]{2,}", "[адрес скрыт]", text)
    text = re.sub(r"(?<!\w)(?:\+?7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)", "[телефон скрыт]", text)
    text = re.sub(r"\bSC-\d+\b", "[номер заказа скрыт]", text, flags=re.IGNORECASE)
    return text


def _quote_catalog(texts, candidate_quotes):
    fragments = dict.fromkeys(candidate_quotes)
    for text in texts:
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
            if fragment := sentence.strip():
                fragments.setdefault(fragment, None)
    return {f"q{index}": quote for index, quote in enumerate(fragments, 1)}


class YandexAI:
    def __init__(self, *, key, folder, model, base_url, temperature, max_tokens, system_prompt):
        try:
            url = urlsplit(base_url)
            valid_url = (
                url.scheme == "https" and url.netloc == API_HOST
                and url.path.rstrip("/") in {"/v1", "/v1/chat/completions"}
                and not (url.query or url.fragment)
            )
        except ValueError:
            valid_url = False
        if (
            not valid_url or not key or not folder or not model
            or not 0 <= temperature <= 2 or max_tokens < 1 or not system_prompt.strip()
            or not all(value.isascii() and all(32 < ord(char) < 127 for char in value) for value in (key, folder))
        ):
            raise ModelError("AI_CONFIG_INVALID")
        model_uri = model if model.startswith("gpt://") else f"gpt://{folder}/{model}"
        if not model_uri.startswith(f"gpt://{folder}/"):
            raise ModelError("AI_CONFIG_INVALID")

        self._key = key
        self.folder = folder
        self.model = model_uri
        self.url = base_url.rstrip("/")
        if not self.url.endswith("/chat/completions"):
            self.url += "/chat/completions"
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.system_prompt = system_prompt
        self.opener = build_opener(NoRedirect())

    @classmethod
    def from_environment(cls):
        load_dotenv(ROOT / ".env", override=False, interpolate=False)
        names = (
            "YANDEX_AI_STUDIO_API_KEY", "YANDEX_FOLDER_ID", "YANDEX_MODEL_URI",
            "YANDEX_BASE_URL", "YANDEX_TEMPERATURE", "YANDEX_MAX_TOKENS",
        )
        values = {name: os.environ.get(name, "").strip() for name in names}
        if any(not value for value in values.values()):
            raise ModelError("AI_CONFIG_MISSING")
        try:
            temperature = float(values["YANDEX_TEMPERATURE"])
            max_tokens = int(values["YANDEX_MAX_TOKENS"])
        except ValueError:
            raise ModelError("AI_CONFIG_INVALID") from None
        return cls(
            key=values["YANDEX_AI_STUDIO_API_KEY"], folder=values["YANDEX_FOLDER_ID"],
            model=values["YANDEX_MODEL_URI"], base_url=values["YANDEX_BASE_URL"],
            temperature=temperature, max_tokens=max_tokens,
            system_prompt=(ROOT / "system-prompt.md").read_text(encoding="utf-8"),
        )

    def _structured(self, mode, data, schema):
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": json.dumps({"mode": mode, **data}, ensure_ascii=False)},
        ]
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
            "response_format": {"type": "json_schema", "json_schema": {"name": mode, "schema": schema}},
        }
        request = Request(
            self.url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": "Api-Key " + self._key,
                "OpenAI-Project": self.folder,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=REQUEST_TIMEOUT) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            status = error.code
            error.close()
            if status in {401, 403}:
                raise ModelError("AI_AUTH_FAILED") from None
            if status == 429:
                raise ModelError("AI_RATE_LIMIT") from None
            if status < 500:
                raise ModelError("AI_REQUEST_REJECTED") from None
            raise ModelError("AI_UNAVAILABLE") from None
        except TimeoutError:
            raise ModelError("AI_TIMEOUT") from None
        except (URLError, OSError, HTTPException):
            raise ModelError("AI_UNAVAILABLE") from None

        if len(raw) > MAX_RESPONSE_BYTES:
            raise ModelError("AI_INVALID_RESPONSE")
        response = _load_json(raw)
        try:
            choices = response["choices"]
            if not isinstance(choices, list) or len(choices) != 1 or choices[0]["finish_reason"] != "stop":
                raise ModelError("AI_INVALID_RESPONSE")
            message = choices[0]["message"]
            if (
                message.get("role") != "assistant" or message.get("refusal")
                or message.get("tool_calls") or message.get("function_call")
            ):
                raise ModelError("AI_INVALID_RESPONSE")
            return _load_json(message["content"])
        except (AttributeError, IndexError, KeyError, TypeError):
            raise ModelError("AI_INVALID_RESPONSE") from None

    def extract_facts(self, sources):
        local_facts, local_conflicts = extract_local_facts(sources)
        order = sources["order"] or {}
        case = sources["case"]
        names = [case.get("sender_name"), order.get("customer_name")]
        originals = [("client", case["letter"])]
        originals.extend((reply["author_role"], reply["text"]) for reply in sources["replies"])
        texts = [_redact(original, names) for _, original in originals]
        categories = sorted({item["category"] for item in order.get("items", [])})
        fields = {"reason", *local_facts}
        fields.update(conflict["field"] for conflict in local_conflicts)
        for category in categories:
            fields.update(REQUIRED_BY_CATEGORY.get(category, ()))
        fields = sorted(fields)
        reason_values = list(REASONS)
        value_schema = _enum(["YES", "NO", *reason_values])
        candidates = {
            field: info for field, info in local_facts.items()
            if any(info["quote"] in text for text in texts)
        }
        catalog = _quote_catalog(texts, (info["quote"] for info in candidates.values()))
        quote_sources = {}
        for identifier, quote in catalog.items():
            for (source, original), text in zip(originals, texts, strict=True):
                if quote in text and quote in original:
                    quote_sources[identifier] = source
                    break
        quotes = {identifier: catalog[identifier] for identifier in quote_sources}
        quote_ids = {quote: identifier for identifier, quote in quotes.items()}
        hints = []
        for field, info in candidates.items():
            if info["quote"] not in quote_ids:
                continue
            value = info["value"]
            if isinstance(value, bool):
                value = "YES" if value else "NO"
            hints.append({"field": field, "value": value, "quote_id": quote_ids[info["quote"]]})
        quote_schema = _enum(quotes)
        fact = _object({"field": _enum(fields), "value": value_schema, "quote_id": quote_schema})
        conflict = _object({"field": _enum(fields), "quote_ids": _array(quote_schema)})
        schema = _object({"facts": _array(fact), "unknown_fields": _array(_enum(fields)), "conflicts": _array(conflict)})
        instructions = (
            "Извлеки сведения из письма. candidate_facts — подсказки, используй и другие цитаты из quotes. "
            "Для каждого факта и противоречия верни идентификаторы соответствующих цитат. "
            "Для причины выбери код из reason_codes, для прочих полей используй YES или NO. "
            "Каждое поле упоминай один раз, неизвестные указывай в unknown_fields."
        )
        response = self._structured("EXTRACT_FACTS", {
            "case_data": {"letter": texts[0], "replies": texts[1:], "categories": categories},
            "fields": {field: QUESTIONS.get(field, "Укажите код причины возврата.") for field in fields},
            "reason_codes": reason_values,
            "candidate_facts": hints,
            "quotes": quotes,
            "instructions": instructions,
        }, schema)
        _exact_keys(response, ("facts", "unknown_fields", "conflicts"))
        if not all(isinstance(response[key], list) for key in response):
            raise ModelError("AI_INVALID_RESPONSE")
        verified = {}
        to_verify = {}
        unknown = set()
        conflicts = []
        seen = set()

        def claim(field):
            if not isinstance(field, str) or field not in fields or field in seen:
                raise ModelError("AI_INVALID_RESPONSE")
            seen.add(field)

        def exact_quote(identifier):
            if not isinstance(identifier, str) or identifier not in quotes:
                raise ModelError("AI_INVALID_RESPONSE")
            return quotes[identifier]

        for item in response["facts"]:
            _exact_keys(item, ("field", "value", "quote_id"))
            field, value = item["field"], item["value"]
            claim(field)
            allowed = reason_values if field == "reason" else ("YES", "NO")
            if value not in allowed:
                raise ModelError("AI_INVALID_RESPONSE")
            identifier = item["quote_id"]
            quote = exact_quote(identifier)
            interpreted = value if field == "reason" else value == "YES"
            candidate = {"value": interpreted, "quote": quote, "source": quote_sources[identifier]}
            local = local_facts.get(field)
            if local and local["value"] == interpreted and local["quote"] == quote:
                verified[field] = candidate
            else:
                to_verify[field] = candidate
        for field in response["unknown_fields"]:
            claim(field)
            unknown.add(field)
        for item in response["conflicts"]:
            _exact_keys(item, ("field", "quote_ids"))
            claim(item["field"])
            identifiers = item["quote_ids"]
            if not isinstance(identifiers, list) or len(identifiers) != 2:
                raise ModelError("AI_INVALID_RESPONSE")
            pair = [exact_quote(identifier) for identifier in identifiers]
            if pair[0] == pair[1]:
                raise ModelError("AI_INVALID_RESPONSE")
            conflicts.append({"field": item["field"], "quotes": pair})

        if to_verify:
            supported = self._verify_facts(to_verify, texts)
            for field, candidate in to_verify.items():
                local = local_facts.get(field)
                if field not in supported:
                    unknown.add(field)
                elif local and local["value"] != candidate["value"]:
                    if local["quote"] == candidate["quote"]:
                        unknown.add(field)
                    else:
                        conflicts.append({"field": field, "quotes": [local["quote"], candidate["quote"]]})
                else:
                    verified[field] = candidate

        missing = unknown.union(set(fields).difference(seen))
        installed = local_facts.get("installed")
        damaged = verified.get("damaged")
        if (
            categories == ["HOME_GOODS"] and "installed" in missing and "installed" not in to_verify
            and installed and installed["value"] is False
            and damaged and damaged["value"] is False
            and installed["source"] == damaged["source"] and installed["quote"] in damaged["quote"]
        ):
            # The accepted damage quote can also state explicitly that there are no installation marks.
            verified["installed"] = installed
            missing.remove("installed")

        return {
            "facts": verified,
            "unverified_fields": sorted(missing),
            "conflicts": conflicts,
        }

    def _verify_facts(self, candidates, texts):
        claims = [
            {"field": field, "question": QUESTIONS.get(field, "Укажите код причины возврата."),
             "value": fact["value"], "quote": fact["quote"]}
            for field, fact in candidates.items()
        ]
        result = self._structured(
            "VERIFY_FACTS",
            {"claims": claims, "letter": texts[0], "replies": texts[1:]},
            _object({"supported_fields": _array(_enum(candidates))}),
        )
        _exact_keys(result, ("supported_fields",))
        supported = result["supported_fields"]
        if (
            not isinstance(supported, list)
            or any(not isinstance(field, str) or field not in candidates for field in supported)
            or len(set(supported)) != len(supported)
        ):
            raise ModelError("AI_INVALID_RESPONSE")
        return set(supported)

    def draft(self, analysis, extraction):
        evidence = analysis.evidence
        client_phrases = (
            {"questions_only": ""}
            if analysis.route == "NEED_MORE_INFORMATION"
            else {"standard": CLIENT_INTRO[analysis.route], "alternative": CLIENT_ALTERNATIVES[analysis.route]}
        )
        questions = {field: QUESTIONS[field] for field in evidence["missing_fields"]}
        findings = {f"fact_{number}": value for number, value in enumerate(evidence["findings"], 1)}
        schema = _object({
            "client_phrase_id": _enum(client_phrases),
            "question_ids": _array(_enum(questions)),
            "manager_finding_ids": _array(_enum(findings)),
        })
        wording = self._structured("SELECT_WORDING", {
            "client_phrases": client_phrases,
            "questions": questions,
            "manager_findings": findings,
            "instructions": (
                "Выбери один client_phrase_id. В question_ids и manager_finding_ids "
                "перечисли все переданные идентификаторы ровно один раз в желаемом порядке. "
                "Если список пуст, верни пустой массив. Не добавляй свободный текст."
            ),
        }, schema)
        _exact_keys(wording, ("client_phrase_id", "question_ids", "manager_finding_ids"))
        phrase_id = wording["client_phrase_id"]
        if not isinstance(phrase_id, str) or phrase_id not in client_phrases:
            raise ModelError("AI_INVALID_RESPONSE")
        question_ids = _permutation(wording["question_ids"], questions)
        finding_ids = _permutation(wording["manager_finding_ids"], findings)
        model = {
            **extraction,
            "source": "yandex_ai_studio",
            "verified_quotes": [
                {"field": field, "quote": fact["quote"]}
                for field, fact in extraction["facts"].items()
            ],
            "question_ids": question_ids,
            "client_phrase_id": phrase_id,
        }
        return render_analysis(
            analysis.route, {**evidence, "model": model}, client_intro=client_phrases[phrase_id],
            questions=question_ids, findings=[findings[identifier] for identifier in finding_ids],
        )
