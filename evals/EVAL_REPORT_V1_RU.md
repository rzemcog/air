# Post-Prototype Eval Report v1 (AIR + Skills Manager)

- **Дата (UTC):** 2026-12-12T17:39:03Z
- **Итог:** 11/11 проверок PASS (`all_passed=True`)

## Базовые метрики корпуса и индекса

| Метрика | Значение |
| --- | --- |
| Источник навыков (read-only) | `C:\Users\EgL\.agents\skills` |
| Импортировано и активировано | 141 / 141 (ошибок: 0) |
| Объём нативного плоского discovery | 44165 chars (vs 8000 бюджет Codex, **5.52x**) |
| Размер `index.sqlite` на диске | 3858432 bytes (3.68 MB) |
| Время импорта | 3063.74 ms |
| Время полной синхронизации индекса (FTS5 + Ollama) | 3904.52 ms |
| Модель эмбеддингов | `bge-m3:latest` (status: `ok`, healthy: `True`) |
| Задержка поиска p50 / p95 / mean | 60.31 ms / 2011.62 ms / 468.2 ms (N=15) |

## Результаты проверок CHK-01 .. CHK-11

| ID | Сценарий | Статус | Ключевые показатели |
| --- | --- | --- | --- |
| CHK-01 | Overflow > native discovery budget + RU/EN hybrid retrieval | **PASS** | 141 skills, 5.52x overflow, max turn-0=3569 chars |
| CHK-02 | Large multi-procedure skill — selective module load | **PASS** | logo-design: 19401/146637 chars (-86.77%), 2/174 modules |
| CHK-03 | Atomic skills composition (1 primary + 0-2 supporting) | **PASS** | primary=better-accessibility, supporting=['a11y-audit', 'design-code'] |
| CHK-04 | Duplicate/overlapping skills & Policy conflict gate | **PASS** | forbid->select=['better-accessibility', 'design-debt-audit', 'design-qa'], conflict->BLOCKED_RESOLUTION, dup_suppressed=1 |
| CHK-05 | Out-of-profile discovery within permissions | **PASS** | profile=['backend', 'python'], selected=['falling-leaves'] |
| CHK-06 | No-skill / near-miss negative (NO_SKILL_NEEDED) | **PASS** | 4/4 NO_SKILL_NEEDED, loaded=0 |
| CHK-07 | Versioned import, overlay without upstream mutation, rollback | **PASS** | upstream_untouched=True, rollback->1.0.0 |
| CHK-08 | Fail-visible SEARCH_ERROR on Ollama outage | **PASS** | strict=SEARCH_ERROR, fallback=degraded_fts_only->SELECT |
| CHK-09 | Compaction/Resume recovery & privacy-safe Trace | **PASS** | gen 1->2, stages=5/5, no_leak=True |
| CHK-10 | Dual-Harness verification — Codex Desktop (Windows) | **PASS** | leak_caught=True, clean=True, toml=True |
| CHK-11 | Dual-Harness verification — Antigravity + Live MCP Server | **PASS** | ag_iso=True, mcp_search=SELECT, active=141 |
