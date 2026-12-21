# scholarship_agent

Агент-«тетрадь» для поиска и отслеживания стипендий на магистратуру (STEM/IT, ЕС, UK, США, Канада). Подробности — в [design doc](docs/design_doc.md).

## Защита • Telegram-бот и живой поиск

**Бот** @scolarship_agent_bot — демо-клиент поверх тетради ([9.6](docs/design_doc.md), сценарий показа — [docs/demo_script.md](docs/demo_script.md)): анкета и профиль-фильтр, вопросы с источником и датой проверки, избранное, сроки и напоминания, задачи «проверить» с передачей человеку, исправления пользователя, `/forget`. Код — `harness/bot/`, сервис — `deploy/scholarship-bot.service`. Нужны `TELEGRAM_BOT_TOKEN` и `OPENAI_API_KEY` в `.env`, база `data/bot_base.json` (вне Git):

```bash
uv run python -m harness.bot.export_base     # база из итогового прогона извлечения (нужны локальные архивы)
uv run python -m harness.bot.app             # запуск бота
```

**Живой поиск** — `harness/live/` ([7.12](docs/design_doc.md), ADR-006, ADR-007). Команды платные (OpenAI и кредиты Tavily, `TAVILY_API_KEY`), данные пишутся в `data/live/<день>/`:

```bash
uv run python -m harness.live.refresh fetch                 # перепроверка страниц базы: что изменилось
uv run python -m harness.live.refresh extract <день>        # повторное извлечение изменившихся, обновление базы
uv run python -m harness.live.discover run P1 P2 --sources=search,portals,knowledge   # discovery по профилю
uv run python -m harness.live.discover filter <день>        # фильтр профиля на выдаче
uv run python -m harness.live.discover m1 <день>            # M1 по эталонному списку A1
python eval/scripts/m3.py sample <день>                      # выборка M3; вердикты — по docs/m3_checker_prompt.md
```

Итог 20–21.12.2026: за 8 недель даты или суммы изменились на 28 % страниц (≈14 % в месяц); discovery после фильтра профиля — M3 0,88 (цель ≥85 % выполнена), M1 0,33 (цель ≥50 % не выполнена, почти всё найденное — совпадения с базой).

## КТ4 • выбор модели и итоговый прогон

