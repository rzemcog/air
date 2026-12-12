# Контракт автоматического обогащения метаданных, общих примитивов Track D и графа структурных трансформаций (Track B / C / D / E)

**Статус:** проект контракта (pre-implementation specification)  
**Область:** `G:\projects\air` (Track B — retrieval/enrichment, Track C — Policy Runtime, Track D — общие примитивы и кэш, Track E — производные структурные трансформации)  
**Опора:** [track1-runtime-metadata-audit.md](G:/projects/air/docs/v2-roadmap-audit/track1-runtime-metadata-audit.md), [track3-policy-semantic-eval-audit.md](G:/projects/air/docs/v2-roadmap-audit/track3-policy-semantic-eval-audit.md)

---

## 1. Контракт автоматического обогащения метаданных навыков (Metadata Enrichment)

Эмпирический аудит 147 живых навыков (`11` core + `136` library) показал `0/147` заполненных `dependencies`, `conflicts_with`, `triggers`, `exclusions`, `aliases_ru_en` и `47.62%` навыков (`70/147`) с телом `SKILL.md > 4000` символов. Ручная разметка каждого навыка не масштабируется; при этом смешивание неподтверждённых гипотез с жёсткими правилами гейтинга создаёт ложные блокировки.

### 1.1 Уровни доверия (4 Trust Tiers)

Каждое обогащённое поле метаданных и каждый узел/ребро обязаны нести явный `trust_tier`:

| Tier | Источник получения | Допустимое использование в рантайме | Может ли автоматически блокировать доставку? |
|---|---|---|---|
| `explicit` | Явно объявлено автором во frontmatter или нормативном документе (`SKILL.md`, утверждённая policy) | Полное (hard constraints, `dependencies`, `conflicts_with`, `FORBID`/`REQUIRE`) | **Да** (в пределах `AuthorityContract`) |
| `deterministic` | Извлечено воспроизводимым парсером/AST/regex из неизменяемого снапшота с точным `source_span` | Индексация (Stage 1/2), структурный роутинг модулей, подсказки при загрузке; блокировка — только для структурно-проверяемых фактов (напр., битая локальная ссылка `references/`) | **Нет** для семантических запретов; **да** только для целостности пакета |
| `inferred` | Выведено эвристикой, эмбеддингами или LLM/Semantic Resolver | Только **кандидат** (ranking boost, shortlist, подсказка для ревью или `RelationCandidate` в статусе `candidate`) | **Категорически нет** |
| `verified` | `inferred` или `deterministic` кандидат, прошедший формальный gate (eval на holdout / тест / подтверждение владельца) с зафиксированным свидетельством | Продвинутый hard metadata / `ResolutionDecision` в рамках делегированной `application_authority` | **Да** (при наличии соответствующей `AuthorityContract`) |

**Инвариант продвижения:** `inferred` никогда не повышается до `verified` автоматически только за счёт `model_confidence` или повторной генерации.

### 1.2 Обязательные поля Provenance и внешнее хранение

Обогащённые метаданные **не записываются в upstream `SKILL.md`**. Они хранятся во внешнем слое (`registry.sqlite` — таблицы `skill_enrichment_records`, `relation_candidates` или версионированные sidecar-файлы в `.air/enrichment/`), чтобы:
1. сохранять неизменность `source_skill_hash` оригинального снапшота;
2. исключить смешение upstream-правок и локального обогащения;
3. обеспечивать мгновенную инвалидацию при смене версии навыка или экстрактора.

Обязательный заголовок каждой записи обогащения:

```json
{
  "enrichment_id": "enr_...",
  "skill_id": "diagram-design",
  "source_skill_hash": "sha256:...",
  "trust_tier": "deterministic | inferred | verified | explicit",
  "extractor_version": "det-v1.0.0 | llm-resolver-v1.0.0",
  "derivation_method": "markdown_ast_links | cli_token_scan | heading_bilingual_map | h1_h3_chunker | negative_cue_regex | semantic_llm_candidate",
  "verification_status": "unverified | candidate | verified | rejected | stale",
  "application_authority": "retrieval_only | ranking_hint | gate_enforced | policy_binding",
  "source_spans": [
    { "file": "SKILL.md", "char_start": 4120, "char_end": 4385 }
  ],
  "created_at": "2026-12-13T00:00:00Z"
}
```

