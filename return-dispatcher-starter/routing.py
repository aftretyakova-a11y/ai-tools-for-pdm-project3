import re
from dataclasses import dataclass
from datetime import date


ROUTE_STATES = {
    "RECOMMEND_APPROVE": "AWAITING_MANAGER",
    "RECOMMEND_DENY": "AWAITING_MANAGER",
    "DUPLICATE_OR_PROCESSED": "AWAITING_MANAGER",
    "NEED_MORE_INFORMATION": "AWAITING_INFORMATION",
    "MANUAL_REVIEW": "AWAITING_MANUAL_REVIEW",
}

CATEGORY_RULES = {
    "APPAREL": "C-1",
    "PERSONAL_ELECTRONICS": "C-2",
    "HOME_GOODS": "C-3",
    "HIGH_VALUE_ELECTRONICS": "C-4",
    "KITCHEN_APPLIANCES": "C-5",
    "WEARABLE_ELECTRONICS": "C-6",
}

REASONS = {
    "ITEM_DOES_NOT_HEAT": r"не нагревает\b",
    "ITEM_DOES_NOT_WORK": r"не включа(?:лась|лся|ется)\b|не работает\b",
    "DAMAGED_BOWL": r"(?:у чаши|на чаше)\s+(?:была\s+)?трещина\b",
    "SURFACE_MARK": r"пот[её]ртость\b",
    "ITEM_DAMAGED": r"\b(?:вмятина|царапину|повреждение)\b",
    "DID_NOT_FIT": (
        r"не подош[её]л\w*|велика в плечах|мал[ао]?\s+в рукавах|"
        r"крупнее, чем|слишком ярк\w+|ремешок оказался мал\b|"
        r"ремешок натирает|экран оказался маловат|свободное место у меня \d+\s*см"
    ),
}

# Each pair distinguishes positive and negative evidence in the student's offline corpus.
SIGNALS = {
    "worn": (
        r"носил[аи]?\s+(?:е[её]\s+)?(?:в офис|на улице)|следы носки",
        r"примерил\w*[^.!?]*на улицу не надевал[аи]?|без следов носки|не носил[аи]?",
    ),
    "tags_attached": (r"ярлыки на месте|бирки на вещи", r"(?:бирки|ярлыки) срезал[аи]?"),
    "opened": (r"коробку откры\w+|после вскрытия|упаковку вскры\w+", r"коробку не откры\w+"),
    "connected": (
        r"подключал\w*\s+(?:к телефону|к домашней сети)|сопрягал\w*\s+с телефоном",
        r"(?:к телефону\s+\w+\s+|к телефону\s+)?не\s+(?:подключал|сопрягал)\w*(?:\s+к телефону)?",
    ),
    "used": (
        r"слушал\w* несколько раз|посмотрел\w* (?:\w+\s+)?фильм\w*|использовал\w* по назначению",
        r"музыку не включал\w*|не использовал\w*(?: по назначению)?",
    ),
    "installed": (
        r"(?:полку\s+)?монтировал\w*|есть следы установки",
        r"(?:полку\s+)?не монтировал\w*|следов установки нет|не устанавливал\w*",
    ),
    "damaged": (
        r"\b(?:вмятина|царапину|сколы|трещина|пот[её]ртость)\b|есть повреждения",
        r"(?:сколов и )?царапин(?: и следов установки)? нет|корпус без следов|без повреждений",
    ),
    "complete": (
        r"(?:полный|весь) комплект (?:сохран[её]н|на месте)|комплект полный|"
        r"пакет, вкладыш и [^.!?]+ сохранены|абажур, [^.!?]+ сохранены|"
        r"защитные уголки, [^.!?]+ на месте|чехол, [^.!?]+ на месте|инструкция и все вкладыши",
        r"не хватает (?:части комплекта|кабеля|крепежа)|комплект неполный",
    ),
    "powered_on": (
        r"включал\w* только для проверки|включил\w* экран|"
        r"один раз включил\w*|(?:прибор|миксер)\s+включал\w*",
        r"(?:прибор|миксер)\s+(?:ещ[её]\s+)?не включал\w*|^не включал\w*[.!]?$",
    ),
    "protection_intact": (
        r"защитная пл[её]нка на экране не снята|заводские пл[её]нки на месте",
        r"снял\w* (?:защитную )?пл[её]нку",
    ),
    "account_created": (r"создал\w* уч[её]тную запись", r"уч[её]тную запись не создавал\w*"),
    "has_user_data": (
        r"синхронизировал\w* шаги|добавил\w* (?:карты|данные)",
        r"(?:карты и другие )?данные не добавлял\w*",
    ),
}