Модель извлечения — `gpt-6.1-terra`: [ADR-004](adr/004-mini.md), сравнение моделей и правки промпта — [8.4](docs/design_doc.md#84-шаг-1-и-шаг-6-на-кт4-правка-промпта-и-выбор-модели), итог на полном наборе — [7.10](docs/design_doc.md#710-итоговый-прогон-извлечения-gpt-61-terra-14122026). На всём наборе: M4 91–92 %, 0 опасных ошибок, M5 88–89 %. На отложенной части M4 83–87 %.

Команды платные, перед запуском нужен `OPENAI_API_KEY` в `.env`:

```bash
uv run python -m harness run --system llm --model gpt-6.1-terra --workers 6                       # видимая часть, ~$0,3
EXTRACT_EM_RULE=0 uv run python -m harness run --system llm --model gpt-6.1-terra --workers 6     # без правила Erasmus Mundus
uv run python -m harness run --system llm --model gpt-6.1-terra --workers 6 --full --repeats 3    # полный набор ×3, нужен HELDOUT_KEY, ~$1
```

Прогоны видимой части сохраняются в `runs/`, полного набора — в `runs/kt4/full/extract/`, эта папка вне Git.

**Дашборд итоговой системы:** [`runs/kt4/public-terra/index.html`](runs/kt4/public-terra/index.html). Это `gpt-6.1-terra` рядом с B1 и notebook, только видимая часть eval v1, 3 повтора: трейсы, P50/P95, стоимость, метрики памяти, примеры. Собирается из локального полного отчёта командой `uv run python -m harness.public_report terra-final`. Числа по отложенной части есть только сводные, в design doc (7.10–7.11).

## КТ4 • локальная демонстрация

Итоговый прогон от 14 декабря описан в [разделе 7.9](docs/design_doc.md#79-полный-прогон-v1-после-проверки-sha-256). Для ревью доступны [агрегаты](runs/kt4/summary/aggregate.json) и [три примера mini на открытых страницах](runs/kt4/summary/visible-traces.json). Полный локальный дашборд находится в `runs/kt4/full/mini/report/index.html`. Закрытые результаты исключены из Git.

### Полный эксперимент

Требуются Python 3.12+, `uv sync --locked` и исходный HELDOUT_KEY в .env. Включать внешний экспорт OTLP для закрытой выборки нельзя. Сначала выполните офлайн-сравнение с тремя повторами.

```bash
uv run python -m harness.kt4 run --full --repeats 3
```

Следующие две команды платные. Потребуются OPENAI_API_KEY и EXTRACT_MODEL=gpt-5.4-mini-2026-03-17. Выполняйте их строго последовательно. Журнал usage.jsonl общий, одновременный запуск нескольких процессов недопустим. Лимит $7,50 учитывает локальные оценки расходов и резервы, баланс провайдера запросить нельзя. Завершённые задания пропускаются. Для нового эксперимента сохраните старый каталог full отдельно.

```bash
uv run python -m harness.mini
uv run python -m harness.mini_chat
```

Сборка отчёта, повтор и просмотр по ID работают без платных вызовов. Для повторения необходимы локальные архивы исходного эксперимента и HELDOUT_KEY.

```bash
uv run python -m harness.mini_report
uv run python -m harness.kt4 replay all --out runs/kt4/full/mini/report
uv run python -m harness.kt4 show TRACE_ID --out runs/kt4/full/mini/report
```

Сводный scholarships.csv содержит все 100 стипендий и объединение дат трёх повторов. При расхождении статусов отображается «проверить». Детализация по раундам, условиям и цитатам находится в scholarships-1.csv, scholarships-2.csv и scholarships-3.csv. P3 проверяет только географические условия. Снимки относятся к 25 октября 2026 года, актуальность открытых конкурсов следует сверять с сайтами.

### Открытая демонстрация без ключей

Откройте [дашборд](runs/kt4/public/index.html) в браузере. В нём есть фильтры, сравнение повторов и раскрываемые примеры трейсов. Разбор провалов приведён в [разделе 9](docs/design_doc.md#9-наблюдаемость-и-эксплуатация), выбор инструмента в [ADR-003](adr/003-observability.md).

```bash
uv sync --locked
uv run python -m unittest discover tests
uv run python -m harness.kt4 show f10374922b9f8f4d9107be5ced396709
uv run python -m harness.kt4 replay all
uv run python -m harness.kt4 report
uv run python -m harness.kt4 run --repeats 3 --out runs/kt4/local
```

Команды запускаются в корне. Для первого использования tiktoken потребуется загрузить словарь. По умолчанию run заменяет файлы в runs/kt4/public и создаёт новые trace_id. Для экспериментов указывайте отдельный --out и передавайте его также командам show, report и replay. В репозитории сохранены исходные трейсы сдачи.

### Закрытая выборка

Восстановите оригинальный HELDOUT_KEY в локальном .env. Новый ключ не расшифрует пакет. Модель и платные API не нужны. При отсутствии ключа --full завершится с ошибкой. Открытый режим не включает оценки скрытых меток.

```bash
uv run python -m harness.kt4 run --full
uv run python -m harness.kt4 replay all --full
```

Результат сохраняется в runs/kt4/full. Закрытую выборку нельзя передавать внешнему коллектору. Сводку с разбивкой по выборкам содержит metrics.json. В B проверяйте содержательную корректность отдельно по критериям истории.

## Извлечение с GPT-5.4 mini

В локальном файле `.env` задайте OPENAI_API_KEY. Версию модели выбирает EXTRACT_MODEL, по умолчанию gpt-5.4-mini-2026-03-17. Явный аргумент --model имеет приоритет. Запуск ниже платный и обрабатывает одну стипендию, включая её подстраницы.

```powershell
.\.venv\Scripts\python.exe -m harness run --system llm --limit 1
```

В каталоге прогона появится scholarships.csv. В нём по строке на срок подачи, при отсутствии даты остаётся строка с unknown. Метка past, today, future или unknown вычисляется относительно локальной даты запуска as_of. Для месяца без дня внутри текущего месяца и даты без года статус unknown. Статус future сам по себе не подтверждает, что приём уже открыт. Дата заморозки eval остаётся прежней.

Колонки P1, P2 и P3 отражают только географические условия из цитат. P3 означает гражданство Узбекистана и обучение в Москве. Резидентство, страна предыдущего диплома и страна подачи неизвестны. Значения eligible и ineligible описывают соответствие указанным условиям, conditional требует уточнения, unknown означает недостаток данных. Источники и цитаты включены в eligibility_sources, структурированные правила доступны в results.jsonl. Набор v1 не содержит эталона P3, дополнительные проверки находятся в tests/test_eligibility.py. Команда harness.kt4 run остаётся офлайн.

## Структура

- `docs/design_doc.md` — design doc проекта.
- `docs/spike_kt2.md` — проверка источников данных и LLM-извлечения перед КТ2.
- `spike/` — скрипты спайка.
- `eval/` — eval-сет, эталонная разметка и скрипты (снимки страниц, проверка меток, согласие разметчиков, отложенная часть).
- `docs/annotation_guide.md` — инструкция разметчика; `docs/annotator_b_prompt.md` — промпт для второго разметчика.
- `harness/` — система (оркестратор, тетрадь SQLite, LLM-извлечение), baseline B1 и eval-харнесс (design doc, разделы 5–6); `harness/bot/` — Telegram-бот; `harness/live/` — живые fetch, поиск, перепроверка и discovery.
- `deploy/` — systemd-юнит бота.
- `adr/` — архитектурные решения; `runs/` — сохранённые прогоны с метаданными; `tests/` — тесты без сети.

## Прогон eval (КТ3)

```bash
python -m harness run --system b1 --suite extract     # baseline B1 на видимой части A2
python -m harness run --system llm --suite extract    # LLM-извлечение: нужен OPENAI_API_KEY в .env (цена gpt-5.4-mini уже в коде)
python -m harness scenarios                         # S1–S7, офлайн с фиксированными ответами экстрактора
python -m harness compare runs/<id1> runs/<id2>       # метрики, стоимость, время рядом
python eval/scripts/m8c.py sample runs/<id>          # M8(в): выборка 30 фактов; проверяет агент по docs/m8c_checker_prompt.md
python eval/scripts/m8c.py score runs/<id>
python -m unittest discover tests
```

Результаты КТ3: [baseline B1](runs/20261123-151721-417369_b1_extract), LLM-извлечение — [повтор 1](runs/20261123-150006-426197_llm_extract) (с M8(в)), [повтор 2](runs/20261123-150438-540296_llm_extract), [повтор 3](runs/20261123-150856-994868_llm_extract), [сценарии S1–S7](runs/20261123-151722-150632_agent-replay_scenarios), [ADR-001](adr/001-notebook-levels.md). Сводка — design doc, 8.3.

Baseline и LLM сравниваются на одинаковых задачах A2. Сценарии проверяют оркестрацию и память на фиксированных ответах экстрактора. Живой LLM-прогон оценивает извлечение отдельно.

Каждый прогон сохраняется в `runs/<дата>_<система>_<набор>/` (`meta.json` — модель, промпт, seed, версия eval, коммит, стоимость, время).

## Разметка eval-сета

Эталонная разметка (ground truth) выполнена с помощью LLM-агента с человеческой проверкой:
- у каждой метки есть URL источника и дословная цитата со страницы, поэтому её можно проверить без знаний предметной области;
- независимая вторая разметка на подвыборке выполнена отдельным LLM-агентом, по ней посчитано согласие разметчиков;
- часть меток выборочно проверена человеком по цитатам.

Процедура описана в design doc, раздел 7.

## Запуск

```bash
uv sync --locked
cp .env.example .env  # и заполнить ключи
```
