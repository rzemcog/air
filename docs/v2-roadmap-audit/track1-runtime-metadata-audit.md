# Track 1: Эмпирический аудит рантайма, изоляции и метаданных AIR (v2 Roadmap)

**Базовый срез:** `G:\projects\air` (`HEAD 51b1be3bbef90c675aca9187709c8e4f7143e7b3`), live-реестр `C:\Users\EgL\.agents\.air\` (`registry.sqlite`, `index.sqlite`, `source_roots.json`, `sessions/`), каталоги `C:\Users\EgL\.agents\skills\` и `C:\Users\EgL\.agents\skills-library\`.  
**Характер документа:** read-only аудит; разделы 1, 2, 3, 6 и 8. Проверенные факты отделены от инженерных предложений/гипотез.

---

## 1. Contract Parity: `route_and_load()` vs `load_skill()` vs `mcp_server.py` vs `cli.py`

### 1.1 Прямой обход инвариантов в `AIRCore.load_skill()` и `AIRMcpServer._tool_load_skill()`

| Инвариант / механизм | `route_and_load()` + `SelectionGate.select()` | `AIRCore.load_skill()` / `AIRMcpServer._tool_load_skill()` | Статус паритета |
|---|---|---|---|
| Lifecycle (`ACTIVE`) и `overlay_disabled` | Проверяется в `selection_gate.py:199-205` | Проверяется в `core.py:798-804` (при `allow_inactive=False`) | Паритет (при `allow_inactive=False`) |
| `FORBID` policy rules | Проверяется в `selection_gate.py:211-274` | Проверяется в `core.py:807-818` | Паритет |
| `NativeAuthorityGuard` | Проверяется в `core.py:618-628` | Проверяется в `core.py:836-844` | Паритет |
| **`dependencies` (обязательные зависимости)** | Транзитивное BFS-разрешение и блокировка `BLOCKED_RESOLUTION` при отсутствии/конфликте/forbid (`selection_gate.py:576-687`) | **Не проверяется и не загружается** (`core.py:780-870` ни разу не обращается к `pkg.dependencies`) | **Разрыв контракта** |
| **`REQUIRE` policy rules и `REQUIRE` vs `FORBID`** | Обязательное включение/постпроверка и `BLOCKED_RESOLUTION` / `BLOCKED_NATIVE_CONFLICT` (`selection_gate.py:224-260, 294-388, 709-735`) | **Полностью игнорируется**: цикл в `core.py:807-810` пропускает всё, кроме `PolicyModality.FORBID` | **Разрыв контракта** |
| **`conflicts_with`** | Проверяется на выбранном наборе и зависимостях (`selection_gate.py:531-538, 671-677, 696-698`) | **Не проверяется**, включая конфликты с уже загруженными в `session_state.loaded_skills` навыками | **Разрыв контракта** |
| **`AgentProfile` (`allowed_scopes`, `domain_tags`, `allow_out_of_profile`)** | Фильтрует политики по `allowed_scopes` и кандидатов по профилю (`selection_gate.py:52-56, 177, 277-287`) | **Параметр `profile` отсутствует** (`core.py:780-791`); `loader.load()` использует дефолт `scope_chain=(GLOBAL, PROJECT, AGENT)` (`loader.py:86`) | **Разрыв контракта** |
| **Предварительная резолюция и трассировка** | Записывает `RETRIEVED`, `SELECTED`, `EXPOSED`, `LOADED` (`core.py:679-760`) | **Не требует** prior `air_search_skills`; пишет только `EXPOSED` и `LOADED` (`core.py:852-869`) | **Разрыв контракта** |

Дополнительно в `mcp_server.py` и `cli.py`:
- `cli.py:168-175` при запуске `mcp-serve` создаёт `AIRCore` с `policies=()` (в памяти пусто; политики не персистятся в SQLite).
- `AIRMcpServer._tool_search_skills()` (`mcp_server.py:234-241`) по `profile_tags` строит временный `AgentProfile(profile_id="mcp", name="mcp", domain_tags=...)`, не позволяя передать `allowed_scopes`, `allow_out_of_profile` или реальный `profile_id`.
- `AIRMcpServer._tool_load_skill()` (`mcp_server.py:330-346`) не принимает `profile`, `policies`, `scope_chain`, `expected_content_hash` / `index_revision`.

### 1.2 TOCTOU между `air_search_skills` и `air_load_skill`

Подтверждённые сценарии рассинхронизации между вызовом `air_search_skills` и последующим `air_load_skill`:
1. **Смена активной версии без пина (`version=None`):** `air_load_skill` объявляет `version` опциональным (`mcp_server.py:53-56, 334`). Если `version` не передан, `core.py:793` вызывает `get_effective_skill(skill_id, version=None, active_only=True)` — при активации новой версии между поиском и загрузкой будет загружен **новый `content_hash` и новое тело**, не проходившее `SelectionGate`.
2. **Мутация overlays при неизменном `content_hash`:** `content_hash` хеширует только файлы снапшота (`parser.py:358`), тогда как `get_effective_skill()` (`registry.py:1012-1080`) подмешивает `overlays` на чтении (`extra_aliases`, `extra_exclusions`, `extra_instructions`, `disabled`). Если overlay изменён после `air_search_skills`, `air_load_skill` даже с переданным `version` загрузит изменённый `body` при том же `content_hash` (или упадёт с `PermissionError` при `disabled=True`).
3. **Асинхронность auto-sync на диске:** `_tool_search_skills()` вызывает `self.core.sync_from_source_dir(trust_new=False, force=False)` (`mcp_server.py:246-247`), а `_tool_load_skill()` — **нет** (`mcp_server.py:330-348`). Прямой `air_load_skill` после правки/удаления файла на диске отдаёт устаревший снапшот из `registry.sqlite`.
4. **Изменение политик / lifecycle:** переход в `STALE`/`ARCHIVED` или добавление `FORBID` блокируется в `load_skill()` (`core.py:799-818`), но появление `REQUIRE`-политики или смена `AgentProfile` игнорируются.

---

## 2. Scope & Isolation Audit

### 2.1 Модель `SkillOverlay` и утечка через общий индекс

- **Факт (код):** `SkillOverlay` (`models.py:135-146`) и таблица `overlays` (`registry.py:151-160`) содержат поля: `overlay_id`, `skill_id`, `scope` (`global | project | agent`), `extra_aliases`, `extra_exclusions`, `extra_instructions`, `disabled`, `created_at`.
- **Отсутствующие поля:** `project_id` и `profile_id` / `agent_id` **отсутствуют**.
- **Следствие 1 (межпроектная/межагентная коллизия):** `get_effective_skill()` (`registry.py:1015, 1021-1030`) отбирает все overlays с `scope in scope_chain` без фильтрации по проекту или агенту. Любой `Scope.PROJECT` overlay проекта A применяется к проекту B при общем `~/.agents/.air/registry.sqlite`.
- **Следствие 2 (утечка в общий `index.sqlite`):** `SkillIndex.sync_from_registry()` (`indexer.py:272-274`) вызывает `registry.get_effective_skill(pkg.skill_id, active_only=False)` с дефолтным `scope_chain=(Scope.GLOBAL, Scope.PROJECT, Scope.AGENT)`. В результате `PROJECT`/`AGENT` overlays (включая `disabled=True`, `extra_aliases`, `extra_instructions`) попадают в единые таблицы `skill_docs`, `skill_fts`, `skill_vectors` для всех проектов и агентов.

### 2.2 `SessionStateStore`, `AIRCore` и split-root (`skills/` + `skills-library/`)

- **Сессии и трасса:** `SessionStateStore` (`session.py:146-156`) и `TraceLogger` (`session.py:359-364`) привязаны к единому `workspace_dir` (`C:\Users\EgL\.agents\.air`). `SessionState` (`session.py:79-89`) не хранит `project_id`, `workspace_dir` или `profile_id`. В `mcp_server.py:62, 336, 389` `session_id` по умолчанию равен `"default"` — разные проекты/агенты без явного уникального `session_id` перезаписывают один файл `default_37a8eec1ce.json` (в live `sessions/` сейчас 5 файлов: `default.json`, `air-codex-review-20261213.json`, `air-review-d61e695_13104ce1d7.json`, `e2e-oop-02.json`, `e2e-ru-01.json`).
- **Политики:** `AIRCore.policies` (`core.py:269`) существует только в памяти процесса; таблицы политик в `registry.sqlite` нет.
- **Split-root на практике (`skills/` + `skills-library/`):**
  - В live `C:\Users\EgL\.agents\.air\source_roots.json` заданы оба корня: `skills` и `skills-library`.
  - На диске: `11` навыков в `skills/` и `136` навыков в `skills-library/` (всего `147`).
  - В `core.py:357-368` `sync_from_source_dir()` объединяет оба корня в один плоский словарь `by_skill_id` без разделения ролей (`core` vs `library`).
  - **Подтверждённый баг метаданных при переносе между корнями:** в `registry.sqlite` (`active_versions`, `N=147`) поле `source_uri` всё ещё указывает на `skills/` у **142** навыков и на `skills-library/` только у **5** навыков (причина: при совпадении `content_hash` в `core.py:457-458` ветка `unchanged += 1` не обновляет `source_uri`). В результате 131 перенесённый навык имеет устаревший `source_uri` в `registry.sqlite`.

---

## 3. Empirical Metadata Audit (все 147 live-навыков)

Live-состояние `C:\Users\EgL\.agents\.air\registry.sqlite`: `149` строк в `skill_versions` (`147` `active`, `2` `staged` — старые версии `air-skills-management` `1.0.0` и `1.0.1` при активной `1.0.2`), `147` уникальных `skill_id`, `0` записей в `overlays`, `0` в `security_scans`, `0` в `rolled_back_hashes`.

### 3.1 Полнота полей метаданных (`N = 147` активных навыков)

| Поле (`SkillPackage` / таблица) | Непустых навыков | Доля (%) | Примечание по фактическому содержимому |
|---|---:|---:|---|
| `dependencies` | **0** | **0.00%** | 0 рёбер зависимостей во всём корпусе |
| `conflicts_with` | **0** | **0.00%** | 0 рёбер конфликтов во всём корпусе |
| `triggers` | **0** | **0.00%** | Не заполнено ни в одном навыке |
| `exclusions` | **0** | **0.00%** | Не заполнено ни в одном навыке |
| `aliases_ru_en` | **0** | **0.00%** | Не заполнено ни в одном навыке |
| `domain_tags` (через `_extract_domain_tags`) | **25** | **17.01%** | Извлекаются из frontmatter/nested `metadata` (`tags`/`category`/`domains`/`domain_tags`) |
| `provenance` (исключая `frontmatter`, все ключи) | **147** | **100.00%** | Во всех 147 заполнены системные ключи (`source_dir`, `body_headings`, `frontmatter`, `file_count`, `snapshot_path`, `source_uri`) |
| `modules` (`references/*.md` секции) | **54** | **36.73%** | Всего `3,700` `SkillModule` чанков (из `350` `.md` файлов) |
| `scripts` | **16** | **10.88%** | — |
| `assets` | **6** | **4.08%** | — |

### 3.2 Оценка `triggers` и `exclusions` в рантайме

- **Проверенный факт:** `triggers` и `exclusions` (включая `extra_exclusions` в `SkillOverlay`) **только парсятся и хранятся, но никогда не вычисляются в рантайме**:
  - Парсятся в `parser.py:397-398`.
  - Хранятся в `registry.py:127-128, 156, 225-226, 546-547` и объединяются в `get_effective_skill()` (`registry.py:1032, 1043-1045, 1070-1071`).
  - В `indexer.py`, `selection_gate.py`, `loader.py` и `core.py` **нет ни одного обращения** к `triggers` или `exclusions`. Они не участвуют ни в поиске (`_build_embed_text`, `skill_fts`), ни в гейтинге (`SelectionGate.select`), ни в загрузке (`SelectiveLoader.load`).

### 3.3 Граф зависимостей и конфликтов

- Реальных рёбер `dependencies`: **0**.
- Реальных рёбер `conflicts_with`: **0**.
- Вывод: графовые механизмы `SelectionGate` (`_resolve_transitive_deps`, `_conflicts_with_selected`) на текущем живом корпусе из 147 навыков **фактически не задействованы** (0% покрытия).

---

## 4. (Секции 6 & 8) `4000-char` Embedding Truncation, References Coverage & 2-Level Index

### 4.1 Эмпирические замеры усечения и невидимого текста (`N = 147`)

В `indexer.py:102-110` функция `_build_embed_text(pkg, ref_headings)` формирует текст для эмбеддинга из `name`, `description`, `aliases_ru_en`, `ref_headings` (только заголовки `references/*.md`) и `pkg.body[:4000]`. Тело самих файлов `references/` в `skill_vectors` не попадает, а всё сверх `4000` символов `SKILL.md` отбрасывается.

| Метрика корпуса (`N = 147` активных навыков) | Значение | Доля / комментарий |
|---|---:|---|
| Суммарный объём `SKILL.md` (`body`) | **999,453** символов | — |
| Навыков с `len(body) > 4000` | **70 / 147** | **47.62%** навыков обрезаются |
| Усечено в `body` (`> 4000` символов) | **566,151** символов | **56.65%** от всего текста `SKILL.md` |
| Навыков с непустым `references/` на диске | **54 / 147** | **36.73%** |
| Файлов в `references/` на диске | **429** файлов | `350` `.md` + `79` не-`.md` (`.yaml`: 64, `.jpg`: 9, `.json`: 2, без расш.: 2, `.js`: 1, `.ndjson`: 1) |
| Объём `references/*.md` в `modules_json` (`3,700` модулей) | **3,642,715** символов | Полностью отсутствует в `skill_vectors` (только заголовки в `ref_headings`) |
| Объём всех текстовых файлов `references/` на диске | **5,175,823** символов | `79` не-`.md` файлов (`parser.py:366`) полностью игнорируются парсером |
| Всего индексируемого процедурного текста (`body + ref_modules`) | **4,642,168** символов | — |
| **Невидимо для начального dense-поиска** (`truncated_body + ref_modules`) | **4,208,866** символов | **90.67%** от `body + ref_modules` |

Крупнейшие усечения `SKILL.md` (топ-5): `scandinavian-design` (`51,808`, потеряно `47,808`), `goal-fidelity-execution` (`31,402`, потеряно `27,402`), `diagram-design` (`30,769`, потеряно `26,769`), `task-atomicity` (`25,630`, потеряно `21,630`), `transitions-dev` (`24,519`, потеряно `20,519`).

### 4.2 Оценка 2-уровневого индекса + Hybrid `SelectiveLoader` (147 -> 1000 навыков)

В текущем `SelectiveLoader.load()` (`loader.py:118-159`):
1. Проверяется только `pkg.modules` (`3,700` чанков в `references/*.md`; у `93` навыков модулей `0`, чанков `SKILL.md` нет).
2. Сначала запускается простое пересечение токенов `_score_module()` (`loader.py:23-34`, не BM25).
3. Если лексических совпадений `0`, делается **синхронный live-вызов Ollama** `embed([query] + mod_labels)` только по заголовкам/путям модулей (`loader.py:132-136`). Для `vibeprompts` (`873` модуля) или `diagram-design` (`741` модуль) это batch из `742–874` строк на лету при загрузке.

**Расчёт масштаба для 2-уровневого индекса (`bge-m3:latest`, `dim=1024`, `float32 = 4096 B/вектор`):**
*(Ниже — расчётные оценки на основе замеров живого корпуса; коэффициент масштабирования к 1000 навыкам = `1000 / 147 ≈ 6.80×`.)*

| Вариант индекса | Векторов (147 ск.) | Размер векторов (147 ск.) | Векторов (1000 ск., эстимация) | Размер векторов (1000 ск., эстимация) |
|---|---:|---:|---:|---:|
| **Текущий (1-уровневый)** | `147` | `588 KB` (`0.57 MB`; `index.sqlite` = `3.80 MB`) | `~1,000` | `~3.91 MB` |
| **2-уровневый (Skill + `references/*.md` модули)** | `147 + 3,700 = 3,847` | `15.03 MB` (`0.57 + 14.45 MB`) | `~26,170` | `~102.23 MB` |
| **2-уровневый (Skill + `references/*.md` + H2/H3-чанки `SKILL.md`, 885 шт.)** | `147 + 4,585 = 4,732` | `18.49 MB` (`0.57 + 17.91 MB`) | `~32,190` | `~125.75 MB` |

**Ключевые компромиссы (tradeoffs):**
1. **Глобальный dense-scan vs 2-этапный роутинг:** при `32k` векторов в `module_vectors` (на 1000 навыках) перебор всех векторов в Python (`unpack_vector` + `cosine_similarity`, как в `indexer.py:579-589`) даст заметную задержку на каждый запрос. Выполнение dense-скоринга **только по модулям отобранных в Stage 1 навыков** (`WHERE skill_id IN (...)`) ограничивает скоринг десятками/сотнями модулей (`max 873` у `vibeprompts`, медиана `~25`) и убирает синхронный batch-embed при `load()`.
2. **Гранулярность чанков `SkillModule`:** в живом корпусе медиана размера модуля — `472` символа, минимум — `6` символов (`p95 = 4,194`, `max = 20,238`). Эмбеддинг мелких заголовков (<200–300 символов) раздувает индекс в `2–3×` и снижает качество косинусного сходства; требуется склейка мелких секций при чанкинге.
3. **Инкрементальное переиндексирование:** первичная индексация `~26k–32k` модулей через локальную Ollama займёт минуты, но `content_hash` на уровне модуля (`SkillModule.content_hash`) позволяет пересчитывать эмбеддинги только изменённых модулей.
4. **Слепые зоны парсера:** `79` не-`.md` файлов в `references/` (включая `64` `.yaml` и `.json`/`.js`) сейчас не индексируются и не передаются в `SelectiveLoader`.