### 1.3 Граница: детерминированный экстрактор vs `inferred` кандидат

| Категория метаданных | Что заполняет **детерминированный** экстрактор сразу (`trust_tier = deterministic`) | Что остаётся **`inferred` кандидатом** до верификации (`trust_tier = inferred`) |
|---|---|---|
| **Ссылки `references/`** | Все явные Markdown/путевые ссылки на `references/*.md`, `scripts/*`, `assets/*` внутри пакета навыка с проверкой существования файла на диске | Смысловая эквивалентность или скрытая зависимость между двумя *разными* навыками без явной ссылки |
| **Зависимости от инструментов / CLI** | Явные токены CLI/MCP (`git`, `docker`, `playwright`, `air_search_skills`, `mcp__*`, команды в fenced code blocks) при точном совпадении со словарём инструментов и `source_span` | Неявная потребность в инструменте, выведенная из общего описания задачи (без явного упоминания в тексте) |
| **RU/EN алиасы заголовков** | Нормализованные заголовки H1–H3 из `SKILL.md` и `references/*.md`, токен-маппинг по двуязычному словарю домена и транслитерация | Свободные семантические перефразировки запроса пользователя и синонимы вне словаря |
| **Секции монолитных `SKILL.md` (`> 4000` симв.)** | Детерминированная нарезка H1–H3 секций с `char_start..char_end`, `section_hash` и склейкой мелких секций (`< 250` симв.) для Stage 2 индекса | Смысловое сжатие/суммаризация секций, переклассификация секций по intent |
| **`exclusions` / negative cues** | Явные ограничительные конструкции с точным `source_span` (`"Do not use when..."`, `"Use X instead"`, `"Не использовать для..."`, `"Except when..."`) | Неявные исключения, выведенные из сравнения описаний двух похожих навыков без прямого запрета в тексте |
| **Межнавыковые отношения (`dependencies`, `conflicts_with`)** | Только явные ссылки вида `requires: <skill_id>` / `conflicts_with: <skill_id>` / `$skill-id` в нормативном разделе | Любые семантические конфликты процедур, дублирование или транзитивные композиции (`Policy↔Skill`, `Skill↔Skill`) |

---

## 2. Контракт общих примитивов Track D (`RelationCandidate`, `ResolutionDecision`, `AuthorityContract`)

Track B (retrieval & enrichment) и Track C (Policy Runtime) используют единый набор типизированных примитивов, разделяющий **гипотезы об отношениях**, **операционные решения** и **границы полномочий**.

```mermaid
flowchart LR
    B["Track B: Enrichment & Retrieval"] --> RC["RelationCandidate (candidate / verified)"]
    C["Track C: Policy Runtime & Facts"] --> RD["ResolutionDecision"]
    RC --> RD
    AC["AuthorityContract"] -->|constrains| RD
    AC -.->|never mutated by| RC
```

### 2.1 `RelationCandidate`

Описывает потенциальную или подтверждённую связь между двумя или более артефактами (`Policy↔Policy`, `Policy↔Skill`, `Skill↔Skill`, `Module↔Module`, `Overlay↔Base`):

- `candidate_id: str` — детерминированный идентификатор от `(sorted(endpoints), relation_type, condition_hash)`.
- `endpoints: list[ArtifactRef]` — минимум 2 ссылки (`artifact_type`, `artifact_id`, `version_or_hash`, `source_span`).
- `relation_type: enum` — `DEPENDS_ON | CONFLICTS_WITH | IMPLEMENTS_CAPABILITY | SUPERSEDES | EXCLUDES | EQUIVALENT_TO | REFINES`.
- `direction: enum` — `directed | symmetric`.
- `condition: TypedPredicate | null` — условность (например, отношение конфликта активно только при `host.os == "windows"` или `scope == "project"`). Отсутствие условия означает безусловность, но сохраняется явно.
- `trust_tier: enum` — `explicit | deterministic | inferred | verified`.
- `evidence: list[EvidenceRef]` — `source_spans`, `eval_run_id`, `resolver_trace_id`.
- `status: enum` — `candidate | verified | rejected | stale`.

