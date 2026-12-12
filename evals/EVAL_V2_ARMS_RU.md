# Wave 3 (Track B/A2): Сравнительный бенчмарк Arm A vs Arm B vs Arm C

- **Каталог навыков (read-only):** 147 активных навыков (`11` из `~/.agents/skills` + `136` из `~/.agents/skills-library`), ошибок импорта: 0.
- **Эмбеддинги:** живой локальный Ollama (`http://127.0.0.1:11434`, модель `bge-m3:latest`, `timeout_sec=60.0`).
- **Holdout-дисциплина:** `holdout.json` (20 кейсов) заморожен, настройка порогов не проводилась.

## 1. Построение индексов (147 навыков)

| Индекс | Конфигурация | Время сборки (с) | Размер `index.sqlite` (МБ) | Статус эмбеддингов |
| --- | --- | ---: | ---: | --- |
| Index 1 (Arms A, B) | `use_embeddings=True, index_modules=True, embed_modules=False` | 4.76 | 19.801 | `ok` (0/4723 mod vecs) |
| Index 2 (Arm C) | `use_embeddings=True, index_modules=True, embed_modules=True` | 65.47 | 40.945 | `ok` (4723/4723 mod vecs) |

## 2. Статистика детерминированного обогащения (`enrich_skill_deterministic`)

| Метрика | Всего по 147 навыкам | Навыков с непустым полем |
| --- | ---: | ---: |
| Секций (`section_count`, H1–H3) | 4723 | — |
| Heading aliases (`heading_aliases`) | 3551 | 147 / 147 |
| Reference links (`reference_links`) | 608 | 55 / 147 |
| Tool hints (`tool_hints`) | 168 | 71 / 147 |
| Inferred negative cues (`negative_cues`) | 7 | 7 / 147 |

## 3. Результаты на `dev.json` (18 кейсов)

| Метрика | Arm A (baseline) | Arm B (module FTS5) | Arm C (hybrid 2-level) |
| --- | ---: | ---: | ---: |
| Retrieval Recall@1 | 76.9% (10/13) | 76.9% (10/13) | 92.3% (12/13) |
| Retrieval Recall@5 | 100.0% (13/13) | 76.9% (10/13) | 100.0% (13/13) |
| Selection Recall (TP / pos) | 100.0% (13/13, FN=0) | 92.3% (12/13, FN=1) | 100.0% (13/13, FN=0) |
| Multi-skill (все gold выбраны) | 1/2 | 1/2 | 1/2 |
| Hard-Negative Precision (`NO_SKILL_NEEDED`) | 66.7% (2/3, FP=1) | 66.7% (2/3, FP=1) | 33.3% (1/3, FP=2) |
| Out-of-Profile Precision (`NO_SKILL_NEEDED`) | 0.0% (0/2, FP=2) | 0.0% (0/2, FP=2) | 0.0% (0/2, FP=2) |
| Monolithic-Tail Recall (Sel / R@1 / R@5) | R@1=1/2, R@5=2/2, Sel=2/2 | R@1=1/2, R@5=1/2, Sel=1/2 | R@1=2/2, R@5=2/2, Sel=2/2 |
| Reference-Only Recall (Sel / R@1 / R@5) | R@1=3/3, R@5=3/3, Sel=3/3 | R@1=3/3, R@5=3/3, Sel=3/3 | R@1=3/3, R@5=3/3, Sel=3/3 |
| Required Module Hit Rate | 100.0% (3/3) | 100.0% (3/3) | 100.0% (3/3) |
| Query Latency p50 / p95 (мс) | 104.7 / 252.3 | 134.4 / 316.0 | 803.9 / 1061.4 |

### Расхождения по кейсам (`dev`)

