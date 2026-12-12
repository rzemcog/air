<!-- @style: ./air.css -->
<!-- @script: ./air.js -->

# AIR — Architecture Decision Records (ADR)

**Статус:** консолидация прежних ADR и пользовательских решений; ревизия `2026-12-12` по утверждённому направлению `INT-01` (EFER-проект `AIR`, `project_id: 07191aca-08cd-4102-93ca-68cf8ba86902`). `ACCEPTED` означает согласие на уровне концепции, не доказательство готового кода. `CANDIDATE` и `OPEN` не заменять на `ACCEPTED` автоматически. Исторические ссылки и наблюдения собраны в `04_EVIDENCE_CHAINS_RU.md`; решения исходных сессий прослеживаются по сохранённой Git-истории.

## ADR-001 — Название и границы системы
**ACCEPTED (REVISED 2026-12-12, `INT-01` / EFER `07191aca-08cd-4102-93ca-68cf8ba86902`).** Название системы — **AIR (Agent Instruction Runtime)**. В границы AIR v1 включается подсистема **Skills Manager** (импорт, реестр, гибридная маршрутизация, модульность и жизненный цикл навыков), при этом `AIR Core` остаётся единым владельцем Policy, Conflict Resolution, Session State, Delivery и Host Adapters. Целевой контур v1 расширен до dual-harness: **Codex Desktop (Windows)** и **Antigravity**.

## ADR-002 — Граница Policy и Skill
**ACCEPTED (REVISED 2026-12-12, `INT-01` / EFER `07191aca-08cd-4102-93ca-68cf8ba86902`).** **Policy отвечает:** «При каких условиях что обязательно, запрещено, разрешено или предпочтительно?» **Skill отвечает:** «Каким способом и в какой последовательности достичь результата?» Политика задаёт ограничения поведения через декларативные условия и модальности; Skill описывает процедуру и последовательность действий, а редактирование upstream `SKILL.md` запрещено (изменения вносятся через overlays). Наряду с native discovery host разрешаются управляемый `Skills Registry` и task-time `Skill Router`. Зафиксирована цепочка активации `retrieved → selected → exposed → loaded → applied`, где `loaded` является основной границей активации, а `applied` измеряется отдельно.

## ADR-003 — Логические приоритеты
**ACCEPTED as semantic intent; RUNTIME_GATE for enforcement.** Current User > active Session Directives > Agent Profile > Project > Global. В частности, Agent Profile выше Project. `silent` автоматически применяет контракт, `interactive` выясняет существенные конфликты с пользователем. Протокольные роли и их приоритет принадлежат host и остаются вне пользовательской модели AIR. Запрещено считать модельную текстовую декларацию способной поменять протокольные message roles.

## ADR-004 — Отдельный resolver и cache
**ACCEPTED (EXTENDED 2026-12-12, `INT-01`).** Семантические отношения, которые невозможно разрешить детерминированно, вычисляются выделенным дешёвым low-reasoning resolver при отсутствии валидного cache decision. Root не выполняет массовую семантическую резолюцию. Ошибка, недоступность или невалидный ответ resolver не заменяются предположением о совместимости; затронутая ветка получает `BLOCKED_RESOLUTION`. Без самооценки уверенности и отдельной постоянной LLM службы. Два уровня кэша: GPA bundle и отдельно conflict decisions. Машинный Resolution Overlay хранится отдельно от model-visible instruction text; пользователь может посмотреть readable result и исправить его. Формальная валидация результата LLM не доказывает смысловую истинность. Принцип fail-visible распространяется на отбор навыков (`Selection Gate`): `SEARCH_ERROR` и `BLOCKED_RESOLUTION` не маскируются под совместимость, а `NO_SKILL_NEEDED` (`abstain`) является штатным исходом. Локальный `Ollama /api/embed` используется только для retrieval-индексации, не подменяя Semantic Resolver в нормативных конфликтах.

## ADR-005 — Грамматика AIR документов
**ACCEPTED principle, SCHEMA_GATE details.** AIR определяет versioned Format Schemas, authored документы **используют** их через `format: air.vocabulary/v1` / `format: air.policy/v1`. Словарь (`Vocabulary`) объявляет доменные symbols/parameter types/facts и human-readable descriptions, но не обязанности. Policy объявляет Rules и ссылается на Vocabulary, не определяя symbols inline. Vocabulary открытые и расширяемые; формат фиксирован и версионируем. `schema:` как поле authored файла уступило `format:` во избежание двусмысленности.

## ADR-006 — Rule structure
**ACCEPTED direction, details CANDIDATE.** `Rule` вместо Instruction Unit. Отвергнуты BDD GIVEN/WHEN/THEN, лишние `subject`, `target`, `target_types`, универсальный `predicate` и обязательные ручные IDs. Пример рабочей структуры: `key?`, `modality`, `operation`, `parameters?`, `applies_if?`, `description?`. `modality` рабочие значения: `require|forbid|permit|prefer`. `description` — natural language opaque для deterministic core. Type constraints берутся из Vocabulary; не зарегистрированный symbol — ошибка, а не повод LLM придумать новый. `applies_if` — булева декларативная логика применимости; формат условий и семантика missing facts требуют фиксации.