### 2.2 `ResolutionDecision`

Операционное решение, принятое ядром (Core) или Semantic Resolver в пределах действующей `AuthorityContract`:

- `decision_id: str`
- `authority_contract_id: str` — ссылка на действующий контракт полномочий.
- `candidate_refs: list[str]` — какие `RelationCandidate` послужили основанием.
- `scope_identity: { scope, project_id, profile_id, session_id }` — адресная привязка (не глобальная по умолчанию).
- `verdict: enum` — `ALLOW | FORBID | REQUIRE_OBLIGATION | PREFER | COMPOSE | BLOCK_RESOLUTION | DEFER_TO_USER`.
- `obligations: list[ObligationRef]` — обязательства действия/результата (например, `verify_outcome`), которые должны быть закрыты до завершения.
- `effective_hashes: dict[str, str]` — зафиксированные хеши всех задействованных артефактов и политик.
- `rationale: str` — машинно- и человекочитаемое обоснование.
- `cache_key: str` — ключ кэша (см. §2.4).

### 2.3 `AuthorityContract`

Явно ограничивает, кто и какие решения имеет право принимать и применять:

- `authority_id: str`
- `actor: enum` — `air_core | semantic_resolver | enrichment_extractor | curator | host_adapter`.
- `delegated_operations: list[str]` — разрешённые действия (напр., `propose_candidate`, `rank_preferences`, `block_on_explicit_forbid`).
- `allowed_scopes: list[Scope]` — границы `global | project | agent`.
- `host_authority_ceiling: enum` — `read_only | advisory | gate_local | never_override_host`.
- `can_block_delivery: bool` — для `semantic_resolver` с `inferred` кандидатами по умолчанию `false`, пока кандидат не переведён в `verified` или не возник материальный нерешённый конфликт обязательных правил (`BLOCK_RESOLUTION`).
- `can_mutate_canonical: bool` — всегда `false` для runtime/resolver; изменение канона — только через staging + acceptance gate.
- `requires_human_approval: list[str]` — перечень операций (напр., публикация нового `verified` правила, разрешение конфликта `N-to-1`).

### 2.4 Ключ кэша и обратная инвалидация (Reverse-Dependency Cache Invalidation)

Кэш решений (`ResolutionDecision`) **нельзя** индексировать только парой `(skill_a, skill_b)`: третье правило, смена `scope`, факта или версии меняют допустимость.

**Состав `cache_key` (SHA-256 от канонической JSON-сериализации):**
1. `involved_artifact_hashes`: отсортированный список `(artifact_id, content_hash)` всех кандидатов и модулей.
2. `overlay_order_hash`: хеш упорядоченной цепочки применимых overlays.
3. `scope_identity`: `(scope, project_id, profile_id)` (адресация контекста).
4. `vocabulary_schema_version`: версия Vocabulary / Rule IR.
5. `authority_contract_hash`: хеш `AuthorityContract`.
6. `resolver_version_and_prompt_hash`: версия модели/промпта/алгоритма резолвера.
7. `applicable_rule_set_hash`: хеш **всех** применимых правил в данном `scope_identity` (включая третьи правила `REQUIRE`/`FORBID`).
8. `relevant_facts_hash`: значения только тех runtime facts, которые читались предикатами `applies_if` / `condition`.
9. `user_session_generation`: счётчик ревизии директив пользователя/сессии.

Для более стабильных `RelationCandidate` (без привязки к конкретной сессии) допускается узкий ключ без `relevant_facts_hash` и `user_session_generation`, если `condition` сохранена в явном виде.

**Обратная инвалидация (`reverse_dependency_index`):**
- В `registry.sqlite` поддерживается индекс `(dependency_type, dependency_id, old_hash) -> set[cache_key]`, где `dependency_type` ∈ `{skill_snapshot, overlay, policy_rule, vocabulary, authority_contract, fact_key}`.
- При изменении любого узла все связанные `cache_key` помечаются `STALE` (lazy recompute при следующем обращении).
- **Инвариант fail-closed:** отсутствие записи в кэше или статус `STALE` **никогда** не трактуются как разрешение (`ALLOW`).