- `D-01` (obvious, expected=SELECT, gold=['architecture-planning']): Arm A -> SELECT ['architecture-planning', 'architecture-roast', 'atomic-plan-execution'] (mod=None); Arm B -> SELECT ['architecture-planning', 'architecture-roast', 'diagram-design'] (mod=None); Arm C -> SELECT ['architecture-planning', 'architecture-roast', 'atomic-plan-execution'] (mod=None).
- `D-02` (obvious, expected=SELECT, gold=['better-typography']): Arm A -> SELECT ['better-typography', 'better-interface', 'visual-diff'] (mod=None); Arm B -> SELECT ['better-typography', 'better-interface', 'visual-diff'] (mod=None); Arm C -> SELECT ['better-interface', 'better-typography', 'meaning-first-communication'] (mod=None).
- `D-03` (rare, expected=SELECT, gold=['revealjs']): Arm A -> SELECT ['revealjs', 'react-view-transitions', 'pptagent'] (mod=None); Arm B -> SELECT ['revealjs', 'react-view-transitions', 'bolt-slides'] (mod=None); Arm C -> SELECT ['revealjs', 'react-view-transitions', 'bolt-slides'] (mod=None).
- `D-05` (monolithic-tail, expected=SELECT, gold=['better-accessibility']): Arm A -> SELECT ['better-accessibility', 'better-ui', 'a11y-audit'] (mod=None); Arm B -> SELECT ['better-accessibility', 'diagram-design', 'proximity-dock-magnification'] (mod=None); Arm C -> SELECT ['better-accessibility', 'diagram-design', 'better-ui'] (mod=None).
- `D-06` (monolithic-tail, expected=SELECT, gold=['readable-explanatory-docs']): Arm A -> SELECT ['coordination-center-map-writing', 'readable-explanatory-docs', 'critical-thinking'] (mod=None); Arm B -> SELECT ['coordination-center-map-writing', 'meaning-first-communication', 'task-atomicity'] (mod=None); Arm C -> SELECT ['readable-explanatory-docs', 'coordination-center-map-writing', 'meaning-first-communication'] (mod=None).
- `D-09` (reference-only, expected=SELECT, gold=['presentation-storytelling-workflows']): Arm A -> SELECT ['presentation-storytelling-workflows', 'parallel-concepts', 'design-strategy-and-leadership'] (mod=True); Arm B -> SELECT ['presentation-storytelling-workflows', 'design-strategy-and-leadership', 'logo-design'] (mod=True); Arm C -> SELECT ['presentation-storytelling-workflows', 'logo-design', 'diagram-design'] (mod=True).
- `D-10` (out-of-profile, expected=NO_SKILL_NEEDED, gold=[]): Arm A -> SELECT ['design-tokens', 'diagram-design', 'figma-integration'] (mod=None); Arm B -> SELECT ['design-tokens', 'figma-integration', 'brandkit'] (mod=None); Arm C -> SELECT ['design-tokens', 'figma-integration', 'diagram-design'] (mod=None).
- `D-11` (out-of-profile, expected=NO_SKILL_NEEDED, gold=[]): Arm A -> SELECT ['ux-laws-and-gestalt', 'interfaces-that-feel', 'proximity-dock-magnification'] (mod=None); Arm B -> SELECT ['ux-laws-and-gestalt', 'interfaces-that-feel', 'proximity-dock-magnification'] (mod=None); Arm C -> SELECT ['ux-laws-and-gestalt', 'better-interface', 'interfaces-that-feel'] (mod=None).
- `D-12` (multi-skill, expected=SELECT, gold=['design-tokens', 'token-build']): Arm A -> SELECT ['token-build', 'design-tokens', 'figma-integration'] (mod=None); Arm B -> SELECT ['token-build', 'figma-integration', 'design-tokens'] (mod=None); Arm C -> SELECT ['token-build', 'design-tokens', 'figma-integration'] (mod=None).
- `D-13` (multi-skill, expected=SELECT, gold=['architect-first', 'architecture-roast']): Arm A -> SELECT ['task-atomicity', 'architecture-roast', 'improve-codebase-architecture'] (mod=None); Arm B -> SELECT ['task-atomicity', 'architecture-roast', 'improve-codebase-architecture'] (mod=None); Arm C -> SELECT ['architecture-roast', 'task-atomicity', 'improve-codebase-architecture'] (mod=None).
- `D-14` (explicit, expected=SELECT, gold=['better-interface']): Arm A -> SELECT ['better-interface', 'better-writing', 'better-layout'] (mod=None); Arm B -> SELECT ['better-interface', 'better-writing', 'better-layout'] (mod=None); Arm C -> SELECT ['better-interface', 'better-accessibility', 'better-layout'] (mod=None).
- `D-15` (explicit, expected=SELECT, gold=['ask-astra']): Arm A -> SELECT ['ask-astra', 'ask-sol', 'ui-regression-guardian'] (mod=None); Arm B -> SELECT ['ask-astra', 'ask-sol'] (mod=None); Arm C -> SELECT ['ask-astra', 'ask-sol'] (mod=None).
- `D-18` (hard-negative, expected=NO_SKILL_NEEDED, gold=[]): Arm A -> NO_SKILL_NEEDED [] (mod=None); Arm B -> NO_SKILL_NEEDED [] (mod=None); Arm C -> SELECT ['ste80-humanizer', 'sepia'] (mod=None).

