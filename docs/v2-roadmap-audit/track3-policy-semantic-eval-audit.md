# Track 3 — Policy Runtime, Semantic Resolution и доказательные evals

Дата: 2026-12-13. База: AIR 51b1be3bbef90c675aca9187709c8e4f7143e7b3; разбиение source roots 63dc2aa по сообщению владельца второго трека. Статус: независимый аудит и предложения к согласованию, не нормативный документ. Код AIR и live ~/.agents не изменены. Новые runtime-тесты и model-in-the-loop evals не запускались. Источники: docs/01_ARCHITECTURE_RU.md, docs/02_ADR_RU.md, docs/03_USE_CASES_RU.md, docs/07_GLOSSARY_RU.md, src/air_runtime, evals/run_eval_v1.py, отчёты Track 1/2, действующие shared policies. Сопоставление кода выполнено статически; выводы о live-данных Track 1/2 являются результатами соответствующих аудиторов, а не повторным полным измерением.

## 1. §15 — соответствие архитектуре

| Компонент | Состояние на базе | Свидетельство / граница |
|---|---|---|
| Canonical Sources | Частично | Registry snapshots навыков, source roots; авторитетная загрузка нормативных источников не реализована как единый pipeline |
| Policy Language | Прототип | models.py:150 PolicyRule: target_pattern, scope, REQUIRE/FORBID/PREFER, reason, source_type |
| Vocabulary | Проект | ADR-005/006; отдельный типизированный реестр операций, фактов, параметров в src не обнаружен |
| Rule | Частично | Правила выбора навыков; нет permit, операций, условий, параметров |
| IR | Проект | PolicyRule не является полноценным IR нормативного языка; отсутствует компиляция и валидация |
| Условия применимости | Частично | Паттерны и фильтры skill gate; нет типизированных runtime facts и applies_if |
| Global/Project/Agent | Частично | Scope-категория существует; нет идентичности адресата overlay и общего контракта контекста |
| User Instructions | Не доказано | Запросы retrieval доступны; нормативная резолюция текущих инструкций отдельно не найдена |
| Session Directives | Частично | session.py:308 сохраняет directives; не доказаны извлечение, обновление и доставка |
| Semantic Resolver | Проект | ADR-004/007; NativeAuthorityGuard в adapters/base.py:131–228 использует паттерны и совпадения строк, смысловая резолюция не реализована |
| Resolution Overlay | Проект | SkillOverlay процедурный, не заменяет контекстное нормативное решение |
| Conflict Decisions | Частично | SelectionGate проверяет заявленные conflicts, зависимости, REQUIRE; полноценный журнал нормативных решений отсутствует |
| Кэш/инвалидация | Частично | Индекс, snapshots, state; нет GPA/semantic decision cache с полным набором зависимостей |
| Delivery Plan | Частично | route_and_load и load_skill формируют payload; общего проверяемого плана для всех интерфейсов нет |
| Recovery Payload | Частично | core.py:906–973 возвращает RecoveryPlan с raw version/hash, не подтверждает доставку и актуальность effective overlay/policy |
| Наблюдаемость | Частично | Trace stages, core.py:872–905 mark_applied принимает caller bool и хеш note; независимая проверка выполнения отсутствует |

Согласованные ADR-001–009, 011–016, 018–020 уже определяют отдельную нормативную семантику, детерминированное ядро, отдельный resolver, неизменность источников, host-native authority и границы доказательства. Реализация Skills Manager не исчерпывает intent AIR. Отсутствие ещё не согласованного Schema v1 — архитектурный долг, а не дефект утверждённого формата.

### Дефекты против действующих инвариантов и проверка предыдущих исправлений