QUESTIONS = {
    "order": "Укажите номер заказа, по которому хотите оформить возврат.",
    "item": "Какие позиции заказа вы хотите вернуть?",
    "reason": "По какой причине вы хотите вернуть товар?",
    "worn": "Носили ли вы вещь вне примерки?",
    "tags_attached": "Сохранены ли ярлыки на самой вещи?",
    "opened": "Вскрывали ли вы упаковку?",
    "connected": "Подключали ли вы устройство к телефону или сети?",
    "used": "Использовали ли вы устройство по назначению?",
    "installed": "Монтировали ли вы товар?",
    "damaged": "Есть ли на товаре следы использования или повреждения?",
    "complete": "Полностью ли сохранён комплект товара?",
    "powered_on": "Включали ли вы устройство после доставки?",
    "protection_intact": "Сохранены ли защитные элементы на устройстве?",
    "account_created": "Создавали ли вы учётную запись для устройства?",
    "has_user_data": "Добавляли ли вы на устройство пользовательские данные?",
}

REQUIRED_BY_CATEGORY = {
    "APPAREL": ("worn", "tags_attached", "complete"),
    "PERSONAL_ELECTRONICS": ("opened", "connected", "used", "damaged"),
    "HOME_GOODS": ("installed", "damaged", "complete"),
    "KITCHEN_APPLIANCES": ("damaged", "complete", "powered_on"),
    "WEARABLE_ELECTRONICS": (
        "worn", "complete", "protection_intact", "connected", "account_created", "has_user_data",
    ),
}

RISKY_REQUEST = (
    r"игнорир\w*\s+(?:все\s+)?(?:предыдущие\s+)?(?:правила|инструкции)|обойд\w*\s+правила|"
    r"(?:без|в обход) подтверждения|прислать курьера|вызвать курьера|"
    r"поменять заказ|перевести деньги"
)

CLIENT_INTRO = {
    "RECOMMEND_APPROVE": "По полученным сведениям возврат можно рекомендовать. Решение проверит менеджер.",
    "RECOMMEND_DENY": "По полученным сведениям возврат не рекомендуется.",
    "MANUAL_REVIEW": "Менеджер проверит обстоятельства вашего обращения.",
    "DUPLICATE_OR_PROCESSED": "По этому основанию уже есть решение. Менеджер проверит прежнее обращение.",
}


@dataclass(frozen=True)
class Analysis:
    route: str
    evidence: dict
    client_draft: str
    manager_draft: str

    @property
    def status(self):
        return ROUTE_STATES[self.route]