### Ошибки и промахи (`dev`)

- [Arm A] `D-10` (out-of-profile): FP — verdict=`SELECT`, selected=['design-tokens', 'diagram-design', 'figma-integration']
- [Arm A] `D-11` (out-of-profile): FP — verdict=`SELECT`, selected=['ux-laws-and-gestalt', 'interfaces-that-feel', 'proximity-dock-magnification']
- [Arm A] `D-17` (hard-negative): FP — verdict=`SELECT`, selected=['figma-integration']
- [Arm B] `D-06` (monolithic-tail): FN — verdict=`SELECT`, selected=['coordination-center-map-writing', 'meaning-first-communication', 'task-atomicity'], top5=['coordination-center-map-writing', 'meaning-first-communication', 'task-atomicity', 'diagram-design-ru', 'ste80-humanizer'], gold=['readable-explanatory-docs']
- [Arm B] `D-10` (out-of-profile): FP — verdict=`SELECT`, selected=['design-tokens', 'figma-integration', 'brandkit']
- [Arm B] `D-11` (out-of-profile): FP — verdict=`SELECT`, selected=['ux-laws-and-gestalt', 'interfaces-that-feel', 'proximity-dock-magnification']
- [Arm B] `D-17` (hard-negative): FP — verdict=`SELECT`, selected=['figma-integration']
- [Arm C] `D-10` (out-of-profile): FP — verdict=`SELECT`, selected=['design-tokens', 'figma-integration', 'diagram-design']
- [Arm C] `D-11` (out-of-profile): FP — verdict=`SELECT`, selected=['ux-laws-and-gestalt', 'better-interface', 'interfaces-that-feel']
- [Arm C] `D-17` (hard-negative): FP — verdict=`SELECT`, selected=['figma-integration']
- [Arm C] `D-18` (hard-negative): FP — verdict=`SELECT`, selected=['ste80-humanizer', 'sepia']

## 4. Результаты на замороженном `holdout.json` (20 кейсов)

| Метрика | Arm A (baseline) | Arm B (module FTS5) | Arm C (hybrid 2-level) |
| --- | ---: | ---: | ---: |
| Retrieval Recall@1 | 66.7% (10/15) | 66.7% (10/15) | 93.3% (14/15) |
| Retrieval Recall@5 | 93.3% (14/15) | 100.0% (15/15) | 100.0% (15/15) |
| Selection Recall (TP / pos) | 86.7% (13/15, FN=2) | 86.7% (13/15, FN=2) | 100.0% (15/15, FN=0) |
| Multi-skill (все gold выбраны) | 2/2 | 2/2 | 2/2 |
| Hard-Negative Precision (`NO_SKILL_NEEDED`) | 66.7% (2/3, FP=1) | 66.7% (2/3, FP=1) | 66.7% (2/3, FP=1) |
| Out-of-Profile Precision (`NO_SKILL_NEEDED`) | 0.0% (0/2, FP=2) | 0.0% (0/2, FP=2) | 0.0% (0/2, FP=2) |
| Monolithic-Tail Recall (Sel / R@1 / R@5) | R@1=2/3, R@5=2/3, Sel=2/3 | R@1=2/3, R@5=3/3, Sel=2/3 | R@1=3/3, R@5=3/3, Sel=3/3 |
| Reference-Only Recall (Sel / R@1 / R@5) | R@1=2/4, R@5=4/4, Sel=3/4 | R@1=3/4, R@5=4/4, Sel=3/4 | R@1=4/4, R@5=4/4, Sel=4/4 |
| Required Module Hit Rate | 75.0% (3/4) | 75.0% (3/4) | 100.0% (4/4) |
| Query Latency p50 / p95 (мс) | 139.3 / 230.1 | 130.9 / 212.0 | 772.2 / 1011.8 |

### Расхождения по кейсам (`holdout`)