## ADR-007 — Граница детерминированности
**ACCEPTED.** Deterministic core может parse/validate/canonicalize/typecheck/hash/evaluate known predicates/assemble. LLM читает free-form descriptions и возвращает ограниченные semantic relations; результат валидирует deterministic layer. Модель не модифицирует Canonical Source, authority, scope или symbols. Структурная проверяемость не гарантирует model compliance.

## ADR-008 — Policy Graph
**CANDIDATE, согласовано как полезная модель, не обязательная внешняя инфраструктура.** Производное in-memory IR/graph: Source→Rule и relationship edges. Не использовать GraphDB; не требовать DAG для полного графа. Fine-grained decisions можно кэшировать на уровне rules/edges; безопасность reuse зависит от контекста третьих правил. Если оправданность графа не подтверждается, может хватить flat IR + typed edges.

## ADR-009 — Native sources и delivery ownership
**ACCEPTED (EXTENDED 2026-12-12, `INT-01`).** Host доставляет собственные native sources. AIR учитывает их как inputs resolver и не повторяет тела через AIR-managed transport. Для Codex это native `AGENTS.md` и native Custom Agent Profile; для Antigravity — native `~/.agents/` и контекстные лимиты harness. Фактические источники глобальных инструкций и их расположение требуется проверять без предположений о личных путях. Имя `AGENTS.md` само по себе не определяет Global vs Project: классификацию задаёт scope/path. Delivery Plan зависит от host/event и не является постоянным свойством Source. Ownership delivery расширяется на управляемую выдачу выбранных навыков и их модулей (`exposed → loaded`) через Host Adapters (Codex Desktop и Antigravity) с учётом различий native discovery и context budget каждого harness.

## ADR-010 — User delegation
**CANDIDATE, experimental.** Предложено узкое self-delegation в существующих `developer_instructions` каждого Custom Agent Profile: явный текущий user может переопределять требования только **данного Agent Profile**. Аналогичный ограниченный контракт внутри AIR Delivery Payload относится только к **этому** payload. Нельзя допускать неопределённое `for managed policies`. Профили старых агентов требуют явной миграции/backup; автоматический безопасный механизм пока не подтверждён.

## ADR-011 — Session Directives
**ACCEPTED model, RUNTIME_GATE mechanics (COMPATIBLE 2026-12-12, `INT-01`).** Session Directives отдельно от GPA и не входят в reusable GPA cache. Текущий user prompt предоставляется исполняющему агенту host штатно; persistent директивы извлекаются дешёвой моделью и фиксируются как Session State для compaction, resume, subagent. Side-effect-only `UserPromptSubmit` — рабочая гипотеза, а не доказанный Desktop contract. `UserPromptSubmit` hot excerpt из прежнего handoff всё ещё утверждён и требует отдельного согласования с новой схемой (см. ADR-013). Совместимо с Skills Manager v1: допустимо хранить в `Session State` сессионные ограничения и предпочтения по навыкам, не смешивая их с кэшем каталога навыков.

## ADR-012 — Persistence/Trace
**ACCEPTED direction.** Authored sources/config отдельно от cache/session state. Windows root `%LOCALAPPDATA%` предпочтителен, конечное имя и выбор между ним/`PLUGIN_DATA` после проверки. `cache/gpa`, `cache/conflicts`, `sessions`, `trace`. Session State сохраняется на протяжении доступной для resume сессии. Атомарная запись; trace содержит служебные метаданные с ограниченной ретенцией; fingerprints/generation отслеживаются.

## ADR-013 — Hooks and recovery
**ACCEPTED intent, RUNTIME_GATE execution (EXTENDED 2026-12-12, `INT-01`).** На `SessionStart(compact)` обязателен актуальный Recovery Payload при поддерживаемом hook; `PostCompact` не заменяет доставку. `SubagentStart` имеет scoped delivery; `UserPromptSubmit` в ранее утверждённой модели доставляет short canonical hot sections. В последующем обсуждении предложен side-effect-only handler, вызывающий separate user-directive resolver. Совместимость двух задач, порядок, timing, latency и необходимость дополнительной инъекции оставлены открытыми. In-turn `PostToolUse` — гипотеза, без подтверждения не включать. Контракт lifecycle и recovery обобщается на оба адаптера v1 (Codex Desktop и Antigravity) через capability contract: доставка навыков (`exposed → loaded`) и recovery после compaction не должны опираться на неподтверждённые hooks.