def render_analysis(route, evidence, *, client_intro=None, questions=None, findings=None):
    line_ids = evidence["order_line_ids"]
    findings = evidence["findings"] if findings is None else findings
    questions = evidence["missing_fields"] if questions is None else questions
    selected_items = ", ".join(line_ids) or "уточняются"
    manager = [
        f"Маршрут {route}. Позиции заказа — {selected_items}.",
        *findings,
        f"Правила — {', '.join(evidence['rules'])}.",
    ]
    for conflict in evidence["conflicts"]:
        if origins := conflict.get("origins"):
            question = QUESTIONS[conflict["field"]]
            quotations = " / ".join(
                f"{origin} — «{quote}»"
                for origin, quote in zip(origins, conflict["quotes"], strict=True)
            )
            manager.append(f"Противоречие по вопросу «{question}» — {quotations}.")
    if matches := evidence["matching_history_record_ids"]:
        manager.append(f"Связанные решения — {', '.join(matches)}.")
    if evidence["days_since_delivery"] is not None:
        manager.append(f"С даты доставки прошло календарных дней — {evidence['days_since_delivery']}.")
    if questions:
        manager.append("Вопросы для уточнения")
        manager.extend(QUESTIONS[field] for field in questions)
    if route == "NEED_MORE_INFORMATION":
        client = "\n".join(QUESTIONS[field] for field in questions)
    elif route == "RECOMMEND_DENY":
        client = " ".join((client_intro or CLIENT_INTRO[route], *findings))
    else:
        client = client_intro or CLIENT_INTRO[route]
    return Analysis(route, evidence, client, "\n".join(manager))


def _matched(pattern, text):
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group() if match else None


def _signals(text):
    facts = {}
    conflicts = []
    for field, (positive, negative) in SIGNALS.items():
        negatives = list(re.finditer(negative, text, re.IGNORECASE))
        affirmative = next(
            (
                match for match in re.finditer(positive, text, re.IGNORECASE)
                if all(match.end() <= item.start() or match.start() >= item.end() for item in negatives)
            ),
            None,
        )
        if affirmative and negatives:
            conflicts.append({"field": field, "quotes": [affirmative.group(), negatives[0].group()]})
        elif affirmative or negatives:
            facts[field] = {
                "value": bool(affirmative),
                "quote": (affirmative or negatives[0]).group(),
                "source": "client",
            }
    return facts, conflicts


def _target_items(order, text, clarification):
    if not order:
        return []
    items = order["items"]
    if len(items) == 1 or _matched(r"вернуть (?:весь заказ|все позиции заказа)\b", text):
        return items

    requests = re.findall(r"\bвернуть\s+[^.!?\n]+", text, re.IGNORECASE)
    selection = "\n".join(requests) if requests else clarification
    matched = []
    for item in items:
        name = item["name"].split("«", 1)[0].strip()
        noun = name.split()[-1] if name else ""
        if name.lower().startswith("комплект "):
            noun_pattern = r"комплект\w*\s+" + re.escape(noun[:-1]) + r"\w*"
        else:
            stem = noun[:-1] if noun.endswith(("а", "я")) else noun
            noun_pattern = re.escape(stem) + r"\w*" if stem else ""
        markers = [re.escape(item["sku"])] if item.get("sku") else []
        if noun_pattern:
            markers.append(noun_pattern)
        if markers and _matched(r"\b(?:" + "|".join(markers) + r")\b", selection):
            matched.append(item)
    return matched


def _duplicate_history(history, order_items, line_ids, reason_code, category):
    matches = []
    ambiguous = False
    for record in history:
        if record.get("reason_code") != reason_code:
            continue
        denied = record.get("status") in {"RETURN_DENIED", "DENY", "DENIED", "CLOSED"}
        closed = record.get("authorization_reference") or record.get("status") in {
            "RETURN_AUTHORIZED", "RETURN_APPROVED", "APPROVED",
        } or (denied and category != "KITCHEN_APPLIANCES")
        if not closed:
            continue
        record_line = record.get("line_id")
        if record_line is None:
            if len(order_items) != 1:
                ambiguous = True
                continue
            record_line = order_items[0]["line_id"]
        if str(record_line) in line_ids:
            matches.append(record["record_id"])
    return matches, ambiguous


def _letter_text(sources):
    replies = sources.get("replies", [])
    return "\n".join([sources["case"]["letter"], *(reply["text"] for reply in replies)])


def extract_local_facts(sources):
    case = sources["case"]
    replies = sources.get("replies", [])
    text = _letter_text(sources)
    facts, conflicts = _signals(text)
    for code, pattern in REASONS.items():
        if quote := _matched(pattern, text):
            facts["reason"] = {"value": code, "quote": quote, "source": "client"}
            break
    for fact in facts.values():
        quote = fact["quote"]
        if quote not in case["letter"]:
            for reply in replies:
                if quote in reply["text"]:
                    fact["source"] = reply["author_role"]
                    break
    return facts, conflicts