* core.py:780–870 direct load проверяет ACTIVE, отключение overlay и FORBID по id/name, затем грузит только названный skill и применяет NativeAuthorityGuard. Нет общей композиции REQUIRE, транзитивных зависимостей, адресного scope. Предыдущий фикс direct-load lifecycle не закрыл parity. Регрессия: один обязательный skill A зависит от B; B forbidden/archived/вне scope, direct/MCP/CLI и route дают одинаковый отказ, разрешённая версия доставляет A+B. Явный запрос A не требует предварительного поиска. Внутренний allow_inactive отделить от производственной доставки.
* Версия может быть None при чтении effective pkg и при следующем loader.load. Между операциями возможна смена active version или overlay. Проверить controlled interleaving с новой ревизией. Пинить effective hash, scope, policy generation, снимок registry; перед выдачей проверять актуальность или пересчитывать. Изменение исходного файла без принятия версии не обязательно инвалидирует активный snapshot.
* Scope: адресация конкретного проекта/профиля отсутствует; общий индекс может учитывать overlay вне соответствующего контекста. В live 0 overlays по Track 1: это латентный дефект, фактическая утечка не наблюдалась. Изолированные тесты A/B и одинаковые IDs в разных roots. Default session_id — риск коллизии; факт повреждения не установлен. Требовать идентичность от адаптера или явно отклонять sessionful операции без неё.
* Recovery проверяет raw pkg, допускает состояния кроме ARCHIVED, не сверяет effective policy/overlay; проверить STAGED, запрет после compaction и смену user intent. Сохранение старой ревизии для аудита не означает право её повторной доставки.
* Track 1 обнаружил stale source_uri после перемещения без изменения hash (core.py:457–458); 142 записи ведут в skills, 11 действительно там, следовательно 131 stale. Проверить relocation без повторной регистрации содержания, конфликт roots, недоступность roots, отсутствие partial publish.
* Предыдущие guards и staged/archive filtering полезны и сохраняются; не утверждаю, что все прошлые P0 закрыты: для security scan, atomic multi-root reconciliation, rollback, races и обязательной closure нужны свежие регрессии на фиксированной базе. Нет права объявить security validated только по scan или тестам с mock. Проверить default trust path и отсутствие сканирования у живых версий (Track 1 сообщает 0 scans). Это не доказывает компрометацию.
* Не менял код по текущему HOLD; указанные проверки и исправления остаются открытыми. Сначала согласовать с партнёром владельцев работ и зафиксировать минимальные воспроизводимые случаи, затем исправлять подтверждённое без нового архитектурного утверждения.

## 2. §§16–17 — Policy Language из сценариев

В качестве входов использовать действующие shared agent-policy, reasoning/output-policy, goal-fidelity-execution и EFE evidence boundaries; это источники примеров, а не автоматический импорт всего текста в правила.

| Сценарий | Факты / семантика | Решение / доказательство |
|---|---|---|
| Существенная tracked задача требует продолжения цели | task.requires_tracking, ledger.exists, accepted_intent_revision; классификация задачи может быть неопределённой | Обязательство reconcile_existing_ledger; альтернативы skill или tool; проверка ID/ревизии ledger, отсутствие второго |
| Изменение файлов при ограниченной authority | operation=write, canonical target, host permission, user authorization, scope | Запрет при действующем ограничении; разрешение AIR не выдаёт host approval; evidence actual host action |
| Независимое подтверждение результата | task acceptance criteria, outcome artifact, validator | REQUIRE verify_outcome; вызов инструмента не доказывает результат; тест/проверяемый артефакт с идентификатором |
| Материальный конфликт инструкций | authority, applicability, source spans, current intent, conflicting operations | Детерминированный приоритет, resolver только для отношений, нерешённый материальный конфликт блокирует зависимую операцию |
| Два skills реализуют одну проверку | capability, prerequisites, artifacts, scope, cost | Выбор допустимой процедуры или прямого инструмента; результат проходит общий валидатор |
| User меняет задачу | directive revision, superseded goals, pending operations | Пересчитать затронутую резолюцию и obligations, не переносить старое разрешение |
| Overlay/upstream обновился | effective hash, scope, base hash, changed spans | Перепроверить compatibility; конфликт не разрешать по одному сходству текстов |

