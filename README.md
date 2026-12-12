<!-- @style: ./docs/air.css -->
<!-- @script: ./docs/air.js -->

# AIR · Agent Instruction Runtime

**Артефакты архитектуры, ADR и прототипа v1 · редакция 2026-12-12 · Dual-harness: Codex Desktop (Windows) + Antigravity**

AIR v1 реализуется по модели **«сначала рабочий прототип, затем eval»** (`INT-01`, трекинг в EFER-проекте `AIR`, `project_id: 07191aca-08cd-4102-93ca-68cf8ba86902`). `AIR Core` остаётся единым владельцем `Policy`, `Conflict Resolution`, `Session State`, `Delivery` и `Host Adapters` независимо от harness, а подсистема **Skills Manager** обеспечивает импорт, реестр, гибридную маршрутизацию (`SQLite FTS5` + локальный `Ollama /api/embed` + опциональный тонкий `stdio MCP`) и цепочку активации до `loaded`. `DEFERRED SCHEMA GATE` для `Schema v1` остаётся открытым до отдельного решения пользователя.

<div class="air-kpi-row" aria-label="Текущее состояние документации">
  <div class="air-kpi"><strong>ACTIVE v1</strong>Прототип + Skills Manager</div>
  <div class="air-kpi"><strong>EFER AIR</strong>07191aca-08cd-4102-93ca-68cf8ba86902</div>
  <div class="air-kpi"><strong>DEFERRED</strong>Schema v1 Gate</div>
  <div class="air-kpi"><strong>DUAL-HARNESS</strong>Codex + Antigravity</div>
</div>

## Начало работы

**Актуальный рабочий контекст:** [`HANDOFF_CURRENT_RU.md`](HANDOFF_CURRENT_RU.md). Правила оформления документации: [`skills/mdstyled-documentation/SKILL.md`](skills/mdstyled-documentation/SKILL.md).


1. Прочитать [`docs/01_ARCHITECTURE_RU.md`](docs/01_ARCHITECTURE_RU.md), [`docs/02_ADR_RU.md`](docs/02_ADR_RU.md), [`docs/07_GLOSSARY_RU.md`](docs/07_GLOSSARY_RU.md).
2. Исполнить **только экспериментальное задание** [`docs/05_EXPERIMENTAL_TZ_RU.md`](docs/05_EXPERIMENTAL_TZ_RU.md). Оно включает host probes R1–R9, карту H1–H24 и evidence-first workflow с локальными blockers.
3. Для будущего этапа есть [`docs/10_IMPLEMENTATION_DRAFT_TZ_RU.md`](docs/10_IMPLEMENTATION_DRAFT_TZ_RU.md). Статус DRAFT: само по себе не разрешает разработчику определить спорную Schema v1 или изменить Shared Policy.
4. При чтении результатов пользоваться цепочками [`docs/04_EVIDENCE_CHAINS_RU.md`](docs/04_EVIDENCE_CHAINS_RU.md) и [`docs/03_USE_CASES_RU.md`](docs/03_USE_CASES_RU.md), а решения о reuse проверять по [`docs/06_REUSE_MATRIX_RU.md`](docs/06_REUSE_MATRIX_RU.md).


Схемы и настройка визуального чтения: [**Визуальное оформление MdStyled**](docs/README_VISUAL_PREVIEW_RU.md).

## Карта рабочих файлов

| Путь | Назначение |
|---|---|
| `HANDOFF_CURRENT_RU.md` | Самодостаточный checkpoint и следующий проверяемый шаг |
| `skills/mdstyled-documentation/SKILL.md` | Регламент HTML/CSS/JS и диагностики MdStyled |
| `docs/README_VISUAL_PREVIEW_RU.md` | Как открыть визуальную документацию в MdStyled, офлайн CSS/JS |
| `docs/01_ARCHITECTURE_RU.md` | Архитектура AIR Core и Host Adapter, диаграммы resolver/delivery |
| `docs/02_ADR_RU.md` | Согласованные и открытые решения |
| `docs/03_USE_CASES_RU.md` | Проблемы, use cases, ожидаемое поведение |
| `docs/04_EVIDENCE_CHAINS_RU.md` | Предыдущие гипотезы/наблюдения и ограничения доказательств |
| `docs/05_EXPERIMENTAL_TZ_RU.md` | **Текущее исполняемое ТЗ экспериментов**, R1–R9 / H1–H24 |
| `docs/06_REUSE_MATRIX_RU.md` | Готовые компоненты для адаптации и ссылки на исходные исследования |
| `docs/07_GLOSSARY_RU.md` | Нормативная терминология |
| `docs/08_CONSENSUS_CONFIDENCE_RU.md` | Консенсус и уровни технической подтверждённости |
| `docs/09_UNAPPLIED_PROPOSALS_RU.md` | Открытые предложения Sol-6, не применённые к архитектуре |
| `docs/10_IMPLEMENTATION_DRAFT_TZ_RU.md` | **Черновик** разработки после закрытия gates, с диаграммой зависимостей |
| `skills/instruction-conflict-resolution/SKILL.md` | **Адаптированный skill**, v0.2.0, для эскалированных конфликтов |
| `skills/instruction-conflict-resolution/MIGRATION_NOTES.md` | Исходник, изменения и ограничения проверок skill |
| `changes/APPLIED_instruction_conflict_resolution.patch` | Применённый patch исходного SKILL.md, отдельно от предложений |
| `proposals/*.patch` | Семь **непринятых** архитектурных патчей к исторической baseline |

## Консенсус и замороженные решения

- Policy задаёт нормативные ограничения; Skill задаёт процедуру и последовательность работы (без правки upstream `SKILL.md`, через overlays).
- Архитектура harness-agnostic; целевой контур v1 — dual-harness: **Codex Desktop (Windows)** и **Antigravity**.
- `AIR Core` единолично владеет `Policy`, `Conflict Resolution`, `Session State`, `Delivery` и `Host Adapters`; `Skills Manager` встроен как подсистема (`SQLite FTS5` + `Ollama /api/embed` + опциональный тонкий `stdio MCP`, без тяжёлых демонов и внешних БД).
- Отдельный дешёвый Semantic Resolver вызывается на неразрешимых структурно отношениях при отсутствии валидного cached decision. Невалидность или недоступность вызывает локальную блокировку.
- `instruction-conflict-resolution` использует **один Shared Policy contract, передаваемый Host Adapter**. В репозитории skill адаптирован, **Shared Policy не менялся**; требуется R8 runtime proof.
- Семантика Schema v1 (`parameters`, `permit`, `applies_if`, unknown facts, literals, `require operation`) **DEFERRED**.
- Две линии ТЗ существуют одновременно: эксперименты = CURRENT; реализация = DRAFT.

## Происхождение материалов и ограничения

Репозиторий содержит текущие архитектурные решения, план экспериментов, обзор исторических наблюдений и патчи, перечисленные выше. Исторические наблюдения собраны в [`docs/04_EVIDENCE_CHAINS_RU.md`](docs/04_EVIDENCE_CHAINS_RU.md). Первичные журналы предыдущих запусков здесь не опубликованы: их результаты нельзя считать независимой проверкой AIR. История Git отражает развитие документов, а не результаты испытаний AIR.

Запрещено в ходе экспериментального задания менять production-проекты, существующие native Agent Profiles, Shared Policy или глобальный bootstrap без явного разрешения, снимка состояния и rollback. Семь unapplied архитектурных предложений нельзя считать утверждёнными только потому, что они лежат в Git.