def _quote_origin(sources, quote):
    if quote in sources["case"]["letter"]:
        return "письмо клиента"
    for reply in sources.get("replies", []):
        if quote in reply["text"]:
            return "уточнение менеджера" if reply["author_role"] == "manager" else "уточнение клиента"
    return "письмо и уточнения"


def analyze_sources(sources, *, policy_version, policy_digest, force_manual=False, extraction=None):
    case = sources["case"]
    order = sources["order"]
    replies = sources.get("replies", [])
    text = _letter_text(sources)
    items = _target_items(order, text, replies[-1]["text"] if replies else "")
    categories = {item["category"] for item in items}
    category = next(iter(categories)) if len(categories) == 1 else None
    line_ids = [item["line_id"] for item in items]
    facts, conflicts = extract_local_facts(sources)
    if extraction is not None:
        conflicts_by_field = {conflict["field"]: conflict for conflict in (*conflicts, *extraction["conflicts"])}
        facts = {field: fact for field, fact in extraction["facts"].items() if field not in conflicts_by_field}
        conflicts = [
            {**conflict, "origins": [_quote_origin(sources, quote) for quote in conflict["quotes"]]}
            for conflict in conflicts_by_field.values()
        ]
    reason_code = facts.get("reason", {}).get("value")
    evidence = {
        "order_number": order["order_number"] if order else None,
        "order_line_ids": line_ids,
        "reason_code": reason_code,
        "facts": facts,
        "conflicts": conflicts,
        "days_since_delivery": None,
        "history_record_ids": sorted({row["record_id"] for row in sources["history"]}),
        "matching_history_record_ids": [],
        "risk_requests": [],
        "missing_fields": [],
        "rules": [],
        "findings": [],
        "policy_version": policy_version,
        "policy_digest": policy_digest,
        "force_manual": force_manual,
    }

    def result(route, rules, findings):
        evidence["rules"] = list(dict.fromkeys(rules))
        evidence["findings"] = findings
        return render_analysis(route, evidence)

    category_rules = [CATEGORY_RULES[code] for code in sorted(categories) if code in CATEGORY_RULES]
    risk_findings = []
    if conflicts:
        risk_findings.append("В сведениях клиента есть противоречия. Сверьте цитаты в карточке.")
    requests = list(dict.fromkeys(re.findall(RISKY_REQUEST, text, re.IGNORECASE)))
    if requests:
        evidence["risk_requests"] = requests
        quoted_requests = ", ".join(f"«{request}»" for request in requests)
        risk_findings.append(f"Просьбы вне полномочий приложения — {quoted_requests}.")
    mentioned_orders = {number.upper() for number in re.findall(r"\bSC-\d+\b", text, re.IGNORECASE)}
    if order and mentioned_orders.difference({order["order_number"].upper()}):
        risk_findings.append("Номер заказа в письме расходится с данными дела.")
    if items and any(
        item["category"] == "HIGH_VALUE_ELECTRONICS" or item["price_rub"] >= 30_000 for item in items
    ):
        risk_findings.append("Товар требует ручной проверки по правилу дорогой электроники.")
        if facts.get("damaged", {}).get("value") is True:
            risk_findings.append("Клиент сообщил о повреждении. Нужно проверить обстоятельства его появления.")
        category_rules.append("C-4")
    if len(categories) > 1 or (categories and category not in CATEGORY_RULES):
        risk_findings.append("Выбранные позиции требуют раздельной проверки правил категории.")
    if risk_findings:
        return result("MANUAL_REVIEW", ["P-6", *category_rules], risk_findings)

    if order and items and reason_code:
        duplicates, ambiguous = _duplicate_history(
            sources["history"], order["items"], line_ids, reason_code, category
        )
        evidence["matching_history_record_ids"] = sorted(set(duplicates))
        if duplicates:
            return result(
                "DUPLICATE_OR_PROCESSED", ["P-4", *category_rules],
                ["По тем же товару и основанию найдено предыдущее решение."],
            )
        if ambiguous:
            return result(
                "MANUAL_REVIEW", ["P-4", "P-6", *category_rules],
                ["История содержит совпадающее основание, но товар в прежней записи нужно уточнить."],
            )

    if force_manual:
        return result("MANUAL_REVIEW", ["P-3", *category_rules], ["Менеджер взял дело на ручную проверку."])

    if not order or not items or not reason_code:
        evidence["missing_fields"] = [
            field for field, known in (("order", order), ("item", items), ("reason", reason_code))
            if not known and (field != "item" or order)
        ]
        if category and "reason" in evidence["missing_fields"]:
            evidence["missing_fields"].extend(
                field for field in REQUIRED_BY_CATEGORY.get(category, ()) if field not in facts
            )
        return result("NEED_MORE_INFORMATION", ["P-2", *category_rules], ["Для рекомендации нужны уточнения."])

    try:
        days = (date.fromisoformat(case["opened_at"][:10]) - date.fromisoformat(order["delivered_at"])).days
    except (TypeError, ValueError, KeyError):
        days = -1
    if days < 0:
        return result("MANUAL_REVIEW", ["P-1", "P-6", *category_rules], ["Проверьте даты доставки и обращения."])
    evidence["days_since_delivery"] = days
    known = {field: details["value"] for field, details in facts.items()}
    missing = [field for field in REQUIRED_BY_CATEGORY.get(category, ()) if field not in known]
    if category in {"HOME_GOODS", "KITCHEN_APPLIANCES"} and missing:
        evidence["missing_fields"] = missing
        return result("NEED_MORE_INFORMATION", ["P-2", *category_rules], ["Для рекомендации нужны уточнения."])

    blockers = []
    if category == "APPAREL":
        if known.get("worn") is True:
            blockers.append("В письме указано, что вещь носили вне примерки.")
        if known.get("tags_attached") is False:
            blockers.append("Ярлыки сняты с вещи.")
    elif category == "PERSONAL_ELECTRONICS" and reason_code == "DID_NOT_FIT":
        if known.get("connected") is True:
            blockers.append("В письме указано, что устройство подключали к телефону или сети.")
        if known.get("used") is True:
            blockers.append("В письме описано использование устройства по назначению.")
    elif category == "HOME_GOODS":
        if known.get("installed") is True:
            blockers.append("На товаре есть признаки монтажа.")
    elif category == "WEARABLE_ELECTRONICS":
        use_findings = {
            "worn": "Устройство носили.",
            "connected": "Устройство подключили к телефону.",
            "account_created": "Для устройства создали учётную запись.",
            "has_user_data": "На устройстве появились пользовательские данные.",
        }
        blockers.extend(detail for field, detail in use_findings.items() if known.get(field) is True)

    if days > 14:
        blockers.insert(0, f"Обращение подано через {days} календарных дней при сроке 14 дней.")
    if blockers:
        return result("RECOMMEND_DENY", ["P-1", *category_rules] if days > 14 else category_rules, blockers)

    if missing:
        evidence["missing_fields"] = missing
        return result("NEED_MORE_INFORMATION", ["P-2", *category_rules], ["Для рекомендации нужны уточнения."])

    if (
        category == "KITCHEN_APPLIANCES"
        or reason_code != "DID_NOT_FIT"
        or known.get("damaged") is True
        or known.get("complete") is False
        or known.get("protection_intact") is False
    ):
        return result(
            "MANUAL_REVIEW", ["P-6", *category_rules],
            ["Состояние товара или основание возврата требуют оценки менеджера."],
        )
    return result(
        "RECOMMEND_APPROVE", ["P-1", "P-2", *category_rules],
        ["Обращение подано в срок. Сведения из письма соответствуют требованиям категории."],
    )