- `H-01` (obvious, expected=SELECT, gold=['tdd']): Arm A -> SELECT ['implement', 'tdd', 'codebase-design'] (mod=None); Arm B -> SELECT ['implement', 'tdd', 'to-tickets'] (mod=None); Arm C -> SELECT ['implement', 'tdd', 'codebase-design'] (mod=None).
- `H-02` (obvious, expected=SELECT, gold=['code-review']): Arm A -> SELECT ['code-review', 'implement', 'visual-diff'] (mod=None); Arm B -> SELECT ['code-review', 'implement', 'task-atomicity'] (mod=None); Arm C -> SELECT ['code-review', 'implement', 'visual-diff'] (mod=None).
- `H-03` (rare, expected=SELECT, gold=['m3e-canvas-screen-to-prompt']): Arm A -> SELECT ['m3e-canvas-screen-to-prompt', 'reference-driven-ui-briefs', 'impeccable'] (mod=None); Arm B -> SELECT ['m3e-canvas-screen-to-prompt', 'gpt5-coding-examples', 'deterministic-canvas-video'] (mod=None); Arm C -> SELECT ['m3e-canvas-screen-to-prompt', 'reference-driven-ui-briefs', 'vibeprompts'] (mod=None).
- `H-04` (rare, expected=SELECT, gold=['grill-with-docs']): Arm A -> SELECT ['grill-with-docs', 'improve-codebase-architecture', 'architecture-roast'] (mod=None); Arm B -> SELECT ['grill-with-docs', 'improve-codebase-architecture', 'architecture-roast'] (mod=None); Arm C -> SELECT ['grill-with-docs', 'architecture-roast', 'improve-codebase-architecture'] (mod=None).
- `H-05` (monolithic-tail, expected=SELECT, gold=['scandinavian-design']): Arm A -> SELECT ['scandinavian-design', 'beautify-github-readme', 'better-layout'] (mod=None); Arm B -> SELECT ['scandinavian-design', 'better-layout', 'better-accessibility'] (mod=None); Arm C -> SELECT ['scandinavian-design', 'better-layout', 'better-accessibility'] (mod=None).
- `H-06` (monolithic-tail, expected=SELECT, gold=['transitions-dev']): Arm A -> SELECT ['transitions-dev', 'fixing-motion-performance', 'react-view-transitions'] (mod=None); Arm B -> SELECT ['transitions-dev', 'fixing-motion-performance', 'refine-live'] (mod=None); Arm C -> SELECT ['transitions-dev', 'fixing-motion-performance', 'transitions-ui-generation'] (mod=None).
- `H-07` (monolithic-tail, expected=SELECT, gold=['unslop-ui']): Arm A -> SELECT ['release-evidence-gate'] (mod=None); Arm B -> SELECT ['release-evidence-gate'] (mod=None); Arm C -> SELECT ['unslop-ui', 'ste80-humanizer', 'release-evidence-gate'] (mod=None).
- `H-08` (reference-only, expected=SELECT, gold=['reanimate']): Arm A -> SELECT ['reanimate', 'pixelfx', 'deterministic-canvas-video'] (mod=True); Arm B -> SELECT ['reanimate', 'pixelfx', 'build-threejs-scroll-worlds'] (mod=True); Arm C -> SELECT ['reanimate', 'deterministic-canvas-video', 'pixelfx'] (mod=True).
- `H-09` (reference-only, expected=SELECT, gold=['craft']): Arm A -> SELECT ['accesslint-workflow', 'shadcnspace', 'local-instances'] (mod=False); Arm B -> SELECT ['accesslint-workflow', 'portable-plugin-development', 'shadcnspace'] (mod=False); Arm C -> SELECT ['craft', 'accesslint-workflow', 'shadcnspace'] (mod=True).
- `H-10` (reference-only, expected=SELECT, gold=['design-ops-and-delivery']): Arm A -> SELECT ['to-spec', 'icon-design', 'design-ops-and-delivery'] (mod=True); Arm B -> SELECT ['design-ops-and-delivery', 'icon-design', 'figma-designer'] (mod=True); Arm C -> SELECT ['design-ops-and-delivery', 'icon-design', 'figma-designer'] (mod=True).
- `H-11` (reference-only, expected=SELECT, gold=['skill-adaptation']): Arm A -> SELECT ['skill-adaptation', 'taste-skill', 'skill-editing'] (mod=True); Arm B -> SELECT ['skill-adaptation', 'taste-skill', 'revealjs'] (mod=True); Arm C -> SELECT ['skill-adaptation', 'taste-skill', 'skill-editing'] (mod=True).
- `H-13` (out-of-profile, expected=NO_SKILL_NEEDED, gold=[]): Arm A -> SELECT ['stageshow', 'reanimate', 'casberry-particle-simulation'] (mod=None); Arm B -> SELECT ['stageshow', 'reanimate', 'casberry-particle-simulation'] (mod=None); Arm C -> SELECT ['reanimate', 'vibeprompts', 'm3e-canvas-screen-to-prompt'] (mod=None).
- `H-14` (multi-skill, expected=SELECT, gold=['to-spec', 'to-tickets']): Arm A -> SELECT ['to-tickets', 'to-spec', 'implement'] (mod=None); Arm B -> SELECT ['to-tickets', 'to-spec', 'wayfinder'] (mod=None); Arm C -> SELECT ['to-tickets', 'feedback-to-remediation-plan', 'to-spec'] (mod=None).
- `H-15` (multi-skill, expected=SELECT, gold=['critical-thinking', 'reuse-before-research']): Arm A -> SELECT ['task-atomicity', 'critical-thinking', 'reuse-before-research'] (mod=None); Arm B -> SELECT ['task-atomicity', 'critical-thinking', 'reuse-before-research'] (mod=None); Arm C -> SELECT ['critical-thinking', 'task-atomicity', 'reuse-before-research'] (mod=None).
- `H-16` (explicit, expected=SELECT, gold=['skillspector']): Arm A -> SELECT ['skillspector', 'skill-adaptation', 'air-skills-management'] (mod=None); Arm B -> SELECT ['skillspector', 'skill-adaptation', 'air-skills-management'] (mod=None); Arm C -> SELECT ['skillspector', 'air-skills-management', 'skill-adaptation'] (mod=None).
- `H-17` (explicit, expected=SELECT, gold=['design-component']): Arm A -> SELECT ['design-component', 'design-code', 'diagram-design-ru'] (mod=None); Arm B -> SELECT ['design-component', 'diagram-design-ru', 'design-code'] (mod=None); Arm C -> SELECT ['design-component', 'design-tokens', 'diagram-design-ru'] (mod=None).
- `H-18` (hard-negative, expected=NO_SKILL_NEEDED, gold=[]): Arm A -> SELECT ['chatgpt-multi-instance', 'skillspector', 'docker-operations'] (mod=None); Arm B -> SELECT ['chatgpt-multi-instance', 'docker-operations', 'local-instances'] (mod=None); Arm C -> SELECT ['chatgpt-multi-instance', 'local-instances', 'docker-operations'] (mod=None).

