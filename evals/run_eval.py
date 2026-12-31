"""Minimal retrieval eval runner.

Answers one question: under a given variant, does /v1/read still put the
facts a human judged relevant near the top?

Three rules this runner will not break:

  * An empty result is a miss, never a dropped row. Excluding empty
    outputs from the denominator is what made a pass rate mathematically
    unable to fall below 100% (2026-10-29).
  * The variant kwargs are written into every report. A number without the
    weights that produced it has caused a misdiagnosis before: eval ran at
    0.4, production was 0.6, the code default was 0.5 (2026-12-26).
  * A negative control that returns a confident wrong answer is reported
    separately, not averaged away.

Usage:
    python evals/run_eval.py                       # server default weights
    python evals/run_eval.py --bm25 0.4 --vec 0.6  # a specific variant
    python evals/run_eval.py --naive               # the lexical-only arm
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import statistics
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
SET_PATH = HERE / "minimal_set.json"


def load_set() -> tuple[dict, str]:
    raw = SET_PATH.read_bytes()
    return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()[:16]


def read(base: str, query: str, top_k: int, variant: dict) -> tuple[list, float]:
    body = {"query": query, "top_k": top_k, "user": "admin", "user_id": "admin"}
    body.update(variant)
    req = urllib.request.Request(
        base + "/v1/read", data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Actor": "admin"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.loads(r.read())
    return (d.get("results") or []), (time.perf_counter() - t0) * 1000


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="astor minimal retrieval eval")
    ap.add_argument("--base", default="http://127.0.0.1:7803")
    ap.add_argument("--top-k", type=int, default=10)
    ap.add_argument("--bm25", type=float, default=None)
    ap.add_argument("--vec", type=float, default=None)
    ap.add_argument("--naive", action="store_true",
                    help="lexical-only arm: vec_weight=0.0 (0.0 is a real "
                         "request, not a falsy default)")
    ap.add_argument("--json", default=None, help="write the report here")
    args = ap.parse_args(argv)

    spec, set_hash = load_set()
    variant = dict(spec.get("default_variant") or {})
    if args.naive:
        variant.update({"bm25_weight": 1.0, "vec_weight": 0.0})
    if args.bm25 is not None:
        variant["bm25_weight"] = args.bm25
    if args.vec is not None:
        variant["vec_weight"] = args.vec

    rows, lat = [], []
    for item in spec["queries"]:
        q, expected = item["query"], list(item.get("expected") or [])
        kind = item.get("kind") or ("negative_control" if item.get("negative_control")
                                    else "scored")
        try:
            results, ms = read(args.base, q, args.top_k, variant)
        except Exception as exc:
            # A failed read is a miss. It does not leave the denominator.
            rows.append({"qid": item["qid"], "query": q, "kind": kind,
                         "error": f"{type(exc).__name__}: {exc}",
                         "expected": expected, "matched": False, "mrr": 0.0,
                         "n_results": 0, "top1": None})
            continue
        lat.append(ms)
        fids = [r.get("fact_id") for r in results]
        rank = next((i + 1 for i, f in enumerate(fids) if f in expected), None)
        rows.append({
            "qid": item["qid"], "query": q, "expected": expected, "kind": kind,
            "matched": rank is not None,
            "rank": rank,
            "mrr": (1.0 / rank) if rank else 0.0,
            "n_results": len(fids), "top1": fids[0] if fids else None,
        })

    # Only queries whose correct answer exists can measure retrieval. A
    # storage gap has nothing to find; counting it as a miss would make the
    # score a corpus-coverage metric wearing a retrieval metric's clothes.
    scored = [r for r in rows if r["kind"] == "scored"]
    gaps = [r for r in rows if r["kind"] == "storage_gap"]
    neg = [r for r in rows if r["kind"] == "negative_control"]
    n = len(scored)  # every scored query, errors included

    def hit_at(k):
        return sum(1 for r in scored if r.get("rank") and r["rank"] <= k) / n if n else 0.0

    report = {
        "eval_set_hash": set_hash,
        "variant": variant,
        "top_k": args.top_k,
        "n_scored": n,
        "n_storage_gap": len(gaps),
        "n_negative_control": len(neg),
        "hit_at_1": round(hit_at(1), 4),
        "hit_at_3": round(hit_at(3), 4),
        "hit_at_5": round(hit_at(5), 4),
        "hit_at_10": round(hit_at(10), 4),
        "mrr": round(statistics.mean([r["mrr"] for r in scored]), 4) if scored else 0.0,
        "empty_results": sum(1 for r in scored if r.get("n_results") == 0),
        "errors": sum(1 for r in rows if "error" in r),
        "avg_latency_ms": round(statistics.mean(lat), 1) if lat else None,
        # A control that returns a confident wrong answer is a failure of a
        # different kind than a miss; keep it visible.
        "negative_control_answered": [r["qid"] for r in neg if r.get("n_results")],
        "detail": rows,
    }

    print(f"variant      : {json.dumps(variant, ensure_ascii=False)}")
    print(f"eval_set_hash: {set_hash}   scored={n}  "
          f"storage_gap={len(gaps)}  control={len(neg)}")
    print(f"hit@1/3/5/10 : {report['hit_at_1']} / {report['hit_at_3']} / "
          f"{report['hit_at_5']} / {report['hit_at_10']}")
    print(f"MRR          : {report['mrr']}")
    print(f"empty results: {report['empty_results']}   errors: {report['errors']}   "
          f"avg latency: {report['avg_latency_ms']} ms")
    if report["negative_control_answered"]:
        print(f"negative control answered (should be empty): "
              f"{report['negative_control_answered']}")
    print()
    for r in rows:
        k = r["kind"]
        if "error" in r:
            print(f"{k[:5]:>5} {r['qid']} ERROR {r['error'][:55]}")
        elif k == "scored":
            print(f"{'scored':>5} {r['qid']} rank={r.get('rank')} n={r['n_results']}  "
                  f"{r['query'][:30]}")
        elif k == "storage_gap":
            print(f"{'gap':>5} {r['qid']} n={r['n_results']}  {r['query'][:30]}"
                  f"   (no answer in corpus)")
        else:
            print(f"{'ctrl':>5} {r['qid']} returned {r['n_results']}  {r['query'][:30]}")

    if args.json:
        pathlib.Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nreport -> {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
