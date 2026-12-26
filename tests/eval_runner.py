"""eval_runner.py — Astor recall evaluation harness

v1.0.0 (2026-09-08, ship)

Usage:
    python eval_runner.py                          # baseline (current production config)
    python eval_runner.py --variant vector_only    # pure vector (no hybrid)
    python eval_runner.py --variant rerank_off    # hybrid but no LLM rerank
    python eval_runner.py --variant stage_off     # no stage_recall entity boost
    python eval_runner.py --all                   # run all variants + compare

Metrics:
- hit_rate@k: fraction of queries where at least min_hits expected_keywords
  appear in top-k results.
- mrr: mean reciprocal rank of first matching result (1/rank; 0 if miss).
- avg_latency_ms: per-query mean.

Outputs:
- astor/metrics/eval_<variant>_<ts>.json      (full per-query detail)
- astor/metrics/eval_<variant>_<ts>_summary.json  (aggregate metrics)
- astor/metrics/eval_history.jsonl           (append summary; trend track)
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# v1.16.98: the oracle side of the evaluation -- see tests/eval_oracle.py.
# It asks the store what it holds without going through the ranking
# layer, so a miss can be attributed to the write path or the read path
# instead of just being a miss.
try:
    from eval_oracle import coverage as _oracle_coverage
    from eval_oracle import classify as _oracle_classify
except ImportError:  # pragma: no cover - running from another cwd
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from eval_oracle import coverage as _oracle_coverage
    from eval_oracle import classify as _oracle_classify

ROOT = Path(os.environ.get("ASTOR_PROJECT_ROOT", str(Path(__file__).resolve().parent.parent if Path(__file__).resolve().parent.name in ("tests", "tools") else Path.cwd())))
TESTS_DIR = ROOT / "tests"
# ASTOR_METRICS_DIR is honoured here, like eval_trend.py / holdout_gate.py /
# eval_complete.py already do. It is what lets a caller (or a test) redirect
# the metrics dir away from the operator's live one: a run that writes
# anywhere else cannot pollute the trend history the dashboard reads.
METRICS_DIR = Path(os.environ.get("ASTOR_METRICS_DIR", str(ROOT / "astor" / "metrics")))
METRICS_DIR.mkdir(parents=True, exist_ok=True)

SERVER = os.environ.get("ASTOR_SERVER", "http://127.0.0.1:7803")
EVAL_SET = TESTS_DIR / "eval_set.jsonl"


def _git_exe() -> str:
    """A git executable that actually runs (see astor_memory._internal.git_bin)."""
    import sys as _sys_g
    _here = Path(__file__).resolve().parent.parent
    if str(_here) not in _sys_g.path:
        _sys_g.path.insert(0, str(_here))
    from astor_memory._internal.git_bin import find_git
    return find_git()


def load_eval_set(path: Path | None = None) -> list[dict]:
    with open(path or EVAL_SET, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _git_commit_hash() -> str | None:
    """Best-effort: read HEAD commit hash. None if not a git repo."""
    try:
        import subprocess
        r = subprocess.run(
                    [_git_exe(), "rev-parse", "HEAD"],
                    cwd=str(ROOT), capture_output=True, text=True, timeout=5,
                )
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def _astor_version() -> str:
    """Read astor-memory version from the package __init__.py."""
    try:
        sys.path.insert(0, str(ROOT))
        from astor_memory import __version__ as v  # type: ignore
        return v
    except Exception:
        return "unknown"


def _eval_set_hash(set_path: Path | None = None) -> str | None:
    """SHA-256 of the eval set this run actually measured.

    The hash is the audit field that lets a trend tool tell "recall
    improved" from "the questions changed". That only works if it
    hashes the set that was LOADED -- hashing the default set while a
    --set run measured a different one records a hash that describes
    a run that never happened.

    None when the set is not there. The default set is the operator's
    own and is gitignored, so a public checkout does not have it, and the
    hash is an audit field -- it must not be the thing that stops a
    run.
    """
    import hashlib
    try:
        with open(set_path or EVAL_SET, "rb") as f:
            h = hashlib.sha256()
            h.update(f.read())
    except OSError:
        return None
    return h.hexdigest()[:16]


def _scorer_hash() -> str:
    """SHA-256 of the scoring code itself (eval_runner.py + eval_oracle.py).

    RSIHub's boundary condition: the evaluator is controlled by the
    framework, so a candidate cannot raise their score by changing the
    scoring rules. A run summary that records only the eval-set hash
    cannot tell "the recall improved" from "the scorer was loosened" --
    editing the set is only half the tampering surface.

    Both files are hashed: eval_runner.py holds score_results(), and
    eval_oracle.py holds the coverage/classify helpers whose verdict
    feeds the gap decomposition.

    v1.17.87: the hash covers the SCORING SURFACE, not the whole file.

    It used to hash eval_runner.py byte-for-byte, which meant any edit
    to the runner's plumbing -- the metrics directory, the set-hash
    plumbing, the off-track guard -- changed the scorer hash. And the
    trend reader keeps only the baselines that share the CURRENT scorer
    hash, so a plumbing edit silently discarded the entire history:
    the window collapsed to the one run recorded after the edit, and
    the trend read "no_data".

    That is what happened on 2026-11-22. The scoring rules did not
    change at all -- score_results() and eval_oracle.py were untouched
    -- but the runner was edited, so every prior baseline became
    "not comparable" and the ruler went blank. A hash whose purpose is
    to detect a changed measurement must not fire on a change that did
    not touch the measurement.

    So the hash now covers exactly what it is for: the source of
    score_results() and the whole of eval_oracle.py. A change to the
    scoring rules still invalidates the history; a change to the
    harness does not.
    """
    import hashlib
    try:
        runner_src = Path(__file__).resolve().read_text(encoding="utf-8")
        oracle_src = (Path(__file__).resolve().parent / "eval_oracle.py").read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    return _scorer_hash_from_source(runner_src, oracle_src)


def _scorer_hash_from_source(runner_src: str, oracle_src: str) -> str:
    """The same hash, computed from source text instead of from disk.

    Used both for the live hash and to re-seed historical rows: a row
    recorded before the hash covered only the scoring surface carries a
    whole-file hash, and the trend reader discards rows whose scorer
    hash is not the current one. Recomputing the surface hash for the
    commit each row was recorded at says whether that row was measured
    by the same rules.

    The extraction is done with ast, not inspect, so it gives the same
    answer whether it is reading a file or a string -- inspect needs a
    live module.
    """
    import ast
    import hashlib
    try:
        tree = ast.parse(runner_src)
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == 'score_results')
        lines = runner_src.splitlines()
        body = "\n".join(lines[fn.lineno - 1:fn.end_lineno])
    except (SyntaxError, StopIteration, OSError):
        return "unknown"
    h = hashlib.sha256()
    h.update(body.encode("utf-8"))
    h.update(oracle_src.encode("utf-8"))
    return h.hexdigest()[:16]


def recall(query: str, tier: str, user: str, top_k: int, **kwargs) -> tuple[list[dict], float]:
    body = {"query": query, "tier": tier, "user": user, "top_k": top_k, **kwargs}
    import time as _t
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                f"{SERVER}/v1/read",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
            )
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=30) as r:
                payload = json.loads(r.read())
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return payload.get("results", []) or [], elapsed_ms
        except (urllib.error.URLError, ConnectionRefusedError, TimeoutError) as e:
            last_err = e
            _t.sleep(5 * (attempt + 1))
            print(f"  [retry {attempt+1}/3] {type(e).__name__}: {e}", file=__import__('sys').stderr)
    raise RuntimeError(f"recall failed after 3 retries: {last_err}")


def load_golden_ids(path: str | None = None) -> dict[str, list[int]]:
    """qid -> the fact ids a human would accept as the answer.

    The keyword ruler cannot tell a right answer written in different
    words from a wrong one that happens to use the right words. On the
    paraphrase set it disagrees with these labels on 10 of 26 queries,
    and it disagreed with a model-based judge on 12 of 26 -- so on its
    own it cannot decide whether a retrieval change helped. This file
    records the accepted answer ids per question.
    """
    if not path:
        path = str(Path(__file__).resolve().parent / "eval_paraphrase_golden.jsonl")
    out: dict[str, list[int]] = {}
    p = Path(path)
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            out[row["qid"]] = [int(x) for x in row.get("answer_fact_ids") or []]
    return out


def score_by_ids(results: list[dict], answer_fact_ids: list[int]) -> dict:
    """hit/mrr against hand-labelled answer ids."""
    if not results or not answer_fact_ids:
        return {"matched": False, "mrr": 0.0, "n_matches": 0, "first_rank": None}
    wanted = set(answer_fact_ids)
    first = None
    n = 0
    for rank, r in enumerate(results, start=1):
        fid = r.get("fact_id", r.get("id"))
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            continue
        if fid in wanted:
            n += 1
            if first is None:
                first = rank
    return {
        "matched": first is not None,
        "mrr": (1.0 / first) if first else 0.0,
        "n_matches": n,
        "first_rank": first,
    }


def score_results(results: list[dict], expected_keywords: list[str], min_hits: int) -> dict:
    """Compute hit/mrr for one query.

    A result "matches" if its content contains ANY of the expected_keywords
    (case-insensitive substring match). mrr = 1/(first match rank); 0 if no match.
    """
    if not results:
        return {"matched": False, "mrr": 0.0, "n_matches": 0, "first_rank": None}
    expected = [kw.lower() for kw in expected_keywords]
    first_rank = None
    n_matches = 0
    for rank, r in enumerate(results, start=1):
        content = (r.get("content") or r.get("text") or "").lower()
        if any(kw in content for kw in expected):
            if first_rank is None:
                first_rank = rank
            n_matches += 1
    return {
        "matched": n_matches >= min_hits,
        "mrr": (1.0 / first_rank) if first_rank else 0.0,
        "n_matches": n_matches,
        "first_rank": first_rank,
    }


def run_variant(variant: str, eval_set: list[dict],
                set_path: Path | None = None) -> dict:
    """Run one variant (a set of recall kwargs overrides)."""
    # Variant -> kwargs to merge into /v1/read body
    variants = {
        "baseline":   {"hybrid": True,  "rerank": "on"},                                  # production config (current ship)
        # Pinned baselines. `baseline` above passes NO weights, so it measures
        # whatever ASTOR_BM25_WEIGHT / ASTOR_VEC_WEIGHT the running server
        # happens to hold -- a number that is not reproducible across
        # restarts and is not comparable run to run. These two pin both
        # weights so a baseline is a baseline.
        "pinned_5_5": {"hybrid": True,  "rerank": "on", "bm25_weight": 0.5, "vec_weight": 0.5},  # v1.17.73 measured peak
        "pinned_6_4": {"hybrid": True,  "rerank": "on", "bm25_weight": 0.6, "vec_weight": 0.4},  # v1.14.5 legacy pair
        "baseline_bm25_6": {"hybrid": True, "rerank": "on", "bm25_weight": 0.6},         # S16: high-bm25 control
        "baseline_bm25_4": {"hybrid": True, "rerank": "on", "bm25_weight": 0.4},         # S16: low-bm25 control
        "vector_only": {"hybrid": False, "rerank": "off"},                              # rerank + hybrid both off
        "rerank_off":  {"hybrid": True,  "rerank": "off"},                              # hybrid on, rerank off
        # Ship M (2026-09-28): MMR lambda ablation. Same hybrid path, only
        # the diversity/relevance trade-off varies. Tests which lambda is
        # best per category so we can lock the default per-environment.
        "mmr_lambda_05": {"hybrid": True, "rerank": "on", "mmr_lambda": 0.5},            # diversity-leaning
        "mmr_lambda_07": {"hybrid": True, "rerank": "on", "mmr_lambda": 0.7},            # production default
        "mmr_lambda_09": {"hybrid": True, "rerank": "on", "mmr_lambda": 0.9},            # relevance-leaning
        "mmr_off":       {"hybrid": True, "rerank": "on", "mmr_lambda": 1.0},           # MMR off (no diversity)
        # Ship O (2026-09-28): HyDE on/off. Same hybrid path; hyde=True
        # turns on the LLM-hypothetical-answer path for short queries.
        "hyde_on":       {"hybrid": True, "rerank": "on", "hyde": True},                  # Ship O on
        "hyde_off":      {"hybrid": True, "rerank": "on", "hyde": False},                 # Ship O explicit off
        # The naive arm: the corpus as a bag of words plus a search tool.
        # A memory system that cannot beat this is not worth its storage.
        # ("No memory at all" is not an arm here: astor is a retrieval
        # layer, so with no facts returned the hit rate is 0 by
        # construction and the number says nothing.)
        "bm25_only":     {"hybrid": True, "rerank": "off",
                          "bm25_weight": 1.0, "vec_weight": 0.0},
    }
    kwargs = variants.get(variant, {})
    _golden_ids = load_golden_ids()

    detail = []
    latencies = []
    for q in eval_set:
        try:
            # v1.14.23 Ship F (2026-09-15): per-query RippleMem hint/filter/time
            # params. If present in the eval query, they pass through to
            # /v1/read as missing_hint/entity_filter/since_ts/until_ts.
            _q_kwargs = {}
            for _qk in ('missing_hint', 'entity_filter', 'since_ts', 'until_ts'):
                if _qk in q:
                    _q_kwargs[_qk] = q[_qk]
            results, lat_ms = recall(
                query=q["query"], tier=q.get("tier", "private"),
                user=q.get("user", "admin"), top_k=q.get("top_k", 10),
                **kwargs, **_q_kwargs,
            )
        except Exception as e:
            detail.append({"qid": q["qid"], "error": str(e), "matched": False, "mrr": 0.0})
            continue
        s = score_results(results, q["expected_keywords"], q.get("min_hits", 1))
        # The hand-labelled ruler. Both are reported: the keyword ruler
        # measures whether the words appear, the id ruler measures
        # whether the answer is there. They disagree on a quarter of
        # the paraphrase set, so a change that moves only one of them
        # has to be read with both.
        # The hand-labelled ruler, reported alongside the keyword one.
        # hit_rate_at_k keeps its meaning -- the keyword ruler -- because
        # the sweep, the gate and the trend tools all read it, and
        # quietly redefining it would make every historical number
        # incomparable. The id numbers are additive.
        _gid = _golden_ids.get(q["qid"])
        s["id_matched"] = None
        s["id_mrr"] = None
        if _gid:
            _gs = score_by_ids(results, _gid)
            s["id_matched"] = _gs["matched"]
            s["id_mrr"] = _gs["mrr"]
            s["id_first_rank"] = _gs["first_rank"]
        # v1.16.98: the same question asked of the store directly. Same
        # keywords, same scoring rule, no embedding/BM25/rerank in
        # between -- so the difference between the two answers is the
        # ranking layer's fault (or the index's), not the question's.
        try:
            _orc = _oracle_coverage(
                q["expected_keywords"], tier=q.get("tier", "private"),
                user=q.get("user", "admin"),
                min_hits=q.get("min_hits", 1),
            )
        except Exception as _oe:
            _orc = {"oracle_hit": False, "oracle_n": 0,
                    "oracle_covered": [], "oracle_missed": [],
                    "oracle_error": str(_oe)[:120]}
        entry = {
            "qid": q["qid"],
            "query": q["query"],
            "category": q.get("category"),
            "latency_ms": round(lat_ms, 2),
            "expected_miss": q.get("expected_miss", False),
            **{k: v for k, v in s.items()},
            "n_results": len(results),
            "top3_fids": [r.get("fact_id") for r in results[:3]],
            "oracle_hit": _orc.get("oracle_hit", False),
            "oracle_n": _orc.get("oracle_n", 0),
            "oracle_missed": _orc.get("oracle_missed", []),
            "gap": _oracle_classify(
                bool(_orc.get("oracle_hit")), bool(s.get("matched"))),
        }
        detail.append(entry)
        latencies.append(lat_ms)

    # S22 (2026-09-15): expected_miss queries don't count toward hit_rate/mrr
    # denominators. They test the recall DOESN'T surface something off-topic
    # (e.g. lifestyle/fitness queries that have no astor representation).
    scored = [d for d in detail if not d.get("expected_miss")]
    n = len(scored)
    hit_rate = sum(1 for d in scored if d.get("matched")) / n if n else 0
    mrr = statistics.mean(d.get("mrr", 0) for d in scored) if n else 0
    # v1.16.98: gap decomposition (see eval_oracle.py).
    _gap_counts = {"hit": 0, "storage_gap": 0, "retrieval_gap": 0}
    for _d in scored:
        _gap_counts[_d.get("gap", "storage_gap")] = (
            _gap_counts.get(_d.get("gap", "storage_gap"), 0) + 1)
    _labelled = [d for d in scored if d.get("id_matched") is not None]
    _oracle_rate = (sum(1 for d in scored if d.get("oracle_hit")) / n) if n else 0
    _storage_gap = (_gap_counts.get("storage_gap", 0) / n) if n else 0
    _retrieval_gap = (_gap_counts.get("retrieval_gap", 0) / n) if n else 0
    avg_lat = statistics.mean(latencies) if latencies else 0
    p50_lat = statistics.median(latencies) if latencies else 0
    p95_lat = (statistics.quantiles(latencies, n=20)[18] if len(latencies) >= 20
               else max(latencies, default=0))

    summary = {
    "variant": variant,
    "kwargs": kwargs,
    "ts": datetime.now(timezone.utc).isoformat(),
    # v1.15.6 (2026-09-22, RRSI pass a): audit fields. Records what
    # code + data produced this run so trend tools can detect when a
    # hit_rate jump is just from tampering with the eval set instead
    # of real recall improvement.
    "astor_version": _astor_version(),
    "git_commit": _git_commit_hash(),
    "eval_set_hash": _eval_set_hash(set_path),
    # v1.17.13: hash the scorer too. eval_set_hash alone cannot tell
    # "recall improved" from "the scoring rule was loosened".
    "scorer_hash": _scorer_hash(),
    "n_queries": n,
    "hit_rate_at_k": round(hit_rate, 4),
    # The hand-labelled ruler's numbers, over the questions that have a
    # label. Kept separate from the totals: the label set covers the
    # paraphrase set, not the whole default set, so mixing them would
    # average two different questions. On the paraphrase set the two
    # rulers disagree on 10 of 26 queries, so quoting one without the
    # other is how a retrieval change gets called an improvement when
    # it only moved the ruler.
    "id_labelled_n": len(_labelled),
    "id_hit_rate": round(
        (sum(1 for d in _labelled if d.get("id_matched")) / len(_labelled))
        if _labelled else 0, 4),
    "id_mrr": round(
        statistics.mean([d.get("id_mrr", 0) for d in _labelled])
        if _labelled else 0, 4),
    "top_ks": sorted({int(q.get("top_k", 10)) for q in eval_set}),
    "mrr": round(mrr, 4),
    # v1.16.98: the decomposition. oracle_hit_rate is the ceiling the
    # store can reach without any ranking at all; storage_gap is what
    # the write path lost; retrieval_gap is what the read path lost.
    # Before this, a miss had no owner and every fix was a guess.
    "oracle_hit_rate": round(_oracle_rate, 4),
    "storage_gap_rate": round(_storage_gap, 4),
    "retrieval_gap_rate": round(_retrieval_gap, 4),
    "gap_breakdown": dict(_gap_counts),
    "avg_latency_ms": round(avg_lat, 2),
    "p50_latency_ms": round(p50_lat, 2),
    "p95_latency_ms": round(p95_lat, 2),
    "by_category": {},
    }
    by_cat: dict[str, list[float]] = {}
    for d in detail:
        cat = d.get("category") or "unknown"
        by_cat.setdefault(cat, []).append(d.get("mrr", 0))
    for cat, mrrs in by_cat.items():
        summary["by_category"][cat] = {
            "n": len(mrrs),
            "mrr": round(statistics.mean(mrrs), 4),
            "hit_rate": round(sum(1 for m in mrrs if m > 0) / len(mrrs), 4),
        }

    return {"summary": summary, "detail": detail}


def _operator_set_fingerprint() -> tuple[str, int] | None:
    """(hash, scored question count) of the operator's own eval set.

    The hash alone is not enough. A row that LIES about its hash -- one
    written by a runner that hashed the default set whatever it loaded
    -- carries the right hash and the wrong questions, and a hash check
    alone would wave it onto the track. The count is the second half of
    the identity: the same questions, byte for byte, and as many of
    them as the operator's set asks.

    None when the set is not there -- it is the operator's own and is
    gitignored, so a public checkout does not have it.
    """
    h = _eval_set_hash(EVAL_SET)
    if not h:
        return None
    try:
        rows = [json.loads(l) for l in
                EVAL_SET.read_text(encoding="utf-8").splitlines() if l.strip()]
    except (OSError, json.JSONDecodeError):
        return None
    scored = sum(1 for r in rows if not r.get("expected_miss"))
    return h, scored


def _is_operator_set_run(summary: dict) -> bool:
    """True when this run measured the operator's own eval set.

    The shared trend track is about ONE question set -- the operator's
    default one. A run is on that track only if it measured that set.

    Two things have to agree, because either alone can be faked by a
    row written by a runner that recorded the wrong thing:

      - the set hash, which says which questions were asked, and
      - the scored question count, which says how many.

    A run whose hash is missing (no set file, no hash) does not
    qualify: an unhashed run cannot be shown to be on the track.
    """
    run_hash = summary.get("eval_set_hash")
    if not run_hash:
        return False
    fp = _operator_set_fingerprint()
    if not fp:
        return False
    default_hash, default_scored = fp
    if run_hash != default_hash:
        return False
    # The count has to agree too. When the set does not score every
    # question (expected_miss rows are not counted), the run's count is
    # the scored count -- the same number the fingerprint holds.
    return summary.get("n_queries") == default_scored


def save_run(run: dict) -> tuple[Path, Path]:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    variant = run["summary"]["variant"]
    detail_path = METRICS_DIR / f"eval_{variant}_{ts}.json"
    summary_path = METRICS_DIR / f"eval_{variant}_{ts}_summary.json"
    detail_path.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
    summary_path.write_text(json.dumps(run["summary"], ensure_ascii=False, indent=2), encoding="utf-8")
    # Append to history (one-line per run).
    #
    # The history file is the trend track: eval_trend.py and the dashboard
    # read it to answer "did recall get better or did the ruler change".
    # A run that measured a DIFFERENT question set than the one the trend
    # is about does not answer that question -- and it lands in the same
    # file, so it is compared against, and averaged with, runs it has
    # nothing in common with. The set hash is what says which set a run
    # measured, so a run whose hash is not the operator's set hash is
    # written to its own file and NOT appended to the shared track.
    #
    # This is why a unit test that calls main() with a three-row scratch
    # set cannot poison the operator's trend history: it writes its
    # detail/summary files (harmless, timestamped, identifiable) and
    # leaves the shared track alone.
    history_path = METRICS_DIR / "eval_history.jsonl"
    if _is_operator_set_run(run["summary"]):
        with open(history_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(run["summary"], ensure_ascii=False) + "\n")
    else:
        off_history = METRICS_DIR / "eval_history_offtrack.jsonl"
        with open(off_history, "a", encoding="utf-8") as f:
            f.write(json.dumps(run["summary"], ensure_ascii=False) + "\n")
    return detail_path, summary_path


def print_summary(run: dict) -> None:
    s = run["summary"]
    print(f"\n=== {s['variant']} ===")
    _ks = s.get("top_ks") or [10]
    _klabel = "/".join(str(k) for k in _ks)
    print(f"  hit_rate@{_klabel}     = {s['hit_rate_at_k']:.3f}   (by expected keyword)")
    if s.get("id_labelled_n"):
        print(f"  id_hit_rate@{_klabel}   = {s.get('id_hit_rate', 0):.3f}   "
              f"(by hand-labelled answer id, n={s['id_labelled_n']})")
        print(f"  id_mrr             = {s.get('id_mrr', 0):.3f}")
    print(f"  mrr               = {s['mrr']:.3f}")
    print(f"  avg / p50 / p95 ms= {s['avg_latency_ms']:.0f} / {s['p50_latency_ms']:.0f} / {s['p95_latency_ms']:.0f}")
    if s["by_category"]:
        print(f"  by category:")
        for cat, m in sorted(s["by_category"].items()):
            print(f"    {cat:12} n={m['n']:>2}  hit={m['hit_rate']:.2f}  mrr={m['mrr']:.3f}")
    # misses
    misses = [d for d in run["detail"] if not d.get("matched")]
    if misses:
        print(f"  misses ({len(misses)}):")
        for m in misses[:5]:
            print(f"    {m['qid']}: {m.get('query','?')[:50]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", default="baseline",
                    choices=["baseline", "pinned_5_5", "pinned_6_4", "baseline_bm25_6", "baseline_bm25_4", "vector_only", "rerank_off", "mmr_lambda_05", "mmr_lambda_07", "mmr_lambda_09", "mmr_off", "hyde_on", "hyde_off", "bm25_only"])
    ap.add_argument("--all", action="store_true", help="Run all variants")
    ap.add_argument("--set", default=str(EVAL_SET), help="Path to eval set jsonl")
    args = ap.parse_args()

    eval_set_path = Path(args.set)
    if not eval_set_path.exists():
        print(f"ERROR: eval set not found at {eval_set_path}", file=sys.stderr)
        return 2
    eval_set = load_eval_set(eval_set_path)
    print(f"Loaded {len(eval_set)} queries from {eval_set_path}")
    print(f"Server: {SERVER}\n")

    variants = ["baseline", "vector_only", "rerank_off", "mmr_lambda_05", "mmr_lambda_07", "mmr_lambda_09", "mmr_off", "hyde_on", "hyde_off", "bm25_only"] if args.all else [args.variant]
    runs = []
    for v in variants:
        run = run_variant(v, eval_set, eval_set_path)
        print_summary(run)
        detail_p, summary_p = save_run(run)
        print(f"  saved: {summary_p.name}")
        runs.append(run)

    if args.all and len(runs) >= 2:
        print(f"\n=== VARIANT COMPARISON (mrr / hit_rate) ===")
        print(f"  {'variant':<14}  mrr    hit@10  avg_ms")
        for r in runs:
            s = r["summary"]
            print(f"  {s['variant']:<14}  {s['mrr']:.3f}  {s['hit_rate_at_k']:.3f}    {s['avg_latency_ms']:.0f}")
        # Suggest winner
        best = max(runs, key=lambda r: r["summary"]["mrr"])
        print(f"\n  >>> best mrr: {best['summary']['variant']} ({best['summary']['mrr']:.3f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
