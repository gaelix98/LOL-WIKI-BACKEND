"""Automated KPI benchmark runner for the LoL Wiki Oracle (`lolwiki.agent.ask`).

Usage (from `backend/`):
    uv run python evals/run_benchmark.py
    uv run python evals/run_benchmark.py --ids T06,T12,T21
    uv run python evals/run_benchmark.py --limit 5
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from lolwiki.agent import ask
from lolwiki.config import get_settings

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_INLINE_CITE_RE = re.compile(r"\[\d+(?:\s*,\s*\d+)*\]")
_IT_WORDS = frozenset({
    "il", "lo", "la", "le", "gli", "un", "una", "del", "della", "delle", "dei", "degli",
    "che", "non", "sono", "è", "per", "con", "nella", "nel", "nelle", "su", "tra", "come",
    "questo", "questa", "storia", "fonti", "locali", "canon", "canonica", "invece", "anche",
})
_EN_WORDS = frozenset({
    "the", "and", "that", "with", "from", "this", "which", "have", "been", "were", "does",
    "not", "their", "into", "between", "sources", "local", "establish", "evidence", "story",
    "canon", "considered", "appears", "within", "about", "there", "these", "would",
})
_ABSTENTION_MARKERS = (
    "no matching evidence",
    "do not establish",
    "non stabiliscono",
    "non contengono",
    "nessuna evidenza",
    "non è presente nelle fonti",
    "non sono presenti nelle fonti",
    "non è presente nei documenti",
    "fonti locali non",
    "documenti locali non",
    "non supportano",
    "fuori dalla copertura",
)


class _TraceCollector(logging.Handler):
    """Captures structured `lolwiki.agent` log events for a single turn."""

    def __init__(self) -> None:
        super().__init__()
        self.steps = 0
        self.refused_reason: str | None = None
        self.supported: bool | None = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = json.loads(record.getMessage())
        except ValueError:
            return
        event = payload.get("event")
        if event == "navigation.step":
            self.steps += 1
        elif event == "answer.refused":
            self.refused_reason = payload.get("reason")
        elif event == "answer.evaluated":
            self.supported = payload.get("supported")


def detect_language(text: str) -> str:
    """Lightweight IT vs EN detector on answer prose."""
    tokens = re.findall(r"[a-zàèéìòù']+", text.casefold())
    if not tokens:
        return "unknown"
    it_score = sum(1 for t in tokens if t in _IT_WORDS) + sum(1 for c in text if c in "àèéìòù")
    en_score = sum(1 for t in tokens if t in _EN_WORDS)
    if it_score == en_score:
        return "unknown"
    return "it" if it_score > en_score else "en"


def is_abstention(answer_text: str, sources: list[dict], collector: _TraceCollector,
                  use_markers: bool = True) -> bool:
    """Hard refusals always count; phrase markers only when an abstention is the expected outcome,
    since a partial answer may legitimately say that part of the sources is missing."""
    if collector.refused_reason in ("no_matching_evidence", "insufficient_evidence"):
        return True
    if not sources:
        return True
    return use_markers and any(marker in answer_text.casefold() for marker in _ABSTENTION_MARKERS)


def _numbers_normalized(text: str) -> str:
    """Lowercased text without thousands separators (3.500 / 3,500 → 3500) for numeric matching."""
    return re.sub(r"(?<=\d)[.,](?=\d{3}(?!\d))", "", text.casefold())


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(p * len(ordered)) - 1))
    return ordered[k]


def evaluate_case(settings, case: dict) -> dict:
    agent_logger = logging.getLogger("lolwiki.agent")
    history: list[dict] = []
    turn_results: list[dict] = []
    all_answers_text: list[str] = []

    for idx, turn in enumerate(case["turns"], 1):
        collector = _TraceCollector()
        agent_logger.addHandler(collector)
        started = perf_counter()
        error_msg = None
        result: dict = {"answer": "", "sources": []}
        try:
            result = ask(settings, turn["question"], history=history or None)
        except Exception as exc:  # noqa: BLE001
            error_msg = f"{type(exc).__name__}: {exc}"
        finally:
            agent_logger.removeHandler(collector)
        elapsed = round(perf_counter() - started, 2)

        answer_text = result.get("answer", "")
        sources = result.get("sources") or []
        detected_lang = detect_language(answer_text)
        abstained = is_abstention(answer_text, sources, collector, use_markers=case["expect_abstention"])
        # Hardcoded English refusal strings from agent.py are treated as abstention, not language drift
        # unless the case didn't expect abstention.
        is_hardcoded_refusal = collector.refused_reason in ("no_matching_evidence", "insufficient_evidence")
        lang_ok = (detected_lang == turn["expected_lang"]) or (is_hardcoded_refusal and case["expect_abstention"])
        inline_cites = _INLINE_CITE_RE.findall(answer_text)
        citation_ok = True if (case["expect_abstention"] or abstained) else (bool(inline_cites) and bool(sources))

        turn_results.append({
            "turn": idx,
            "question": turn["question"],
            "expected_lang": turn["expected_lang"],
            "detected_lang": detected_lang,
            "language_ok": lang_ok,
            "answer": answer_text,
            "sources": sources,
            "sources_count": len(sources),
            "inline_citations_count": len(inline_cites),
            "citation_ok": citation_ok,
            "abstained": abstained,
            "refused_reason": collector.refused_reason,
            "steps": collector.steps,
            "latency_s": elapsed,
            "error": error_msg,
        })
        all_answers_text.append(answer_text)
        history.append({"role": "user", "content": turn["question"]})
        history.append({"role": "assistant", "content": answer_text})

    combined = "\n".join(all_answers_text).casefold()
    must_any = case.get("must_mention_any") or []
    last_turn = turn_results[-1]

    if any(t["error"] for t in turn_results):
        rule_ok = False
        verdict = "ERROR"
    elif case["expect_abstention"]:
        rule_ok = last_turn["abstained"]
        verdict = "PASS" if (rule_ok and all(t["language_ok"] for t in turn_results)) else "FAIL"
    else:
        keyword_ok = (not must_any) or any(kw.casefold() in combined for kw in must_any)
        normalized = _numbers_normalized(combined)
        keyword_ok = keyword_ok and all(kw.casefold() in normalized for kw in case.get("must_mention_all") or [])
        rule_ok = keyword_ok and not last_turn["abstained"]
        lang_all_ok = all(t["language_ok"] for t in turn_results)
        cite_all_ok = all(t["citation_ok"] for t in turn_results)
        if rule_ok and lang_all_ok and cite_all_ok:
            verdict = "PASS"
        elif rule_ok and (lang_all_ok or cite_all_ok):
            verdict = "WARN"
        else:
            verdict = "FAIL"

    return {
        "id": case["id"],
        "category": case["category"],
        "expect_abstention": case["expect_abstention"],
        "rubric": case["rubric"],
        "rule_ok": rule_ok,
        "language_ok": all(t["language_ok"] for t in turn_results),
        "citation_ok": all(t["citation_ok"] for t in turn_results),
        "auto_verdict": verdict,
        "turns": turn_results,
    }


def compute_kpis(results: list[dict]) -> dict:
    turns = [t for r in results for t in r["turns"]]
    latencies = [t["latency_s"] for t in turns if t["error"] is None]
    steps = [t["steps"] for t in turns if t["error"] is None]

    def pct(num: int, den: int) -> float:
        return round((100.0 * num / den), 1) if den else 0.0

    non_abstention_turns = [t for r in results if not r["expect_abstention"] for t in r["turns"]]
    canon_cases = [r for r in results if r["category"] == "canon_rigor"]
    abstention_cases = [r for r in results if r["expect_abstention"]]
    multihop_cases = [r for r in results if r["category"] == "multi_hop_lore"]
    gameplay_cases = [r for r in results if r["category"] == "gameplay_precision"]
    multiturn_cases = [r for r in results if r["category"] == "multi_turn"]

    return {
        "total_cases": len(results),
        "total_turns": len(turns),
        "pass_cases": sum(1 for r in results if r["auto_verdict"] == "PASS"),
        "warn_cases": sum(1 for r in results if r["auto_verdict"] == "WARN"),
        "fail_cases": sum(1 for r in results if r["auto_verdict"] == "FAIL"),
        "error_cases": sum(1 for r in results if r["auto_verdict"] == "ERROR"),
        "overall_pass_rate_pct": pct(sum(1 for r in results if r["auto_verdict"] == "PASS"), len(results)),
        "language_lock_pct": pct(sum(1 for t in turns if t["language_ok"]), len(turns)),
        "citation_presence_pct": pct(sum(1 for t in non_abstention_turns if t["citation_ok"]), len(non_abstention_turns)),
        "canon_rigor_pct": pct(sum(1 for r in canon_cases if r["rule_ok"]), len(canon_cases)),
        "abstention_accuracy_pct": pct(sum(1 for r in abstention_cases if r["rule_ok"]), len(abstention_cases)),
        "multi_hop_recall_pct": pct(sum(1 for r in multihop_cases if r["rule_ok"]), len(multihop_cases)),
        "gameplay_precision_pct": pct(sum(1 for r in gameplay_cases if r["rule_ok"]), len(gameplay_cases)),
        "multi_turn_pass_pct": pct(sum(1 for r in multiturn_cases if r["auto_verdict"] == "PASS"), len(multiturn_cases)),
        "latency_p50_s": round(statistics.median(latencies), 2) if latencies else 0.0,
        "latency_p95_s": round(percentile(latencies, 0.95), 2) if latencies else 0.0,
        "avg_steps": round(statistics.mean(steps), 2) if steps else 0.0,
    }


def render_markdown(model: str, stamp: str, kpis: dict, results: list[dict]) -> str:
    lines = [
        f"# LoL Wiki Oracle Benchmark — {stamp}",
        "",
        f"- **Model:** `{model}`",
        f"- **Cases:** {kpis['total_cases']} ({kpis['total_turns']} turns)",
        f"- **Auto Verdicts:** PASS={kpis['pass_cases']} · WARN={kpis['warn_cases']} · FAIL={kpis['fail_cases']} · ERROR={kpis['error_cases']}",
        "",
        "## KPI Dashboard",
        "",
        "| KPI | Risultato | Target |",
        "|---|---:|---:|",
        f"| Overall Auto-Pass Rate | **{kpis['overall_pass_rate_pct']}%** | ≥ 90% |",
        f"| Language Lock (per turno) | **{kpis['language_lock_pct']}%** | 100% |",
        f"| Inline Citation Presence | **{kpis['citation_presence_pct']}%** | ≥ 90% |",
        f"| Canon & LoR Rigor (auto) | **{kpis['canon_rigor_pct']}%** | 100% |",
        f"| Abstention Accuracy | **{kpis['abstention_accuracy_pct']}%** | ≥ 95% |",
        f"| Multi-Hop Lore Recall | **{kpis['multi_hop_recall_pct']}%** | ≥ 85% |",
        f"| Gameplay Precision | **{kpis['gameplay_precision_pct']}%** | 100% |",
        f"| Multi-Turn Pass | **{kpis['multi_turn_pass_pct']}%** | 100% |",
        f"| Latency P50 / P95 | **{kpis['latency_p50_s']}s / {kpis['latency_p95_s']}s** | P50 ≤ 12s |",
        f"| Avg Navigation Steps | **{kpis['avg_steps']}** | ≤ 5 |",
        "",
        "## Riepilogo per Caso",
        "",
        "| ID | Categoria | Verdict | Lang | Cite | Rule | Steps | Latenza |",
        "|---|---|---:|:---:|:---:|:---:|---:|---:|",
    ]
    for r in results:
        total_steps = sum(t["steps"] for t in r["turns"])
        total_lat = round(sum(t["latency_s"] for t in r["turns"]), 2)
        lines.append(
            f"| {r['id']} | `{r['category']}` | **{r['auto_verdict']}** | "
            f"{'OK' if r['language_ok'] else 'NO'} | {'OK' if r['citation_ok'] else 'NO'} | "
            f"{'OK' if r['rule_ok'] else 'NO'} | {total_steps} | {total_lat}s |"
        )

    lines += ["", "## Dettaglio Risposte (per revisione Groundedness manuale)", ""]
    for r in results:
        lines += [
            f"### {r['id']} — `{r['category']}` — **{r['auto_verdict']}**",
            f"- *Rubrica:* {r['rubric']}",
            "",
        ]
        for t in r["turns"]:
            srcs = ", ".join(f"`[{s['number']}] {s['path']}`" for s in t["sources"]) or "_nessuna_"
            lines += [
                f"**Turno {t['turn']}** (`{t['expected_lang']}` → rilevato `{t['detected_lang']}`, {t['steps']} step, {t['latency_s']}s)",
                f"> **Q:** {t['question']}",
                "",
                t["answer"] if not t["error"] else f"**ERROR:** `{t['error']}`",
                "",
                f"- Fonti: {srcs}",
                "",
            ]
    return "\n".join(lines).rstrip("\n") + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run automated KPI benchmark against lolwiki.agent.ask.")
    parser.add_argument("--dataset", type=Path, default=Path(__file__).with_name("dataset.jsonl"))
    parser.add_argument("--ids", type=str, default="", help="Comma-separated case IDs, e.g. T06,T12,T21")
    parser.add_argument("--limit", type=int, default=0, help="Run only the first N selected cases.")
    parser.add_argument("--out-dir", type=Path, default=Path(__file__).with_name("results"))
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite benchmark.json and benchmark.md instead of creating timestamped reports.",
    )
    args = parser.parse_args()

    cases = [json.loads(line) for line in args.dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.ids:
        wanted = {item.strip().upper() for item in args.ids.split(",") if item.strip()}
        cases = [c for c in cases if c["id"].upper() in wanted]
    if args.limit > 0:
        cases = cases[:args.limit]
    if not cases:
        print("No matching benchmark cases.", file=sys.stderr)
        return 1

    settings = get_settings()
    # Keep agent trace logs quiet on stdout while _TraceCollector still captures them.
    agent_logger = logging.getLogger("lolwiki.agent")
    agent_logger.handlers.clear()
    agent_logger.addHandler(logging.NullHandler())
    agent_logger.propagate = False

    print(f"Running {len(cases)} benchmark case(s) with model={settings.llm_model}...")
    results: list[dict] = []
    for i, case in enumerate(cases, 1):
        res = evaluate_case(settings, case)
        results.append(res)
        total_lat = round(sum(t["latency_s"] for t in res["turns"]), 2)
        total_steps = sum(t["steps"] for t in res["turns"])
        print(
            f"[{i:02d}/{len(cases):02d}] {res['id']} ({res['category']:18s}) -> "
            f"{res['auto_verdict']:5s} | lang={'OK' if res['language_ok'] else 'NO'} "
            f"cite={'OK' if res['citation_ok'] else 'NO'} rule={'OK' if res['rule_ok'] else 'NO'} "
            f"| {total_steps} steps | {total_lat}s"
        )

    kpis = compute_kpis(results)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    report_stem = "benchmark" if args.overwrite else f"benchmark_{stamp}"
    json_path = args.out_dir / f"{report_stem}.json"
    md_path = args.out_dir / f"{report_stem}.md"
    json_path.write_text(
        json.dumps({"timestamp": stamp, "model": settings.llm_model, "kpis": kpis, "results": results},
                   indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(render_markdown(settings.llm_model, stamp, kpis, results), encoding="utf-8")

    print("\n=== KPI SUMMARY ===")
    for k, v in kpis.items():
        print(f"  {k}: {v}")
    print(f"\nReport JSON: {json_path}")
    print(f"Report MD:   {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