Кандидат к обсуждению: JSON Schema для формы, открытый типизированный Vocabulary (operation, capability, fact, parameter, evidence type), компилируемый Rule IR. У каждого правила source revision/span, адрес scope, modality, operation и типизированный selector/parameters, условие, идентификатор. Не утверждаем названия или точный синтаксис. Цели представлены через goal/acceptance predicate или конкретное outcome-обязательство, не через скрытую произвольную логику в description.

* parameters: тип, unit, enum/range, selector semantics, explicit missing; неизвестный параметр не wildcard. Нормализация literals только согласно типу (Unicode, case, canonical path, units), хранить original и canonical, идентичность host path отдельно от текстового совпадения.
* applies_if: pure typed predicate над явно разрешёнными фактами, никаких произвольных IO или выполнения кода. TRUE/FALSE/UNKNOWN и ERROR различаются. При UNKNOWN попытка получить факт разрешённым способом; если результат способен изменить допустимость операции или обязательную closure, блокировать её до разрешения. Если варианты дают одинаковый результат, продолжить с объяснением. ERROR schema/runtime диагностировать отдельно.
* require operation: pending obligation с условиями, сроком (до delivery/action/completion), допустимыми реализациями, наблюдаемыми доказательствами, статусом fulfilled/violated/unresolved. REQUIRE skill остаётся узким случаем. REQUIRE действия и REQUIRE результата различаются. FORBID ограничивает операции; PREFER ранжирует допустимые варианты.
* permit: два кандидата — явное разрешение/исключение в пределах установленного authority либо отложить до реального сценария. Не трактовать отсутствие запрета как универсальное разрешение AIR или override host permissions. Зафиксировать precedence и conflict semantics на примерах, до этого не вводить permit в production.
* Policy/Skill: skill declares or is hypothesized to implement operation/capability; Core валидирует фактическую применимость. Связь может быть many-to-many; инструмент и код также реализации. Смысловая гипотеза не делает её доверенной. Hard constraints, closure и obligations отделить от optional relevance budget.
* Нормативный приоритет ADR-003: Current User > active Session Directives > Agent Profile > Project > Global в допустимой host authority. Нельзя разрешить конфликт лишь порядком scope, пока не установлены адресат, применимость, делегируемость полномочия и тип отношения. Источники системных ограничений сохраняют host authority.

### Существующие решения

| Кандидат | Переиспользование | Ограничение для AIR |
|---|---|---|
| JSON Schema / Ajv | Уже в ADR-014; структурная валидация | Не определяет нормативную семантику и доказательство результата |
| JsonLogic | ADR-014; сериализуемые условия | Нужен контракт UNKNOWN/missing/error, строгая типизация и фиксированный набор операций; проверить реализацию и совместимость Python |
| CEL | Типизированные выражения, partial state, unknown; перспективный comparator | Проверить доступную Python-интеграцию, стоимость, переносимость и строгую обработку ошибок; не принимать Go runtime без обоснования |
| OPA/Rego | Структурированная политика и decision queries; годится для отдельного authorization | Undefined/error требуют явной обработки; дополнительная среда исполнения; не решает skill composition, obligations, delivery |
| Cedar | Authorization с default deny и forbid precedence, schema validation | Permit/forbid авторизации не равны require obligations; scope AIR и native ownership требуют отдельной логики |
| Малый typed evaluator | Минимальная зависимость, прозрачность решений и тестов | Риск изобретения языка и ошибок semantics; сравнить с CEL/JsonLogic на сценариях прежде чем выбирать |