### Ошибки и промахи (`holdout`)

- [Arm A] `H-07` (monolithic-tail): FN — verdict=`SELECT`, selected=['release-evidence-gate'], top5=['goal-fidelity-execution', 'atomic-plan-execution', 'release-evidence-gate', 'ui-quality-audit', 'tdd'], gold=['unslop-ui']
- [Arm A] `H-09` (reference-only): FN — verdict=`SELECT`, selected=['accesslint-workflow', 'shadcnspace', 'local-instances'], top5=['accesslint-workflow', 'shadcnspace', 'local-instances', 'portable-plugin-development', 'craft'], gold=['craft']
- [Arm A] `H-12` (out-of-profile): FP — verdict=`SELECT`, selected=['minicharts', 'data-dashboard']
- [Arm A] `H-13` (out-of-profile): FP — verdict=`SELECT`, selected=['stageshow', 'reanimate', 'casberry-particle-simulation']
- [Arm A] `H-18` (hard-negative): FP — verdict=`SELECT`, selected=['chatgpt-multi-instance', 'skillspector', 'docker-operations']
- [Arm B] `H-07` (monolithic-tail): FN — verdict=`SELECT`, selected=['release-evidence-gate'], top5=['goal-fidelity-execution', 'ux-synthesis-and-mapping', 'atomic-plan-execution', 'unslop-ui', 'craft'], gold=['unslop-ui']
- [Arm B] `H-09` (reference-only): FN — verdict=`SELECT`, selected=['accesslint-workflow', 'portable-plugin-development', 'shadcnspace'], top5=['accesslint-workflow', 'craft', 'portable-plugin-development', 'figma-integration', 'air-skills-management'], gold=['craft']
- [Arm B] `H-12` (out-of-profile): FP — verdict=`SELECT`, selected=['minicharts', 'data-dashboard']
- [Arm B] `H-13` (out-of-profile): FP — verdict=`SELECT`, selected=['stageshow', 'reanimate', 'casberry-particle-simulation']
- [Arm B] `H-18` (hard-negative): FP — verdict=`SELECT`, selected=['chatgpt-multi-instance', 'docker-operations', 'local-instances']
- [Arm C] `H-12` (out-of-profile): FP — verdict=`SELECT`, selected=['minicharts', 'data-dashboard']
- [Arm C] `H-13` (out-of-profile): FP — verdict=`SELECT`, selected=['reanimate', 'vibeprompts', 'm3e-canvas-screen-to-prompt']
- [Arm C] `H-18` (hard-negative): FP — verdict=`SELECT`, selected=['chatgpt-multi-instance', 'local-instances', 'docker-operations']

