<!-- @style: ./docs/air.css -->
<!-- @script: ./docs/air.js -->

# AIR — актуальный handoff

**Актуализация:** 2026-12-12. **Стадия:** активная разработка прототипа AIR v1 (`INT-01` + подсистема `Skills Manager`, подход «сначала прототип, затем eval»). **Трекинг требований и проверок:** EFER-проект `AIR` (`07191aca-08cd-4102-93ca-68cf8ba86902`). Dual-harness E2E (Codex Desktop Windows + Antigravity) ещё не завершён.

## Продолжение работы

1. Проверить `git status --short` и `git log -4 --oneline`.
2. Прочитать [README](README.md), [архитектуру](docs/01_ARCHITECTURE_RU.md), [ADR](docs/02_ADR_RU.md), [словарь](docs/07_GLOSSARY_RU.md) и [статусы согласования](docs/08_CONSENSUS_CONFIDENCE_RU.md).
3. Рабочие задания: [эксперименты R1–R9 / H1–H24](docs/05_EXPERIMENTAL_TZ_RU.md) и реализация прототипа v1 (`AIR Core` + `Skills Manager` на `SQLite FTS5` + `Ollama /api/embed` + опциональный тонкий `stdio MCP`) с последующим eval по 7 пилотным сценариям и dual-harness проверке (EFER-проект `AIR`, `07191aca-08cd-4102-93ca-68cf8ba86902`). [ТЗ реализации](docs/10_IMPLEMENTATION_DRAFT_TZ_RU.md) остаётся в статусе DRAFT для спорных расширений `Schema v1`.
4. Для доказательных ограничений читать [use cases](docs/03_USE_CASES_RU.md) и [исторические наблюдения](docs/04_EVIDENCE_CHAINS_RU.md). Для поиска готовых компонентов — [матрицу reuse](docs/06_REUSE_MATRIX_RU.md).
5. Для изменения оформления применять [skill по MdStyled](skills/mdstyled-documentation/SKILL.md) и [инструкцию просмотра](docs/README_VISUAL_PREVIEW_RU.md).
6. После правок запускать `python tools/verify_package.py` и `git diff --check`, обновлять `SHA256SUMS` после окончательного изменения отслеживаемых файлов.

## Согласованные границы

- **Policy** задаёт нормы: что запрещено, обязательно, разрешено и при каких условиях. **Skill** задаёт процедуру достижения результата; редактирование upstream `SKILL.md` запрещено (используются overlays).
- Архитектура **harness-agnostic**. В v1 зафиксирован dual-harness контур: **Codex Desktop (Windows)** и **Antigravity**. `AIR Core` остаётся единым владельцем `Policy`, `Conflict Resolution`, `Session State`, `Delivery` и `Host Adapters`; `Skills Manager` встроен как подсистема `AIR Core` (`retrieved → selected → exposed → loaded → applied`, основная метрика активации `loaded`, `Selection Gate`).
- Разрешены встраиваемый `SQLite FTS5`, вызовы уже запущенного локального `Ollama /api/embed` и опциональный тонкий `stdio MCP`; тяжёлые фоновые демоны и внешние серверы БД запрещены (`ADR-014`).
- `Global + Project + Agent` (GPA) разрешаются отдельно от пользовательских `Session Directives`. Semantic Resolver вызывается для неоднозначных отношений и валидирует результат; недостоверный cache и ошибка резолюции не считаются доказательством совместимости.
- Canonical Sources, Vocabulary, Rules, IR, Conflict Decisions, Delivery Plan, Payload, Session State и Trace разделены. Host native sources не дублируются через AIR.
- [Skill разрешения конфликтов](skills/instruction-conflict-resolution/SKILL.md) использует один предоставленный Host Adapter контракт Shared Policy. Изменение Shared Policy в данное задание не входит.
- Значения `parameters`, `permit`, `applies_if`, `require operation`, unknown facts и literals для Schema v1 остаются **НЕ СОГЛАСОВАНЫ**.
- Семь [архитектурных предложений P01–P07](docs/09_UNAPPLIED_PROPOSALS_RU.md) остаются **PROPOSED / UNAPPLIED**; их патчи хранятся в `proposals/`.

## Ограничения исполнения

Эксперименты проводить изолированно, с проверяемым состоянием host и rollback. Не изменять production-профили, native policies, Shared Policy или глобальный bootstrap без отдельного утверждения. Не начинать разработку спорной Schema v1, не переносить результаты других проектов на AIR без проверки. Отчёты о прошлых запусках из [исторических наблюдений](docs/04_EVIDENCE_CHAINS_RU.md) являются вторичными сведениями: первичные логи не входят в репозиторий и не доказывают работоспособность AIR.

## Текущее следующее действие

Довести рабочий прототип AIR v1 + Skills Manager (`SQLite FTS5` + `Ollama /api/embed` + dual-harness адаптеры Codex Desktop Windows и Antigravity), прогнать 7 пилотных сценариев и dual-harness верификацию, а также синхронизировать статусы и свидетельства в EFER-проекте `AIR` (`07191aca-08cd-4102-93ca-68cf8ba86902`). При технической неопределённости фиксировать конкретный blocker без преждевременного `DONE`.
