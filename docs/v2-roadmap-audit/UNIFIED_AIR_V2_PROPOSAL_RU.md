# AIR v2 — Совместный аудит, исправления и дорожная карта развития (Antigravity + Codex)

**Дата:** 2026-12-13  
**База кода:** `G:\projects\air` (`51b1be3` на момент аудита → **`5be5bbf`** после исправления 3 подтверждённых дефектов, запушено на `origin/main`), `C:\Users\EgL\.agents` (`63dc2aa`: 11 Core в `skills/` + 136 в `skills-library/` + 147/147 в `.air`).  
**Статус:** совместный аналитический пакет и предложения на согласование владельца (все новые предложения — `draft`, не утверждённые требования).

**Первичные отчёты трёх независимых треков:**
- [track1-runtime-metadata-audit.md](file:///G:/projects/air/docs/v2-roadmap-audit/track1-runtime-metadata-audit.md) — паритет контрактов, Scope/Isolation, аудит метаданных 147 скиллов, обрезка `4000` символов и 2-уровневый индекс (Antigravity).
- [track2-hermes-audit.md](file:///G:/projects/air/docs/v2-roadmap-audit/track2-hermes-audit.md) — read-only аудит самообучения Hermes (`AppData\Local\hermes`, 875 записей `.curator_ledger.jsonl`, 26 профилей) и моделей сосуществования Hermes ↔ AIR (Antigravity).
- [track3-policy-semantic-eval-audit.md](file:///G:/projects/air/docs/v2-roadmap-audit/track3-policy-semantic-eval-audit.md) — Policy Runtime & Schema v1 от реальных сценариев, единый Semantic Resolution, методика реальных model-in-the-loop dual-harness E2E и независимая критика Track 1/2 (Codex).

---

## 1. Покрытие всех 14 ожидаемых результатов (§26)

| № | Пункт §26 | Статус | Ключевой итог и источник |
|---:|---|---|---|
| 1 | Актуальная оценка состояния AIR | **Готово** | Skills Manager — рабочий v1 (147 скиллов, FTS5 + `bge-m3:latest`, MCP в Antigravity и Codex). Policy Runtime, Vocabulary, IR, Semantic Resolver, автоизвлечение `Session Directives` и реальные host-пробы — пока проект/частичный каркас ([Track 3 §1](file:///G:/projects/air/docs/v2-roadmap-audit/track3-policy-semantic-eval-audit.md)). |
| 2 | Проверка оставшихся замечаний прошлых ревью | **Готово** | Выявлены расхождение `load_skill()` vs `route_and_load()`, TOCTOU, отсутствие `scope_target` в `SkillOverlay`, `131` устаревший `source_uri` после миграции, неполная проверка `RecoveryPlan` и синтетический характер `CHK-09..11`. |
| 3 | Исправление подтверждённых дефектов | **Частично закрыто (`5be5bbf`)** | В коммите `5be5bbf` исправлены и покрыты тестами (68 тестов — OK): (a) единый нормативный контракт в `load_skill()` + `expected_content_hash` TOCTOU guard + throttled sync в MCP; (b) `SkillOverlay.scope_target` (`project_id`/`profile_id`) + изоляция `index.sqlite`; (c) обновление `source_uri` на месте при переносе между корнями (живой `sync-dir --force` прошёл 147/147). **Остаётся в A1:** сверка `RecoveryPlan` против `effective` overlay/policy/STAGED и строгая обязательность `session_id`. |
| 4 | Аудит фактической информативности метаданных skills | **Готово** | На 147 живых скиллах: `dependencies` `0/147`, `conflicts_with` `0/147`, `triggers` `0/147`, `exclusions` `0/147`, `aliases_ru_en` `0/147`, `domain_tags` `25/147` (`17.01%`), `references/*.md` `54/147` (`3 700` модулей). `triggers`/`exclusions` пока не вычисляются в runtime ([Track 1 §3](file:///G:/projects/air/docs/v2-roadmap-audit/track1-runtime-metadata-audit.md)). |
| 5 | Аудит изменений upstream skills, внесённых Hermes | **Готово** | Реальные данные в `AppData\Local\hermes` (875 записей `.curator_ledger.jsonl`, 26 профилей, `consolidation off`). Подтверждены локальные патчи bundled-навыков (`requesting-code-review`, `hermes-agent`, `sdlc-review`; с оговоркой Track 3 о необходимости 3-way diff против точного base release v3.2.0), происхождение `diagram-design-ru`/`meaning-first-communication` и `10` скиллов с `UNKNOWN_PROVENANCE` ([Track 2](file:///G:/projects/air/docs/v2-roadmap-audit/track2-hermes-audit.md)). |
| 6 | Оценка модульной индексации и Selective Loading | **Готово** | `70/147` скиллов длиннее `4000` символов (`56.65%` текста `SKILL.md` усечено), вместе с `3 700` модулями `references/` **90.67%** текстового объёма вне первичного dense-поиска (оговорка Track 3: объём текста ≠ 90.67% потери recall). 2-уровневый индекс (`skill` + `module`, `bge-m3`) займёт всего `~15–18 МБ` на 147 скиллов (`~102–126 МБ` на 1 000). Предложены arms `B` (global module retrieval) и `C` (precomputed module embeddings + Hybrid SelectiveLoader с RRF и обязательными модулями). |
| 7 | Автоматическое обогащение метаданных | **Предложение** | При импорте/обновлении генерировать **кандидатов** метаданных (`triggers`, `exclusions`, `aliases`, `dependencies`, `conflicts`, `capabilities`) со строгим разделением 4 уровней доверия: `explicit` → `deterministic` → `inferred` (гипотеза) → `verified/accepted`. Непревзойдённые гипотезы не становятся жёсткими гейтами и не правят upstream `SKILL.md`. |
| 8 | Развитие Semantic Resolver | **Предложение** | Двухэтапная гибридная модель ([Track 3 §3](file:///G:/projects/air/docs/v2-roadmap-audit/track3-policy-semantic-eval-audit.md)): (1) анализ при импорте только среди релевантных кандидатов (не `O(N²)`), хранение типизированных relation candidates с spans/hashes в SQLite; (2) runtime-вызов только для нерешённых существенных отношений с полным ключом кэша и обратной инвалидацией; недоступность → `BLOCKED_RESOLUTION` на зависимой ветке. |
| 9 | Развитие overlays и структурных преобразований | **Предложение** | Разделить цепочку: `Immutable Upstream Snapshots` → `Versioned Derived Artifacts` (split/merge/repair/compress с lineage many-to-many) → `Scoped Overlays` (`project_id`/`profile_id` + `base_hash`) → `Policy Resolution` → `Effective Instructions`. При обновлении upstream — 3-way diff (`old base / local / new upstream`) без молчаливого наложения старых патчей. |
| 10 | Полноценный Policy Runtime и Schema v1 | **Предложение** | Сценарный подход от 7 реальных кейсов (ledger continuity, write authority, independent verify_outcome, material conflict, 2 skills = 1 capability, user directive change, overlay update). Связь `Policy → operation/capability` (many-to-many с skills и tools). Узкий детерминированный Rule IR + JSON Schema + сравнительный spike **JsonLogic vs CEL vs малый typed evaluator** (с 4-значной логикой `TRUE/FALSE/UNKNOWN/ERROR`); OPA/Cedar только при доказанном отдельном authorization-сценарии ([Track 3 §2](file:///G:/projects/air/docs/v2-roadmap-audit/track3-policy-semantic-eval-audit.md)). |
| 11 | Концепция дальнейшей эволюции (Evidence-based Curator) | **Предложение** | Замкнутый цикл: `outcome evidence → root-cause diagnosis (10 классов причин) → hypothesis → candidate → isolated regression eval → accept/reject`. Защита редких навыков (частота ≠ бесполезность), запрет саморасширения нормативных полномочий агентом. Для Hermes↔AIR рекомендована **Модель 2 (Hermes proposals в staging AIR)** при запрете прямых shared-записей. |
| 12 | Экспериментальный план и критерии приёмки | **Предложение** | Реальные **model-in-the-loop dual-harness E2E** (Codex Desktop + Antigravity) на frozen holdout-корпусе (RU/EN) со справедливым baseline **N** (штатный Progressive Disclosure, а не сравнение со всеми `references/` целиком!) и абляциями **A / B / C / D**. Раздельные метрики retrieval, delivery (`MODEL_CONTEXT_UNKNOWN` при отсутствии наблюдения), compliance и полных токенов за задачу ([Track 3 §4](file:///G:/projects/air/docs/v2-roadmap-audit/track3-policy-semantic-eval-audit.md)). |
| 13 | Обоснованный Roadmap | **Готово** | 5 параллельно-зависимых треков **A1/A2 → B → C → D → E** без откладывания Policy Runtime до «идеального» Skills Manager (см. §2 ниже). |
| 14 | Перечень решений на согласование владельца | **Готово** | 8 конкретных решений, без которых нельзя менять границы/семантику/автономность (см. §3 ниже). |

---

## 2. Дорожная карта (Roadmap) с зависимостями и параллелизмом

```text
[A1: Runtime Hardening] ──► [A2: Real Dual-Harness Model-in-the-Loop E2E Baseline (N vs A)]
        │                                     ▲
        ├── (параллельно) ──► [B: 2-Level Module Index + Hybrid Loader + Metadata Candidates (Arms B/C)]
        │                                     │
        ├── (параллельно) ──► [C: Policy Runtime & Schema v1 Spike (JsonLogic vs CEL) + Vertical Slice]
        │                                     │
        │                                     ▼
        └──────────────────► [D: Unified Semantic Resolution & Cache/Invalidation]
                                              │
                                              ▼
                             [E: Derived Structural Transforms + 3-Way Update + Hermes Proposals + Curator]
```

- **A1 (немедленно, без новых архитектурных утверждений):** закрыть оставшиеся мелкие дефекты контракта (`RecoveryPlan` сверка против `effective` overlay/policy/STAGED, обязательность `session_id` для sessionful-операций, воспроизводимые регрессии по `security`/`rollback`/races).
- **A2 (параллельно с A1, приёмка после A1):** собрать изолированный frozen holdout (RU/EN) и провести честный **model-in-the-loop** baseline **N** (штатный Progressive Disclosure) vs **A** (текущий AIR) в **Codex Desktop** и **Antigravity**.
- **B (параллельно с C):** реализовать и сравнить на holdout 2-уровневый индекс (`skill` + `module`, Arm **B**) + Hybrid `SelectiveLoader` с предвычисленными эмбеддингами и обязательными модулями (Arm **C**) + извлечение кандидатов метаданных (`inferred`).
- **C (не откладывать после B!):** провести исполняемый spike **JsonLogic vs CEL vs typed evaluator** на 7 реальных сценариях, согласовать **Schema v1** и собрать сквозной вертикальный срез `Policy require verify_outcome → выбор skill/tool → delivery → независимое доказательство результата → recovery`.
- **D (примитивы параллельно с B/C, нормативное применение после C):** общий слой `relation candidates`, spans/provenance, кэш с обратной инвалидацией и эскалация.
- **E (после A1 + C + D):** производные структурные преобразования (3-way diff при обновлении upstream), приём proposals из Hermes в staging AIR и Evidence-based Curator.

---

## 3. 8 существенных решений, требующих согласования владельца

Ни одно из этих решений не применяется молча — выберите направление (или отложите нужные пункты):

1. **Идентичность `scope` и `session_id`:** требовать ли от адаптеров явные `project_id`, `profile_id` и уникальный `session_id` (отклоняя sessionful-операции без них вместо общего `"default"`), и как делить состояние между родителем и субагентами?
2. **Профили доверия к `source roots`:** сохраняем ли текущий режим (`skills/` и `skills-library/` — доверенные для правок активных скиллов, любые новые → `staged`) или вводим отдельные профили доверия (`trusted_local` / `staging_external` / `hermes_proposals`) с разными гейтами (`SkillSpector`, functional eval, compatibility)?
3. **Семантика Policy Runtime (Schema v1):** утверждаем ли старт со сценарного spike **JsonLogic vs CEL** и 4-значной логики `applies_if` (`TRUE/FALSE/UNKNOWN/ERROR`) + `require operation/outcome` (отложив `permit` до реального кейса, где его нельзя выразить через `require`/`forbid`)?
4. **Semantic Resolver (модель, бюджет, автономия):** какую модель/бюджет допускаем для offline-анализа при импорте и редких runtime-конфликтов, и подтверждаем ли жёсткое правило: *вывод LLM-резолвера — только гипотеза (`inferred`), без права автономно расширять полномочия*?
5. **Приоритеты retrieval и ресурсы 2-уровневого индекса:** согласны ли выделить `~15–20 МБ` (на 147 скиллов; `~100–130 МБ` на 1 000) под предвычисленные модульные эмбеддинги `bge-m3` для Arms B/C, и какие целевые модели/effort фиксируем для реальных model-in-the-loop E2E в Codex и Antigravity?
6. **Модель эволюции скиллов (`Derived` + `Scoped Overlays` + 3-way diff):** утверждаем ли разделение *производных оптимизированных версий* и *локальных scoped overlays* с 3-way diff при обновлении upstream (при конфликте — сохраняем `last-known-good` и создаём `candidate`)?
7. **Граница Hermes ↔ AIR:** утверждаем ли **Модель 2** (Hermes генерирует предложения в staging AIR, без прямой записи в канон AIR и без совместной записи в одни файлы) и запрет на автономный `hard-delete`/автослияние в Curator?
8. **Порядок запуска следующих работ:** запускаем ли сразу **A1 + подготовку A2 (frozen holdout)** параллельно с **C (Policy spike по 7 сценариям)** и **B (прототип 2-уровневого индекса)**, либо выбираете более узкий первый фокус?