---

## 3. Контракт производных структурных трансформаций (Many-to-Many Lineage DAG, Section 6 / Track E)

При развитии библиотеки навыков (Curator / Track E) возникают операции, меняющие саму топологию файлов: расщепление монолита на модули/навыки (`atomize`, `modularize`), слияние дублей (`consolidate`) и целевой ремонт (`repair`).

### 3.1 Модель Lineage DAG

Линейная ссылка `parent_skill_id` недостаточна; используется направленный ациклический граф (DAG) трансформаций:

```
source_skills[] (pinned source_skill_hash + source_spans)
   └──► transformation_op (atomize | consolidate | modularize | repair)
           ├── op_params (границы секций, правила слияния, target_layout)
           ├── patch_intent_log[] (декларативные локальные адаптации)
           ├── eval_evidence_ref (результаты regression/holdout проверки)
           └──► derived_skills[] (derived_skill_hash, active_revision, staged_revision)
```

Каждое ребро DAG хранит `source_skill_id`, `source_skill_hash`, `source_spans[]`, `derived_skill_id`, `derived_skill_hash` и `transformation_op_id`.

### 3.2 Почему обычный 3-way diff ломается на `1-to-N` и `N-to-1`

1. **`1-to-N` (`atomize` / `modularize`):** один upstream `SKILL.md` разрезан на `N` дочерних навыков или модулей `references/*.md`. При выходе новой версии upstream-монолита линейный 3-way diff `(old_base, local_derived_i, new_upstream)` не знает:
   - к какому из `N` дочерних артефактов относится правка, если она затрагивает границу разреза или общую преамбулу;
   - нужно ли породить новый `N+1`-й модуль для новой секции upstream;
   - является ли удаление фрагмента в `local_derived_i` намеренным выносом в `local_derived_j` или конфликтующим удалением.
2. **`N-to-1` (`consolidate`):** `N` upstream-навыков объединены в 1 канонический производный навык с дедупликацией общих правил. При обновлении одного из `N` источников обычный 3-way diff относительно одного `base` не видит инвариантов, пришедших от остальных `N-1` источников, и либо молча перезаписывает дедуплицированные секции, либо теряет приоритет разрешения противоречий между источниками.

### 3.3 Patch-Intent Replay и Conflict Staging с сохранением `last-known-good`

Чтобы обновления upstream не разрушали локальные адаптации и не приводили к тихой деградации в production:

1. **Декларативные `patch_intents` вместо сырых текстовых диффов:** локальная правка фиксируется как структурированное намерение (`op`: `append_rule | replace_span | add_exclusion | localize_ru`, `semantic_anchor`: заголовок/идентификатор секции + `base_source_span`, `payload`).
2. **Обновление через Replay:** при изменении любого `source_skill_hash` в `source_skills[]`:
   - вычисляется `upstream_delta` (`old_source_hash -> new_source_hash`);
   - заново прогоняется `transformation_op` на новом наборе `source_skills[]`;
   - поверх полученного базового результата последовательно применяются `patch_intents[]` с привязкой к `semantic_anchor`.
3. **Gate и Conflict Staging (`last-known-good`):**
   - Если replay прошёл без пересечения анкеров, все ссылки/инварианты DAG целы и regression eval пройден — создаётся новая версия `derived_skills[]` (сначала `staged`, затем промоут в `active`).
   - Если обнаружен любой конфликт (исчез или неоднозначен `semantic_anchor`, коллизия двух `patch_intent`, пересечение границ `atomize`/`consolidate`, падение gate) — обновление **не применяется** к активной ветке:
     - `last-known-good` (`active_revision`) остаётся неприкосновенной и продолжает обслуживать рантайм;
     - конфликтный результат помещается в `staged_conflict` с точными `source_spans`, описанием конфликтующих `patch_intents` и статусом `NEEDS_RESOLUTION` до явного решения владельца/куратора.
