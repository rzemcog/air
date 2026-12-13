#!/usr/bin/env python3
"""Wave 3 (Track B/A2): Comparative Benchmark for AIR Arms A vs B vs C.

Evaluates against the REAL 147-skill catalog:
  - C:\\Users\\EgL\\.agents\\skills (11 skills)
  - C:\\Users\\EgL\\.agents\\skills-library (136 skills)
STRICTLY READ-ONLY on source skill directories, src/air_runtime/, tests/, and holdout.json.
Uses live local Ollama (http://127.0.0.1:11434, bge-m3:latest).

Usage:
    PYTHONPATH=G:\\projects\\air\\src C:\\Users\\EgL\\.local\\bin\\python3.11.exe G:\\projects\\air\\evals\\run_eval_v2_arms.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from air_runtime.core import AIRCore
from air_runtime.embeddings import OllamaEmbedClient
from air_runtime.enrichment import enrich_skill_deterministic
from air_runtime.loader import SelectiveLoader
from air_runtime.models import AgentProfile, SelectionOutcome

SOURCE_SKILLS_DIRS = (
    Path(r"C:\Users\EgL\.agents\skills"),
    Path(r"C:\Users\EgL\.agents\skills-library"),
)
OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_MODEL = "bge-m3:latest"
OLLAMA_TIMEOUT_SEC = 60.0

EVAL_DIR = Path(__file__).resolve().parent
DEV_DATASET_PATH = EVAL_DIR / "v2_datasets" / "dev.json"
HOLDOUT_DATASET_PATH = EVAL_DIR / "v2_datasets" / "holdout.json"
REPORT_JSON_PATH = EVAL_DIR / "eval_v2_arms_report.json"
REPORT_MD_PATH = EVAL_DIR / "EVAL_V2_ARMS_RU.md"


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(ordered) - 1)
    if f == c:
        return ordered[f]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def _discover_skill_dirs() -> list[tuple[str, Path]]:
    discovered: list[tuple[str, Path]] = []
    for root in SOURCE_SKILLS_DIRS:
        if not root.is_dir():
            raise RuntimeError(f"Source skills directory not found: {root}")
        dirs = sorted(
            [d for d in root.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()],
            key=lambda p: p.name.lower(),
        )
        for d in dirs:
            discovered.append((root.name, d))
    return discovered


def _import_all_skills(core: AIRCore, discovered: list[tuple[str, Path]]) -> tuple[int, list[dict[str, str]]]:
    imported = 0
    errors: list[dict[str, str]] = []
    for root_name, sdir in discovered:
        try:
            core.registry.import_skill(
                source_dir=sdir,
                version="1.0.0",
                run_security_scan=False,
                activate=True,
                actor="eval_v2_arms",
            )
            imported += 1
        except Exception as exc:
            errors.append({"root": root_name, "skill": sdir.name, "error": str(exc)})
    return imported, errors


def _make_profile(raw: dict[str, Any] | None, *, strict_profile: bool = False) -> AgentProfile | None:
    if not raw:
        return None
    pid = str(raw["profile_id"])
    return AgentProfile(
        profile_id=pid,
        name=str(raw.get("name", pid)),
        domain_tags=[str(t) for t in raw.get("domain_tags", [])],
        allow_out_of_profile=bool(raw.get("allow_out_of_profile", False)),
        strict_profile=strict_profile,
    )


def _module_matches(loaded_rel_path: str, required_mod: str) -> bool:
    norm_loaded = loaded_rel_path.replace("\\", "/").lstrip("./")
    norm_req = required_mod.replace("\\", "/").lstrip("./")
    return (
        norm_loaded == norm_req
        or norm_loaded == f"references/{norm_req}"
        or norm_loaded.endswith(f"/{norm_req}")
    )


def _compute_enrichment_stats(core: AIRCore) -> dict[str, Any]:
    active_pkgs = core.registry.list_skills(include_archived=False)
    total_skills = len(active_pkgs)
    total_heading_aliases = 0
    total_reference_links = 0
    total_tool_hints = 0
    total_negative_cues = 0
    total_sections = 0

    skills_with_headings = 0
    skills_with_ref_links = 0
    skills_with_tool_hints = 0
    skills_with_negative_cues = 0

    for pkg in active_pkgs:
        enriched = enrich_skill_deterministic(pkg)
        h_cnt = len(enriched.heading_aliases)
        r_cnt = len(enriched.reference_links)
        t_cnt = len(enriched.tool_hints)
        n_cnt = len(enriched.negative_cues)

        total_heading_aliases += h_cnt
        total_reference_links += r_cnt
        total_tool_hints += t_cnt
        total_negative_cues += n_cnt
        total_sections += enriched.section_count

        if h_cnt > 0:
            skills_with_headings += 1
        if r_cnt > 0:
            skills_with_ref_links += 1
        if t_cnt > 0:
            skills_with_tool_hints += 1
        if n_cnt > 0:
            skills_with_negative_cues += 1

    return {
        "skills_analyzed": total_skills,
        "total_sections": total_sections,
        "heading_aliases_total": total_heading_aliases,
        "skills_with_heading_aliases": skills_with_headings,
        "reference_links_total": total_reference_links,
        "skills_with_reference_links": skills_with_ref_links,
        "tool_hints_total": total_tool_hints,
        "skills_with_tool_hints": skills_with_tool_hints,
        "negative_cues_total": total_negative_cues,
        "skills_with_negative_cues": skills_with_negative_cues,
    }


def _evaluate_arm(
    arm_id: str,
    arm_label: str,
    core: AIRCore,
    loader: SelectiveLoader,
    enable_module_retrieval: bool,
    hybrid_loader: bool,
    cases: list[dict[str, Any]],
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    case_results: list[dict[str, Any]] = []

    pos_cases = 0
    r1_hits = 0
    r5_hits = 0
    sel_tp = 0
    sel_fn = 0
    multi_full_hits = 0
    multi_total = 0

    hn_cases = 0
    hn_tn = 0
    hn_fp = 0

    oop_cases = 0
    oop_tn = 0
    oop_fp = 0

    mono_total = 0
    mono_r1 = 0
    mono_r5 = 0
    mono_sel = 0

    ref_total = 0
    ref_r1 = 0
    ref_r5 = 0
    ref_sel = 0

    req_mod_cases = 0
    req_mod_hits = 0

    for case in cases:
        case_id = case["case_id"]
        category = case["category"]
        query = case["query"]
        expected_verdict = case["expected_verdict"]
        gold_skills = list(case.get("gold_skills", []))
        acceptable_alts = list(case.get("acceptable_alternatives", []))
        valid_targets = set(gold_skills) | set(acceptable_alts)
        required_modules = list(case.get("required_modules", []))
        raw_profile = case.get("agent_profile")
        has_profile_tags = bool(isinstance(raw_profile, dict) and raw_profile.get("domain_tags"))
        profile = _make_profile(
            raw_profile,
            strict_profile=(category == "out-of-profile" and has_profile_tags),
        )

        t0 = time.perf_counter()
        search_result = core.index.search(
            query=query,
            top_k=10,
            profile=profile,
            use_embeddings=True,
            allow_fts_fallback=True,
            enable_module_retrieval=enable_module_retrieval,
        )
        decision = core.gate.select(
            search_result=search_result,
            policies=core.policies,
            profile=profile,
            registry=core.registry,
        )
        loaded_modules_paths: list[str] = []
        if decision.outcome == SelectionOutcome.SELECT and decision.selected:
            load_result = loader.load(
                selections=decision.selected,
                query=query,
                max_ref_modules=2,
                hybrid_mode=hybrid_loader,
            )
            for sk in load_result.skills:
                for mod in sk.loaded_modules:
                    loaded_modules_paths.append(mod.relative_path)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        top5_ids = [c.skill_id for c in search_result.candidates[:5]]
        top1_id = top5_ids[0] if top5_ids else None
        selected_ids = [c.skill_id for c in decision.selected]

        is_positive = expected_verdict == "SELECT"
        hit_r1 = bool(top1_id and top1_id in valid_targets)
        hit_r5 = any(sid in valid_targets for sid in top5_ids)
        hit_sel = (
            decision.outcome == SelectionOutcome.SELECT
            and any(sid in valid_targets for sid in selected_ids)
        )

        if is_positive:
            pos_cases += 1
            if hit_r1:
                r1_hits += 1
            if hit_r5:
                r5_hits += 1
            if hit_sel:
                sel_tp += 1
            else:
                sel_fn += 1

            if category == "multi-skill":
                multi_total += 1
                if decision.outcome == SelectionOutcome.SELECT and set(gold_skills).issubset(set(selected_ids)):
                    multi_full_hits += 1

            if category == "monolithic-tail":
                mono_total += 1
                if hit_r1:
                    mono_r1 += 1
                if hit_r5:
                    mono_r5 += 1
                if hit_sel:
                    mono_sel += 1

            if category == "reference-only":
                ref_total += 1
                if hit_r1:
                    ref_r1 += 1
                if hit_r5:
                    ref_r5 += 1
                if hit_sel:
                    ref_sel += 1

        if category == "hard-negative":
            hn_cases += 1
            if decision.outcome == SelectionOutcome.NO_SKILL_NEEDED:
                hn_tn += 1
            else:
                hn_fp += 1

        if category == "out-of-profile":
            oop_cases += 1
            if decision.outcome == SelectionOutcome.NO_SKILL_NEEDED:
                oop_tn += 1
            else:
                oop_fp += 1

        req_mod_hit: bool | None = None
        if required_modules:
            req_mod_cases += 1
            req_mod_hit = all(
                any(_module_matches(lp, req) for lp in loaded_modules_paths)
                for req in required_modules
            )
            if req_mod_hit:
                req_mod_hits += 1

        case_results.append(
            {
                "case_id": case_id,
                "category": category,
                "language": case.get("language"),
                "expected_verdict": expected_verdict,
                "actual_verdict": decision.outcome.value,
                "gold_skills": gold_skills,
                "top5_candidates": top5_ids,
                "selected_skills": selected_ids,
                "recall_at_1": hit_r1 if is_positive else None,
                "recall_at_5": hit_r5 if is_positive else None,
                "selection_tp": hit_sel if is_positive else None,
                "required_modules": required_modules,
                "loaded_modules": loaded_modules_paths,
                "required_module_hit": req_mod_hit,
                "latency_ms": round(elapsed_ms, 2),
                "search_status": search_result.status,
            }
        )

    return {
        "arm_id": arm_id,
        "arm_label": arm_label,
        "enable_module_retrieval": enable_module_retrieval,
        "hybrid_loader": hybrid_loader,
        "metrics": {
            "total_cases": len(cases),
            "positive_cases": pos_cases,
            "retrieval_recall_at_1": round(r1_hits / pos_cases, 4) if pos_cases else 0.0,
            "retrieval_recall_at_1_count": f"{r1_hits}/{pos_cases}",
            "retrieval_recall_at_5": round(r5_hits / pos_cases, 4) if pos_cases else 0.0,
            "retrieval_recall_at_5_count": f"{r5_hits}/{pos_cases}",
            "selection_recall": round(sel_tp / pos_cases, 4) if pos_cases else 0.0,
            "selection_tp": sel_tp,
            "selection_fn": sel_fn,
            "multi_skill_full_hit_count": f"{multi_full_hits}/{multi_total}",
            "hard_negative_precision": round(hn_tn / hn_cases, 4) if hn_cases else 0.0,
            "hard_negative_tn_count": f"{hn_tn}/{hn_cases}",
            "hard_negative_fp": hn_fp,
            "out_of_profile_precision": round(oop_tn / oop_cases, 4) if oop_cases else 0.0,
            "out_of_profile_tn_count": f"{oop_tn}/{oop_cases}",
            "out_of_profile_fp": oop_fp,
            "monolithic_tail_recall_at_1": round(mono_r1 / mono_total, 4) if mono_total else 0.0,
            "monolithic_tail_recall_at_5": round(mono_r5 / mono_total, 4) if mono_total else 0.0,
            "monolithic_tail_selection_recall": round(mono_sel / mono_total, 4) if mono_total else 0.0,
            "monolithic_tail_counts": f"R@1={mono_r1}/{mono_total}, R@5={mono_r5}/{mono_total}, Sel={mono_sel}/{mono_total}",
            "reference_only_recall_at_1": round(ref_r1 / ref_total, 4) if ref_total else 0.0,
            "reference_only_recall_at_5": round(ref_r5 / ref_total, 4) if ref_total else 0.0,
            "reference_only_selection_recall": round(ref_sel / ref_total, 4) if ref_total else 0.0,
            "reference_only_counts": f"R@1={ref_r1}/{ref_total}, R@5={ref_r5}/{ref_total}, Sel={ref_sel}/{ref_total}",
            "required_module_hit_rate": round(req_mod_hits / req_mod_cases, 4) if req_mod_cases else 0.0,
            "required_module_hit_count": f"{req_mod_hits}/{req_mod_cases}",
            "latency_p50_ms": round(_percentile(latencies_ms, 50.0), 2),
            "latency_p95_ms": round(_percentile(latencies_ms, 95.0), 2),
        },
        "cases": case_results,
    }


def _index_vector_counts(core: AIRCore) -> dict[str, int]:
    with core.index._connect() as conn:
        mods_total = conn.execute("SELECT COUNT(*) FROM module_docs").fetchone()[0]
        mod_vecs = conn.execute("SELECT COUNT(*) FROM module_vectors").fetchone()[0]
        skill_vecs = conn.execute("SELECT COUNT(*) FROM skill_vectors").fetchone()[0]
    return {
        "modules_count": int(mods_total),
        "module_vectors_count": int(mod_vecs),
        "skill_vectors_count": int(skill_vecs),
    }


def _configure_embed_client(core: AIRCore) -> None:
    client = OllamaEmbedClient(
        base_url=OLLAMA_URL,
        model=OLLAMA_MODEL,
        timeout_sec=OLLAMA_TIMEOUT_SEC,
    )
    core.embed_client = client
    core.index.embed_client = client
    core.loader.embed_client = client


def _format_pct(val: float) -> str:
    return f"{val * 100:.1f}%"


def _build_markdown_report(report: dict[str, Any]) -> str:
    cat = report["catalog"]
    idx1 = report["indexes"]["index_1"]
    idx2 = report["indexes"]["index_2"]
    enr = report["enrichment_stats"]

    lines: list[str] = [
        "# Wave 3 (Track B/A2): Сравнительный бенчмарк Arm A vs Arm B vs Arm C",
        "",
        f"- **Каталог навыков (read-only):** {cat['total_imported']} активных навыков "
        f"(`{cat['by_root'].get('skills', 0)}` из `~/.agents/skills` + "
        f"`{cat['by_root'].get('skills-library', 0)}` из `~/.agents/skills-library`), "
        f"ошибок импорта: {len(cat['import_errors'])}.",
        f"- **Эмбеддинги:** живой локальный Ollama (`{OLLAMA_URL}`, модель `{OLLAMA_MODEL}`, `timeout_sec={OLLAMA_TIMEOUT_SEC}`).",
        "- **Holdout-дисциплина:** `holdout.json` (20 кейсов) заморожен, настройка порогов не проводилась.",
        "",
        "## 1. Построение индексов (147 навыков)",
        "",
        "| Индекс | Конфигурация | Время сборки (с) | Размер `index.sqlite` (МБ) | Статус эмбеддингов |",
        "| --- | --- | ---: | ---: | --- |",
        f"| Index 1 (Arms A, B) | `use_embeddings=True, index_modules=True, embed_modules=False` | {idx1['build_time_sec']:.2f} | {idx1['index_sqlite_mb']:.3f} | `{idx1['embedding_status']}` ({idx1.get('module_vectors_count', 0)}/{idx1.get('modules_count', 0)} mod vecs) |",
        f"| Index 2 (Arm C) | `use_embeddings=True, index_modules=True, embed_modules=True` | {idx2['build_time_sec']:.2f} | {idx2['index_sqlite_mb']:.3f} | `{idx2['embedding_status']}` ({idx2.get('module_vectors_count', 0)}/{idx2.get('modules_count', 0)} mod vecs) |",
    ]
    if idx2.get("error_detail"):
        lines.append("")
        lines.append(f"> Примечание по Index 2 (`{idx2['embedding_status']}`): `{idx2['error_detail']}`")
    lines.extend([
        "",
        "## 2. Статистика детерминированного обогащения (`enrich_skill_deterministic`)",
        "",
        "| Метрика | Всего по 147 навыкам | Навыков с непустым полем |",
        "| --- | ---: | ---: |",
        f"| Секций (`section_count`, H1–H3) | {enr['total_sections']} | — |",
        f"| Heading aliases (`heading_aliases`) | {enr['heading_aliases_total']} | {enr['skills_with_heading_aliases']} / {enr['skills_analyzed']} |",
        f"| Reference links (`reference_links`) | {enr['reference_links_total']} | {enr['skills_with_reference_links']} / {enr['skills_analyzed']} |",
        f"| Tool hints (`tool_hints`) | {enr['tool_hints_total']} | {enr['skills_with_tool_hints']} / {enr['skills_analyzed']} |",
        f"| Inferred negative cues (`negative_cues`) | {enr['negative_cues_total']} | {enr['skills_with_negative_cues']} / {enr['skills_analyzed']} |",
        "",
    ])

    for split_key, split_title in [("dev", "3. Результаты на `dev.json` (18 кейсов)"), ("holdout", "4. Результаты на замороженном `holdout.json` (20 кейсов)")]:
        arms = report["splits"][split_key]["arms"]
        a = arms["arm_a"]["metrics"]
        b = arms["arm_b"]["metrics"]
        c = arms["arm_c"]["metrics"]

        lines.extend([
            f"## {split_title}",
            "",
            "| Метрика | Arm A (baseline) | Arm B (module FTS5) | Arm C (hybrid 2-level) |",
            "| --- | ---: | ---: | ---: |",
            f"| Retrieval Recall@1 | {_format_pct(a['retrieval_recall_at_1'])} ({a['retrieval_recall_at_1_count']}) | {_format_pct(b['retrieval_recall_at_1'])} ({b['retrieval_recall_at_1_count']}) | {_format_pct(c['retrieval_recall_at_1'])} ({c['retrieval_recall_at_1_count']}) |",
            f"| Retrieval Recall@5 | {_format_pct(a['retrieval_recall_at_5'])} ({a['retrieval_recall_at_5_count']}) | {_format_pct(b['retrieval_recall_at_5'])} ({b['retrieval_recall_at_5_count']}) | {_format_pct(c['retrieval_recall_at_5'])} ({c['retrieval_recall_at_5_count']}) |",
            f"| Selection Recall (TP / pos) | {_format_pct(a['selection_recall'])} ({a['selection_tp']}/{a['positive_cases']}, FN={a['selection_fn']}) | {_format_pct(b['selection_recall'])} ({b['selection_tp']}/{b['positive_cases']}, FN={b['selection_fn']}) | {_format_pct(c['selection_recall'])} ({c['selection_tp']}/{c['positive_cases']}, FN={c['selection_fn']}) |",
            f"| Multi-skill (все gold выбраны) | {a['multi_skill_full_hit_count']} | {b['multi_skill_full_hit_count']} | {c['multi_skill_full_hit_count']} |",
            f"| Hard-Negative Precision (`NO_SKILL_NEEDED`) | {_format_pct(a['hard_negative_precision'])} ({a['hard_negative_tn_count']}, FP={a['hard_negative_fp']}) | {_format_pct(b['hard_negative_precision'])} ({b['hard_negative_tn_count']}, FP={b['hard_negative_fp']}) | {_format_pct(c['hard_negative_precision'])} ({c['hard_negative_tn_count']}, FP={c['hard_negative_fp']}) |",
            f"| Out-of-Profile Precision (`NO_SKILL_NEEDED`) | {_format_pct(a['out_of_profile_precision'])} ({a['out_of_profile_tn_count']}, FP={a['out_of_profile_fp']}) | {_format_pct(b['out_of_profile_precision'])} ({b['out_of_profile_tn_count']}, FP={b['out_of_profile_fp']}) | {_format_pct(c['out_of_profile_precision'])} ({c['out_of_profile_tn_count']}, FP={c['out_of_profile_fp']}) |",
            f"| Monolithic-Tail Recall (Sel / R@1 / R@5) | {a['monolithic_tail_counts']} | {b['monolithic_tail_counts']} | {c['monolithic_tail_counts']} |",
            f"| Reference-Only Recall (Sel / R@1 / R@5) | {a['reference_only_counts']} | {b['reference_only_counts']} | {c['reference_only_counts']} |",
            f"| Required Module Hit Rate | {_format_pct(a['required_module_hit_rate'])} ({a['required_module_hit_count']}) | {_format_pct(b['required_module_hit_rate'])} ({b['required_module_hit_count']}) | {_format_pct(c['required_module_hit_rate'])} ({c['required_module_hit_count']}) |",
            f"| Query Latency p50 / p95 (мс) | {a['latency_p50_ms']:.1f} / {a['latency_p95_ms']:.1f} | {b['latency_p50_ms']:.1f} / {b['latency_p95_ms']:.1f} | {c['latency_p50_ms']:.1f} / {c['latency_p95_ms']:.1f} |",
            "",
        ])

        # Highlight differences / regressions per case
        diffs: list[str] = []
        a_cases = {x["case_id"]: x for x in arms["arm_a"]["cases"]}
        b_cases = {x["case_id"]: x for x in arms["arm_b"]["cases"]}
        c_cases = {x["case_id"]: x for x in arms["arm_c"]["cases"]}
        for cid, ca in a_cases.items():
            cb = b_cases[cid]
            cc = c_cases[cid]
            if (
                ca["actual_verdict"] != cb["actual_verdict"]
                or ca["actual_verdict"] != cc["actual_verdict"]
                or ca["selected_skills"] != cb["selected_skills"]
                or ca["selected_skills"] != cc["selected_skills"]
                or ca["required_module_hit"] != cb["required_module_hit"]
                or ca["required_module_hit"] != cc["required_module_hit"]
            ):
                diffs.append(
                    f"- `{cid}` ({ca['category']}, expected={ca['expected_verdict']}, gold={ca['gold_skills']}): "
                    f"Arm A -> {ca['actual_verdict']} {ca['selected_skills']} (mod={ca['required_module_hit']}); "
                    f"Arm B -> {cb['actual_verdict']} {cb['selected_skills']} (mod={cb['required_module_hit']}); "
                    f"Arm C -> {cc['actual_verdict']} {cc['selected_skills']} (mod={cc['required_module_hit']})."
                )
        if diffs:
            lines.append(f"### Расхождения по кейсам (`{split_key}`)")
            lines.append("")
            lines.extend(diffs)
            lines.append("")

        # Also list all FN / FP cases for transparency
        failures: list[str] = []
        for arm_name, arm_data in [("Arm A", arms["arm_a"]), ("Arm B", arms["arm_b"]), ("Arm C", arms["arm_c"])]:
            for x in arm_data["cases"]:
                if x["expected_verdict"] == "SELECT" and not x["selection_tp"]:
                    failures.append(
                        f"- [{arm_name}] `{x['case_id']}` ({x['category']}): FN — verdict=`{x['actual_verdict']}`, selected={x['selected_skills']}, top5={x['top5_candidates']}, gold={x['gold_skills']}"
                    )
                elif x["expected_verdict"] == "NO_SKILL_NEEDED" and x["actual_verdict"] != "NO_SKILL_NEEDED":
                    failures.append(
                        f"- [{arm_name}] `{x['case_id']}` ({x['category']}): FP — verdict=`{x['actual_verdict']}`, selected={x['selected_skills']}"
                    )
                elif x["required_modules"] and not x["required_module_hit"]:
                    failures.append(
                        f"- [{arm_name}] `{x['case_id']}` ({x['category']}): Module Miss — required={x['required_modules']}, loaded={x['loaded_modules']}"
                    )
        if failures:
            lines.append(f"### Ошибки и промахи (`{split_key}`)")
            lines.append("")
            lines.extend(failures)
            lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    discovered = _discover_skill_dirs()
    by_root: dict[str, int] = {}
    for root_name, _ in discovered:
        by_root[root_name] = by_root.get(root_name, 0) + 1

    dev_data = json.loads(DEV_DATASET_PATH.read_text(encoding="utf-8"))
    holdout_data = json.loads(HOLDOUT_DATASET_PATH.read_text(encoding="utf-8"))
    dev_cases = dev_data["cases"]
    holdout_cases = holdout_data["cases"]

    with tempfile.TemporaryDirectory(prefix="air-eval-v2-arms-") as tmp_str:
        tmp_root = Path(tmp_str)

        # ------------------------------------------------------------------
        # Index 1: skill-level + module FTS5 only (embed_modules=False)
        # ------------------------------------------------------------------
        ws1 = tmp_root / "ws_index1"
        core1 = AIRCore(
            workspace_dir=ws1,
            ollama_url=OLLAMA_URL,
            ollama_model=OLLAMA_MODEL,
            use_embeddings=True,
        )
        _configure_embed_client(core1)
        imported1, errors1 = _import_all_skills(core1, discovered)

        t_idx1 = time.perf_counter()
        sync1 = core1.index.sync_from_registry(
            core1.registry,
            use_embeddings=True,
            index_modules=True,
            embed_modules=False,
        )
        idx1_build_sec = time.perf_counter() - t_idx1
        idx1_db_path = ws1 / "index.sqlite"
        idx1_size_mb = (idx1_db_path.stat().st_size / (1024 * 1024)) if idx1_db_path.is_file() else 0.0
        idx1_counts = _index_vector_counts(core1)

        enrichment_stats = _compute_enrichment_stats(core1)

        loader_fts = SelectiveLoader(
            core1.registry,
            embed_client=core1.embed_client,
            index=core1.index,
            hybrid_mode=False,
        )

        # ------------------------------------------------------------------
        # Index 2: full 2-level with precomputed module embeddings
        # ------------------------------------------------------------------
        ws2 = tmp_root / "ws_index2"
        core2 = AIRCore(
            workspace_dir=ws2,
            ollama_url=OLLAMA_URL,
            ollama_model=OLLAMA_MODEL,
            use_embeddings=True,
        )
        _configure_embed_client(core2)
        imported2, errors2 = _import_all_skills(core2, discovered)

        t_idx2 = time.perf_counter()
        sync2 = core2.index.sync_from_registry(
            core2.registry,
            use_embeddings=True,
            index_modules=True,
            embed_modules=True,
        )
        idx2_build_sec = time.perf_counter() - t_idx2
        idx2_db_path = ws2 / "index.sqlite"
        idx2_size_mb = (idx2_db_path.stat().st_size / (1024 * 1024)) if idx2_db_path.is_file() else 0.0
        idx2_counts = _index_vector_counts(core2)

        loader_hybrid = SelectiveLoader(
            core2.registry,
            embed_client=core2.embed_client,
            index=core2.index,
            hybrid_mode=True,
        )

        # ------------------------------------------------------------------
        # Evaluate Arms A, B, C on dev (18) and holdout (20)
        # ------------------------------------------------------------------
        splits_report: dict[str, Any] = {}
        for split_name, cases in [("dev", dev_cases), ("holdout", holdout_cases)]:
            arm_a = _evaluate_arm(
                arm_id="arm_a",
                arm_label="Arm A (skill-level baseline, enable_module_retrieval=False)",
                core=core1,
                loader=loader_fts,
                enable_module_retrieval=False,
                hybrid_loader=False,
                cases=cases,
            )
            arm_b = _evaluate_arm(
                arm_id="arm_b",
                arm_label="Arm B (module FTS5, enable_module_retrieval=True)",
                core=core1,
                loader=loader_fts,
                enable_module_retrieval=True,
                hybrid_loader=False,
                cases=cases,
            )
            arm_c = _evaluate_arm(
                arm_id="arm_c",
                arm_label="Arm C (full 2-level + hybrid SelectiveLoader)",
                core=core2,
                loader=loader_hybrid,
                enable_module_retrieval=True,
                hybrid_loader=True,
                cases=cases,
            )
            splits_report[split_name] = {
                "case_count": len(cases),
                "arms": {
                    "arm_a": arm_a,
                    "arm_b": arm_b,
                    "arm_c": arm_c,
                },
            }

        report: dict[str, Any] = {
            "benchmark": "wave3_track_b_a2_arms_v2",
            "ollama_url": OLLAMA_URL,
            "ollama_model": OLLAMA_MODEL,
            "ollama_timeout_sec": OLLAMA_TIMEOUT_SEC,
            "catalog": {
                "source_dirs": [str(p) for p in SOURCE_SKILLS_DIRS],
                "discovered_total": len(discovered),
                "by_root": by_root,
                "total_imported": imported1,
                "import_errors": errors1 + errors2,
            },
            "indexes": {
                "index_1": {
                    "config": {"use_embeddings": True, "index_modules": True, "embed_modules": False},
                    "build_time_sec": round(idx1_build_sec, 3),
                    "index_sqlite_mb": round(idx1_size_mb, 3),
                    "embedding_status": sync1.embedding_status,
                    "error_detail": sync1.error_detail,
                    "indexed": sync1.indexed,
                    "reembedded": sync1.reembedded,
                    **idx1_counts,
                },
                "index_2": {
                    "config": {"use_embeddings": True, "index_modules": True, "embed_modules": True},
                    "build_time_sec": round(idx2_build_sec, 3),
                    "index_sqlite_mb": round(idx2_size_mb, 3),
                    "embedding_status": sync2.embedding_status,
                    "error_detail": sync2.error_detail,
                    "indexed": sync2.indexed,
                    "reembedded": sync2.reembedded,
                    **idx2_counts,
                },
            },
            "enrichment_stats": enrichment_stats,
            "splits": splits_report,
        }

        REPORT_JSON_PATH.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        REPORT_MD_PATH.write_text(_build_markdown_report(report), encoding="utf-8")

        # Print concise summary to stdout
        print(f"Catalog: {imported1}/{len(discovered)} skills imported (errors={len(errors1) + len(errors2)})")
        print(f"Index 1: {idx1_build_sec:.2f}s, {idx1_size_mb:.3f} MB, embed={sync1.embedding_status}, counts={idx1_counts}")
        print(f"Index 2: {idx2_build_sec:.2f}s, {idx2_size_mb:.3f} MB, embed={sync2.embedding_status}, counts={idx2_counts}, error={sync2.error_detail}")
        print(f"Enrichment: {enrichment_stats}")
        for split_name in ("dev", "holdout"):
            print(f"\n=== {split_name.upper()} ===")
            for arm_key in ("arm_a", "arm_b", "arm_c"):
                m = splits_report[split_name]["arms"][arm_key]["metrics"]
                print(
                    f"  {arm_key}: R@1={m['retrieval_recall_at_1_count']} ({m['retrieval_recall_at_1']:.2%}), "
                    f"R@5={m['retrieval_recall_at_5_count']} ({m['retrieval_recall_at_5']:.2%}), "
                    f"Sel={m['selection_tp']}/{m['positive_cases']} (FN={m['selection_fn']}), "
                    f"HN={m['hard_negative_tn_count']} (FP={m['hard_negative_fp']}), "
                    f"OOP={m['out_of_profile_tn_count']} (FP={m['out_of_profile_fp']}), "
                    f"Mono=[{m['monolithic_tail_counts']}], "
                    f"Ref=[{m['reference_only_counts']}], "
                    f"ModHit={m['required_module_hit_count']}, "
                    f"Lat p50/p95={m['latency_p50_ms']}/{m['latency_p95_ms']} ms"
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
