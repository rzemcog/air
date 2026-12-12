# AIR v2 Evaluation Datasets (`tuning`, `dev`, `holdout`)

## Purpose & Split Hygiene

These three datasets provide a **family-disjoint** benchmark across the live 147-skill catalog (`11` core skills in `~/.agents/skills/` + `136` library skills in `~/.agents/skills-library/`) for Track B (2-level retrieval & SelectiveLoader) and Track A2 (dual-harness E2E evaluation).

| Split | File | Cases | Frozen | Role |
|---|---|---:|---|---|
| **Tuning** | `tuning.json` | 12 | No | Threshold calibration, RRF weights, chunking experiments |
| **Dev** | `dev.json` | 18 | No | Iterative ablation comparison (Arm A/B/C/D) |
| **Holdout** | `holdout.json` | 20 | **Yes** | Independent final evaluation; **never** tune prompts or thresholds on holdout |

### Zero Family-Leakage Guarantee

Skills are partitioned into **mutually exclusive skill families** before assigning cases to splits. No skill family (and no `skill_id`, whether in `gold_skills`, `acceptable_alternatives`, or `out_of_profile_skills`) appears in more than one split:

- **`tuning` families:** `fam_a11y`, `fam_docker_infra`, `fam_diagrams`, `fam_icons`, `fam_prose_humanize`, `fam_core_exec`, `fam_creative_motion_fx`
- **`dev` families:** `fam_better_ui`, `fam_architecture`, `fam_presentations`, `fam_tokens_systems`, `fam_clinical_qa`, `fam_readme_docs`, `fam_ux_research`
- **`holdout` families:** `fam_aesthetics_styles`, `fam_transitions_motion`, `fam_skill_meta`, `fam_craft_polish`, `fam_charts_viz`, `fam_spec_delivery`, `fam_ui_components`, `fam_reanimate_ref`, `fam_reasoning_conflict`, `fam_grilling_discovery`

`hard-negative` cases (`NO_SKILL_NEEDED`) use `skill_family: "none"` and general engineering questions unrelated to any skill family so they do not leak split-specific distractors.

## Coverage Matrix

Every split covers **both RU and EN** queries across all 8 required evaluation categories:

1. `obvious` — direct match to frontmatter `name` / `description`
2. `rare` — specialized or low-frequency domain skill
3. `monolithic-tail` — answer resides past the 4000-character embedding truncation boundary in `SKILL.md`
4. `reference-only` — answer resides exclusively inside `references/*.md` (often with minimal or placeholder `SKILL.md` description)
5. `out-of-profile` — `AgentProfile` with `allow_out_of_profile: false` must block the candidate and return `NO_SKILL_NEEDED`
6. `multi-skill` — requires composing 2 distinct skills
7. `explicit` — explicit `$skill` invocation (including skills with minimal `>-` frontmatter descriptions)
8. `hard-negative` — general technical question where `expected_verdict` is `NO_SKILL_NEEDED`

## Validation Invariants

Before running any evaluation:
1. All JSON files parse cleanly.
2. Every `skill_id` in `gold_skills`, `acceptable_alternatives`, and `out_of_profile_skills` exists in the live 147-skill catalog (`~/.agents/skills` + `~/.agents/skills-library`).
3. Every `required_modules` path exists under `<skill_dir>/references/`.
4. Zero overlap of `skill_family` (excluding `"none"`) and zero overlap of `skill_id` across `tuning.json`, `dev.json`, and `holdout.json`.