## ADR-014 — Reuse/packaging
**ACCEPTED strategy (REVISED 2026-12-12, `INT-01` / EFER `07191aca-08cd-4102-93ca-68cf8ba86902`).** Не начинать с нуля: переиспользовать `Agent Skills` spec, `NVIDIA SkillSpector`, паттерны `Hermes Curator`, `codex-rules`, `codex-subpath-agentsmd-hooks`, `caveman`, `plugin.json` (`extensions.com.openai`), Ajv/JSON Schema, JsonLogic и официальные контракты Codex. Общий запрет «без новых MCP/DB/daemon» пересмотрен для лёгких встроенных средств: разрешены встраиваемый **SQLite FTS5**, обращения к **уже запущенному локальному Ollama `/api/embed`** и **опциональный тонкий stdio MCP**. Запрет на новые тяжёлые фоновые демоны и внешние серверы БД сохраняется.

## ADR-015 — No guaranteed enforcement
**ACCEPTED.** AIR обеспечивает воспроизводимую обработку, доставку где поддерживается и наблюдаемость; не гарантирует 100% повиновение LLM. `hook exit 0`, trace и `cache hit` не подтверждают model-visible context и compliant behavior; раздельные E2E observables.

## ADR-016 — Legacy policies и миграция
**ACCEPTED direction, implementation OPEN.** Адаптация `instruction-conflict-resolution` skill принята и выполнена в текущем репозитории; [`skills/instruction-conflict-resolution/SKILL.md`](../skills/instruction-conflict-resolution/SKILL.md) использует контракт, предоставленный host. **Изменение действующего Shared Policy сейчас не требуется и не выполняется.** Сама структурированная политика становится canonical после явной миграции, legacy Markdown не нужно вечно поддерживать как равноправный DSL. **До cutover** нельзя потерять действующие правила или скрыто переписать исходные инструкции; migration diff/review/rollback обязательны. Native bootstrap очищается только после подтверждённого transport.

## ADR-017 — Статус AIR и происхождение решений
**FACT.** AIR находится в состоянии проектирования; результаты Windows Desktop экспериментов ещё ожидаются. Эти ADR консолидируют решения исходных сессий и уточняют условия проверки.

## ADR-018 — Harness-neutral Core и интеграция v1
**ACCEPTED (EXTENDED 2026-12-12, `INT-01`).** Архитектура, терминология, Rule/Vocabulary/Resolver/Cache/Session State, подсистема `Skills Manager` и универсальные lifecycle-flow описываются независимо от harness. Host Adapter предоставляет native sources, transport, roles, runtime facts, доступность Shared Policy и capabilities. В v1 зафиксированы два равноправных адаптера — **Codex Desktop (Windows)** и **Antigravity**; оба обязаны реализовывать единый capability contract и доказательство `exposed → loaded`. `host-agnostic` не означает, что все hosts поддерживают все возможности.

## ADR-019 — Escalation и единый нормативный контракт
**ACCEPTED (COMPATIBLE 2026-12-12, `INT-01`).** AIR использует единый нормативный контракт разрешения конфликтов. Semantic Resolver выполняет автоматический анализ правил. Skill `instruction-conflict-resolution` адаптирован для разрешения эскалированных конфликтов и использует тот же контракт. Загрузка Shared Policy осуществляется через интеграцию с host. Сам Shared Policy в текущей редакции не меняется. Конфликты между выбранными навыками (`primary`/`supporting`) и активными Policy или между навыками разрешаются по тому же контракту и при необходимости эскалируются тем же механизмом.

## ADR-020 — Разделение заданий по зрелости архитектуры и модель поставки v1
**ACCEPTED (REVISED 2026-12-12, `INT-01` / EFER `07191aca-08cd-4102-93ca-68cf8ba86902`).** Экспериментальное ТЗ [`05_EXPERIMENTAL_TZ_RU.md`](05_EXPERIMENTAL_TZ_RU.md) остаётся базой для host-проверок R1–R9, а [`10_IMPLEMENTATION_DRAFT_TZ_RU.md`](10_IMPLEMENTATION_DRAFT_TZ_RU.md) — черновиком для спорных расширений. Для поставки v1 принята модель **«сначала рабочий прототип, затем eval»**: 7 обязательных пилотных сценариев и dual-harness проверка (Codex Desktop Windows + Antigravity) служат acceptance gate до заявления о готовности v1. При этом **DEFERRED SCHEMA GATE** (`parameters`, `permit`, `applies_if` в `Schema v1`) остаётся закрытым для молчаливого утверждения и требует отдельного решения пользователя.

## Обязательные открытые решения перед `DONE`

1. Инсталляция plugin и фактический dispatch hooks на конкретной сборке Windows Desktop.
2. Authoritative delivery с profile developer instructions, user delegation и native `AGENTS.md` при compaction.
3. **DEFERRED SCHEMA GATE:** нормативная семантика `parameters`, `permit`, `applies_if`, missing facts, normalizing literals и поведение `require operation`. Пока согласование отложено, решение остаётся за пользователем.
4. Нужен ли online semantic resolver синхронно в hook или только precompile/offline cache; как вести себя на cache miss при latency/error.
5. Разведение original `UserPromptSubmit hot reminders` и новой session-directive extraction.
6. Проверка live global bootstrap/ENTRYPOINT/Profile для первой интеграции и согласование миграций. Shared Policy не изменять на этом этапе.
7. Алгоритм manual correction с cache invalidation и safe approval.
