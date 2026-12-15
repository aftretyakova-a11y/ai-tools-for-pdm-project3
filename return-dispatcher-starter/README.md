# Клевер Маркет

Учебное приложение разбирает очередь из 16 обращений по возвратам. Yandex AI Studio помогает извлекать сведения из писем и подбирать формулировки. Сервер сверяет заказ, историю и правила, сохраняет маршрут и два черновика. Итоговое решение фиксирует менеджер.

## Запуск

Установите Python 3.13 и откройте терминал в папке `return-dispatcher-starter`. Команды используют интерпретатор из виртуального окружения напрямую. [Документация Python о venv](https://docs.python.org/3.13/library/venv.html)

### macOS

```bash
python3.13 --version
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
if [ ! -e .env ]; then cp .env.example .env; fi
.venv/bin/python app.py serve
```

### Windows PowerShell

```powershell
py -3.13 --version
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
.\.venv\Scripts\python.exe app.py serve
```

Команда `py -3.13` использует Python Launcher. Если Python 3.13 доступен через `python`, можно проверить версию командой `python --version` и создать окружение через `python -m venv .venv`. [Документация Python для Windows](https://docs.python.org/3.13/using/windows.html)

Откройте [локальную страницу](http://127.0.0.1:5055/). При первом запуске Flask импортирует исходную очередь. При следующих запусках он открывает сохранённое состояние из `data/runtime/returns.sqlite3`. Сервер останавливается сочетанием `Ctrl+C`.

### Yandex AI Studio

Кнопка **Разобрать обращение** использует значения из локального `.env` или окружения процесса. Приоритет у окружения процесса. Для доступа к модели заполните параметры по [.env.example](.env.example).

| Переменная | Значение |
| --- | --- |
| `YANDEX_AI_STUDIO_API_KEY` | Ключ API с доступом к модели |
| `YANDEX_FOLDER_ID` | Идентификатор каталога |
| `YANDEX_MODEL_URI` | URI модели из своего каталога, например `gpt://<каталог>/<модель>` |
| `YANDEX_BASE_URL` | `https://ai.api.cloud.yandex.net/v1` |
| `YANDEX_TEMPERATURE` | `0.3` |
| `YANDEX_MAX_TOKENS` | `6000` |

`YANDEX_MODEL_ID` присутствует в шаблоне. Приложение берёт идентификатор модели из `YANDEX_MODEL_URI`. Храните реальные значения в своём окружении или в локальном `.env`.

## Проверка работы

1. Выберите **Менеджер** и откройте дело. Карточка показывает письмо, позиции заказа, историю и правила.
2. Для открытого дела нажмите **Разобрать обращение**. Сервер сохранит маршрут и два черновика. Кнопка **Ручная проверка** доступна для передачи дела менеджеру без вызова модели.
3. Проверьте основания и при необходимости нажмите **Сохранить черновики**. Чтобы зафиксировать допустимый итог, выберите его и подтвердите действие в диалоге.
4. После открытия дела переключитесь в роль **Клиент**, чтобы проверить клиентское представление. При одобренном возврате здесь видны итог и учебное разрешение.

Для прогона без изменения рабочей очереди запустите приложение с отдельной базой. Например, на macOS выполните первую команду, на Windows — вторую. Страница тестовой очереди откроется на [порту 5056](http://127.0.0.1:5056/).

```bash
.venv/bin/python app.py --db data/runtime/demo.sqlite3 serve --port 5056
```

```powershell
.\.venv\Scripts\python.exe app.py --db data/runtime/demo.sqlite3 serve --port 5056
```

Безмодельный прогон через CLI и восстановление тестовой очереди описаны в [runbook.md](runbook.md). Запуск и повторное открытие SQLite проверены на NUC с Linux и Python 3.13.

### Автоматические проверки

После установки зависимостей запустите тесты из корня проекта.

На macOS выполните команду.

```bash
.venv/bin/python -m unittest discover -s tests -v
```

В Windows используйте PowerShell.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Тесты используют временные базы SQLite и тестовые ответы HTTP-адаптера модели. Итоги рабочего прогона всех 16 дел через реальный Yandex AI Studio и результаты проверок указаны в [checks.md](checks.md).

## Материалы для сдачи

| Материал | Файлы |
| --- | --- |
| Приложение | `app.py`, `storage.py`, `routing.py`, `yandex_ai.py`, `schema.sql`, `templates/index.html`, `requirements.txt`, `.env.example`, `.gitignore` |
| Исходная очередь и правила | `data/open-cases.json`, `data/orders.json`, `data/return-history.json`, `policy/return-policy.md`, `policy/category-rules.md` |
| Спецификации | [spec.md](spec.md), [AGENTS.md](AGENTS.md), [agent-spec.md](agent-spec.md), [system-prompt.md](system-prompt.md) |
| Описание и эксплуатация | [README.md](README.md), [agent-decision-card.md](agent-decision-card.md), [case-card.md](case-card.md), [runbook.md](runbook.md) |
| Результаты и автоматические проверки | [case-results.md](case-results.md), [checks.md](checks.md), [tests/test_model_facts.py](tests/test_model_facts.py) |

Таблица результатов сохраняет черновики и итоги рабочей очереди. Воспроизводимая чистая очередь создаётся из исходных JSON. При передаче проекта используйте перечисленные файлы. `.env`, виртуальное окружение и содержимое `data/runtime/` относятся к локальному окружению.