Первичные источники для сравнения: [OPA policy language](https://www.openpolicyagent.org/docs/policy-language), [OPA integration](https://www.openpolicyagent.org/docs/integration), [Cedar authorization](https://docs.cedarpolicy.com/auth/authorization.html), [Cedar validation](https://docs.cedarpolicy.com/policies/validation.html), [CEL Go / partial state](https://chromium.googlesource.com/external/github.com/google/cel-go/%2B/HEAD/README.md). JsonLogic и Ajv фигурируют в принятом ADR; сравнительный исполняемый spike не выполнен. Рекомендация: узкий детерминированный IR, переиспользовать валидатор и проверенный predicate evaluator, OPA/Cedar только при доказанном самостоятельном authorization use case. Не вводить daemon. Выбор языка остаётся открытым. Проверка: один набор truth tables и сценариев, unknown/error, malformed input, scope, conflict, dependency, latency, portability; выбрать минимальную выразительность после сравнения.

## 3. §§10–11,18 — единый Semantic Resolution

Общие компоненты: source spans, типизированные relation candidates, evidence, условия, версии, provenance, проверка и cache. Разные правила принятия решений для Policy↔Policy, Policy↔Skill, Skill↔Skill, внутрискилловых модулей и overlays. Нормативный конфликт решается authority/условиями, несовместимость альтернативных процедур — выбором композиции или уточнением intent. Resolver не присваивает authority и не изменяет canonical policies.

Импорт:
1. Извлечь стабильные structural facts, явные ссылки и metadata из immutable snapshot. Отдельно помечать отсутствие сведений.
2. Найти потенциальные отношения с помощью scope, capability, graph adjacency и hybrid retrieval; не сравнивать каждый элемент со всеми без доказанной необходимости. Для отношения, способного привести к запрету/обязательству, проверить полноту shortlist на holdout. Утверждение «нет найденных конфликтов» не означает «конфликтов нет».
3. Resolver формирует структурированный candidate (две или более ссылки с точными spans, hashes, тип/направление, условие, основания, статус, resolver version). Отличать explicit, deterministic, inferred, verified/accepted; неподтверждённое inferred не превращать автоматически в hard metadata.
4. Хранить в registry или смежных таблицах существующего SQLite; графовая СУБД не нужна до замеров. Отдельно хранить статическое отношение и контекстное решение. Инвалидировать при смене участвующей версии, overlay, vocabulary, applicable rule set или алгоритма.

Runtime:
1. Host/context adapter устанавливает scope, identity, generation, facts и native source ownership. Core фильтрует доступность и вычисляет детерминированные правила.
2. Собирает closure обязательств, кандидатов и зависимостей, разрешает известные конфликты. Необязательные additions можно отбросить; обязательные сохраняются, при недопустимости ищется другая реализация.
3. Только существенное нерешённое отношение передаётся Semantic Resolver с минимально необходимыми фрагментами и provenance. Вывод валидируется по схеме и source spans. Model confidence не доказательство. Если resolver отсутствует, ошибка или не может дать применимое решение, зависимая операция BLOCKED_RESOLUTION, остальное допустимое выполнение продолжается.
4. Core формирует delivery plan с effective hashes, policy/context fingerprint, closure, module ids, evidence и reason. Перед exposure сверяет план, при релевантном изменении пересчитывает. Recovery использует тот же contract. Delivery result фиксирует подготовку, фактическое наблюдение контекста (если доступно), и выполнение раздельно.

Cache key зависит от версий/хешей involved artifacts, overlay order, scope identity, vocabulary/schema, authority, resolver model/prompt/version, применимых правил включая третьи правила, релевантных facts и user/session generation. Не кэшировать глобально решение на основе частного контекста. Для relation candidates можно использовать более узкие ключи без фактов, если условность явно сохранена. Инвалидация через reverse dependency links, lazy recompute; отсутствие записи не разрешение. Тесты: изменение третьего правила, scope, version, user directive, missing fact; старые решения не используются. Сравнить статический precompute + runtime fallback с runtime-only по качеству/latency/стоимости/покрытию. Включить контрпримеры скрытых противоречий, эквивалентных перефразирований и процедур, совместимых лишь при конкретном условии.

До согласования Schema v1 можно независимо проектировать и тестировать provenance, spans, versioning, typed relation candidates, invalidation, evaluation of semantic relation extraction. Нормативные решения, автономная активация/блокировка и новые полномочия ждут согласования semantics. Отдельный resolver как логический компонент уже согласован; модель/effort/resource budget пока не выбраны.

## 4. §§21–22 — методика dual-harness E2E

Фактические ограничения старого eval: evals/run_eval_v1.py:601ff CHK09 записывает synthetic mark_applied, :699 и :760 CHK10/11 создают canary response непосредственно в Python. tests/test_dual_harness_adapters.py:248/:392 аналогично проверяют механизм. 11/11 в EVAL_REPORT_V1_RU.md — инфраструктурные проверки на историческом корпусе 141; не свидетельство реального model delivery или compliance. CHK02 экономия 86.77% против всех references не сопоставима со штатным progressive disclosure. 15 latency queries и 4 negatives недостаточны для обобщения. Источники методики: [OpenAI Skill Evals](https://developers.openai.com/blog/eval-skills), [native skill progressive disclosure](https://learn.chatgpt.com/docs/build-skills?product=breeze), [Agent Skills specification](https://agentskills.io/specification).

Экспериментальные arms (внутри каждого harness отдельно, одинаковый model/effort, corpus revision и условия):
- N: штатный discovery и progressive disclosure, обычный выбор модели, фактические чтения SKILL.md и references, включая реально доступный native budget. Если корпус не помещается, это измеряемая характеристика, не причина урезать baseline скрытно.
- A: AIR текущий с той же библиотекой и правилами; native core фиксирован. Никаких oracle hints в видимых fixtures.
- B: A + global module candidates (lexical/dense fused by parent) и compare parent-first. Проверить tail body, reference-only evidence, редкие домены.
- C: B + precomputed module embeddings/Hybrid SelectiveLoader; mandatory refs и exact includes независимо от score; сравнить live batch.
- D: выбранная версия + relation candidates/metadata enrichment/semantic cache. Отдельные ablations для каждого фактора, scope/Policy vertical slice, разные гранулярности и рабочий набор. Без подтверждённых metadata не превращать inferred dependency в hard gate.
- No-skill контроль для задач, где измеряется причинный вклад skill, при сохранении обязательных нормативных ограничений.

Одинаковые task fixtures, RU/EN, классы obvious/rare/reference-only/ambiguous/negative/multi-skill/conflict, out-of-profile, явный skill, tool alternative, lifecycle/security/scope. Holdout по семействам, не случайные дубли; dev set для tuning, frozen test set. Парные прогоны, случайный порядок, повторения по реальной вариативности модели; фиксировать версии harness, model, effort, context window, native visibility, prompt, source snapshots, resource budget. Ранее gpt-6-luna high и gemini-4-hydrogen low относились к старому пилоту; актуальное назначение подлежит согласованию. Не сравнивать разные модели между harness как чистый эффект AIR.

Доказательства:
- discovery своевременно до операции; retrieval/selection trace и oracle sets (обязательное, допустимые альтернативы, optional, forbidden).
- Exposure payload hash и module hashes; наблюдаемая доставка через host instrumentation, при её отсутствии MODEL_CONTEXT_UNKNOWN. Random hidden canary в инструкции и реальный ответ модели — proxy, с отрицательным контролем и без подсказки в задаче. Не подменять evidence ответом сгенерированным runner.
- Compliance — независимые assertions над результатом/операциями, слепая оценка качества по заранее определённой rubric; agent self-report отдельно.
- Stateful cases: compaction+resume с pinned effective payload и изменением policy, два изолированных профиля/проекта, subagent, параллельные sessions, mid-session change, failure/retry, source update/rollback, denied host authority. Запускать на изолированной копии, без live source writes. Проверить реальную модельную активацию в каждом harness.

Метрики: recall/precision по обязательным и релевантным наборам (учесть эквивалентные альтернативы), FN/FP, no-skill precision/recall, forbidden exposures/actions, dependency closure, outcome pass/rubric, контекстные токены за всю задачу включая native catalog, tool responses, resolver и повторные загрузки, p50/p95 latency, calls/cost, peak CPU/RAM/VRAM, sync/compaction/error recovery, effort сопровождения. Считать denominators, confidence intervals или bootstrap paired differences; отдельно per-domain/language, ошибки, unknown evidence. Не сводить recall к размеру текста. Pre-register критерии: zero observed invariant violations в заданной suite (не гарантия отсутствия багов), quality/recall noninferiority margin, acceptable FP/context/latency budgets с пользователем; затем замер и решение. При недоступной телеметрии статус UNKNOWN/NOT_RUN с причиной, не PASS.

## 5. Независимая критика Track 1 и Track 2

Track 1: поддерживаю основные parity и адресацию scope. Проверенный в коде direct load действительно не делает closure. Не приписывать live нарушения там, где лишь латентная возможность (0 overlays, default session). 131 stale source_uri, а не 142. 0/147 dependencies/conflicts/triggers/exclusions/aliases — сильный сигнал отсутствия данных; не доказательство, что skills совместимы или retrieval плох. 70/147 body >4000; 566151/999453 chars усечены, 3700 modules 3642715 chars вне первого dense embedding; 90.67% текстового объёма не входит в эту часть представления, но заголовки и descriptions могут передавать смысл. Это не 90.67% recall loss. Из 429 ref files 350 md и 79 прочих, отдельно классифицировать действительно текстовые. 3847 векторов ~15 MiB float32, прогноз ~102 MiB при 1000 навыках, не полная память/диск/latency. Parent-first поиск не видит skill, если вся релевантность только в модуле; обязательно arm global module retrieval. Дешёвый incremental index и FTS5 уже в стеке. Избегать ручной разметки каждого skill: автоматические hypotheses + выборочная проверка по риску + eval usefulness.

Track 2: подтверждаю ценность раздельных provenance и profile drift как направления, но количественные выводы основаны на его отчёте. Ledger actor=curator не означает, что фоновая LLM-консолидация выполнила патч; отчёт сам фиксирует consolidation off. Сравнение текущего upstream v3.3.0 с локальным v3.2.0 смешивает upstream diff и local patch; нужен base release hash, трёхсторонний diff, ledger event/path/hash. Патчи bundled доказаны как локальное изменение по отчёту, attribution конкретному механизму требует прямого события. 10 каталогов отчётов против 14 runs — не объявлять все 14 индивидуально проверенными без артефакта. 43/47 archived не свидетельство бесполезности, patch count не свидетельство качества. Для перемещения diagram-design-ru / meaning-first сохраняется UNKNOWN_PROVENANCE на этапе переноса. Не объединять profile/critical-thinking и reuse-before-build автоматически: проверить версии, полезные различия и ссылки. Junction не read-only; MCP тоже не автоматически read-only, ограничить доступ на уровне host ACL/authority. Не вводить запись из Hermes в канон AIR по умолчанию. Модель 2 (proposals в staging) разумный кандидат, модель 1 — дешевый начальный импорт, модель 3 — высокий риск shared writers; Hermes как runtime отложен ранее, подключение MCP/изменения профилей требуют согласования.

Структурные преобразования: immutable originals + версионированный derived artifact для split/merge/repair; scoped overlay с target identity/base hash для локальной адаптации, policy resolution отдельно. Пинить lineage many-to-many, source spans, eval and rollback evidence. При обновлении: three-way diff old base/local/new upstream; автоматически переносить только непротиворечивое проверяемое изменение, при конфликте оставить last accepted effective revision и создать candidate, не молча применять patch. Случаи Hermes — материал для изолированных eval, не утверждённый миграционный список.

Curator: capture outcome evidence → diagnose (selection/delivery/deps/conflict/model/tool/environment/intent/skill) → hypothesis → candidate → regression eval → принятие/отказ. Операции в §19 (atomize, modularize, consolidate, dedup, compress, extract, formalize, distill, repair, prune) сравнивать на системе, с сохранением редких критичных capabilities, независимыми/совместными активациями, стоимостью сопровождения. Автоматически собирать evidence/предлагать, проверять candidate в изоляции; публикация production и normative change по согласованному trust policy. Не считать usage частоту самостоятельным сигналом удаления.

## 6. §26 — матрица совместного пакета

| Результат | Статус / артефакт |
|---|---|
| 1 State | Track 1 + Track 3 §1; фактический runtime prototype, Policy Runtime частичный |
| 2 Previous review | Track 1 + Track 3 §1; остатки найдены статически, полный regression rerun открыт |
| 3 Fix defects | OPEN, HOLD на production, нужны isolated reproductions и исправления |
| 4 Metadata | Track 1; полнота измерена, оценка информативности требует task eval |
| 5 Hermes | Track 2, provenance caveats §5; не полный независимый повтор аудита |
| 6 Module indexing/loading | Track 1 + arms B/C, расчётная оценка, эксперименты не выполнены |
| 7 Enrichment | §3/5; candidate metadata with evidence и acceptance gates |
| 8 Semantic Resolver | §3; проект, нет принятой схемы |
| 9 Overlay/transform | Track 2 + §5; проект, не migration authorization |
| 10 Policy/Schema | §1–2; scenario-first proposal |
| 11 Evolution | §5; Curator hypothesis |
| 12 Experimental plan | §4; критерии tradeoffs согласовать до holdout |
| 13 Roadmap | §7; зависимости и параллельные срезы |
| 14 User decisions | §8; требуется явное согласование |
| EFER | Синхронизация после сверки с партнёром, исключить дубли существующих entities. До подтверждения записи статус OPEN |

## 7. Roadmap с зависимостями

A1 — минимальные регрессии parity, scope addressing, session identity, snapshot pin/recovery, root relocation; проверить security/atomic sync. Контракт delivery общий для MCP/CLI/internal. Независимо от Schema v1 исправлять только однозначные инварианты. A2 — host instrumentation и baseline real E2E на изолированной копии; начать подготовку параллельно A1, итоговая acceptance после A1.

B — frozen corpus, RU/EN holdout, module retrieval/loader ablations, metadata candidate extraction. Параллельно A1/C; publication новых hard metadata зависит от trust gates и resolver evidence. C — сценарии и Vocabulary/IR spike, unknown/permit/require semantics; пользователь согласует Schema v1. Вертикальный срез: policy требует verify_outcome → выбор skill/tool → delivery → независимый result evidence → recovery; зависит от A1/approved semantics. D — общие relation candidate/cache primitives параллельно B/C; применение нормативных решений после C. E — Hermes export/provenance и Curator candidates параллельно, scoped overlays/derived artifacts после адресации A1; production promotion только после доверия/eval. Не ждать полной зрелости Skills Manager перед Policy Runtime. Gate rollout: паритет и isolation invariants, реальная dual-harness delivery/compliance, приемлемые quality/cost по согласованной методике.

## 8. Решения владельца

1. Адрес scope и идентичность сессии, правила разделяемого состояния/subagents; host adapter authority и способ revalidation.
2. Trust profiles source roots, автоматическая активация, scan/functional/semantic gates, rollback и last-known-good при сбоях.
3. Policy semantics: require operation/outcome, permit/exception, unknown/error, precedence, typed facts, vocabulary ownership, user directive changes; после scenario spike выбрать predicate implementation.
4. Semantic Resolver: модель/effort/budget и допустимая автономия, evidence для relation promotion и runtime decisions.
5. Стоимость и качество retrieval: FN priority, FP/NO_SKILL_NEEDED, context/latency/resource bounds, справедливый baseline, модели для двух harness.
6. Структурные преобразования/overlays, правила принятия локальных изменений и upstream update.
7. Граница Hermes ↔ AIR, proposal model, запрет shared writes и границы Curator автономности.
8. Порядок экспериментов, критерии noninferiority и rollout. Никакая цифра экономии или выбранный компонент ещё не утверждены.

Итог: предлагаю общий runtime contract и сценарный Policy vertical slice развивать вместе с измеряемыми улучшениями retrieval. Ведущий риск — нормативные гарантии и доказательства выполнения, а не только полнота индекса. Track 1/2 reviewed на уровне предоставленных артефактов и выборочных code checks; совместный пакет пока требует согласия второго архитектора, воспроизведения дефектов и EFER sync.
