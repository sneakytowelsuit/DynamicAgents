#!/usr/bin/env python
# ruff: noqa: E501
"""Routing eval: run router backends over evals/router_cases.yaml and report quality, speed, cost.

    direnv exec . uv run python scripts/router_eval.py                      # everything, once
    direnv exec . uv run python scripts/router_eval.py --backends jev_per_skill,triggers --repeat 2
    direnv exec . uv run python scripts/router_eval.py --limit 10           # smoke run

Backends: triggers, jev_per_skill, jev_single_choice, llm, layered (as configured in hollow.yaml).
The llm backend uses hollow.yaml's `router.llm` (Haiku through the Claude CLI on the subscription
unless ANTHROPIC_API_KEY is set), so a full pass costs real (small) money; `--backends` limits it.

Metrics (ambiguous cases are excluded from the headline numbers and reported separately):
exact-set accuracy, micro P/R/F1 over skills, per-skill P/R, latency p50/p95, input tokens and
estimated cost (Jev $0.042 / 1M input tokens; the CLI path reports the SDK's total_cost_usd),
stability across `--repeat` runs, and a threshold sweep (0.30-0.80) over the stored scores of
jev_per_skill and llm (no extra calls). Markdown goes to stdout, JSON to .state/evals/.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hollow.core.types import Principal, RequestContext  # noqa: E402
from hollow.router import TriggerRouter, build_router  # noqa: E402
from hollow.router.layered import estimate_tokens  # noqa: E402
from hollow.sources import LocalSkillSource  # noqa: E402

JEV_USD_PER_TOKEN = 0.042 / 1_000_000
ALL_BACKENDS = ["triggers", "jev_per_skill", "jev_single_choice", "llm", "layered"]
THRESHOLDS = [round(0.10 + 0.05 * i, 2) for i in range(15)]  # 0.10 .. 0.80 (spec: 0.30-0.80)

# -- filler for long prompts ---------------------------------------------------------------

_TEAMS = ["platform", "finance", "support", "sales", "design", "security", "data", "mobile"]
_TOPICS = ["hiring plan", "budget", "roadmap", "vendor contract", "incident review", "pricing"]
_VERBS = ["reviewed", "debated", "postponed", "approved", "questioned", "revisited"]
_PKGS = ["auth", "billing", "search", "sync", "exports", "notifications", "onboarding", "api"]
_PLACES = ["Madrid", "Lyon", "Turin", "Gdansk", "Porto", "Graz"]


def filler(kind: str, tokens: int) -> str:
    out: list[str] = []
    size = 0
    i = 0
    while size < tokens * 4:
        i += 1
        t, v, p = _TEAMS[i % 8], _VERBS[i % 6], _TOPICS[(i * 7) % 6]
        if kind == "meeting":
            s = (
                f"Item {i}. The {t} team {v} the {p}. Attendees raised {i % 5 + 1} concerns about "
                f"timing and cost, and the chair noted that the figure of {i * 13 % 97 + 3} "
                f"percent would be revisited next quarter. Action: {t} to report back in {i % 6 + 1} "
                f"weeks.\n\n"
            )
        elif kind == "changes":
            pk = _PKGS[i % 8]
            kinds = ["feat", "fix", "chore", "docs"]
            s = f"- {kinds[i % 4]}({pk}): change #{i}: adjust {pk} handling for case {i * 31 % 400}\n"
        elif kind == "email":
            s = (
                f"On message {i}, the {t} lead wrote that the offsite in {_PLACES[i % 6]} needs a "
                f"final headcount, that the venue deposit is due in {i % 9 + 2} days, and that "
                f"travel should be booked early.\n\n"
            )
        else:  # essay
            s = (
                f"Paragraph {i}. Cities grow through a patient accumulation of small decisions: "
                f"where a road bends, which corner gets a market, how far apart the {t} offices "
                f"sit. In the {i % 4 + 2}th century of such growth, the number seven recurs "
                f"{i % 3} times in the records, which proves little but amuses historians.\n\n"
            )
        out.append(s)
        size += len(s)
    return "".join(out)


# -- loading -------------------------------------------------------------------------------


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases = yaml.safe_load(path.read_text())
    for c in cases:
        c["expected"] = set(c.get("expected") or [])
        c["ambiguous"] = bool(c.get("ambiguous", False))
        if "{doc}" in c["prompt"]:
            c["prompt"] = c["prompt"].replace(
                "{doc}", filler(c.get("filler", "essay"), int(c["filler_tokens"]))
            )
        c["est_tokens"] = estimate_tokens(c["prompt"])
    return cases


def build_backends(names: list[str], router_cfg: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    thr = float(router_cfg.get("threshold", 0.5))
    for n in names:
        if n == "triggers":
            out[n] = TriggerRouter()
        elif n in ("jev_per_skill", "jev_single_choice"):
            jev = copy.deepcopy(router_cfg.get("jev") or {})
            jev["strategy"] = "per_skill" if n == "jev_per_skill" else "single_choice"
            out[n] = build_router({"kind": "jev", "threshold": thr, "jev": jev})
        elif n == "llm":
            out[n] = build_router(
                {"kind": "llm", "threshold": thr, "llm": router_cfg.get("llm") or {}}
            )
        elif n == "layered":
            out[n] = build_router({**router_cfg, "kind": "layered"})
        else:
            raise SystemExit(f"unknown backend {n!r}; choose from {ALL_BACKENDS}")
    return out


# -- running -------------------------------------------------------------------------------


def _usage(res: Any) -> tuple[int, float | None]:
    """(input tokens, cost in USD or None if unknown) for the backend that answered."""
    d = res.detail
    used = d.get("backend_used")
    sub = d.get(used) if used in ("jev", "llm") else d
    usage = (sub or {}).get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    tokens = sum(
        int(usage.get(k) or 0)
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    backend = res.backend
    if backend == "jev" or used == "jev":
        return tokens, tokens * JEV_USD_PER_TOKEN
    if backend == "triggers" or used is None and backend == "layered":
        return 0, 0.0
    cost = usage.get("cost_usd")
    return tokens, (float(cost) if cost is not None else None)


async def run_one(router: Any, skills: list[Any], case: dict[str, Any]) -> dict[str, Any]:
    ctx = RequestContext("eval", "eval", Principal("eval"), case["prompt"])
    t0 = time.perf_counter()
    rec: dict[str, Any] = {"error": None, "backend_used": None}
    try:
        res = await router.route(case["prompt"], skills, ctx)
    except Exception as e:  # noqa: BLE001
        rec.update(got=[], scores={}, error=f"{type(e).__name__}: {e}", tokens=0, cost=0.0)
    else:
        scores = res.detail.get("scores")
        used = res.detail.get("backend_used")
        if scores is None and used in ("jev", "llm"):
            scores = (res.detail.get(used) or {}).get("scores")
        tokens, cost = _usage(res)
        errs = res.detail.get("errors") or {}
        rec.update(
            got=sorted(p.skill for p in res.predictions),
            scores=scores or {},
            tokens=tokens,
            cost=cost,
            backend_used=used,
            error=json.dumps(errs) if errs and used is None else None,
            fallback_errors=errs or None,
        )
    rec["latency_s"] = time.perf_counter() - t0
    return rec


async def run_backend(
    name: str, router: Any, skills: list[Any], cases: list[dict[str, Any]], repeat: int
) -> list[list[dict[str, Any]]]:
    runs = []
    for r in range(repeat):
        recs = []
        for i, c in enumerate(cases):
            recs.append(await run_one(router, skills, c))
            print(f"\r[{name} run {r + 1}/{repeat}] {i + 1}/{len(cases)}", end="", file=sys.stderr)
        print(file=sys.stderr)
        runs.append(recs)
    return runs


# -- metrics -------------------------------------------------------------------------------


def prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    p = tp / (tp + fp) if tp + fp else 1.0
    r = tp / (tp + fn) if tp + fn else 1.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return p, r, f


def pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, round(q * (len(s) - 1)))]


def score_sets(
    cases: list[dict[str, Any]], got: list[set[str]], skill_names: list[str]
) -> dict[str, Any]:
    tp = fp = fn = exact = 0
    per = {s: [0, 0, 0] for s in skill_names}
    for c, g in zip(cases, got, strict=True):
        e = c["expected"]
        exact += g == e
        tp, fp, fn = tp + len(g & e), fp + len(g - e), fn + len(e - g)
        for s in skill_names:
            per[s][0] += s in g and s in e
            per[s][1] += s in g and s not in e
            per[s][2] += s not in g and s in e
    p, r, f = prf(tp, fp, fn)
    return {
        "n": len(cases),
        "exact": exact,
        "accuracy": exact / len(cases) if cases else 0.0,
        "precision": p,
        "recall": r,
        "f1": f,
        "per_skill": {
            s: dict(zip(("precision", "recall"), prf(*v)[:2], strict=True)) for s, v in per.items()
        },
    }


def summarize(
    name: str, runs: list[list[dict[str, Any]]], cases: list[dict[str, Any]], skill_names: list[str]
) -> dict[str, Any]:
    first = runs[0]
    got = [set(r["got"]) for r in first]
    core = [i for i, c in enumerate(cases) if not c["ambiguous"]]
    amb = [i for i, c in enumerate(cases) if c["ambiguous"]]
    sel = lambda idx: ([cases[i] for i in idx], [got[i] for i in idx])  # noqa: E731
    out: dict[str, Any] = {
        "name": name,
        "core": score_sets(*sel(core), skill_names),
        "ambiguous": score_sets(*sel(amb), skill_names) if amb else None,
    }
    cats: dict[str, list[int]] = defaultdict(list)
    for i, c in enumerate(cases):
        cats[c["category"]].append(i)
    out["by_category"] = {
        k: {"n": len(v), "exact": sum(got[i] == cases[i]["expected"] for i in v)}
        for k, v in cats.items()
    }
    lat = [r["latency_s"] * 1000 for run in runs for r in run]
    out["latency_ms"] = {"p50": pct(lat, 0.5), "p95": pct(lat, 0.95), "mean": statistics.fmean(lat)}
    recs = [r for run in runs for r in run]
    out["input_tokens"] = sum(r["tokens"] for r in recs)
    known = [r["cost"] for r in recs if r["cost"] is not None]
    out["cost_usd"] = sum(known)
    out["cost_unknown_calls"] = len(recs) - len(known)
    out["errors"] = sum(1 for r in recs if r["error"])
    out["runs"] = len(runs)
    out["unstable"] = (
        [
            cases[i]["id"]
            for i in range(len(cases))
            if len({tuple(run[i]["got"]) for run in runs}) > 1
        ]
        if len(runs) > 1
        else None
    )
    out["backend_used"] = dict(
        defaultdict(int, {}) if name != "layered" else _count([r["backend_used"] for r in first])
    )
    return out


def _count(items: list[Any]) -> dict[str, int]:
    d: dict[str, int] = defaultdict(int)
    for x in items:
        d[str(x)] += 1
    return dict(d)


def sweep(
    runs: list[list[dict[str, Any]]], cases: list[dict[str, Any]], skill_names: list[str]
) -> list[dict[str, Any]]:
    first = runs[0]
    idx = [i for i, c in enumerate(cases) if not c["ambiguous"] and not first[i]["error"]]
    rows = []
    for t in THRESHOLDS:
        got = [{s for s, p in first[i]["scores"].items() if p >= t} for i in idx]
        m = score_sets([cases[i] for i in idx], got, skill_names)
        rows.append(
            {"threshold": t, **{k: m[k] for k in ("accuracy", "precision", "recall", "f1")}}
        )
    return rows


def best_threshold(rows: list[dict[str, Any]]) -> dict[str, Any]:
    top = max(r["f1"] for r in rows)
    plateau = [r["threshold"] for r in rows if r["f1"] >= top - 1e-9]
    near = [r["threshold"] for r in rows if r["f1"] >= top - 0.01]
    return {"best_f1": top, "argmax": plateau, "within_0.01": [min(near), max(near)]}


# -- report --------------------------------------------------------------------------------


def report(
    summaries: dict[str, Any],
    sweeps: dict[str, Any],
    cases: list[dict[str, Any]],
    skill_names: list[str],
    raw: dict[str, Any],
) -> str:
    L: list[str] = []
    core_n = sum(not c["ambiguous"] for c in cases)
    long_n = sum(c["est_tokens"] > 2500 for c in cases)
    L.append(
        f"# Router eval\n\n{len(cases)} cases ({core_n} core + {len(cases) - core_n} ambiguous; "
        f"{long_n} with > 2,500 est. tokens). Headline numbers exclude ambiguous cases.\n"
    )
    L.append("## Headline (core cases)\n")
    L.append(
        "| backend | exact | acc | P | R | F1 | p50 ms | p95 ms | input tok | est. cost | errors |"
    )
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for n, s in summaries.items():
        c = s["core"]
        cost = f"${s['cost_usd']:.4f}" + (
            f" (+{s['cost_unknown_calls']} unknown)" if s["cost_unknown_calls"] else ""
        )
        L.append(
            f"| {n} | {c['exact']}/{c['n']} | {c['accuracy']:.1%} | {c['precision']:.2f} | "
            f"{c['recall']:.2f} | {c['f1']:.2f} | {s['latency_ms']['p50']:.0f} | "
            f"{s['latency_ms']['p95']:.0f} | {s['input_tokens']} | {cost} | {s['errors']} |"
        )
    L.append(
        "\nCost: Jev at $0.042 / 1M input tokens; LLM via the CLI reports the SDK's "
        "`total_cost_usd` (subscription usage, not billed per token). Latency and tokens "
        "cover every run when `--repeat` > 1.\n"
    )
    L.append("## Ambiguous cases (separate)\n")
    L.append("| backend | exact | P | R |")
    L.append("|---|---|---|---|")
    for n, s in summaries.items():
        a = s["ambiguous"]
        if a:
            L.append(f"| {n} | {a['exact']}/{a['n']} | {a['precision']:.2f} | {a['recall']:.2f} |")
    L.append("\n## Exact-set accuracy by category\n")
    cats = list(next(iter(summaries.values()))["by_category"])
    L.append("| backend | " + " | ".join(cats) + " |")
    L.append("|---|" + "---|" * len(cats))
    for n, s in summaries.items():
        L.append(
            f"| {n} | "
            + " | ".join(f"{s['by_category'][c]['exact']}/{s['by_category'][c]['n']}" for c in cats)
            + " |"
        )
    L.append("\n## Per-skill precision / recall (core)\n")
    L.append("| backend | " + " | ".join(skill_names) + " |")
    L.append("|---|" + "---|" * len(skill_names))
    for n, s in summaries.items():
        ps = s["core"]["per_skill"]
        L.append(
            f"| {n} | "
            + " | ".join(f"{ps[k]['precision']:.2f} / {ps[k]['recall']:.2f}" for k in skill_names)
            + " |"
        )
    unstable = {n: s["unstable"] for n, s in summaries.items() if s["unstable"] is not None}
    if unstable:
        L.append("\n## Stability across repeated runs\n")
        for n, u in unstable.items():
            L.append(
                f"* {n}: {len(u)} of {len(cases)} prompts changed set"
                + (f" ({', '.join(u)})" if u else "")
            )
    if "layered" in summaries:
        L.append(f"\nLayered answered by: {summaries['layered']['backend_used']}")
    for n, rows in sweeps.items():
        b = best_threshold(rows)
        L.append(f"\n## Threshold sweep: {n} (core, stored scores)\n")
        L.append("| threshold | exact acc | P | R | F1 |")
        L.append("|---|---|---|---|---|")
        for r in rows:
            mark = " **<- best**" if r["threshold"] in b["argmax"] else ""
            L.append(
                f"| {r['threshold']:.2f} | {r['accuracy']:.1%} | {r['precision']:.2f} | {r['recall']:.2f} | {r['f1']:.3f}{mark} |"
            )
        L.append(
            f"\nBest F1 {b['best_f1']:.3f} at {b['argmax']}; within 0.01 F1 of best for thresholds {b['within_0.01'][0]} to {b['within_0.01'][1]}."
        )
    L.append("\n## Misses (core cases, first run)\n")
    for n, runs in raw.items():
        miss = [
            f"`{c['id']}` want {sorted(c['expected']) or '-'} got {r['got'] or '-'}"
            + (f" ERROR {r['error'][:80]}" if r["error"] else "")
            for c, r in zip(cases, runs[0], strict=True)
            if not c["ambiguous"] and set(r["got"]) != c["expected"]
        ]
        L.append(f"* **{n}** ({len(miss)}): " + ("; ".join(miss) if miss else "none"))
    return "\n".join(L) + "\n"


async def amain(args: argparse.Namespace) -> None:
    cfg = yaml.safe_load((ROOT / "hollow.yaml").read_text())
    router_cfg = cfg.get("router") or {}
    skills = await LocalSkillSource(ROOT / "skills").list_skills()
    skill_names = sorted(s.name for s in skills)
    cases = load_cases(
        Path(args.cases),
    )
    if args.limit:
        cases = cases[: args.limit]
    names = [n.strip() for n in args.backends.split(",") if n.strip()]
    rep_names = (
        {n.strip() for n in args.repeat_backends.split(",")} if args.repeat_backends else set(names)
    )
    backends = build_backends(names, router_cfg)
    for n, b in backends.items():
        print(f"{n:18} -> {type(b).__name__}", file=sys.stderr)
    raw: dict[str, list[list[dict[str, Any]]]] = {}
    for n, b in backends.items():
        if type(b).__name__ == "TriggerRouter" and n != "triggers":
            print(f"WARNING: {n} is unavailable (missing key/binary): skipping", file=sys.stderr)
            continue
        raw[n] = await run_backend(n, b, skills, cases, args.repeat if n in rep_names else 1)
    summaries = {n: summarize(n, runs, cases, skill_names) for n, runs in raw.items()}
    sweeps = {n: sweep(raw[n], cases, skill_names) for n in ("jev_per_skill", "llm") if n in raw}
    md = report(summaries, sweeps, cases, skill_names, raw)
    print(md)
    out_dir = ROOT / ".state" / "evals"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"router-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(
        json.dumps(
            {
                "config": router_cfg,
                "cases": [
                    {
                        **{k: v for k, v in c.items() if k != "prompt"},
                        "expected": sorted(c["expected"]),
                        "prompt_head": c["prompt"][:200],
                    }
                    for c in cases
                ],
                "summaries": summaries,
                "sweeps": {n: {"rows": r, "best": best_threshold(r)} for n, r in sweeps.items()},
                "runs": raw,
            },
            indent=1,
            default=str,
        )
    )
    print(f"JSON: {path}", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--backends", default=",".join(ALL_BACKENDS), help=f"comma list of {ALL_BACKENDS}"
    )
    ap.add_argument("--repeat", type=int, default=1, help="runs per backend (stability)")
    ap.add_argument("--repeat-backends", default="", help="restrict --repeat to these backends")
    ap.add_argument("--limit", type=int, default=0, help="only the first N cases")
    ap.add_argument("--cases", default=str(ROOT / "evals" / "router_cases.yaml"))
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
