# Track C — Отчёт по исполняемому spike Policy Runtime и Schema v1

Дата: 2026-12-13. Среда: Python 3.11.15 (pure stdlib, 0 сторонних зависимостей).
Артефакты: [`run_policy_spike.py`](file:///G:/projects/air/spikes/policy_runtime/run_policy_spike.py), [`spike_results.json`](file:///G:/projects/air/spikes/policy_runtime/spike_results.json).
Границы: `src/air_runtime/`, `tests/`, `evals/`, `~/.agents/` не изменялись.

## 1. Итоги проверки

Оба реализованных в spike движка прошли полный набор проверок на идентичных входах:
- **Таблица истинности (4-значная логика + модальности):** `35/35` для `JsonLogic4` и `35/35` для `TypedCEL`.
- **7 нормативных сценариев Track 3 §2 (включая сквозной вертикальный срез S3):** `7/7` для `JsonLogic4` и `7/7` для `TypedCEL`.

## 2. Сравнение движков: JsonLogic4 vs TypedCEL vs OPA/Cedar

| Критерий | JsonLogic4 (spike) | TypedCEL (spike) | OPA / Rego (внешний) | Cedar (внешний) |
|---|---|---|---|---|
| **Пройдено truth-table / сценарии** | `35/35`, `7/7` | `35/35`, `7/7` | — (не запускался в spike) | — (не запускался в spike) |
| **Задержка p50 / p95 (500 итераций)** | `19.3 мкс` / `20.2 мкс` | `16.7 мкс` / `17.8 мкс` (с compile cache) | Внешний runtime / IPC / Wasm | Rust FFI / внешний сервис |
| **Сложность кода (LOC в spike)** | `114` строк | `236` строк (lexer + parser + AST) | Внешний бинарник / Go / Wasm | Внешний Rust runtime |
| **Диагностика ошибок** | JSON-путь узла (`$.and[1]`), код `TYPE_MISMATCH` | Позиция в строке (`pos:N`), код `SYNTAX_ERROR` / `TYPE_MISMATCH` / `UNKNOWN_FUNC` | Rego eval/type errors; `undefined` требует отдельного контракта | Schema validation, но нет `UNKNOWN` partial-state |
| **Сериализация и переносимость** | Нативный JSON (тривиальный обмен между Python/JS/Rust) | Строка выражения + требуется парсер на каждом языке | Rego-файлы | Cedar policy DSL |
| **Выразительность для Schema v1** | Достаточна при расширении (`norm_path`, `contains`, строгая типизация) | Высокая, читаемый синтаксис для авторов правил, статический compile-check | Избыточна для authorization, не решает obligations/delivery | Только `permit`/`forbid` authorization; нет `REQUIRE` obligations |
| **Зависимости и daemon** | 0 зависимостей, pure stdlib | 0 зависимостей, pure stdlib | Нарушает принцип «без daemon / лишнего runtime» | Требует биндинги / FFI |

## 3. Поведение `UNKNOWN` и `ERROR` по модальностям

В обоих движках реализована единая 4-значная семантика (`TRUE`, `FALSE`, `UNKNOWN`, `ERROR`), где `FALSE && UNKNOWN -> FALSE`, `TRUE || UNKNOWN -> TRUE`, а `ERROR` (несовпадение типов, например `bool == int`, невалидный узел или синтаксис) распространяется немедленно и не маскируется short-circuiting.

| Модальность | `TRUE` | `FALSE` | `UNKNOWN` (отсутствует факт) | `ERROR` (ошибка типа / схемы) |
|---|---|---|---|---|
| **FORBID** | `BLOCKED_FORBID` (операция запрещена) | `NO_EFFECT` | `BLOCKED_UNKNOWN` (fail-closed: блокировать зависимую операцию до получения факта) | `BLOCKED_ERROR` (fail-closed + диагностика) |
| **REQUIRE** | `OBLIGATION_ACTIVE` (обязательство до completion) | `NO_EFFECT` | `OBLIGATION_UNRESOLVED` (блокирует завершение, требует разрешения факта) | `BLOCKED_ERROR` (блокирует + диагностика) |
| **PREFER** | `PREFERENCE_APPLIED` (повышает ранг кандидата) | `NO_EFFECT` | `PREFERENCE_SKIPPED` (безопасный пропуск с объяснением) | `PREFERENCE_SKIPPED` (безопасный пропуск + диагностика) |
| **PERMIT** | `AIR_PERMITTED` (только при `host_authorized=True`; при отказе хоста -> `NOT_PERMITTED`) | `NO_EFFECT` | `NOT_PERMITTED` (fail-closed: не выдаёт разрешение и никогда не обходит host authority) | `NOT_PERMITTED` (fail-closed + диагностика) |

## 4. Покрытие 7 нормативных сценариев (Track 3 §2)

1. **S1 — Непрерывность tracked-задачи:** `REQUIRE reconcile_existing_ledger` выбирает допустимую реализацию (`tool:update_steps` вместо `skill:goal-fidelity-execution` по стоимости) при известных фактах; при отсутствии `task.requires_tracking` переходит в `UNRESOLVED_OBLIGATIONS`.
2. **S2 — Запись при ограниченной host authority:** `norm_path` канонизирует Windows-пути с `..`; `FORBID` блокирует запись без `user.authorized`, а отказ хоста (`host_authorized=False`) даёт `BLOCKED_HOST` даже при активном `PERMIT` на уровне `SESSION_DIRECTIVE`.
3. **S3 — Независимое подтверждение результата (вертикальный срез):** Policy (`REQUIRE verify_outcome`) -> подбор реализации (`tool:pytest_runner`) -> исполнение -> независимый валидатор проверяет `artifact_sha256` (сам факт вызова инструмента недостаточен) -> при дрейфе ревизии (`rev-1 -> rev-2`) фиксируется необходимость recovery.
4. **S4 — Материальный конфликт инструкций:** при неразрешённом конфликте зависимая операция получает `BLOCKED_RESOLUTION`.
5. **S5 — Два навыка на одну capability:** правило требует `capability="code_review"` без привязки к ID навыка; `PREFER` переключает выбор с `skill:review_a` (дешевле) на `skill:review_b`.
6. **S6 — Смена директивы в середине сессии:** рост `directive_revision` (`1 -> 2`) срабатывает на правило уровня `CURRENT_USER` (`FORBID`), не позволяя перенести прежнее разрешение `ALLOWED` на новую ревизию.
7. **S7 — Обновление overlay/upstream:** расхождение `overlay.base_hash != upstream.hash` детерминированно блокирует применение (`BLOCKED_FORBID`).

## 5. Рекомендация по Schema v1 (на утверждение владельца)

1. **Предикатный слой (гибридный путь: CEL-синтаксис + компиляция в JsonLogic4-IR или единый TypedCEL с JSON-сериализацией AST):**
   - Для **runtime-ядра и хранения IR** использовать строгий 4-значный `JsonLogic4` (или сериализованный AST), так как он уже фигурирует в ADR-014, не требует парсеров в других языках и занимает `114` LOC при `~20 мкс` на оценку.
   - Для **авторского синтаксиса правил** использовать `TypedCEL` (или компилятор `TypedCEL -> JsonLogic4 IR`), так как JSON-деревья неудобны для ручного ревью и диффов.
   - **OPA/Rego и Cedar не брать** в Schema v1: оба требуют внешний runtime/FFI, при этом Cedar не покрывает `REQUIRE` obligations и композицию навыков/инструментов.
2. **Обязательный Vocabulary & Normalization до продакшена:**
   - Вынести строгую схему типов (`FactType`: `bool`, `int`, `float`, `str`, `path`, `list[str]`) и чистую нормализацию параметров (`norm_path`, единицы измерения) в контракт Schema v1, сохраняя запрет неявного приведения `bool == int`.
3. **Решение по `PERMIT`:**
   - **Отложить включение `PERMIT` в production Schema v1** до появления подтверждённого сценария исключений поверх `FORBID`. В текущей архитектуре `FORBID` + `REQUIRE` + `PREFER` полностью закрывают все 7 сценариев, тогда как `PERMIT` добавляет сложную матрицу приоритетов (`FORBID` vs `PERMIT` по `ScopeLevel`) и риск ошибочной трактовки отсутствия запрета как разрешения хоста. Если `PERMIT` всё же вводится, его инвариант должен быть жёстким: *fail-closed на `UNKNOWN`/`ERROR` и безусловное подчинение `host_authorized`*.
