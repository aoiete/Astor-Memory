"""
CLI entry point for `am` command.

Provides v1.0 minimal commands:
- am init: First-time setup
- am write "text": Write fact
- am recall "query": Recall facts
- am doctor: Health check
- am config: View / modify config
- am version: Show version
"""

from __future__ import annotations

import pathlib
import argparse
import datetime
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

from .. import __version__
from ..config import load_config, get_default_astor_dir

# v1.15.2 (2026-09-22, Ship a): module-level zone map. Used by both
# cmd_recall (zone -> kinds filter) and cmd_recall_auto (zone walker).
# Defined here, NOT inside build_parser, so the lookup survives across
# function calls without a closure capture.
ZONE_KINDS = {
    'failure':   'failure_pattern',
    'success':   'success_pattern',
    'lesson':    'postmortem,lesson',
    'all-zones': 'user_preference,failure_pattern,success_pattern,postmortem,lesson',
}


def main(argv: list[str] | None = None) -> int:
    """Main CLI entry point."""
    # v1.17.33: same .env loading as the server, so `am confirm --llm`
    # can reach a provider from a plain shell.
    try:
        from ..config import load_env_file
        load_env_file()
    except Exception:
        pass
    # v1.13.1 (2026-09-14, Ship E/F/G fix): force stdout line buffering.
    # Without this, print() buffers until process exits — and on Windows
    # the parent PTY buffers further. Symptom: cli output appears
    # truncated/empty in Hermes terminal even though rc=0. Python 3.7+
    # supports reconfigure() for this exact case. See fact 10795
    # (Hermes client stdout truncation) — server-side mitigation.
    #
    # v1.17.5: also force the encoding. A Windows console defaults to
    # GBK, and reconfigure() without an encoding keeps it — so a fact
    # holding an arrow, an emoji or a piece of CJK punctuation killed
    # the print with UnicodeEncodeError. In a cron that is a job that
    # fails on content that had nothing wrong with it. `errors` is
    # 'replace' rather than 'strict' on purpose: a character that
    # cannot be shown should not stop the run.
    try:
        sys.stdout.reconfigure(line_buffering=True, encoding='utf-8',
                               errors='replace')
        sys.stderr.reconfigure(line_buffering=True, encoding='utf-8',
                                errors='replace')
    except (AttributeError, ValueError, TypeError):
        # Older Python or non-text stream — fall back to flush=True in
        # individual print() calls (already done in ship D v1.1.0 by_reflect).
        pass

    parser = argparse.ArgumentParser(
        prog='am',
        description='Astor-Memory CLI',
        epilog='See docs/ for full command reference.',
    )
    parser.add_argument('--version', action='store_true', help='Show version')

    subparsers = parser.add_subparsers(dest='command')

    # am version
    # am dashboard passcode -- the gate on the public dashboard
    dash_p = subparsers.add_parser(
        'dashboard', help='Dashboard access control')
    dash_sub = dash_p.add_subparsers(dest='dashboard_command', required=True)
    dash_pc = dash_sub.add_parser(
        'passcode', help='Show or set the dashboard passcode')
    dash_pc.add_argument('--set', default=None,
                          help='Set a new passcode (min 6 chars) and revoke sessions')
    dash_pc.add_argument('--reset', action='store_true',
                          help='Print the current passcode')
    dash_pc.set_defaults(func=cmd_dashboard_passcode)


    sub = subparsers.add_parser('version', help='Show version')
    sub.set_defaults(func=cmd_version)

    # am export -- the memory as readable Markdown (Agent Memory Repo shape)
    exp_p = subparsers.add_parser(
        'export',
        help='Export the memory as Markdown files (MEMORY.md + one bullet per memory)')
    exp_p.add_argument('--out',
                        default=os.path.join(os.path.expanduser('~'), 'astor-export'),
                        help='Output directory (default: ~/astor-export)')
    exp_p.add_argument('--tiers', default=None,
                        help='Comma-separated tiers to include (default: all)')
    exp_p.add_argument('--astor-dir', default=None,
                        help='Astor runtime dir (default: $ASTOR_DIR)')
    exp_p.add_argument('--git', action='store_true',
                        help='Init or reuse a git repo in the output and commit')
    exp_p.add_argument('--dry-run', action='store_true',
                        help='Report what would be written without writing it')
    exp_p.set_defaults(func=cmd_export)

    # am bundle -- the memory state as one portable file (machine-readable)
    bundle_p = subparsers.add_parser(
        'bundle',
        help='Pack the memory state into one file, and put it back')
    bundle_sub = bundle_p.add_subparsers(dest='bundle_cmd', required=True)

    b_export = bundle_sub.add_parser(
        'export', help='Pack the memory state into a tar.gz')
    b_export.add_argument('--out', default=None,
                          help='Output file (default: <astor_dir>/bundles/memory_<ts>.tar.gz)')
    b_export.add_argument('--tiers', default='public',
                          help='Comma-separated tiers to pack (default: public)')
    b_export.add_argument('--users', default=None,
                          help='Comma-separated private users to pack (default: every user)')
    b_export.add_argument('--astor-dir', default=None,
                          help='Astor runtime dir (default: $ASTOR_DIR)')
    b_export.add_argument('--dry-run', action='store_true',
                          help='Report what would be packed without packing it')
    b_export.set_defaults(func=cmd_bundle_export)

    b_import = bundle_sub.add_parser('import', help='Restore a bundle')
    b_import.add_argument('path', help='Path to the bundle file')
    b_import.add_argument('--astor-dir', default=None,
                          help='Astor runtime dir (default: $ASTOR_DIR)')
    b_import.add_argument('--dry-run', action='store_true',
                          help='Report what would be restored without restoring it')
    b_import.add_argument('--no-verify', action='store_true',
                          help='Skip the checksum check (not recommended)')
    b_import.set_defaults(func=cmd_bundle_import)

    b_inspect = bundle_sub.add_parser('inspect', help='Show a bundle manifest')
    b_inspect.add_argument('path', help='Path to the bundle file')
    b_inspect.set_defaults(func=cmd_bundle_inspect)

    # am init
    sub = subparsers.add_parser('init', help='Initialize astor-memory')
    sub.set_defaults(func=cmd_init)

    # am write
    seed_p = subparsers.add_parser(
        'seed', help='Populate demo data (first run / screenshots / HN)')
    seed_p.add_argument('--user-id', default='admin',
                        help='Owner user_id (default: admin)')
    seed_p.add_argument('--count', type=int, default=0,
                        help='Max demo facts (default: all bundles)')
    seed_p.add_argument('--quiet', action='store_true',
                        help='Suppress per-fact output')
    seed_p.set_defaults(func=cmd_seed)

    sub = subparsers.add_parser('write', help='Write a fact')
    sub.add_argument('text', help='Fact text')
    sub.add_argument('--user', default='admin', help='User ID')
    sub.add_argument('--mode', default=None, help='Extract mode: auto|none|regex|llm')
    sub.add_argument('--tier', default='public', help='Tier: public|source|private_<user>')
    # v1.17.15: the escape hatch the HTTP path has as pii_scan=False.
    # A public-tier fact is readable by every peer, so the CLI refuses
    # one containing PII -- unless the operator says otherwise.
    sub.add_argument('--allow-pii', action='store_true',
                     help='Write to the public tier even if it contains PII')
    sub.set_defaults(func=cmd_write)

    # am recall
    # v1.17.38: Procedure Memory -- a fact shaped as
    # "when X -> diagnose -> act -> verify".  The trigger leads so a
    # question-shaped query matches it.
    proc_p = subparsers.add_parser(
        'procedure', help='Write a Procedure Memory fact (trigger/diagnose/act/verify)')
    proc_p.add_argument('--trigger', help='When this happens (the question shape)')
    proc_p.add_argument('--analysis', default='', help='How to diagnose it')
    proc_p.add_argument('--action', default='', help='What to do')
    proc_p.add_argument('--verify', default='', help='How to confirm it worked')
    proc_p.add_argument('--text', help='Free-form write-up to split into the four parts')
    proc_p.add_argument('--from-file', help='Read the write-up from a file')
    proc_p.add_argument('--tier', default='private', choices=['public', 'source', 'private'],
                     help='Tier to write (default private)')
    proc_p.add_argument('--user', default='admin', help='Namespace / owner (default admin)')
    proc_p.add_argument('--user-id', default=None,
                     help='Private-tier owner id (defaults to --user)')
    proc_p.add_argument('--importance', type=float, default=0.9)
    proc_p.set_defaults(func=cmd_procedure)

    # v1.17.39: render a procedure memory as an agent skill document.
    # The output directory is a parameter -- astor does not know where
    # any platform keeps its skills.
    sd_p = subparsers.add_parser(
        'skill-distill',
        help='Render a procedure memory as an agent skill document')
    sd_p.add_argument('--fact', type=int, required=True,
                      help='Procedure fact id to render')
    sd_p.add_argument('--out-dir', required=True,
                      help='Directory to write the document into')
    sd_p.add_argument('--name', help='Document name (default: derived from the fact id)')
    sd_p.add_argument('--category', default='',
                      help='Optional subdirectory under --out-dir')
    sd_p.add_argument('--description', default='', help='One-line description')
    sd_p.add_argument('--tier', default='private',
                      choices=['public', 'source', 'private'])
    sd_p.add_argument('--user-id', default=None, help='Private-tier owner id')
    sd_p.add_argument('--extra-frontmatter', default='',
                      help='JSON object merged into the frontmatter metadata')
    sd_p.add_argument('--sanitize', action='store_true',
                      help='Strip PII and replace names/dates/places')
    sd_p.set_defaults(func=cmd_skill_distill)

    sc_p = subparsers.add_parser(
        'skill-stale-check',
        help='Report skill documents whose source facts changed or died')
    sc_p.add_argument('--skills-dir', required=True,
                      help='Directory to scan (recursively)')
    sc_p.add_argument('--tier', default='private',
                      choices=['public', 'source', 'private'])
    sc_p.add_argument('--user-id', default=None, help='Private-tier owner id')
    sc_p.set_defaults(func=cmd_skill_stale_check)

    # v1.17.38: read-only noise report.  Every deployment accumulates
    # tool transcripts and test fixtures; this shows how much of a pool
    # is machine noise without touching anything.
    noise_p = subparsers.add_parser(
        'noise-scan', help='Report machine-noise rows in a pool (read-only)')
    noise_p.add_argument('--tier', default='private',
                      choices=['public', 'source', 'private', 'repo'])
    noise_p.add_argument('--user-id', default=None, help='Private-tier owner id')
    noise_p.add_argument('--limit', type=int, default=50,
                      help='Rows to list; 0 = all (default 50)')
    noise_p.add_argument('--show', action='store_true', help='Print the row content')
    noise_p.add_argument('--archive', action='store_true',
                      help='Soft-tombstone the matched rows (reversible via POST /v1/fact/<id>/restore)')
    noise_p.set_defaults(func=cmd_noise_scan)

    sub = subparsers.add_parser('recall', help='Recall facts')
    sub.add_argument('query', help='Query text')
    sub.add_argument('--user', default='admin', help='User ID')
    sub.add_argument('--top-k', type=int, default=5, help='Number of results')
    # v1.13.1 (2026-09-14, Ship G): --kinds filter for zone-prioritized
    # recall. Comma-separated list, e.g. `--kinds user_preference,failure_pattern`
    # to only surface success+failure zones, skipping neutral `fact` rows.
    sub.add_argument('--kinds', default=None,
             help='Comma-separated kind filter (e.g. user_preference,failure_pattern)')
    # v1.15.1 (2026-09-22, Ship a): --zone shortcut. Agents should recall by
    # outcome zone, not by raw kind list. Three named zones cover the common
    # agent loop: failure (I just hit a wall / want to avoid repeating),
    # success (I want a proven recipe), lesson (postmortem — what to do
    # next time). Mutually exclusive with --kinds; explicit --kinds wins
    # if both are passed (escape hatch for advanced callers).
    # v1.15.2 (2026-09-22, Ship a): promote ZONE_KINDS to module-level
    # constant so cmd_recall and cmd_recall_auto can both reference it
    # without going through a closure on the parser-builder function.
    sub.add_argument('--zone', default='success',
                     choices=sorted(list(ZONE_KINDS.keys()) + ['none']),
                     help='Named outcome zone (default: success). '
                          'failure | success | lesson | all-zones | none (raw)')
    # v1.15.4 (2026-09-22, jev pass e): opt-in jev relevance rerank.
    # When on, take the top hits from the local hybrid search and ask jev
    # to score them; reorder by jev's relevance verdict. Default off —
    # jev is a shadow/experimental hook today. Errors degrade silently:
    # if jev_call fails / times out, original hybrid ranking is returned.
    sub.add_argument('--jev-relevance', default='off', choices=['off', 'on'],
                     help='Rerank top hits via jev (off | on; default off)')
    sub.set_defaults(func=cmd_recall)

    # am doctor
    sub = subparsers.add_parser('doctor', help='Health check')
    sub.add_argument('--memory', action='store_true', help='Memory stats')
    sub.add_argument('--schema', action='store_true', help='Schema check')
    # v1.16.79: report — and optionally repair — user_meta rows whose
    # default_tier / subscription_plan hold values the router cannot use.
    # 'admin' is a role; stored in either column it was unroutable and had to
    # be special-cased downstream.
    sub.add_argument('--migrate-user-meta', action='store_true',
                     help='Report user_meta rows with unroutable '
                          'default_tier / subscription_plan')
    sub.add_argument('--apply', action='store_true',
                     help='With --migrate-user-meta, apply the repair')
    sub.set_defaults(func=cmd_doctor)

    # am scrub-public
    sub = subparsers.add_parser(
        'scrub-public',
        help='Replace machine-local identifiers in shared-tier facts')
    sub.add_argument('--apply', action='store_true',
                     help='Actually rewrite (default: dry-run)')
    sub.set_defaults(func=cmd_scrub_public)

    # am mine-public
    sub = subparsers.add_parser(
        'mine-public',
        help='Promote reusable private-tier facts to the shared tier')
    sub.add_argument('--apply', action='store_true',
                     help='Actually promote (default: dry-run)')
    sub.add_argument('--limit', type=int, default=0,
                     help='Stop after N promotions (0: no limit)')
    sub.add_argument('--min-length', type=int, default=40,
                     help='Shortest fact worth sharing (default: 40)')
    sub.set_defaults(func=cmd_mine_public)

    # am config
    sub = subparsers.add_parser('config', help='View / modify config')
    sub.add_argument('action', nargs='?', default='show', help='show | get | set')
    sub.add_argument('key', nargs='?', help='Config key (e.g. rate_limits.recall_per_hour)')
    sub.add_argument('value', nargs='?', help='Value to set')
    sub.set_defaults(func=cmd_config)

    # v1.16.77: preflight — verify the host can run astor BEFORE anything
    # tries. `am doctor` answers "is it healthy", this answers "will it even
    # start", which is a different question on Windows where the native
    # embedding stack can hard-crash the interpreter.
    sub = subparsers.add_parser(
        'preflight',
        help='Check that this host can run astor (run this right after install)')
    sub.add_argument(
        '--simulate-vcruntime', metavar='X.Y',
        help='Pretend vcruntime140_1.dll reports this version. Exercises the '
             'blocked path so the failure output can be verified without '
             'downgrading anything. Windows only.')
    sub.add_argument(
        '--fix', action='store_true',
        help='Attempt to repair what can be repaired automatically. Currently: '
             'download and install the Visual C++ redistributable when it is '
             'too old for onnxruntime. Requires administrator rights; will '
             'prompt via UAC.')
    sub.set_defaults(func=cmd_preflight)

    # am install
    sub = subparsers.add_parser('install', help='Install Astor-Memory into another agent')
    sub.add_argument('--ide', required=True,
                     choices=['claude-code', 'cline', 'opencode', 'hermes', 'openclaw', 'cursor', 'continue', 'windsurf', 'aider'],
                     help='Target agent')
    sub.add_argument('--mode', default='auto',
                     choices=['auto', 'priority', 'coexist', 'replace', 'verify'],
                     help='Install mode')
    sub.add_argument('--agent-dir', default='~', help='Agent config dir (default: ~)')
    sub.add_argument('--apply', action='store_true', help='Actually write files (default: dry-run)')
    sub.set_defaults(func=cmd_install)

    # am reembed
    sub = subparsers.add_parser('reembed', help='Compute + persist embeddings for all canonical facts')
    sub.add_argument('--limit', type=int, default=None, help='Max facts to re-embed (default: all)')
    sub.add_argument('--batch-size', type=int, default=32, help='Batch size for model.embed()')
    sub.set_defaults(func=cmd_reembed)

    # v1.13.0 (2026-09-02): am learn — auto-detect success pattern + write.
    # Mirrors `am write` but tags outcome='success' when the text contains
    # a success-phrase (搞定了 / this works / shipped / etc.). After write,
    # if the fact is success-tagged and similar facts recurs ≥3 times,
    # auto-promotes to tier='public' for cross-session recall.
    sub = subparsers.add_parser(
        'learn',
        help='Write a fact + auto-detect success pattern + auto-promote recurring success',
    )
    sub.add_argument('text', help='Fact text (often a "this works / 搞定了" statement)')
    sub.add_argument('--user', default='admin', help='User ID')
    sub.add_argument('--tier', default='private', help='Tier: public|source|private_<user> (default private)')
    sub.add_argument('--threshold', type=int, default=3,
                     help='Auto-promote to public if similar success facts >= threshold (default 3)')
    sub.add_argument('--no-promote', action='store_true',
                     help='Skip auto-promotion; just write with outcome=success')
    sub.add_argument('--allow-pii', action='store_true',
                     help='Write to the public tier even if it contains PII')
    sub.set_defaults(func=cmd_learn)

    # v1.13.1 (2026-09-14, Ship E): am fail — mirror of `am learn` for
    # failure_pattern detection. Auto-tags outcome='failure', forces
    # kind='failure_pattern', importance=0.90, tier='public' (so the agent
    # sees the failed approach on next attempt and avoids repeating it).
    #
    # v1.13.1 (2026-09-14, Ship I): why default=public? failure_patterns
    # are CROSS-USER useful (others should learn from your mistakes). If
    # you want a personal failure, pass --tier private. Same logic applies
    # to am learn (default private — your preferences) and am postmortem
    # (default private — your lessons). The asymmetry is by design.
    sub = subparsers.add_parser(
        'fail',
        help='Write a fact + auto-detect failure pattern (kind=failure_pattern, tier=public)',
    )
    sub.add_argument('text', help='Fact text describing a failed approach')
    sub.add_argument('--user', default='admin', help='User ID')
    sub.add_argument('--tier', default='public',
                    help='Tier: public|source|private_<user> (default public)')
    sub.add_argument('--allow-pii', action='store_true',
                     help='Write to the public tier even if it contains PII')
    sub.set_defaults(func=cmd_fail)

    # v1.13.1 (2026-09-14, Ship E): am postmortem — for severe error +
    # root cause + lesson (LESSON zone, public, importance=0.99).
    # v1.16.x: default tier changed private -> public to align with the
    # "lessons are cross-user shared" principle. Use --tier private_<user>
    # explicitly to keep a lesson private.
    sub = subparsers.add_parser(
        'postmortem',
        help='Write a LESSON fact (kind=postmortem/lesson, tier=public, importance=0.99)',
    )
    sub.add_argument('text', help='LESSON fact text (must include error + root cause + fix)')
    sub.add_argument('--user', default='admin', help='User ID')
    sub.add_argument('--tier', default='public',
                    help='Tier: public|source|private_<user> (default public, v1.16+)')
    sub.add_argument('--tier-hint', default='lesson',
                    help='tier_hint metadata field (default: lesson)')
    sub.add_argument('--behavior-class', default='lesson',
                    help='behavior_class when tier_hint=behavior (default: lesson)')
    sub.set_defaults(func=cmd_postmortem)

    # v1.15.36 (Ship P1.1): am mental-model — Hindsight-style fixed-question
    # answer sheets. Read = direct DB lookup (no LLM, no vector search).
    # `rebuild` synthesizes a fresh answer from recent canonical facts
    # using a cheap LLM, tombstoning the prior version.
    sub = subparsers.add_parser(
        'mental-model',
        help='Hindsight-style fixed-question answer sheet (kind=mental_model)',
    )
    mm_sub = sub.add_subparsers(dest='mm_action', required=True)

    mm_list_p = mm_sub.add_parser('list', help='List all mental_models for tier')
    mm_list_p.add_argument('--tier', default='public', help='Tier (default public)')
    mm_list_p.add_argument('--user-id', default=None, help='User filter')
    mm_list_p.set_defaults(func=cmd_mm_list)

    mm_rebuild_p = mm_sub.add_parser('rebuild',
                                       help='Re-synthesize a mental_model from canonical facts')
    mm_rebuild_p.add_argument('--question', required=True, help='The fixed question')
    mm_rebuild_p.add_argument('--answer', required=True,
                              help='New answer text (operator-supplied or LLM-synthesized)')
    mm_rebuild_p.add_argument('--confidence', type=float, default=0.7,
                              help='Confidence 0.0-1.0 (default 0.7)')
    mm_rebuild_p.add_argument('--tier', default='public')
    mm_rebuild_p.add_argument('--user-id', default=None)
    mm_rebuild_p.add_argument('--source-fact', type=int, action='append', default=[],
                              help='Source fact_id backing this answer (repeatable)')
    mm_rebuild_p.set_defaults(func=cmd_mm_rebuild)

    # v1.15.39 (Ship P3.1): am knowledge-page (kp) — Hindsight-style
    # operator-curated markdown pages linking related facts.
    sub = subparsers.add_parser(
        'knowledge-page',
        help='Hindsight-style knowledge page (kind=knowledge_page)',
    )
    kp_sub = sub.add_subparsers(dest='kp_action', required=True)

    kp_upsert_p = kp_sub.add_parser('upsert', help='Insert or refresh a knowledge_page')
    kp_upsert_p.add_argument('--slug', required=True, help='Unique slug (e.g. "astor-arch")')
    kp_upsert_p.add_argument('--title', required=True, help='Page title')
    kp_upsert_p.add_argument('--body', required=True, help='Markdown body')
    kp_upsert_p.add_argument('--tier', default='public')
    kp_upsert_p.add_argument('--user-id', default=None)
    kp_upsert_p.add_argument('--parent-ids', default='', help='Comma-separated parent fact_ids')
    kp_upsert_p.add_argument('--confidence', type=float, default=0.7)
    kp_upsert_p.set_defaults(func=cmd_kp_upsert)

    kp_list_p = kp_sub.add_parser('list', help='List knowledge_pages')
    kp_list_p.add_argument('--tier', default='public')
    kp_list_p.add_argument('--user-id', default=None)
    kp_list_p.set_defaults(func=cmd_kp_list)

    kp_get_p = kp_sub.add_parser('get', help='Get knowledge_page by slug + linked facts')
    kp_get_p.add_argument('--slug', required=True)
    kp_get_p.add_argument('--tier', default='public')
    kp_get_p.add_argument('--user-id', default=None)
    kp_get_p.set_defaults(func=cmd_kp_get)

    # v1.2.0 (2026-08-16): am cascade — replay the cascade write queue.
    # When nest.store() failed during promote_candidate (e.g. embedding
    # model OOM), the (fact_id, content, tier, user_id) is queued in
    # cascade_state. `am cascade replay` drains it; `am cascade stats`
    # shows counts. Equivalent to POST /v1/cascade/{replay,stats}.
    sub = subparsers.add_parser('cascade', help='Replay cascade write queue (embed failures)')
    cascade_sub = sub.add_subparsers(dest='cascade_action', required=True)
    cascade_replay_p = cascade_sub.add_parser('replay', help='Replay pending cascade rows')
    cascade_replay_p.add_argument('--limit', type=int, default=100, help='Max rows to process (default 100)')
    cascade_replay_p.add_argument('--max-attempts', type=int, default=5, help='Per-row max retry count (default 5)')
    cascade_replay_p.set_defaults(func=cmd_cascade_replay)
    cascade_stats_p = cascade_sub.add_parser('stats', help='Show cascade queue counts')
    cascade_stats_p.set_defaults(func=cmd_cascade_stats)
    cascade_purge_p = cascade_sub.add_parser('purge', help='Delete old succeeded/failed rows')
    cascade_purge_p.add_argument('--status', choices=['succeeded', 'failed', 'pending'], default='succeeded')
    cascade_purge_p.add_argument('--older-than-days', type=int, default=7, help='Default 7 days')
    cascade_purge_p.set_defaults(func=cmd_cascade_purge)

    # v1.1: am mcp — Model Context Protocol server (stdio JSON-RPC 2.0).
    # Per Plan § v1.1 MCP integration. No external deps — implements the
    # minimal MCP handshake (initialize + tools/list + tools/call) so any
    # MCP-compatible client (Claude Desktop, Cursor, Continue, etc.) can use astor
    # as a tool provider. Run with: `am mcp serve`
    sub = subparsers.add_parser('mcp', help='MCP server (Model Context Protocol)')
    mcp_sub = sub.add_subparsers(dest='mcp_action', required=True)
    mcp_serve = mcp_sub.add_parser('serve', help='Run MCP stdio server')

    # v1.2.2 (2026-08-16): am reflection — episodic consolidation
    # (EverOS pattern, simplified for SQLite stack). Merges clusters of
    # similar facts into a single winner, tombstones losers.
    sub = subparsers.add_parser('reflection', help='Episodic reflection (merge + tombstone)')
    reflection_sub = sub.add_subparsers(dest='reflection_action', required=True)
    reflection_run_p = reflection_sub.add_parser('run', help='Run reflection on a tier')
    reflection_run_p.add_argument('--tier', default='public', help='Tier to reflect on (default public)')
    reflection_run_p.add_argument('--user-id', default=None, help='User id (for private tier)')
    reflection_run_p.add_argument('--min-size', type=int, default=2, help='Min cluster size (default 2)')
    reflection_run_p.add_argument('--max-clusters', type=int, default=50, help='Max clusters to process (default 50)')
    reflection_run_p.add_argument('--kinds', default=None, help='Comma-separated kinds to filter (default: all)')
    reflection_run_p.set_defaults(func=cmd_reflection_run)

    # v1.2.3 (2026-08-16): am auto-link — establish auto-link edges
    # between similar facts (A-MEM Zettelkasten pattern). Backfill runs
    # once over existing facts; live writes trigger auto_link_for_fact
    # in the server hot path.
    sub = subparsers.add_parser('auto-link', help='Zettelkasten auto-link (audit-safe)')
    auto_link_sub = sub.add_subparsers(dest='auto_link_action', required=True)
    auto_link_backfill_p = auto_link_sub.add_parser('backfill', help='Backfill auto-links for existing facts')
    auto_link_backfill_p.add_argument('--tier', default='public', help='Tier to backfill (default public)')
    auto_link_backfill_p.add_argument('--user-id', default=None, help='User id (for private tier)')
    auto_link_backfill_p.add_argument('--limit', type=int, default=500, help='Max facts to process (default 500)')
    auto_link_backfill_p.add_argument('--cosine-threshold', type=float, default=0.85, help='Cosine threshold (default 0.85)')
    auto_link_backfill_p.add_argument('--max-links-per-fact', type=int, default=5, help='Max links per fact (default 5)')
    auto_link_backfill_p.set_defaults(func=cmd_auto_link_backfill)

    # v1.14.73 (2026-09-18): am decay-sweep — auto soft-tombstone stale facts per spec
    # Inspired by WeChat article "Alan 的记录与分享 - Agent Memory Lifecycle" (mp.weixin.qq.com/s/ntcO59mPowrpiaLNGGd67Q)
    sub = subparsers.add_parser('decay-sweep', help='[v1.14.73] Auto soft-tombstone facts by stale policy')
    decay_sub = sub.add_subparsers(dest='decay_action', required=True)
    decay_run_p = decay_sub.add_parser('run', help='Run decay sweep (dry-run by default)')
    decay_run_p.add_argument('--tier', default='public', choices=['public', 'source', 'private', 'repo'],
                          help='Tier to sweep (default public)')
    decay_run_p.add_argument('--user-id', default=None, help='User id (for private_<user> sweeps)')
    decay_run_p.add_argument('--max-importance', type=float, default=0.5,
                         help='Soft-tombstone facts with importance <= this (default 0.5)')
    decay_run_p.add_argument('--idle-days', type=int, default=30,
                         help='Days since last_confirmed_at before considered stale (default 30)')
    decay_run_p.add_argument('--low-access-count', type=int, default=0,
                         help='Optional: require access_count <= N to qualify (default 0)')
    decay_run_p.add_argument('--limit', type=int, default=500, help='Max facts to process (default 500)')
    # v1.15.8 (2026-09-22, RRSI pass c): edit-budget alias. Identical to
    # --limit, but named for the RRSI paper's "edit budget per round"
    # concept. Documented in docs/rrsi-roadmap.md.
    decay_run_p.add_argument('--max-sweep-size', type=int, default=None,
                         help="RRSI edit-budget alias for --limit (default: same as --limit)")
    decay_run_p.add_argument('--execute', action='store_true',
                         help='Actually tombstone; default is dry-run report only')
    decay_run_p.add_argument('--reason', required=True,
                             help='Why this sweep — written to audit log (RRSI pass: ledger rationale)')
    # v1.15.3 (2026-09-22, Ship a): incremental sweep.
    # Only consider facts with canonical id > --since-canonical-id, so a
    # bus-event hook or wrapper can run decay on the new rows only and
    # skip the full-table scan. Saves the 24h cron from wasting work when
    # only a handful of new facts have been written since last sweep.
    decay_run_p.add_argument('--since-canonical-id', type=int, default=0,
                         help='Only consider facts with id > this (default 0 = full sweep)')
    # v1.15.7 (2026-09-22, RRSI pass b): noise-floor gate from the RRSI
    # paper's "noise floor" constraint — a small drop / gain isn't
    # meaningful; only sweep facts nobody has recalled in the last
    # N days. Default 30 days: a fact untouched for a month is
    # probably noise; recall even once protects it from decay.
    # 0 = legacy (off): only importance + access_count gate.
    decay_run_p.add_argument('--require-no-recall-days', type=int, default=30,
                         help='Tombstone only if last_confirmed_at older than N days (default 30; 0 = off)')
    decay_run_p.set_defaults(func=cmd_decay_sweep_run)
    decay_stats_p = decay_sub.add_parser('stats', help='Show decay-eligible counts only (no sweep)')
    decay_stats_p.add_argument('--tier', default='public', choices=['public', 'source', 'private', 'repo'])
    decay_stats_p.add_argument('--user-id', default=None)
    decay_stats_p.add_argument('--max-importance', type=float, default=0.5)
    decay_stats_p.add_argument('--idle-days', type=int, default=30)
    decay_stats_p.add_argument('--low-access-count', type=int, default=0)
    # v1.15.7 (RRSI pass b): mirror the noise-floor gate on `stats` so the
    # count matches what `run` would actually sweep.
    decay_stats_p.add_argument('--since-canonical-id', type=int, default=0,
    help='Only consider facts with id > this (default 0 = full sweep)')
    decay_stats_p.add_argument('--require-no-recall-days', type=int, default=30,
    help='Count only if last_confirmed_at older than N days (default 30; 0 = off)')
    decay_stats_p.set_defaults(func=cmd_decay_sweep_stats)
    # v1.15.11 (2026-09-22, RRSI pass c deferred #3): stagnation detector.
    # Reads audit log for recent decay-sweep runs; flags if last N
    # sweeps all tombstoned facts in the same kind / namespace / user_id
    # (i.e. "stuck in a corner"). Read-only — does not change sweep
    # behavior. Use this to decide whether to widen the sweep kind or
    # namespace before the next run.
    decay_stag_p = decay_sub.add_parser(
        'stagnation', help='Detect stagnation in recent decay sweeps (read-only)')
    decay_stag_p.add_argument('--tier', default='public',
    choices=['public', 'source', 'private', 'repo'])
    decay_stag_p.add_argument('--user-id', default=None)
    decay_stag_p.add_argument('--window', type=int, default=5,
    help='How many recent sweep runs to inspect (default 5)')
    decay_stag_p.add_argument('--thresh', type=int, default=4,
    help='Flag stagnation if N of last --window sweeps share the same dimension (default 4)')
    decay_stag_p.set_defaults(func=cmd_decay_sweep_stagnation)

    # v1.17.88: `am consolidate` -- ADR-0007 chose option C ("astor
    # consolidate CLI with 4 actions") and the module shipped
    # (astor_memory/consolidate.py) but the CLI subcommand was never
    # added, so the tool had no entry point and zero callers.
    #
    # The defaults also hid the tool: --tier private + --age-days 30 on a
    # corpus whose facts are long R-class lessons (each with a DIFFERENT
    # first 30 characters, so the dedup prefix grouping finds nothing)
    # returned "0 actions" every time -- which reads like "the tool is
    # broken" rather than "the scope was empty". The defaults now cover
    # every tier and every age, which is what an operator asking
    # "consolidate my memory" means.
    consol_p = subparsers.add_parser(
        'consolidate', help='Sleep-period memory maintenance (ADR-0007): dedup / upgrade / classify / promote')
    consol_p.add_argument('--actions', default='dedup,upgrade,classify',
                        help='comma-separated subset of dedup,upgrade,classify,promote')
    consol_p.add_argument('--age-days', type=int, default=0,
                        help='only consider facts older than this (default 0 = every age)')
    consol_p.add_argument('--user', default='admin',
                        help="whose private tier to look in ('admin' = admin's own DB)")
    consol_p.add_argument('--tier', default='all', choices=['all', 'public', 'source', 'private'],
                        help="which tier to look in (default all)")
    consol_p.add_argument('--cap', type=int, default=6000,
                        help='max facts to consider per run (default 6000)')
    consol_p.add_argument('--execute', action='store_true',
                        help='actually apply the changes; default is a dry-run report')
    consol_p.add_argument('--report', default=None,
                        help='write the JSON report to this file')
    consol_p.set_defaults(func=cmd_consolidate)

    mcp_serve.add_argument('--transport', default='stdio', choices=['stdio'],
                       help='MCP transport (only stdio supported in v1.1)')
    mcp_serve.set_defaults(func=cmd_mcp_serve)

    # am bot - multi-user management (plan §2591-2594)
    bot_p = subparsers.add_parser('bot', help='Multi-user bot management (admin only)')
    bot_sub = bot_p.add_subparsers(dest='bot_command')
    bot_sub.add_parser('on', help='Enable multi-user mode').set_defaults(func=cmd_bot_on)
    bot_sub.add_parser('off', help='Disable multi-user mode').set_defaults(func=cmd_bot_off)
    bot_add = bot_sub.add_parser('add-user', help='Create empty 9-db layout for a new user')
    bot_add.add_argument('user_id', help='User id (regex [a-zA-Z0-9_-]{1,64})')
    bot_add.add_argument('--role', default='user', choices=['user', 'admin'], help='Role for new user')
    # v1.16.79: short_alias is required by upsert_user, and it is what the
    # operator will actually type later. Defaulting it to the user_id keeps the
    # command usable without it while making the alias explicit when it matters.
    bot_add.add_argument('--short-alias', default=None,
                         help='Human-facing alias shown in the dashboard '
                              '(defaults to the user id)')
    bot_add.set_defaults(func=cmd_bot_add_user)
    bot_sub.add_parser('list-users', help='List users on disk + their roles').set_defaults(func=cmd_bot_list_users)
    bot_promote = bot_sub.add_parser('promote', help='Promote user to admin')
    bot_promote.add_argument('user_id', help='User to promote')
    bot_promote.set_defaults(func=cmd_bot_promote)
    bot_demote = bot_sub.add_parser('demote', help='Demote admin to user')
    bot_demote.add_argument('user_id', help='User to demote')
    bot_demote.set_defaults(func=cmd_bot_demote)
    bot_bind = bot_sub.add_parser('bind-platform', help='Map platform chat_id to user_id')
    bot_bind.add_argument('user_id', help='User id')
    bot_bind.add_argument('platform', choices=['telegram', 'discord', 'wechat', 'feishu', 'webchat'])
    bot_bind.add_argument('chat_id', help='Chat/channel id from the platform')
    bot_bind.set_defaults(func=cmd_bot_bind_platform)
    bot_unbind = bot_sub.add_parser('unbind', help='Remove a platform binding')
    bot_unbind.add_argument('platform', choices=['telegram', 'discord', 'wechat', 'feishu', 'webchat'])
    bot_unbind.add_argument('chat_id', help='Chat id to unbind')
    bot_unbind.set_defaults(func=cmd_bot_unbind)
    bot_p_status = bot_sub.add_parser('status', help='Show bot on/off + platform bindings')
    bot_p_status.set_defaults(func=cmd_bot_status)

    # am bot apikey -- per-user runtime credentials
    key_p = bot_sub.add_parser('apikey', help='Issue / list / revoke per-user API keys')
    key_sub = key_p.add_subparsers(dest='apikey_command')
    key_issue = key_sub.add_parser('issue', help='Issue a key (plaintext shown once)')
    key_issue.add_argument('user_id', help='User the key acts as')
    key_issue.add_argument('--label', help='Free-text label for the audit trail')
    key_issue.add_argument('--platform', help='Metadata only; not needed at runtime')
    key_issue.add_argument('--chat-id', help='Metadata only; not needed at runtime')
    key_issue.add_argument('--scope', action='append',
                           help='Repeatable. Default: read:private write:private read:public')
    key_issue.add_argument('--expires', help='ISO timestamp; omit for no expiry')
    key_issue.set_defaults(func=cmd_bot_apikey_issue)
    key_list = key_sub.add_parser('list', help='List keys (never shows a secret)')
    key_list.add_argument('user_id', nargs='?', help='Filter to one user')
    key_list.add_argument('--all', action='store_true', help='Include revoked keys')
    key_list.set_defaults(func=cmd_bot_apikey_list)
    key_revoke = key_sub.add_parser('revoke', help='Revoke a key by key_id')
    key_revoke.add_argument('key_id', help='key_id from `am bot apikey list`')
    key_revoke.set_defaults(func=cmd_bot_apikey_revoke)

    # am admin - admin system operations
    admin_p = subparsers.add_parser('admin', help='admin system operations')
    admin_sub = admin_p.add_subparsers(dest='admin_command')
    admin_audit = admin_sub.add_parser('audit-log', help='Read audit rows')
    admin_audit.add_argument('--actor', help='Filter by actor')
    admin_audit.add_argument('--user', help='Filter by user_id')
    admin_audit.add_argument('--action', help='Filter by action')
    admin_audit.add_argument('--since', help='Filter by ts >= ...')
    admin_audit.add_argument('--limit', type=int, default=50, help='Max rows (default 50)')
    admin_audit.set_defaults(func=cmd_admin_audit_log)
    admin_demote = admin_sub.add_parser('demote', help='Move a public fact to private_<user> (admin only)')
    admin_demote.add_argument('fact_ids', nargs='+', help='fact_id(s) to demote')
    admin_demote.add_argument('--to-user', required=True, help='Target user_id (private_<user>)')
    admin_demote.add_argument('--reason', required=True, help='Why (audit)')
    admin_demote.set_defaults(func=cmd_admin_demote)
    admin_who = admin_sub.add_parser('whoami', help='Show current admin lock')
    admin_who.set_defaults(func=cmd_admin_whoami)

    # am lock-rule ... (Phase E1: LOCK rules that drive /v1/classify)
    lock_p = subparsers.add_parser('lock-rule',
                                    help='Manage LOCK rules that drive /v1/classify')
    lock_sub = lock_p.add_subparsers(dest='lock_rule_command', required=True)
    lock_add = lock_sub.add_parser('add', help='Seed a new LOCK rule')
    lock_add.add_argument('--topic', required=True, help='Unique rule name (e.g. personal-finance-private)')
    lock_add.add_argument('--keyword', action='append', required=True,
                          help='Trigger pattern (regex or literal, case-insensitive). Repeat for multiple.')
    lock_add.add_argument('--tier', choices=['public', 'private', 'source', 'rule_ship'],
                          default='private', help='Target tier (default private)')
    lock_add.add_argument('--scope', choices=['global', 'user'], default='global',
                          help='Rule scope (default global)')
    lock_add.add_argument('--priority', type=int, default=5, help='Match priority 1-10 (default 5)')
    lock_add.add_argument('--action', choices=['route', 'block', 'tag'], default='route',
                          help='What to do on match (default route)')
    lock_add.add_argument('--description', default='', help='Human-readable rule description')
    lock_add.add_argument('--tag', action='append', default=[],
                          help='Extra tag to add when rule matches. Repeat for multiple.')
    lock_add.add_argument('--user', default='admin', help='Owner user_id (default admin)')
    lock_add.set_defaults(func=cmd_lock_rule_add)

    lock_list = lock_sub.add_parser('list', help='List LOCK rules')
    lock_list.add_argument('--scope', choices=['global', 'user', 'all'], default='all')
    lock_list.set_defaults(func=cmd_lock_rule_list)

    lock_del = lock_sub.add_parser('delete', help='Soft-delete a LOCK rule by rule_id')
    lock_del.add_argument('rule_id', type=int, help='rule_id (fact_id) to delete')
    lock_del.set_defaults(func=cmd_lock_rule_delete)

    lock_test = lock_sub.add_parser('test', help='Evaluate text against current LOCK rules')
    lock_test.add_argument('text', help='Text to evaluate')
    lock_test.add_argument('--user', default='admin', help='user_id scope (default admin)')
    lock_test.set_defaults(func=cmd_lock_rule_test)

    # am recall-history ... (v1.14.65 P7: list past recall queries so
    # users can find what they've asked before. Solves the "I forget
    # what I asked" dead-end.)
    hist_p = subparsers.add_parser('recall-history',
                                   help='List recent recall queries (from recall_log.jsonl)')
    hist_p.add_argument('--limit', type=int, default=20,
                        help='Max entries to show (default 20)')
    hist_p.add_argument('--tier', default=None,
                        help='Filter by tier (public/source/private)')
    hist_p.add_argument('--user', default=None,
                        help='Filter by user_id')
    hist_p.add_argument('--hours', type=int, default=None,
                        help='Only show entries from the last N hours')
    hist_p.add_argument('--contains', default=None,
                        help='Substring filter on query text')
    hist_p.add_argument('--reverse', action='store_true',
                        help='Show oldest first (default newest first)')
    hist_p.set_defaults(func=cmd_recall_history)

    # am recall-trail <fact_id> (v1.17.14: which of my queries brought
    # THIS memory back -- the fact-level half of recall-history).
    trail_p = subparsers.add_parser(
        'recall-trail',
        help='Trace which recall queries brought a fact back')
    trail_p.add_argument('fact_id', help='fact id to trace')
    trail_p.add_argument('--hours', type=int, default=0,
                         help='only the last N hours (0 = all time)')
    trail_p.add_argument('--limit', type=int, default=20,
                         help='cap rows shown (default 20)')
    trail_p.set_defaults(func=cmd_recall_trail)

    # v1.16.x: am consult — reactive consult endpoint. Use when stuck on a
    # problem and want to see what worked/failed/was-learned before. Mirrors
    # POST /v1/consult but uses direct SQL (no HTTP layer).
    cons_p = subparsers.add_parser(
        'consult',
        help='Reactive consult: surface success_pattern / failure_pattern / lesson hits for query',
    )
    cons_p.add_argument('query', help='What you\'re stuck on / want to consult about')
    cons_p.add_argument('--user', default='admin', help='User ID')
    cons_p.add_argument('--tier', default='public',
                        help='Tier to consult (public|source|private_<user>, default public)')
    cons_p.add_argument('--top-k', type=int, default=2,
                        help='Top K hits per kind (default 2)')
    cons_p.set_defaults(func=cmd_consult)

    # v1.15.2 (2026-09-22, Ship b): am recall-auto — paste an error or
    # tool output and let the CLI auto-classify the right recall zone.
    # Walks failure -> lesson -> success zones with the most informative
    # tokens from the input. First non-empty zone wins.
    auto_p = subparsers.add_parser(
        'recall-auto',
        help='Auto-classify an error / tool-output string into the right recall zone',
    )
    auto_p.add_argument('text', help='Error message or tool output (use "-" for stdin)')
    auto_p.set_defaults(func=cmd_recall_auto)

    # am peer ... (v1.14.67 Phase 1: peer_id + keypair + status)
    # Full peer network ships Phase 2-5 (friend list, topic routing,
    # gossip, rekey, anti-spam). Phase 1 ships just identity + status CLI.
    # v1.17.20: the relay -- a postman that cannot read the mail.
    relay_p = subparsers.add_parser(
        'relay', help='Relay service (postman, not reader)')
    relay_sub = relay_p.add_subparsers(dest='relay_cmd')

    relay_serve = relay_sub.add_parser(
        'serve', help='Run the relay service')
    relay_serve.add_argument('--host', default='127.0.0.1')
    relay_serve.add_argument('--port', type=int, default=7900)
    relay_serve.add_argument('--state-dir', default=None)
    relay_serve.add_argument('--threads', type=int, default=16)
    relay_serve.set_defaults(func=cmd_relay_serve)

    relay_reg = relay_sub.add_parser(
        'register', help='Register this node with a relay')
    relay_reg.add_argument('--url', required=True,
                           help='Relay base url (http://host:port)')
    relay_reg.add_argument('--ttl', type=int, default=3600)
    relay_reg.set_defaults(func=cmd_relay_register)

    relay_add = relay_sub.add_parser(
        'add', help='Add another relay this node can use')
    relay_add.add_argument('--url', required=True,
                           help='Relay base url (http://host:port)')
    relay_add.set_defaults(func=cmd_relay_add)

    relay_ban = relay_sub.add_parser(
        'ban', help='Ban a node from the relay, or list and lift bans')
    relay_ban.add_argument('action', choices=['add', 'unban', 'list'])
    relay_ban.add_argument('who', nargs='?', default='',
                           help='The key id or the address to ban')
    relay_ban.add_argument('--reason', default='')
    relay_ban.add_argument('--state-dir', default=None,
                           help="Where the relay keeps its files")
    relay_ban.set_defaults(func=cmd_relay_ban)

    relay_list = relay_sub.add_parser(
        'list', help='Show the relays this node uses, in order')
    relay_list.set_defaults(func=cmd_relay_list)

    relay_poll = relay_sub.add_parser(
        'poll', help='Take what the relay has for us and answer it')
    relay_poll.add_argument('--url', default='',
                             help='Relay base url (default: the one this '
                                  'node is registered with)')
    relay_poll.add_argument('--wait', type=int, default=0,
                             help='Seconds to wait for a message (default 0)')
    relay_poll.set_defaults(func=cmd_relay_poll)

    relay_look = relay_sub.add_parser(
        'lookup', help='Check whether a peer is on the relay')
    relay_look.add_argument('--url', default='',
                            help='Relay base url (default: the one this '
                                 'node is registered with)')
    relay_look.add_argument('key_id', help="The peer's key_id")
    relay_look.set_defaults(func=cmd_relay_lookup)

    # v1.17.19: the pending-candidate queue -- facts that were written
    # but never promoted, so the operator can see and decide.
    pending_p = subparsers.add_parser(
        'pending', help='List candidates that were written but never promoted')
    pending_p.add_argument('--limit', type=int, default=20,
                            help='How many to list (default 20)')
    pending_p.add_argument('--tier', default='all',
                            help="Which tier to look in: all | public | private")
    pending_p.add_argument('--user', default='admin',
                            help="Whose private tier to look in (default admin)")
    pending_p.set_defaults(func=cmd_pending)

    # v1.17.48: the retired-fact queue -- facts the operator (or the
    # feedback hook) reported as not working. They stay in the store,
    # marked and bounded, but they are no longer current truth.
    retired_p = subparsers.add_parser(
        'retired', help='List the facts that were retired as not working')
    retired_p.add_argument('--limit', type=int, default=20,
                            help='How many to list (default 20)')
    retired_p.add_argument('--tier', default='all',
                            help="Which tier to look in: all | public | private")
    retired_p.add_argument('--user', default='admin',
                            help="Whose private tier to look in (default admin)")
    retired_p.set_defaults(func=cmd_retired)

    reactivate_p = subparsers.add_parser(
        'reactivate', help='Restore a retired fact to current truth')
    reactivate_p.add_argument('fact_id', help='Fact id')
    reactivate_p.add_argument('--reason', default='restored by the operator',
                               help='Why it is being restored')
    reactivate_p.set_defaults(func=cmd_reactivate)

    confirm_p = subparsers.add_parser(
        'confirm', help='Promote a pending candidate')
    confirm_p.add_argument('candidate_id', help='Candidate id')
    confirm_p.add_argument('--force', action='store_true',
                            help='Required: publishes the fact as commons')
    confirm_p.add_argument('--kind', default='',
                            help="Kind to publish as (public only holds "
                                 "lessons/methods/workflows/models/patterns)")
    confirm_p.add_argument('--tier', default='all',
                            help="Which tier to look in: all | public | private")
    confirm_p.add_argument('--user', default='admin',
                           help='Whose private tier to look in (default admin)')
    confirm_p.add_argument('--llm', action='store_true',
                           help='When the content reads as private, ask the '
                                'LLM to abstract the method out of it and '
                                'publish the abstraction instead. The rules '
                                'judge the proposal; a proposal that still '
                                'reads as private is refused.')
    confirm_p.set_defaults(func=cmd_confirm)

    agent_p = subparsers.add_parser(
        'agent', help='Which LLM provider each connecting agent wants used')
    agent_p.add_argument('name', nargs='?', default='',
                         help='Agent name, e.g. hermes')
    agent_p.add_argument('--provider', default='',
                         help='minimax | openai | openrouter | custom')
    agent_p.add_argument('--model', default='',
                         help='Model name, e.g. MiniMax-M3.1-Flash-Preview')
    agent_p.add_argument('--list', action='store_true',
                         help='Show the table')
    agent_p.add_argument('--remove', default='',
                         help='Remove an agent from the table')
    agent_p.set_defaults(func=cmd_agent)

    reject_p = subparsers.add_parser(
        'reject', help='Drop a pending candidate')
    reject_p.add_argument('candidate_id', help='Candidate id')
    reject_p.add_argument('--reason', default='',
                           help='Why it is dropped')
    reject_p.add_argument('--tier', default='all',
                           help="Which tier to look in: all | public | private")
    reject_p.add_argument('--user', default='admin',
                           help="Whose private tier to look in (default admin)")
    reject_p.set_defaults(func=cmd_reject)

    peer_p = subparsers.add_parser('peer', help='Peer network identity + relationships (Phase 1: status only)')
    peer_sub = peer_p.add_subparsers(dest='peer_command', required=True)

    # v1.17.0: public-tier read-only access for peers we cannot reach.
    # A node behind NAT cannot be dialled, so the working direction is
    # outbound from their side. These three commands make that a
    # one-liner on each end.
    peer_open_search = peer_sub.add_parser(
        'open-search',
        help='Open or close public-tier search for signature-verified peers')
    peer_open_search.add_argument('--peer-id', default='*',
                                  help="Peer ID to invite, or '*' for all (default: *)")
    peer_open_search.add_argument('--allow', action='store_true',
                                  help='Open public-tier search (default)')
    peer_open_search.add_argument('--off', action='store_true',
                                  help='Close public-tier search')
    peer_open_search.add_argument('--note', default='',
                                  help='Free-text note stored with the setting')
    peer_open_search.set_defaults(func=cmd_peer_open_search)

    peer_connect = peer_sub.add_parser(
        'connect',
        help='Meet a node that cannot reach you: read its identity and record it')
    peer_connect.add_argument('target',
                              help='URL of the other node, or a friend code '
                                   '(astor:<hex>@host)')
    peer_connect.add_argument('--alias', help='Human-readable name for it')
    peer_connect.add_argument('--trust', type=int, default=60,
                              help='Trust score 0-100 (default 60)')
    peer_connect.add_argument('--note', default='', help='Note sent with the request')
    peer_connect.add_argument('--send', action='store_true',
                              help='Also send a signed friend request')
    peer_connect.add_argument('--timeout', type=int, default=20,
                              help='Network timeout in seconds')
    peer_connect.set_defaults(func=cmd_peer_connect)

    peer_read = peer_sub.add_parser(
        'read',
        help="Search a peer's public tier (read-only, signed)")
    peer_read.add_argument('query', help='Search query')
    peer_read.add_argument('--peer-id', required=True, help='Peer to query')
    peer_read.add_argument('--topic', default=None, help='Optional topic filter')
    peer_read.add_argument('--limit', type=int, default=10, help='Max results')
    peer_read.add_argument('--timeout', type=int, default=20,
                           help='Network timeout in seconds')
    peer_read.set_defaults(func=cmd_peer_read)


    peer_status = peer_sub.add_parser('status',
        help='Show this peer identity (peer_id + key + DB path)')
    peer_status.add_argument('--reveal-private', action='store_true',
        help='Also print private key (DANGEROUS, only for backup)')
    peer_status.set_defaults(func=cmd_peer_status)

    peer_init = peer_sub.add_parser('init',
        help='Initialize peer identity if not yet present (idempotent)')
    peer_init.set_defaults(func=cmd_peer_init)

    peer_sign = peer_sub.add_parser('sign',
        help='Sign a payload (for testing)')
    peer_sign.add_argument('payload', help='String to sign')
    peer_sign.set_defaults(func=cmd_peer_sign)

    peer_verify = peer_sub.add_parser('verify',
        help='Verify a signature against a public key')
    peer_verify.add_argument('payload', help='Original payload')
    peer_verify.add_argument('signature_b64', help='Base64 signature')
    peer_verify.add_argument('public_key_b64', help='Base64 public key')
    peer_verify.set_defaults(func=cmd_peer_verify)

    # v1.14.68 (2026-09-17) — Phase 2: friend + trust + blacklist + rekey
    # am peer friend add <peer_id> [--alias=X] [--trust=N] [--pubkey=B]
    # am peer friend list [--kind=friend|blacklist|whitelist|pending]
    # am peer friend remove <peer_id>
    # am peer trust set <peer_id> <0-100>
    # am peer trust bump <peer_id> <delta>
    # am peer trust decay
    # am peer trust show <peer_id>
    # am peer blacklist <peer_id> [--reason="..."]
    # am peer export [--out=path.yaml]
    # am peer import <path.yaml> [--strategy=skip|overwrite|merge]
    # am peer rekey [--old=<old_peer_id>]   # build rekey msg JSON
    # am peer rekey-apply <path.json> [--auto]  # apply received rekey msg
    peer_friend = peer_sub.add_parser('friend',
        help='Manage friend list (Phase 2)')
    friend_sub = peer_friend.add_subparsers(dest='friend_command')
    friend_add = friend_sub.add_parser('add',
        help='Add or update a friend')
    friend_add.add_argument('peer_id', help='Peer ID (astor:<32-hex>)')
    friend_add.add_argument('--alias', help='Human-readable alias')
    friend_add.add_argument('--trust', type=int, default=60,
        help='Trust score 0-100 (default 60 = new peer default)')
    friend_add.add_argument('--pubkey', help='Base64 public key for verify')
    friend_add.add_argument('--endpoint', help='HTTP endpoint URL (Phase 3)')
    friend_add.add_argument('--note', default='',
        help='Short message shown to the other party when they get the '
             'friend request prompt')
    friend_add.add_argument('--send', action='store_true',
        help='After adding locally, send a signed friend request to the '
             "peer's endpoint so it appears on their prompt (v1.16.83). "
             'Implied when --endpoint is given unless --no-send is passed.')
    friend_add.add_argument('--no-send', action='store_true',
        help='Never send the request, even when an endpoint is known')
    friend_add.set_defaults(func=cmd_peer_friend_add)

    # v1.16.83: operator-facing request queue
    friend_code = friend_sub.add_parser('code',
        help="Print this install's friend code to share with others")
    friend_code.set_defaults(func=cmd_peer_friend_code)

    friend_requests = friend_sub.add_parser('requests',
        help='List inbound friend requests (pending by default)')
    friend_requests.add_argument('--all', action='store_true',
        help='Include accepted/rejected rows')
    friend_requests.set_defaults(func=cmd_peer_friend_requests)

    friend_accept = friend_sub.add_parser('accept',
        help='Accept a pending inbound friend request by id')
    friend_accept.add_argument('request_id', type=int)
    friend_accept.add_argument('--trust', type=int, default=60,
        help='Trust score to assign on accept (0-100, default 60)')
    friend_accept.add_argument('--alias', help='Override the alias '
        'displayed in the friend list')
    friend_accept.set_defaults(func=cmd_peer_friend_accept)

    friend_reject = friend_sub.add_parser('reject',
        help='Reject a pending inbound friend request by id')
    friend_reject.add_argument('request_id', type=int)
    friend_reject.set_defaults(func=cmd_peer_friend_reject)

    friend_list = friend_sub.add_parser('list',
        help='List friends and other relationships')
    friend_list.add_argument('--kind', choices=['friend', 'blacklist',
        'whitelist', 'pending'], help='Filter by kind')
    friend_list.add_argument('--min-trust', type=int,
        help='Filter by minimum trust score')
    friend_list.set_defaults(func=cmd_peer_friend_list)

    friend_remove = friend_sub.add_parser('remove',
        help='Remove a peer relationship')
    friend_remove.add_argument('peer_id', help='Peer ID to remove')
    friend_remove.set_defaults(func=cmd_peer_friend_remove)

    peer_trust = peer_sub.add_parser('trust',
        help='Read or change a peer trust score')
    # v1.17.116: the positional `am peer trust <peer_id> <score>` form is gone.
    # bump/decay/show handlers existed since v1.15.23 but were never registered,
    # so trust never decayed; they are subcommands now and `set` takes the old
    # positional form's place.
    trust_sub = peer_trust.add_subparsers(dest='trust_action', required=True)

    trust_set = trust_sub.add_parser('set',
        help='Set a peer trust score (0-100)')
    trust_set.add_argument('peer_id', help='Peer ID')
    trust_set.add_argument('score', type=int, help='New trust score (0-100)')
    trust_set.set_defaults(func=cmd_peer_trust)

    trust_bump = trust_sub.add_parser('bump',
        help='Add a signed delta to a peer trust score (clamped 0..100)')
    trust_bump.add_argument('peer_id', help='Peer ID')
    trust_bump.add_argument('delta', type=int, help='Signed delta, e.g. 5 or -3')
    trust_bump.set_defaults(func=cmd_peer_trust_bump)

    trust_decay = trust_sub.add_parser('decay',
        help='Sweep peers stale past DECAY_DAYS down by 5')
    trust_decay.set_defaults(func=cmd_peer_trust_decay)

    trust_show = trust_sub.add_parser('show',
        help='Show a peer trust score, error counter and age')
    trust_show.add_argument('peer_id', help='Peer ID')
    trust_show.set_defaults(func=cmd_peer_trust_show)

    peer_audit = peer_sub.add_parser('audit',
        help='Show audit log feed for a peer (Ship I)')
    peer_audit.add_argument('peer_id', help='Peer ID (astor:<32-hex>)')
    peer_audit.add_argument('--action', help='Filter by action (exact or LIKE pattern, e.g. peer_recall or peer_%%)')
    peer_audit.add_argument('--since', help='ISO timestamp lower bound (e.g. 2026-09-28T00:00:00Z)')
    peer_audit.add_argument('--until', help='ISO timestamp upper bound')
    peer_audit.add_argument('--limit', type=int, default=50, help='Max rows (default 50, max 200)')
    peer_audit.set_defaults(func=cmd_peer_audit)

    peer_health = peer_sub.add_parser('health',
        help='Show health status for a peer (Ship J)')
    peer_health.add_argument('peer_id', nargs='?', default=None,
                              help='Peer ID (omit with --all)')
    peer_health.add_argument('--all', action='store_true',
                              help='Show health for all known peers')
    peer_health.set_defaults(func=cmd_peer_health)

    peer_quarantine = peer_sub.add_parser('quarantine',
        help='Quarantine a peer (Ship L) -- exclude from fanout, set trust=0')
    peer_quarantine.add_argument('peer_id', nargs='?', default=None,
                                   help='Peer ID to quarantine (omit with --list)')
    peer_quarantine.add_argument('--reason', help='Why this peer is being quarantined')
    peer_quarantine.add_argument('--unquarantine', action='store_true',
                                   help='Restore peer (set kind=friend)')
    peer_quarantine.add_argument('--no-restore', action='store_true',
                                   help='On unquarantine: keep trust at 0 (do not restore original)')
    peer_quarantine.add_argument('--list', action='store_true',
                                   help='List currently quarantined peers')
    peer_quarantine.set_defaults(func=cmd_peer_quarantine)

    peer_blacklist = peer_sub.add_parser('blacklist',
        help='Blacklist a peer (trust=0)')
    peer_blacklist.add_argument('peer_id', help='Peer ID to blacklist')
    peer_blacklist.add_argument('--reason', help='Reason for blacklist')
    peer_blacklist.set_defaults(func=cmd_peer_blacklist)

    peer_export = peer_sub.add_parser('export',
        help='Export social_graph to YAML for backup')
    peer_export.add_argument('--out', help='Output path (default: peer_social_<ts>.yaml in ASTOR_DIR)')
    peer_export.set_defaults(func=cmd_peer_export)

    peer_export_config = peer_sub.add_parser('export-config',
        help='Full peer-config export (Ship M) - v1.1 bundle with topics + quarantine + rate limits')
    peer_export_config.add_argument('--out', help='Output path (default: peer_config_<ts>.yaml in ASTOR_DIR)')
    peer_export_config.set_defaults(func=cmd_peer_export_config)

    peer_import_config = peer_sub.add_parser('import-config',
        help='Full peer-config import (Ship M) - v1.0 or v1.1 bundle')
    peer_import_config.add_argument('path', help='Path to YAML bundle')
    peer_import_config.add_argument('--strategy', choices=['skip', 'overwrite', 'add_only'],
                                       default='skip', help='How to handle existing peers (default: skip)')
    peer_import_config.set_defaults(func=cmd_peer_import_config)

    peer_import = peer_sub.add_parser('import',
        help='Import social_graph from YAML bundle')
    peer_import.add_argument('path', help='Path to YAML bundle')
    peer_import.add_argument('--strategy', choices=['skip', 'overwrite', 'merge'],
        default='merge', help='Conflict strategy (default merge)')
    peer_import.set_defaults(func=cmd_peer_import)

    peer_rekey = peer_sub.add_parser('rekey',
        help='Build a signed REKEY message (announces peer_id change)')
    peer_rekey.add_argument('--old', default='',
        help='Old peer_id (if known). Default: current (bootstrap)')
    peer_rekey.add_argument('--out', help='Output JSON path (default: stdout)')
    peer_rekey.set_defaults(func=cmd_peer_rekey)

    peer_rekey_apply = peer_sub.add_parser('rekey-apply',
        help='Apply a received REKEY message')
    peer_rekey_apply.add_argument('path', help='Path to REKEY JSON')
    peer_rekey_apply.add_argument('--auto', action='store_true',
        help='Auto-apply without manual confirmation (trust>=70 only)')
    peer_rekey_apply.set_defaults(func=cmd_peer_rekey_apply)

    peer_rekey_log = peer_sub.add_parser('rekey-log',
        help='Show REKEY message audit log')
    peer_rekey_log.add_argument('--status', choices=['pending', 'auto_accepted',
        'manual_pending', 'rejected'],
        help='Filter by status')
    peer_rekey_log.set_defaults(func=cmd_peer_rekey_log)

    peer_rekey_accept = peer_sub.add_parser('rekey-accept',
        help='Accept a pending rekey by id (Ship N)')
    peer_rekey_accept.add_argument('rekey_id', help='Rekey id (from `am peer rekey-log`)')
    peer_rekey_accept.set_defaults(func=cmd_peer_rekey_accept)

    peer_rekey_reject = peer_sub.add_parser('rekey-reject',
        help='Reject a pending rekey by id (Ship N)')
    peer_rekey_reject.add_argument('rekey_id', help='Rekey id (from `am peer rekey-log`)')
    peer_rekey_reject.add_argument('--reason', help='Reason for rejection (stored in audit log)')
    peer_rekey_reject.set_defaults(func=cmd_peer_rekey_reject)

    peer_rekey_pending = peer_sub.add_parser('rekey-pending',
        help='List pending rekey requests awaiting confirmation (Ship N)')
    peer_rekey_pending.set_defaults(func=cmd_peer_rekey_pending)

    # v1.14.72 (2026-09-17) — Phase 3: peer_endpoint
    # am peer endpoint set <peer_id> <url>
    # am peer endpoint get <peer_id>
    # am peer endpoint clear <peer_id>
    peer_endpoint = peer_sub.add_parser('endpoint',
        help='Manage peer HTTP endpoint (Phase 3 transport)')
    endpoint_sub = peer_endpoint.add_subparsers(dest='endpoint_command')
    ep_set = endpoint_sub.add_parser('set',
        help='Set the HTTP endpoint URL for a peer')
    ep_set.add_argument('peer_id', help='Peer ID')
    ep_set.add_argument('url', help='Full URL including https://, e.g. '
                    'https://alice.example.com:7803')
    ep_set.set_defaults(func=cmd_peer_endpoint_set)

    ep_get = endpoint_sub.add_parser('get',
        help='Get the endpoint URL for a peer')
    ep_get.add_argument('peer_id', help='Peer ID')
    ep_get.set_defaults(func=cmd_peer_endpoint_get)

    ep_clear = endpoint_sub.add_parser('clear',
        help='Clear the endpoint URL for a peer')
    ep_clear.add_argument('peer_id', help='Peer ID')
    ep_clear.set_defaults(func=cmd_peer_endpoint_clear)

    # v1.14.72 — Phase 3: outbound message send
    # am peer send-rekey <peer_id> [--old=<old_peer_id>]
    # am peer send-topic <peer_id>          # broadcasts my topic_index
    # am peer recv <path.json>              # alias for rekey-apply
    peer_send_rekey = peer_sub.add_parser('send-rekey',
        help='Build + POST signed REKEY msg to a peer (Phase 3 transport)')
    peer_send_rekey.add_argument('peer_id', help='Peer ID (recipient)')
    peer_send_rekey.add_argument('--old', default='',
        help='Old peer_id (default: current = bootstrap case)')
    peer_send_rekey.add_argument('--dry-run', action='store_true',
        help='Build + verify the msg without sending')
    peer_send_rekey.set_defaults(func=cmd_peer_send_rekey)

    peer_send_topic = peer_sub.add_parser('send-topic',
        help='Build + POST my topic_index to a peer (Phase 3 transport)')
    peer_send_topic.add_argument('peer_id', help='Peer ID (recipient)')
    peer_send_topic.add_argument('--dry-run', action='store_true',
        help='Build + verify without sending')
    peer_send_topic.set_defaults(func=cmd_peer_send_topic)

    # v1.14.73 (2026-09-17) — Phase 4 PPS (demand-driven public search)
    # am peer allow-search <peer_id>          # mark friend as allow-search
    # am peer search <query> [--topic=X] [--limit=N]   # dispatch search
    # am peer allow-me <peer_id>             # (on friend side) record me as allowed
    peer_allow_search = peer_sub.add_parser('allow-search',
        help='Mark a friend as allowing my searches (opt-in)')
    peer_allow_search.add_argument('peer_id', help='Peer ID to allow')
    peer_allow_search.add_argument('--off', action='store_true',
                            help='Revoke the opt-in in one step')
    peer_allow_search.set_defaults(func=cmd_peer_allow_search)

    peer_unallow_search = peer_sub.add_parser('unallow-search',
        help='Revoke search permission for a friend')
    peer_unallow_search.add_argument('peer_id', help='Peer ID to revoke')
    peer_unallow_search.set_defaults(func=cmd_peer_unallow_search)

    # v1.17.3: the OUTBOUND mirror of allow-search. allow-search is
    # "that peer may search me"; this is "I may search that peer".
    # v1.17.3: a peer can be reachable at several addresses. The first
    # is the primary; the rest are tried in order if it does not answer.
    peer_endpoints = peer_sub.add_parser('endpoints',
        help='List or replace the addresses for a peer')
    peer_endpoints.add_argument('peer_id', help='Peer ID')
    peer_endpoints.add_argument('urls', nargs='*',
        help='Addresses, most preferred first')
    peer_endpoints.set_defaults(func=cmd_peer_endpoints)

    # v1.17.22: the connection test -- one click instead of four gates.
    peer_test_p = peer_sub.add_parser(
        'test', help='Run a real search against a peer and say where it stopped')
    peer_test_p.add_argument('peer_id')
    peer_test_p.add_argument('--mode', default='direct',
                             choices=['direct', 'relay'])
    peer_test_p.set_defaults(func=cmd_peer_test)

    # v1.17.21: relay mode for a peer.
    peer_cmode = peer_sub.add_parser(
        'connect-mode',
        help='Put a peer in direct or relay mode')
    peer_cmode.add_argument('peer_id')
    peer_cmode.add_argument('mode', choices=['direct', 'relay'])
    peer_cmode.set_defaults(func=cmd_peer_connect_mode)

    peer_rkey = peer_sub.add_parser(
        'relay-key', help="Record a peer's encryption key")
    peer_rkey.add_argument('peer_id')
    peer_rkey.add_argument('public_key',
                           help="The peer's x25519 public key (base64)")
    peer_rkey.set_defaults(func=cmd_peer_relay_key)

    peer_rstat = peer_sub.add_parser(
        'relay-status', help='Show the relay state of every peer')
    peer_rstat.set_defaults(func=cmd_peer_relay_status)

    peer_outbound = peer_sub.add_parser('outbound-search',
        help='Set whether I may search a peer (default: yes)')
    peer_outbound.add_argument('peer_id', help='Peer ID')
    peer_outbound.add_argument('--off', action='store_true',
                               help='Stop searching this peer')
    peer_outbound.set_defaults(func=cmd_peer_outbound_search)

    # v1.17.2: the node-level auto peer-search switch. `am peer fanout`
    # shows it; `--off` turns it off, `--on` turns it on. Default is ON.
    peer_fanout = peer_sub.add_parser('fanout',
        help='Auto peer-search on a local miss (on by default)')
    peer_fanout.add_argument('--on', action='store_true', help='Enable')
    peer_fanout.add_argument('--off', action='store_true', help='Disable')
    peer_fanout.set_defaults(func=cmd_peer_fanout)

    # v1.15.22 Ship E: PPS per-peer rate limit CLI.
    peer_rl = peer_sub.add_parser('rl',
        help='PPS per-peer rate-limit admin: status / reset / rebuild')
    peer_rl_sub = peer_rl.add_subparsers(dest='rl_command')
    rl_status = peer_rl_sub.add_parser('status',
        help='Show summary (all peers with active windows)')
    rl_status.add_argument('peer_id', nargs='?', default=None,
        help='Optional: show only this peer_id')
    rl_status.set_defaults(func=cmd_peer_rl_status)
    rl_reset = peer_rl_sub.add_parser('reset',
        help='Admin escape: clear one peer\'s bucket')
    rl_reset.add_argument('peer_id', help='Peer ID to clear')
    rl_reset.set_defaults(func=cmd_peer_rl_reset)
    rl_rebuild = peer_rl_sub.add_parser('rebuild',
        help='Re-derive buckets from audit (post-restart recovery)')
    rl_rebuild.set_defaults(func=cmd_peer_rl_rebuild)

    peer_search = peer_sub.add_parser('search',
        help='Demand-driven search across friends (read-only, no DB write)')
    peer_search.add_argument('query', help='Search query')
    peer_search.add_argument('--topic', help='Optional topic filter (Ship K)')
    peer_search.add_argument('--topic-min-weight', type=float, default=0.5,
        help='Min weight for --topic filter (default 0.5, range 0..10)')
    peer_search.add_argument('--limit', type=int, default=10,
        help='Max results per peer (default 10, max 20)')
    peer_search.set_defaults(func=cmd_peer_search)

    # v1.14.70 (2026-09-17) — S1 topic-aware routing
    # am peer topic set <topic> <peer_id> [--weight=0.0-1.0]
    # am peer topic list [--peer=X] [--min-weight=N]
    # am peer topic list-peers <topic> [--min-weight=N]
    # am peer topic list-all [--min-weight=N]
    # am peer topic remove <topic> <peer_id>
    # am peer topic bump <topic> <peer_id>  # mark as recently seen
    peer_topic = peer_sub.add_parser('topic',
        help='Manage topic_index for soft routing (S1)')
    topic_sub = peer_topic.add_subparsers(dest='topic_command')
    topic_set = topic_sub.add_parser('set',
        help='Set or update topic weight(s) for a peer. '
             'Single: `am peer topic set poker <peer>`. '
             'Multi: `am peer topic set poker,nlhe <peer> --weights=0.9,0.5`.')
    topic_set.add_argument('topic', help='Topic name, OR comma-separated topics '
                            '(e.g. "poker,nlhe,fortune")')
    topic_set.add_argument('peer_id', help='Peer ID (astor:<32-hex>)')
    topic_set.add_argument('--weight', type=float, default=None,
        help='Single weight 0.0-1.0 (default 1.0). Ignored if --weights given.')
    topic_set.add_argument('--weights', type=str, default=None,
        help='Comma-separated weights matching comma-separated topics '
             '(e.g. "0.9,0.5"). Use when topic has multiple values.')
    topic_set.set_defaults(func=cmd_peer_topic_set)

    topic_list = topic_sub.add_parser('list',
        help='List topics for a peer (or all topics)')
    topic_list.add_argument('--peer', help='Peer ID (omit to list all topics)')
    topic_list.add_argument('--min-weight', type=float,
        help='Filter by minimum weight')
    topic_list.set_defaults(func=cmd_peer_topic_list)

    topic_list_peers = topic_sub.add_parser('list-peers',
        help='List peers that have a given topic')
    topic_list_peers.add_argument('topic', help='Topic name')
    topic_list_peers.add_argument('--min-weight', type=float,
        help='Filter by minimum weight')
    topic_list_peers.set_defaults(func=cmd_peer_topic_list_peers)

    topic_remove = topic_sub.add_parser('remove',
        help='Remove a topic for a peer')
    topic_remove.add_argument('topic', help='Topic name')
    topic_remove.add_argument('peer_id', help='Peer ID')
    topic_remove.set_defaults(func=cmd_peer_topic_remove)

    topic_bump = topic_sub.add_parser('bump',
        help='Bump last_seen_at + fact_count for (topic, peer)')
    topic_bump.add_argument('topic', help='Topic name')
    topic_bump.add_argument('peer_id', help='Peer ID')
    topic_bump.set_defaults(func=cmd_peer_topic_bump)

    # am platform ... (bot-binding.db CRUD)
    plat_p = subparsers.add_parser('platform', help='Manage bot-binding.db (platforms + bindings + users)')
    plat_sub = plat_p.add_subparsers(dest='platform_command')
    plat_list = plat_sub.add_parser('list', help='List platforms')
    plat_list.set_defaults(func=cmd_platform_list)
    plat_list_users = plat_sub.add_parser('list-users', help='List user_meta rows')
    plat_list_users.set_defaults(func=cmd_platform_list_users)
    plat_list_b = plat_sub.add_parser('list-bindings', help='List bindings (active only)')
    plat_list_b.add_argument('--all', action='store_true', help='Include revoked bindings')
    plat_list_b.set_defaults(func=cmd_platform_list_bindings)
    plat_resolve = plat_sub.add_parser('resolve', help='Resolve a chat_id -> user_id')
    plat_resolve.add_argument('platform_id', help='e.g. weixin:<your_bot_id>@im.bot or telegram:bot1')
    plat_resolve.add_argument('chat_id', help='The chat/channel/wxid to resolve')
    plat_resolve.set_defaults(func=cmd_platform_resolve)
    plat_token_get = plat_sub.add_parser('token-get', help='Print platform token (audit row written)')
    plat_token_get.add_argument('platform_id')
    plat_token_get.set_defaults(func=cmd_platform_token_get)
    plat_token_set = plat_sub.add_parser('token-set', help='Update token for an existing platform row')
    plat_token_set.add_argument('platform_id')
    plat_token_set.add_argument('token', help='New token value')
    plat_token_set.set_defaults(func=cmd_platform_token_set)
    plat_bind = plat_sub.add_parser('bind', help='Create binding (chat_id -> user_id)')
    plat_bind.add_argument('platform_id')
    plat_bind.add_argument('chat_id')
    plat_bind.add_argument('user_id')
    plat_bind.add_argument('--allow-from', default=None, help='security allow_from (default=chat_id)')
    plat_bind.add_argument('--scope', default='single')
    plat_bind.set_defaults(func=cmd_platform_bind)
    plat_unbind = plat_sub.add_parser('unbind', help='Revoke a binding by binding_id or chat_id')
    plat_unbind.add_argument('platform_id')
    plat_unbind.add_argument('chat_id')
    plat_unbind.set_defaults(func=cmd_platform_unbind)
    plat_user = plat_sub.add_parser('add-user', help='Add user_meta row (and 9-db layout)')
    plat_user.add_argument('user_id')
    plat_user.add_argument('short_alias')
    plat_user.add_argument('--real-name', default=None)
    plat_user.add_argument('--role', default='user', choices=['user', 'admin'])
    plat_user.add_argument('--plan', default='free', choices=['admin', 'free', 'vip', 'power'])
    plat_user.set_defaults(func=cmd_platform_add_user)
    plat_setplan = plat_sub.add_parser('set-plan', help='Update a user\'s subscription_plan (admin only)')
    plat_setplan.add_argument('user_id', help='Target user_id (must exist)')
    plat_setplan.add_argument('plan', choices=['admin', 'free', 'vip', 'power'],
                              help='New plan: free | vip | power')
    plat_setplan.add_argument('--reason', default=None, help='Why this plan change (logged)')
    plat_setplan.set_defaults(func=cmd_platform_set_plan)
    plat_verify = plat_sub.add_parser('verify', help='Verify all 6 invariants on bot-binding.db')
    plat_verify.set_defaults(func=cmd_platform_verify)

    args = parser.parse_args(argv)


    if args.version or args.command == 'version':
        return cmd_version(args)
    if args.command is None:
        parser.print_help()
        return 0

    # v1.10.9 (2026-08-26): initialize ACL before dispatching. CLI runs as
    # admin by default (highest privilege, since most commands are
    # operational like cascade stats/replay). Individual commands can
    # override this with `astor_init_acl` if they need a different role.
    # v1.13.1 (2026-09-14, Ship E fix): admin actor cannot read private_
    # (strict privacy model). Impersonate as 'user:admin' with role='user'
    # and plan='power' so private_<admin> access works. admin-only ops
    # (cascade stats, bot admin) still work because each per-tier check
    # verifies role on its own.
    from .._internal.acl import astor_init_acl as _ia_cli
    try:
        _ia_cli(actor='user:admin', role='user', tier='private',
                user_id='admin', subscription_plan='power')
    except Exception:
        pass  # if ACL already init'd (e.g. via server boot), skip

    return args.func(args)


def cmd_scrub_public(args) -> int:
    """Make the shared tier portable: replace machine-local identifiers.

    The public tier is what peers read. A method fact belongs there --
    how to fetch a page, which port a service listens on -- but a path
    that only exists on this host is private data in a shared place, and
    a peer searching the tier learns it.

    This rewrites the facts that are already there. New public writes
    are scrubbed at the door, so this is a one-time cleanup.

    EVERY text column is scrubbed, not just the content: a path turns
    up in the context, in the keywords, in the entities and in the
    metadata, and a peer reads the whole row.

    Facts that change get their content hash, their stable id and their
    embedding recomputed -- a fact whose text changed but whose vector
    did not is a fact that can no longer be found by what it says.

    Dry-run by default. --apply writes.
    """
    import hashlib

    from .._internal.acl import astor_init_acl
    from ..nest.public_scrub import scrub_values

    try:
        astor_init_acl(actor='admin:admin', role='admin', tier='public')
    except Exception:
        pass

    from ..bus.store import astor_bus, _node_user_names
    from ..nest.vector_store import astor_nest

    bus = astor_bus(tier='public')
    nest = astor_nest(tier='public')
    # The node's own user ids. A handle named in prose (no path in the
    # text) is private data in the shared tier, and the path rule alone
    # never learns it.
    user_names = _node_user_names()

    # Columns that are not free text: an id, a hash, a timestamp.
    skip = {'id', 'stable_id', 'created_at', 'promoted_at', 'valid_until',
            'expires_at', 'tombstoned_at', 'invalidated_at', 'event_id',
            'candidate_id', 'namespace', 'user_id', 'scope_type', 'kind',
            'memory_class', 'provenance_kind', 'provenance_agent',
            'event_date', 'event_date_precision'}
    text_cols = [r[1] for r in bus.conn.execute(
        "PRAGMA table_info(memory_canonical)")
        if (r[2] or '').upper() in ('TEXT', '') and r[1] not in skip]

    rows = bus.conn.execute(
        "SELECT id, content, scope_type, %s FROM memory_canonical "
        "WHERE tombstoned = 0" % ", ".join(text_cols)).fetchall()

    changed = []
    for row in rows:
        fid = row[0]
        vals = {col: row[3 + idx] for idx, col in enumerate(text_cols)}
        new_vals, ch = scrub_values(vals, user_names)
        if not ch:
            continue
        new_vals = {k: v for k, v in new_vals.items() if vals.get(k) != v}
        changed.append((fid, new_vals, len(ch)))

    print(f'[scrub-public] {len(changed)} of {len(rows)} public facts carry '
          f'machine-local identifiers')
    for fid, vals, n in changed[:20]:
        print(f'  id={fid} columns={sorted(vals)} ({n} identifiers)')
    if len(changed) > 20:
        print(f'  ... and {len(changed) - 20} more')
    if not changed:
        return 0
    if not args.apply:
        print('(Dry-run. Pass --apply to rewrite.)')
        return 0

    written = 0
    for fid, vals, _n in changed:
        sets = ", ".join("%s = ?" % c for c in vals)
        args_row = list(vals.values())
        try:
            new_content = vals.get('content')
            if new_content is None:
                row = bus.conn.execute(
                    "SELECT content, scope_type FROM memory_canonical WHERE id = ?",
                    (fid,)).fetchone()
                new_content = row[0] if row else ''
                scope = row[1] if row else 'long_term'
            else:
                scope = bus.conn.execute(
                    "SELECT scope_type FROM memory_canonical WHERE id = ?",
                    (fid,)).fetchone()[0] or 'long_term'
            new_hash = hashlib.sha256(
                new_content.encode('utf-8', errors='ignore')).hexdigest()[:16]
            bus.conn.execute(
                "UPDATE memory_canonical SET %s, stable_id = ? WHERE id = ?" % sets,
                args_row + [f'public:_:{scope}:{new_hash}', fid])
            bus.conn.commit()
        except Exception as e:
            print(f'  id={fid} update failed: {e}')
            continue
        try:
            nest.store(fid, new_content)
        except Exception as e:
            print(f'  id={fid} re-embed failed: {e}')
        written += 1
    print(f'[scrub-public] rewrote {written} facts')
    return 0


# --- v1.17.19: the pending-candidate queue --------------------------
#
# A fact that the store refused (a personal fact aimed at the public
# tier) leaves a candidate row behind: it was inserted, then the
# promotion was rejected. Until now nobody could see those rows, so a
# fact that looked written and was not simply vanished.
#
# The queue already existed -- memory_candidates.review_state defaults
# to 'pending' and only promote_candidate moves it -- so this is a read
# side, not a new subsystem.

def _pending_buses(args):
    """The buses a pending candidate can sit in: the shared public tier
    and the caller's own private tier."""
    from ..bus.store import astor_bus
    out = []
    want = (getattr(args, 'tier', 'all') or 'all').lower()
    if want in ('all', 'public'):
        try:
            out.append(('public', astor_bus(tier='public', user_id=None)))
        except Exception as _e:
            print(f'[WARN] public tier unavailable: {_e}', file=sys.stderr)
    if want in ('all', 'private'):
        u = getattr(args, 'user', None) or 'admin'
        try:
            from .._internal.acl import open_own_private
            out.append(('private', open_own_private(u)))
        except Exception as _e:
            print(f'[WARN] private tier unavailable: {_e}', file=sys.stderr)
    return out


def cmd_pending(args) -> int:
    """List the candidates that were written but never promoted."""
    limit = int(getattr(args, 'limit', 20) or 20)
    rows = []
    for label, bus in _pending_buses(args):
        try:
            for r in bus.conn.execute(
                "SELECT id, kind, content, confidence, importance, "
                "created_at, rejected_reason FROM memory_candidates "
                "WHERE review_state = 'pending' "
                "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall():
                # the bus connection hands back plain tuples
                rows.append((label, {
                    'id': r[0], 'kind': r[1], 'content': r[2],
                    'confidence': r[3], 'importance': r[4],
                    'created_at': r[5], 'rejected_reason': r[6]}))
        except Exception as _e:
            print(f'[WARN] {label}: {_e}', file=sys.stderr)
    if not rows:
        print('[OK] no pending candidates')
        return 0
    print(f'[astor] {len(rows)} pending candidate(s):')
    for label, r in rows:
        reason = r['rejected_reason'] or ''
        print(f"  #{r['id']} [{label}] {r['kind']} conf={r['confidence']} "
              f"{str(r['created_at'])[:10]}")
        print(f"      {str(r['content'])[:160]}")
        if reason:
            print(f"      why: {reason[:200]}")
    print()
    print('  promote one:  am confirm <id> --force')
    print('  drop one:     am reject <id> --reason "..."')
    return 0


def cmd_retired(args) -> int:
    """List the facts that were retired because they did not work.

    A retired fact stays in the store: it is still recallable, it is
    marked [INACTIVE], and it ages out on its own. What it loses is
    being served as current truth. This is where the operator sees
    which facts those are and why each one was retired.
    """
    limit = int(getattr(args, 'limit', 20) or 20)
    rows = []
    for label, bus in _pending_buses(args):
        try:
            for r in bus.conn.execute(
                    "SELECT id, content, kind, status, scope_type, expires_at, "
                    "created_at FROM memory_canonical "
                    "WHERE status = 'inactive' AND tombstoned = 0 "
                    "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall():
                rows.append((label, {
                    'id': r[0], 'content': r[1], 'kind': r[2], 'status': r[3],
                    'scope_type': r[4], 'expires_at': r[5], 'created_at': r[6],
                    'reason': _retire_reason(bus, r[0])}))
        except Exception as _e:
            print(f'[WARN] {label}: {_e}', file=sys.stderr)
    if not rows:
        print('[OK] no retired facts')
        return 0
    print(f'[astor] {len(rows)} retired fact(s):')
    for label, r in rows:
        until = str(r['expires_at'] or '')[:10] or '-'
        print(f"  #{r['id']} [{label}] {r['kind']} scope={r['scope_type']} "
              f"until {until}")
        print(f"      {str(r['content'])[:160]}")
        if r['reason']:
            print(f"      why: {r['reason'][:200]}")
    print()
    print('  restore one:  am reactivate <id>')
    return 0


def _retire_reason(bus, fact_id) -> str:
    """The reason a fact was retired, from the audit trail.

    The reason is written next to the fact, in the same database, so
    the fact and its reason are read together.
    """
    try:
        row = bus.conn.execute(
            "SELECT reason FROM audit_log WHERE event = 'set_status' "
            "AND target_id = ? ORDER BY id DESC LIMIT 1",
            (str(fact_id),)).fetchone()
        return (row[0] or '') if row else ''
    except Exception:
        return ''


def cmd_reactivate(args) -> int:
    """Restore a retired fact: it becomes current truth again."""
    fid = int(getattr(args, 'fact_id', 0) or 0)
    if not fid:
        print('[ERR] a fact id is required', file=sys.stderr)
        return 1
    import os as _os
    import urllib.request as _ur
    endpoint = _os.environ.get('ASTOR_ENDPOINT', 'http://127.0.0.1:7803')
    body = json.dumps({
        'status': 'active',
        'reason': str(getattr(args, 'reason', '') or 'restored by the operator'),
    }).encode()
    req = _ur.Request(f'{endpoint}/v1/fact/{fid}/set_status', data=body,
                       headers={'Content-Type': 'application/json'})
    try:
        with _ur.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except Exception as exc:
        print(f'[ERR] could not reach the astor server: {exc}',
              file=sys.stderr)
        print(f'       is it running? {endpoint}', file=sys.stderr)
        return 1
    if not data.get('ok'):
        print(f'[ERR] {data.get("error", "could not restore")}: '
              f'{data.get("detail", "")}', file=sys.stderr)
        return 1
    print(f'[OK] fact #{fid} is active again')
    print(f"     restored in: {', '.join(data.get('updated_tiers') or [])}")
    return 0


def cmd_confirm(args) -> int:
    """Promote a pending candidate that the store refused."""
    from ..bus.store import astor_bus
    try:
        cid = int(str(args.candidate_id).strip())
    except Exception:
        print(f'[ERR] candidate id must be an integer: {args.candidate_id!r}',
              file=sys.stderr)
        return 2
    target = None
    for label, bus in _pending_buses(args):
        row = bus.conn.execute(
            "SELECT id, event_id, namespace, content, kind, confidence, "
            "importance, tags, metadata, scene FROM memory_candidates "
            "WHERE id = ? AND review_state = 'pending'", (cid,)).fetchone()
        if row:
            target = (label, bus, {
                'id': row[0], 'event_id': row[1], 'namespace': row[2],
                'content': row[3], 'kind': row[4], 'confidence': row[5],
                'importance': row[6], 'tags': row[7], 'metadata': row[8],
                'scene': row[9]})
            break
    if target is None:
        print(f'[ERR] no pending candidate with id {cid}', file=sys.stderr)
        return 1
    label, bus, row = target
    if not getattr(args, 'force', False):
        print('[ERR] confirming needs --force: it publishes the fact as '
              'commons. Read it first:', file=sys.stderr)
        print(f"       #{cid} {str(row['content'])[:160]}", file=sys.stderr)
        return 2
    tier = 'public' if label == 'public' else 'private'
    uid = getattr(args, 'user', None) or 'admin'
    # The public tier holds lessons, methods, workflows, models and
    # patterns -- a raw 'fact' does not belong there, however the
    # operator feels about it. The candidate keeps the kind it was
    # created with, so promoting into public means naming the kind it
    # is published as.
    kind = getattr(args, 'kind', None) or row['kind']
    if tier == 'public':
        from ..nest.visibility_classifier import AUTO_COMMONS_KINDS
        if kind not in AUTO_COMMONS_KINDS:
            print(f'[ERR] the public tier only holds '
                  f'{sorted(AUTO_COMMONS_KINDS)}; this candidate is a '
                  f'"{kind}". Name the kind it is published as: '
                  f'--kind lesson', file=sys.stderr)
            return 2
        # v1.17.33: the kind whitelist says the candidate is a method or a
        # lesson. It says nothing about whether the content is private.
        # `promote_candidate(force=True)` skips the store's own check --
        # "tier='public' requires visibility='commons'" -- so without
        # this, a candidate the classifier called personal could be
        # published by the operator and no layer would stop it.
        #
        # There is no override on purpose. The operator's way out is to
        # rewrite the content until the classifier agrees it is shareable:
        # the reason it was called personal is a marker word in the text,
        # and a marker word in a shared note is a mistake either way.
        from ..nest.visibility_classifier import classify_visibility
        _content = str(row['content'])
        # confidence=1.0: the operator asked for this to be published, and
        # the whole point of this check is "does it read as private" --
        # the kind-driven auto route is not what is being asked here.
        # v1.17.64: an unmeasured confidence is not confidence.
        _dec = classify_visibility(text=_content, kind=kind, hint=None,
                                   admin_allow_commons=True, confidence=1.0)
        if _dec.get('visibility') != 'commons':
            # The content reads as private. With --llm, ask for the method
            # to be abstracted out of it and publish the abstraction --
            # never the original. The proposal is judged by the same
            # rules, so this cannot launder private text: it can only
            # publish something that reads as a method.
            _abstracted = None
            if getattr(args, 'llm', False):
                from ..nest.llm_judge import abstract_to_shareable
                _abs = abstract_to_shareable(_content)
                if _abs.get('shareable'):
                    _abstracted = _abs['text']
                    # Belt and braces. The LLM module already judges its
                    # own proposal, but this is the last line before the
                    # text reaches a tier every peer can read, so the
                    # rules get the final word here regardless of what
                    # the module said.
                    _recheck = classify_visibility(
                        text=_abstracted, kind=kind, hint=None,
                        admin_allow_commons=True, confidence=1.0)
                    if _recheck.get('visibility') != 'commons':
                        _abstracted = None
            if not _abstracted:
                _sig = _dec.get('signals') or {}
                _why = ', '.join(k for k, v in _sig.items() if v) or _dec.get('reason', '')
                print(f'[ERR] this content reads as private ({_why}); '
                      f'publishing it would put it in a tier every peer can '
                      f'read.', file=sys.stderr)
                print('       Rewrite it without the personal markers and '
                      'confirm again, or keep it in the private tier.',
                      file=sys.stderr)
                if getattr(args, 'llm', False):
                    print('       (--llm was asked for; the LLM did not '
                          'produce an abstraction the rules accept.)',
                          file=sys.stderr)
                return 2
            bus.conn.execute(
                "UPDATE memory_candidates SET content = ? WHERE id = ?",
                (_abstracted, cid))
            bus.conn.commit()
            print(f'[OK] published the abstraction, not the original:\n'
                  f'       {_abstracted[:160]}')
        bus.conn.execute(
            "UPDATE memory_candidates SET kind = ? WHERE id = ?",
            (kind, cid))
        bus.conn.commit()
    try:
        canon_id = bus.promote_candidate(
            candidate_id=cid, promoted_by='operator', user_id=uid,
            tier=tier, scope_type='long_term',
            visibility='commons' if tier == 'public' else 'personal',
            verdict='settled', force=True)
    except Exception as _e:
        print(f'[ERR] promote failed: {_e}', file=sys.stderr)
        return 1
    print(f'[OK] candidate #{cid} promoted to fact #{canon_id} ({tier})')
    return 0


def cmd_agent(args) -> int:
    """Which LLM provider each connecting agent wants astor to use.

    `am agent --list`
    `am agent hermes --provider minimax --model MiniMax-M3.1-Flash-Preview`
    `am agent --remove hermes`

    The table lives in astor's own runtime directory (agents.json), not
    in any agent's config tree -- astor must not reach into another
    program's installation to find out what model it runs on. The agent
    names itself with an X-Astor-Agent header; astor then asks that
    provider first, using its own key for it.
    """
    from ..nest.llm_judge import (KNOWN_PROVIDERS, load_agent_table,
                                   save_agent_table, _agents_path)
    table = load_agent_table()
    if getattr(args, 'remove', None):
        name = str(args.remove).strip().lower()
        if name in table:
            del table[name]
            save_agent_table(table)
            print(f'[OK] removed {name}')
            return 0
        print(f'[ERR] no agent named {name}', file=sys.stderr)
        return 1
    name = str(getattr(args, 'name', None) or '').strip().lower()
    prov = str(getattr(args, 'provider', None) or '').strip().lower()
    model = str(getattr(args, 'model', None) or '').strip()
    if not name:
        print('agents known to astor:')
        if not table:
            print('  (none yet -- `am agent hermes --provider minimax`)')
        for k in sorted(table):
            print(f"  {k:16} {table[k]['provider']:10} {table[k]['model']}")
        print(f'\ntable: {_agents_path()}')
        print(f'providers astor accepts: {", ".join(KNOWN_PROVIDERS)}')
        return 0
    if not prov:
        print(f'[ERR] --provider is required to set {name}', file=sys.stderr)
        return 2
    if prov not in KNOWN_PROVIDERS:
        print(f'[ERR] unknown provider {prov!r}; astor accepts '
              f'{", ".join(KNOWN_PROVIDERS)}', file=sys.stderr)
        return 2
    table[name] = {'provider': prov, 'model': model}
    if not save_agent_table(table):
        print('[ERR] could not write the table', file=sys.stderr)
        return 1
    print(f'[OK] {name} -> {prov} {model}')
    return 0


def cmd_reject(args) -> int:
    """Drop a pending candidate."""
    try:
        cid = int(str(args.candidate_id).strip())
    except Exception:
        print(f'[ERR] candidate id must be an integer: {args.candidate_id!r}',
              file=sys.stderr)
        return 2
    reason = getattr(args, 'reason', '') or 'rejected by operator'
    done = 0
    for label, bus in _pending_buses(args):
        try:
            cur = bus.conn.execute(
                "UPDATE memory_candidates SET review_state = 'rejected', "
                "rejected_reason = ? WHERE id = ? AND review_state = 'pending'",
                (reason, cid))
            if cur.rowcount:
                bus.conn.commit()
                done += cur.rowcount
                print(f'[OK] candidate #{cid} rejected ({label}): {reason}')
        except Exception as _e:
            print(f'[WARN] {label}: {_e}', file=sys.stderr)
    if not done:
        print(f'[ERR] no pending candidate with id {cid}', file=sys.stderr)
        return 1
    return 0


# --- v1.17.20: the relay ---------------------------------------------
#
# The relay is a separate service (it can run on a machine of its own);
# these commands are the node's side of it, plus a way to run the
# service locally for testing.

def cmd_relay_serve(args) -> int:
    """Run the relay service."""
    from ..relay_server import create_relay_app
    host = getattr(args, 'host', None) or '127.0.0.1'
    port = int(getattr(args, 'port', None) or 7900)
    state_dir = getattr(args, 'state_dir', None)
    threads = int(getattr(args, 'threads', None) or 16)
    print(f'[astor] relay on http://{host}:{port} '
          f'(state: {state_dir or "default"})')
    print('[astor] the relay holds ciphertext only and has no way to '
          'call a third party')
    app = create_relay_app(state_dir=state_dir)
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=threads)
    except ImportError:
        app.run(host=host, port=port, threaded=True)
    return 0


def cmd_relay_register(args) -> int:
    """Register this node with a relay."""
    from .._internal.relay_client import register, RelayClientError
    try:
        out = register(args.url, ttl_seconds=int(getattr(args, 'ttl', 3600)))
    except RelayClientError as _e:
        print(f'[ERR] {_e}', file=sys.stderr)
        return 1
    # remember it, so `am relay poll` and the timer that runs it do not
    # need the address on the command line every time
    from .._internal.relay_client import write_relay_entry
    write_relay_entry(args.url, out.get('key_id'), out.get('token'),
                      primary=not getattr(args, 'add', False))
    print(f'[OK] registered with {args.url} '
          f'(key_id {out.get("key_id")}, expires {out.get("expires_at")})')
    return 0


def cmd_relay_list(args) -> int:
    """The relays this node uses, in the order they are tried."""
    from .._internal.relay_client import read_relay_entries
    entries = read_relay_entries()
    if not entries:
        print('  no relay configured for this node')
        return 1
    for i, e in enumerate(entries):
        print(f"  {i + 1}. {e['base_url']}  key_id={e.get('key_id', '')}")
    return 0


def cmd_relay_add(args) -> int:
    """Add another relay this node can use.

    The node tries its relays in order, so a second one is what keeps
    the node reachable when the first goes down or is blocked.
    """
    from .._internal.relay_client import register, write_relay_entry
    from .._internal.relay_client import RelayClientError
    try:
        out = register(args.url)
    except RelayClientError as exc:
        print(f'[ERR] {exc}', file=sys.stderr)
        return 1
    write_relay_entry(args.url, out.get('key_id'), out.get('token'),
                      primary=False)
    print(f'[OK] {args.url} added (key_id {out.get("key_id")})')
    return 0


def cmd_relay_ban(args) -> int:
    """Ban a node from the relay: by key id, or by the address it comes from."""
    from ..relay_server import create_relay_app
    app = create_relay_app(state_dir=getattr(args, 'state_dir', None) or None)
    bans = app.astor_bans
    if args.action == 'list':
        rows = bans.list()
        if not rows:
            print('  no bans')
            return 0
        for r in rows:
            print(f"  {r['who']} ({r['kind']}) {r['reason']}")
        return 0
    if args.action == 'unban':
        if bans.remove(args.who):
            print(f'[OK] unbanned {args.who}')
            return 0
        print(f'[ERR] {args.who} is not banned', file=sys.stderr)
        return 1
    kind = 'address' if args.who.replace('.', '').isdigit() else 'key_id'
    bans.add(args.who, kind=kind, reason=getattr(args, 'reason', '') or '')
    print(f'[OK] banned {args.who} ({kind})')
    return 0


def cmd_relay_poll(args) -> int:
    """Take what the relay has for us and answer what needs answering.

    This is the receiving half. A node that wants to be reachable
    through a relay runs this on a timer: the search requests that
    arrive sealed are opened, checked against the same rules a direct
    request goes through, and answered.
    """
    from .._internal.relay_node import poll_and_dispatch
    from .._internal.relay_client import read_config
    cfg = read_config()
    url = (getattr(args, 'url', None) or cfg.get('base_url') or '').strip()
    if not url:
        # a node that does not use a relay has nothing to poll -- that is
        # a configuration state, not a failure
        print('[astor] no relay configured for this node; nothing to poll')
        return 0
    # The relay forgets a registration when it expires -- and it
    # forgets everything when it restarts, because the routing table
    # is memory only. A node that did not notice would go quiet
    # without saying anything. So ask whether we are still there, and
    # register again if not. One request covers both cases.
    try:
        from .._internal.relay_client import lookup, register, write_config
        from .._internal.relay_crypto import key_id_for
        from .._internal.peer_identity import get_identity
        _ident = get_identity()
        _my_key = key_id_for(_ident['public_key']) if _ident else ''
        _here = lookup(url, _my_key) if _my_key else {'found': False}
        if not _here.get('found'):
            _out = register(url)
            write_config(url, key_id=_out.get('key_id'),
                         token=_out.get('token'),
                         expires_at=_out.get('expires_at'))
            print(f"[astor] relay registration renewed (key_id "
                  f"{_out.get('key_id')})")
    except Exception as _e:
        print(f'[ERR] could not renew the relay registration: {_e}',
              file=sys.stderr)
        return 1
    try:
        summary = poll_and_dispatch(url, wait=int(getattr(args, 'wait', 0) or 0))
    except Exception as exc:
        print(f'[ERR] {exc}', file=sys.stderr)
        return 1
    if summary.get('error'):
        print(f"[ERR] {summary.get('error')}: {summary.get('detail', '')}",
              file=sys.stderr)
        return 1
    print(f"[astor] relay: {summary['received']} received, "
          f"{summary['answered']} answered, "
          f"{summary['friend_requests']} friend requests, "
          f"{summary['acked']} acked")
    for d in summary.get('dropped') or []:
        print(f"  dropped {d.get('msg_id', '')}: {d.get('why')} "
              f"{d.get('detail', '')}")
    return 0


def cmd_relay_lookup(args) -> int:
    """Is a peer on the relay right now?"""
    from .._internal.relay_client import lookup, read_config
    url = (getattr(args, 'url', None) or read_config().get('base_url') or '').strip()
    if not url:
        print('[astor] no relay configured for this node')
        return 1
    out = lookup(url, args.key_id)
    if not out.get('found'):
        print(f'  {args.key_id}: not on this relay')
        return 1
    print(f"  {args.key_id}: online={out.get('online')} "
          f"peer_id={out.get('peer_id')} expires={out.get('expires_at')}")
    return 0


def _scan_for_secrets(text: str) -> set:
    """Names of the secret/PII patterns the broad scan found in `text`.

    The classifier's has_pii() knows names, places and emotions; the
    broad scan (memory_defense) knows bearer tokens, PEM keys and api
    keys. A fact that is about to be promoted into the shared tier has
    to pass both -- the shared tier is readable by every peer.
    """
    try:
        from ..nest.memory_defense import scan_policy as _md_scan
        _text, _matches = _md_scan(text, policy='block')
    except Exception:
        # If the scanner cannot run, do not publish.
        return {'scanner_unavailable'}
    return {m.name for m in _matches
            if m.severity in ('block', 'redact')}


def cmd_mine_public(args) -> int:
    """Move what the private tier learned into the shared tier.

    The private tier is where the work happens, and it is where the
    methods, patterns, models and workflows accumulate. The public tier
    is what peers read. Between them there is a bridge, and this is
    the bridge: it looks for private facts that are true on every
    machine, cleans them of everything that is true on this one, and
    promotes them to the shared tier.

    A fact qualifies when its kind is one of the reusable kinds, when
    it carries no personal content, and when enough of it survives the
    cleaning to be worth sharing. A fact already promoted is skipped,
    so this is safe to run again.

    Dry-run by default. --apply writes.
    """
    import json as _json
    from datetime import datetime as _dt, timezone as _tz

    import os
    import sqlite3 as _sq

    from .._internal.acl import astor_init_acl
    from .._internal.acl_layout import list_user_ids
    from ..nest.distiller import clear_tool_results as _clear_tools
    from ..nest.distiller import distill as _distill
    from ..nest.public_scrub import scrub_local_identifiers
    from ..nest.visibility_classifier import (
        AUTO_COMMONS_KINDS, has_emotion, has_first_person, has_geographic,
        has_pii,
    )

    from .._internal.bot_binding import distill_mining_allowed as _distill_mining_allowed
    from ..bus.store import astor_bus

    limit = int(getattr(args, 'limit', 0) or 0)
    min_len = int(getattr(args, 'min_length', 40) or 40)

    # Whose facts may be mined. The operator's own tier is theirs to
    # share -- running the command is the consent. Another user's tier
    # is theirs, and they have to have said yes: distill_opt_in is the
    # flag that says yes, and allow_commons_write says no.
    _astor_dir = get_default_astor_dir()
    _own = os.environ.get('ASTOR_USER_ID') or 'admin'
    _allow_commons = {}
    try:
        # bot_binding owns the schema, and its connect() migrates it, so
        # the two consent columns exist on a database from any version.
        # Reading them with raw SQL raised "no such column" on a v1.16.x
        # database and the command quietly fell back to its own tier --
        # the switch was not honoured and nobody was told.
        from .._internal import bot_binding as _bb
        for _r in _bb.list_users(active_only=False):
            _allow_commons[_r['user_id']] = int(
                _r.get('allow_commons_write') or 0)
    except Exception as _e:
        print(f'  user_meta unavailable ({_e}); mining own tier only')

    # v1.17.5: the operator's own tier is mined unless the operator has
    # switched it off in the dashboard. Running the command is the
    # consent; the switch is how that consent is withdrawn, and a
    # switch that cannot switch off is not a switch.
    #
    # A user who is not in user_meta at all has no row to read, so the
    # operator's own row falls back to "on" -- which is the historical
    # behaviour and the safe one, since the operator is running the
    # command in the first place.
    scopes = []
    # v1.17.8: the switch turns the AUTOMATIC runs off. It does not
    # forbid the MANUAL run -- the operator said "turn off automatic
    # and it becomes manual", and the person typing the command is
    # the consent. So the operator's own tier is always minable by
    # hand; what the switch governs is the weekly job and the
    # distill_auto endpoint.
    if _distill_mining_allowed(_own, own=True):
        scopes.append(('private', _own))
    else:
        print(f'  mining disabled for {_own} (distill_opt_in=0)')
    for _u in list_user_ids():
        if _u == _own:
            continue
        # Another user's tier needs their own consent: distill_opt_in=1
        # AND allow_commons_write. A user who has never been asked
        # defaults to not consenting.
        if _allow_commons.get(_u, 0) != 0 and _distill_mining_allowed(_u):
            scopes.append(('private', _u))
    print(f'[mine-public] scopes: {[u for _t, u in scopes]}')

    candidates = []
    for tier, user_id in scopes:
        try:
            # Reading a private tier is the owner's business. Act as
            # them for the read; the write to the shared tier happens
            # as the operator.
            astor_init_acl(actor='user:%s' % user_id, role='user',
                           tier='private', user_id=user_id,
                           subscription_plan='power')
            bus = astor_bus(tier=tier, user_id=user_id)
        except Exception as e:
            print(f'  scope {tier}/{user_id}: {e}')
            continue
        rows = bus.conn.execute(
            "SELECT id, kind, content, namespace, importance "
            "FROM memory_canonical WHERE tombstoned = 0").fetchall()
        for fid, kind, content, namespace, imp in rows:
            if kind not in AUTO_COMMONS_KINDS:
                continue
            c = content or ''
            if len(c) < min_len:
                continue
            if (has_pii(c) or has_first_person(c) or has_emotion(c)
                    or has_geographic(c)):
                continue
            candidates.append((tier, user_id, fid, kind, namespace, c))

    # A fact that was already promoted is not promoted again. The write
    # to the shared tier happens as the operator, not as the owner of
    # the fact it came from.
    try:
        astor_init_acl(actor='admin:admin', role='admin', tier='public')
    except Exception:
        pass
    pub = astor_bus(tier='public', user_id=None)
    already = set()
    for (meta,) in pub.conn.execute(
            "SELECT metadata FROM memory_canonical WHERE tombstoned = 0 "
            "AND metadata LIKE '%distilled_from%'"):
        # A row whose metadata is not valid JSON would make json_extract
        # fail the whole query, and one bad row is enough to take the
        # scan down.
        try:
            v = json.loads(meta or '{}').get('distilled_from')
            if v is not None:
                already.add(int(v))
        except Exception:
            continue
    candidates = [c for c in candidates if c[2] not in already]

    print(f'[mine-public] {len(candidates)} candidate facts in the private '
          f'tier ({len(already)} already promoted)')

    promoted = []
    for tier, user_id, fid, kind, namespace, content in candidates:
        from ..bus.store import _node_user_names
        scrubbed, _ident_changes = scrub_local_identifiers(
            content, _node_user_names())
        cleared, _blocks = _clear_tools(scrubbed, keep_recent_n=3)
        cleaned, removed, report = _distill(cleared)
        if not cleaned or len(cleaned) < min_len // 2:
            continue

        # v1.17.64: has_pii() is the classifier's PII check -- names,
        # places, emotions. It does not know about bearer tokens, PEM
        # private keys or api keys: the broad secret scan does. Mining a
        # private fact into the shared tier used only the first one, so a
        # private note holding a token was published with the token in
        # it. Same door as `am write --tier public`.
        _secret_names = _scan_for_secrets(cleaned)
        if _secret_names:
            print(f'[mine-public] skipped id={fid}: '
                  f'{len(_secret_names)} secret/PII match(es) including '
                  f'{sorted(_secret_names)}', file=sys.stderr)
            continue

        if (has_pii(cleaned) or has_first_person(cleaned)
                or has_emotion(cleaned) or has_geographic(cleaned)):
            continue
        promoted.append((tier, user_id, fid, kind, namespace, cleaned,
                         removed, report))
        if limit and len(promoted) >= limit:
            break

    print(f'[mine-public] {len(promoted)} of them survive cleaning')
    for tier, user_id, fid, kind, namespace, cleaned, removed, report in promoted[:10]:
        print(f'  {tier}/{user_id} id={fid} {kind} -> {cleaned[:90]}')
    if len(promoted) > 10:
        print(f'  ... and {len(promoted) - 10} more')
    if not promoted:
        return 0
    if not args.apply:
        print('(Dry-run. Pass --apply to promote.)')
        return 0

    written = 0
    for tier, user_id, fid, kind, namespace, cleaned, removed, report in promoted:
        try:
            event_id = pub.append_event(
                namespace=namespace or 'distillation',
                agent_id='am.mine-public',
                source='am.mine-public',
                action='write',
                content=cleaned,
            )
            cand = pub.insert_candidate(
                event_id=event_id,
                namespace=namespace or 'distillation',
                content=cleaned,
                kind=kind or 'method',
                confidence=0.9,
                importance=0.7,
                tags=['distilled', 'from_personal', 'mined'],
            )
            meta = {
                'distilled_from': fid,
                'distilled_by': 'am.mine-public',
                'source_tier': tier,
                'source_user_id': user_id,
                'removed_segments': removed,
                'distill_report': report,
                'mined_at': _dt.now(_tz.utc).isoformat(),
            }
            pub.promote_candidate(
                cand, promoted_by='am.mine-public',
                user_id=None, tier='public', scope_type='long_term',
                provenance_kind='user_distilled',
                visibility='commons',
                extra_metadata=_json.dumps(meta, ensure_ascii=False),
            )
            written += 1
        except Exception as e:
            print(f'  id={fid} promote failed: {e}')
    print(f'[mine-public] promoted {written} facts to the public tier')
    return 0

def cmd_seed(args) -> int:
    """Populate a fresh install with demo facts.

    v1.16.76 (2026-10-16): a brand new `am init` gives an empty
    dashboard, which reads as a broken product on first run. This
    writes a small, realistic fact set across all three tiers so
    `am recall`, the dashboard, and the tier views all have something
    to show.

    Demo content is generic (no real user data, no PII) so it is safe
    for screenshots and public demos.
    """
    from .._internal.acl import astor_init_acl
    uid = getattr(args, 'user_id', None) or 'admin'
    astor_init_acl(actor=f'user:{uid}', role='user', tier='private',
                   user_id=uid, subscription_plan='power')
    # also bind public/source so public-tier demo facts are accepted
    for tier in ('public', 'source'):
        try:
            astor_init_acl(actor=f'user:{uid}', role='user', tier=tier,
                           user_id=uid, subscription_plan='power')
        except Exception:
            pass

    # (text, tier) — deliberately generic, teaches the tier model.
    # v1.16.76: source tier removed from the demo set. A plain user
    # cannot read/write tier=source (admin-only per the ACL matrix),
    # so seeding those 5 facts always failed with PermissionError.
    DEMO = [
        ("Astor-Memory is a self-hosted memory server with a peer-to-peer "
         "public layer.", "public"),
        ("The public tier is designed to gossip between trusted peers.",
         "public"),
        ("Private facts never leave the machine they were written on.",
         "public"),
        ("Peer trust is a 0-100 score; per-topic weights decide what "
         "flows.", "public"),
        ("Quarantine holds new peers until an operator approves them.",
         "public"),
        ("Retrieval is hybrid: BM25 lexical plus dense vectors, fused "
         "by RRF.", "public"),
        ("Facts are promoted from bus events through candidates into the "
         "canonical table.", "public"),
        ("A fact written with tier=private is readable only by its owner "
         "and admins.", "private"),
        ("My preferred editor is Neovim with a minimal Lua config.",
         "private"),
        ("I run experiments in a Python 3.11 virtualenv on Windows.",
         "private"),
        ("The decay sweep down-weights stale facts by half-life.",
         "private"),
        ("ACL is evaluated before any read or write touches a store.",
         "private"),
    ]
    limit = getattr(args, 'count', 0) or 0
    if limit:
        DEMO = DEMO[:limit]
    quiet = getattr(args, 'quiet', False)

    # reuse the same write path as `am write` so seeding exercises the
    # real pipeline (event -> candidate -> canonical) instead of
    # inserting rows directly
    import argparse as _ap
    import contextlib as _cl
    import io as _io
    wrote = 0
    failed = 0
    for text, tier in DEMO:
        # cmd_write reads: .text .user .tier .mode  (verified against
        # the write subparser — v1.16.76 had tags/top_k/json/quiet here,
        # none of which exist, and `mode` was missing entirely)
        ns = _ap.Namespace(text=text, user=uid, tier=tier, mode=None)
        try:
            buf = _io.StringIO()
            with _cl.redirect_stdout(buf):
                rc = cmd_write(ns)
            wrote += 1 if rc == 0 else 0
            if rc != 0:
                failed += 1
        except Exception as e:
            failed += 1
            if not quiet:
                print(f'  ! {text[:44]}... {type(e).__name__}: '
                      f'{str(e)[:60]}')

    print(f'seeded {wrote} fact(s)'
          + (f', {failed} failed' if failed else '')
          + f' for user={uid}')
    if wrote:
        # v1.16.76: `am recall` defaults to --zone success, which filters
        # out plain facts. The demo facts are plain facts, so the hint
        # must pass --zone none or the user gets 'No results found'.
        print('try:  am recall "hybrid retrieval" --zone none --top-k 5')
    return 0 if wrote else 1


def cmd_export(args) -> int:
    """`am export` -- write the memory as readable Markdown files.

    The database stays the source of truth; this is a projection of it,
    in the shape of the Agent Memory Repo format: MEMORY.md is the
    short entry point, every other file is one bullet per memory.
    """
    from astor_memory.export.markdown import export

    astor_dir = args.astor_dir or get_default_astor_dir()
    out = os.path.abspath(os.path.expanduser(args.out))
    tiers = [t.strip() for t in args.tiers.split(',')] if args.tiers else None
    rep = export(astor_dir, out, tiers=tiers, git=args.git,
                 dry_run=args.dry_run)
    if args.dry_run:
        print('[dry-run] %d rows -> %d files in %s'
              % (rep['rows'], rep['files'], rep['out']))
        return 0
    print('[OK] exported %d rows to %d files in %s'
          % (rep['rows'], rep['files'], rep['out']))
    if args.git:
        print('     git: %s' % ('committed' if rep.get('git') else 'FAILED'))
    return 0


def cmd_bundle_export(args) -> int:
    """`am bundle export` -- pack the memory state into one tar.gz."""
    from astor_memory.bundle import export_bundle

    astor_dir = (args.astor_dir or get_default_astor_dir())
    tiers = [t.strip() for t in args.tiers.split(',') if t.strip()]
    users = ([u.strip() for u in args.users.split(',') if u.strip()]
             if args.users else None)
    out = args.out or os.path.join(
        astor_dir, 'bundles', 'memory_%s.tar.gz'
        % time.strftime('%Y%m%d_%H%M%S'))
    rep = export_bundle(astor_dir, out, tiers=tiers, user_ids=users,
                        dry_run=args.dry_run)
    man = rep['manifest']
    if args.dry_run:
        print('[dry-run] %d files, %.1f MB -> %s'
              % (len(man['files']), man['total_bytes'] / 1024 / 1024, out))
        for f in man['files']:
            print('    %-52s %8.1f KB' % (f['arcname'], f['bytes'] / 1024))
        return 0
    print('[OK] packed %d files (%.1f MB) -> %s'
          % (len(man['files']), man['total_bytes'] / 1024 / 1024, out))
    for f in man['files']:
        print('    %-52s %8.1f KB  %s'
              % (f['arcname'], f['bytes'] / 1024, f['sha256'][:12]))
    return 0


def _safe_term(s) -> str:
    """Untrusted text, made safe to print.

    A bundle is somebody else's file. Its path, version and file names
    can carry ANSI escapes and newlines, and a terminal will happily
    run them -- a forged output line, a cleared screen, a pasted
    command. Control characters become '?'.
    """
    return str(s).translate(
        {i: '?' for i in list(range(0x20)) + list(range(0x7f, 0xa0))})


def cmd_bundle_import(args) -> int:
    """`am bundle import` -- put a bundle back."""
    from astor_memory.bundle import import_bundle

    astor_dir = (args.astor_dir or get_default_astor_dir())
    try:
        rep = import_bundle(args.path, astor_dir, dry_run=args.dry_run,
                             verify=not args.no_verify)
    except ValueError as e:
        print('[FAIL] %s' % e)
        return 1
    if args.dry_run:
        print('[dry-run] %d files would be restored into %s'
              % (len(rep['plan']), astor_dir))
        for p in rep['plan']:
            print('    %-52s -> %s'
                  % (_safe_term(p['arcname']), _safe_term(p['target'])))
        return 0
    print('[OK] restored %d files into %s' % (rep['restored'], astor_dir))
    return 0


def cmd_bundle_inspect(args) -> int:
    """`am bundle inspect` -- show what a bundle holds."""
    from astor_memory.bundle import inspect_bundle

    try:
        man = inspect_bundle(args.path)
    except Exception as e:
        print('[FAIL] %s' % e)
        return 1
    print('bundle      %s' % _safe_term(man['bundle_path']))
    print('size        %.1f MB' % (man['bundle_bytes'] / 1024 / 1024))
    print('created     %s' % _safe_term(man['created_at']))
    print('astor       %s' % _safe_term(man.get('astor_version')))
    print('tiers       %s'
          % _safe_term(', '.join(man.get('tiers') or [])))
    print('files       %d (%.1f MB)'
          % (len(man['files']), man['total_bytes'] / 1024 / 1024))
    for f in man['files']:
        rows = ', '.join('%s=%d' % (k, v) for k, v in
                         sorted(f['rows'].items()) if v)
        print('    %-52s %8.1f KB  %s'
              % (_safe_term(f['arcname']), f['bytes'] / 1024,
                 _safe_term(f['sha256'][:12])))
        if rows:
            print('        %s' % _safe_term(rows))
    return 0


def cmd_version(args) -> int:
    """Print astor-memory version + python + platform info."""
    print(f'astor-memory {__version__}')
    return 0


def cmd_init(args) -> int:
    """Initialize astor-memory (creates 3 DBs: astor_bus.db, astor_forge.db, astor_nest.db).

    v1.16.62: prompt operator for astor_dir on first install.
    Reads ASTOR_DIR env first, then ~/.astor/install.json (if it exists),
    then prompts. Writes the chosen path to install.json so subsequent
    invocations (sync_to_runtime, server restart) find it without
    hardcoded defaults.
    """
    from .. import astor_bus as _astor_bus_func, astor_nest as _astor_nest_func, astor_forge as _astor_forge_func
    from .._internal.acl import astor_init_acl

    # 2026-08-16 fix: bind ACL first so subsequent bus/nest singleton
    # creation doesn't trip on `astor_acl not initialized`. This makes
    # `am init` work as a true process entry without a separate setup step.
    astor_init_acl(actor='admin:admin', role='admin', tier='public')

    # 1. ASTOR_DIR env wins (CI / scripted installs)
    env_dir = os.environ.get('ASTOR_DIR')
    if env_dir:
        astor_dir = Path(env_dir).expanduser()
        # v1.17.3 (2026-10-27): ASTOR_DIR pointed at a directory that
        # does not exist (or is empty) while the install.json on this
        # machine points somewhere that HAS data. Init then created a
        # second, empty runtime there and -- because the peer id is
        # derived from the runtime path -- the node came up under a
        # NEW identity, with health returning 200 and no error. The
        # operator saw the node "come up" and did not know it was a
        # different node.
        #
        # An explicit ASTOR_DIR is still honoured -- the operator may
        # genuinely want a second runtime -- but it is never silent.
        try:
            from ..config import _astor_home as _ah
            _ij = _ah() / '.astor' / 'install.json'
            if _ij.exists() and not astor_dir.exists():
                _cfg = json.loads(_ij.read_text(encoding='utf-8'))
                _saved = _cfg.get('astor_dir')
                if _saved and Path(_saved).expanduser() != astor_dir:
                    _sp = Path(_saved).expanduser()
                    _has = _sp.exists() and any(_sp.glob('*.db'))
                    if _has:
                        print(f'[init] WARNING: ASTOR_DIR={astor_dir} does not exist, '
                              f'but install.json points at {_sp}, which HAS data.')
                        print('[init]          Initializing here gives this node a NEW '
                              'peer id and leaves the old data behind.')
                        print('[init]          If that is not what you want, unset '
                              'ASTOR_DIR and run again.')
        except Exception as _warn_exc:
            print(f'[init] (could not check install.json: {_warn_exc})')
    else:
        # 2. ~/.astor/install.json if it exists
        # ASTOR_HOME env var overrides Path.home() (e.g. when run from
        # a service / kernel context where Path.home() returns a system dir).
        home_root = Path(os.environ.get('ASTOR_HOME') or str(Path.home()))
        install_json = home_root / '.astor' / 'install.json'
        astor_dir = None
        if install_json.exists():
            try:
                cfg = json.loads(install_json.read_text(encoding='utf-8'))
                saved = cfg.get('astor_dir')
                if saved:
                    astor_dir = Path(saved).expanduser()
                    print(f'[init] using saved install.json: {astor_dir}')
            except Exception as _e:
                print(f'[init] WARN: cannot read {install_json}: {_e}')

        # 3. Prompt operator
        if astor_dir is None:
            from ..config import default_install_dir, resolve_install_dir
            default = str(default_install_dir())
            print('astor-memory first install — choose install location.')
            print(f'  Default: {default}')
            print('  Examples:')
            print('    Linux/Mac:  /var/lib/astor | ~/astor | /opt/astor')
            print('    Windows:    C:/astor | <runtime-dir> | ~/astor')
            try:
                answer = input(f'  Path [{default}]: ').strip()
            except (EOFError, KeyboardInterrupt):
                answer = ''
            if not answer:
                answer = default
            astor_dir = resolve_install_dir(answer)
        else:
            # A saved path may be relative (written by an older `am init`).
            # Resolve it now so the next write is absolute.
            from ..config import resolve_install_dir
            astor_dir = resolve_install_dir(astor_dir)

        # Persist
        install_json.parent.mkdir(parents=True, exist_ok=True)
        from ..config import _source_dir as _src_dir
        install_json.write_text(
            json.dumps({'astor_dir': str(astor_dir),
                        'source_dir': str(_src_dir()),
                        'installed_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())},
                       indent=2),
            encoding='utf-8'
        )
        print(f'[init] saved {install_json}')

    # Set env so downstream code (get_default_astor_dir) sees it
    os.environ['ASTOR_DIR'] = str(astor_dir)
    astor_dir.mkdir(parents=True, exist_ok=True)

    # Force creation of all 3 DB singletons (each opens + schema-inits its own file).
    bus = _astor_bus_func()
    nest = _astor_nest_func()
    _forge_module = _astor_forge_func()  # forge is pure module; ensures it's importable
    print(f'[OK] Astor-Memory initialized at {astor_dir}')

    # v1.16.79: identity and owner row.
    #
    # Neither existed after `am init` until the operator happened to run
    # `am peer init` / `am peer status`, which is the only thing that calls
    # init_identity(). So a fresh install had no peer id — and no way to sign,
    # no way to be found by a peer, and nothing on disk identifying this
    # install as itself. init_identity() is idempotent and DB-bound, so calling
    # it here costs one file read on an install that already has one.
    try:
        from .._internal.peer_identity import init_identity
        _v1679_ident = init_identity()
        print(f'[OK]    peer id: {_v1679_ident["peer_id"]}')
    except Exception as _v1679_pid:
        print(f'[WARN]  could not initialize peer identity: {_v1679_pid}')

    # The owner row. `am init` created the databases and stopped, so user_meta
    # stayed empty and the dashboard counted zero users — matching the operator
    # report of "no admin". Nothing else creates this row either: `am bot
    # add-user` and `am platform add-user` both take an explicit user_id.
    #
    # All three columns are 'admin' per the operator's stated intent that admin
    # is one consistent value across role / plan / tier. Both are legal in
    # VALID_ROLES and VALID_SUBSCRIPTION_PLANS, and 'admin' resolves to the
    # operator's own private bucket on the write path.
    #
    # This is not a privilege grant: an admin row with no platform binding
    # cannot be reached by an agent, because binding is what authorises a
    # caller. It makes the install self-describing rather than empty.
    try:
        from .._internal.bot_binding import upsert_user, set_user_default_tier
        upsert_user(
            user_id='admin',
            short_alias='admin',
            role='admin',
            subscription_plan='admin',
            source='cli:init',
        )
        # upsert_user does not take default_tier — it is a separate setter,
        # because tier is the column the routing layer reads and changing it
        # mid-life moves an existing user's facts between databases.
        set_user_default_tier('admin', 'admin')
        print('[OK]    owner row: user_meta admin (role=admin plan=admin '
              'tier=admin)')
    except Exception as _v1679_owner:
        print(f'[WARN]  could not create owner row: {_v1679_owner}')

    # v1.16.79: point at the next step. `am init` creates the databases and
    # stops, leaving a dashboard that shows zeroes with no indication of how to
    # change that — the operator has to already know that users live in
    # bot-binding.db user_meta, that the dashboard counts only active ones, and
    # that a binding is what makes an agent able to reach astor at all.
    print()
    print('[next] to make the dashboard show something:')
    print('   am bot add-user <user_id> --role user   # per-user layout + user_meta')
    print('   am seed --user-id admin                 # optional demo facts')
    print('   am dashboard                            # then open the dashboard')
    print('  verify with: am doctor')
    print(f'   - {bus.db_path.name} (bus: events + canonical facts)')
    print(f'   - {nest.db_path.name} (nest: vector embeddings)')
    print(f'   - astor_forge.db (forge: LLM extraction cache, v0.2+ LLM extract)')
    print('   Run `astor-server` to start, or `am doctor` to verify.')
    return 0


def cmd_skill_distill(args) -> int:
    """v1.17.39: render a procedure memory as an agent skill document.

    Platform-neutral on purpose: the caller says where the document
    goes and which platform-specific frontmatter to add.  astor only
    knows about the procedure and the traceability record.
    """
    from ..bus import astor_bus
    from .._internal.procedure import PROCEDURE_PREFIX, split_procedure
    from .._internal.skill_doc import render_skill_document

    tier = getattr(args, 'tier', 'private')
    user_id = getattr(args, 'user_id', None)
    if tier == 'private':
        if not user_id:
            print('[skill-distill] --user-id is required for the private tier',
                  file=sys.stderr)
            return 2
        from .._internal.acl import open_own_private as _own_priv
        bus = _own_priv(user_id)
    else:
        from .._internal.acl import astor_init_acl as _init_acl
        _init_acl(actor='admin:admin', role='admin', tier=tier)
        bus = astor_bus(tier=tier, user_id=None)

    row = bus.conn.execute(
        "SELECT id, content, access_count, last_confirmed_at, tombstoned "
        "FROM memory_canonical WHERE id = ?", (int(args.fact),)).fetchone()
    if row is None:
        print('[skill-distill] fact %s not found' % args.fact, file=sys.stderr)
        return 2
    if row[4]:
        print('[skill-distill] fact %s is archived' % args.fact, file=sys.stderr)
        return 2

    content = row[1] or ''
    if not content.lstrip().startswith(PROCEDURE_PREFIX):
        print('[skill-distill] fact %s is not a procedure' % args.fact,
              file=sys.stderr)
        return 2

    extra = {}
    if getattr(args, 'extra_frontmatter', ''):
        try:
            extra = json.loads(args.extra_frontmatter)
        except Exception as exc:
            print('[skill-distill] --extra-frontmatter is not valid JSON: %s'
                  % exc, file=sys.stderr)
            return 2
        if not isinstance(extra, dict):
            print('[skill-distill] --extra-frontmatter must be a JSON object',
                  file=sys.stderr)
            return 2

    name = getattr(args, 'name', '') or ('procedure-%s' % args.fact)
    proc = {
        'id': row[0], 'content': content, 'access_count': row[2] or 0,
        'last_confirmed_at': row[3],
        'parts': split_procedure(content),
    }
    doc, report = render_skill_document(
        proc, name=name, description=getattr(args, 'description', '') or '',
        extra_frontmatter=extra, sanitize=bool(getattr(args, 'sanitize', False)))

    out_dir = pathlib.Path(args.out_dir)
    if getattr(args, 'category', ''):
        out_dir = out_dir / args.category
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / (name + '.md')
    out.write_text(doc, encoding='utf-8')
    print('[skill-distill] wrote %s (%d chars, sanitized=%s)'
          % (out, len(doc), report.get('sanitized')))
    return 0


def cmd_skill_stale_check(args) -> int:
    """v1.17.39: report skill documents whose source facts changed or died."""
    from ..bus import astor_bus
    from .._internal.skill_doc import parse_frontmatter, sha256_short

    tier = getattr(args, 'tier', 'private')
    user_id = getattr(args, 'user_id', None)
    if tier == 'private':
        if not user_id:
            print('[skill-stale-check] --user-id is required for the private tier',
                  file=sys.stderr)
            return 2
        from .._internal.acl import open_own_private as _own_priv
        bus = _own_priv(user_id)
    else:
        from .._internal.acl import astor_init_acl as _init_acl
        _init_acl(actor='admin:admin', role='admin', tier=tier)
        bus = astor_bus(tier=tier, user_id=None)

    root = pathlib.Path(args.skills_dir)
    if not root.exists():
        print('[skill-stale-check] %s does not exist' % root, file=sys.stderr)
        return 2

    problems = 0
    checked = 0
    for path in sorted(root.rglob('*.md')):
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except Exception:
            continue
        fm = parse_frontmatter(text)
        astor_meta = ((fm.get('metadata') or {}).get('astor') or {})
        sources = astor_meta.get('source_facts') or []
        if not sources:
            continue
        checked += 1
        hashes = astor_meta.get('source_hashes') or {}
        for fid in sources:
            row = bus.conn.execute(
                "SELECT content, tombstoned FROM memory_canonical WHERE id = ?",
                (int(fid),)).fetchone()
            rel = path.relative_to(root)
            if row is None:
                print('  STALE  %s -- source fact %s is gone' % (rel, fid))
                problems += 1
                continue
            if row[1]:
                print('  STALE  %s -- source fact %s is archived' % (rel, fid))
                problems += 1
                continue
            want = hashes.get(str(fid))
            if want and sha256_short(row[0] or '') != want:
                print('  STALE  %s -- source fact %s changed since rendering'
                      % (rel, fid))
                problems += 1
    if not checked:
        print('  no rendered skill documents found under %s' % root)
        return 0
    print('  %d document(s) checked, %d stale source link(s)' % (checked, problems))
    return 1 if problems else 0


def cmd_procedure(args) -> int:
    """v1.17.38: write a Procedure Memory fact.

    The four parts are explicit, or derived from a free-form write-up.
    Nothing is extracted twice: the procedure is one fact, written in one
    shape, with the trigger leading so BM25 and the embedding match a
    question-shaped query.
    """
    from ..bus import astor_bus
    from .._internal.procedure import (
        build_content, split_parts, structured, PROCEDURE_KIND,
    )

    explicit = any([args.trigger, args.analysis, args.action, args.verify])
    if explicit:
        parts = {
            'trigger': args.trigger or '',
            'analysis': args.analysis or '',
            'action': args.action or '',
            'verify': args.verify or '',
        }
    else:
        raw = ''
        if args.from_file:
            with open(args.from_file, 'r', encoding='utf-8', errors='replace') as fh:
                raw = fh.read()
        elif args.text:
            raw = args.text
        if not raw.strip():
            print('[procedure] nothing to do: pass --text/--from-file or the four parts',
                  file=sys.stderr)
            return 2
        parts = split_parts(raw)

    if not (parts.get('trigger') or '').strip():
        print('[procedure] refused: no trigger could be determined', file=sys.stderr)
        return 2

    content = build_content(parts)
    tier = getattr(args, 'tier', 'private')
    user = getattr(args, 'user', 'admin')
    user_id = getattr(args, 'user_id', None) or user

    from .._internal.acl import astor_init_acl as _init_acl
    if tier == 'private':
        from .._internal.acl import open_own_private as _own_priv
        bus = _own_priv(user_id)
    else:
        # source is admin-only; the CLI is a local operator tool.
        _init_acl(actor='admin:admin', role='admin', tier=tier)
        bus = astor_bus(tier=tier, user_id=None)

    event_id = bus.append_event(
        namespace=user, agent_id='cli', source='cli.procedure',
        action='write', content=content,
    )
    cand_id = bus.insert_candidate(
        event_id=event_id,
        namespace=user,
        content=content,
        kind=PROCEDURE_KIND,
        confidence=1.0,
        importance=float(getattr(args, 'importance', 0.9)),
        tags=['procedure'],
        metadata={'procedure': structured(parts), 'procedure_version': 1},
        context=parts['trigger'],
    )
    fact_id = bus.promote_candidate(
        cand_id, promoted_by='cli.procedure', user_id=user_id, tier=tier,
        provenance_kind='manual', provenance_agent='cli',
    )
    print(f'[procedure] written: fact_id={fact_id} tier={tier} '
          f'trigger={parts["trigger"][:80]}')
    return 0


def cmd_noise_scan(args) -> int:
    """v1.17.38: report machine noise in a pool. Read-only by design.

    Deciding what to do with a match stays with the operator: an archive
    command may follow, but it must not be implied by a scan.
    """
    from ..bus import astor_bus
    from .._internal import noise as _noise

    tier = getattr(args, 'tier', 'private')
    user_id = getattr(args, 'user_id', None)
    from .._internal.acl import astor_init_acl as _init_acl
    if tier == 'private':
        if not user_id:
            print('[noise-scan] --user-id is required for the private tier',
                  file=sys.stderr)
            return 2
        from .._internal.acl import open_own_private as _own_priv
        bus = _own_priv(user_id)
    else:
        # source is admin-only; the CLI is a local operator tool.
        _init_acl(actor='admin:admin', role='admin', tier=tier)
        bus = astor_bus(tier=tier, user_id=None)

    n_noise, n_active = _noise.count(bus)
    pct = (n_noise / n_active * 100) if n_active else 0.0
    print(f'[noise-scan] tier={tier} user={user_id or "-"}')
    print(f'  active facts : {n_active}')
    print(f'  machine noise: {n_noise}  ({pct:.1f}%)')

    limit = int(getattr(args, 'limit', 50))
    rows = _noise.scan(bus, limit=limit if limit > 0 else 100000)
    if not rows:
        print('  no machine-noise rows matched')
        return 0
    print(f'  --- {len(rows)} row(s) ---')
    for r in rows:
        line = f'  id={r["id"]:<7} {r["label"]}'
        if r.get('access_count'):
            line += f'  acc={r["access_count"]}'
        print(line)
        if getattr(args, 'show', False):
            print('      ' + r['content'].replace('\n', ' ')[:160])

    if not getattr(args, 'archive', False):
        return 0

    # Archive through the server's own forget path so the versioning
    # snapshot, the audit row and the lex/nest index sync all happen the
    # way they do everywhere else.  tombstone_only keeps it reversible.
    import json as _json
    import urllib.request as _urlreq
    import urllib.error as _urlerr
    endpoint = getattr(args, 'endpoint', None) or os.environ.get(
        'ASTOR_ENDPOINT', 'http://127.0.0.1:7803')
    archived = failed = 0
    for r in rows:
        body = _json.dumps({
            'fact_id': r['id'], 'tombstone_only': True,
            'tier': tier, 'user_id': user_id,
        }).encode('utf-8')
        req = _urlreq.Request(
            endpoint + '/v1/forget', data=body, method='POST',
            headers={'Content-Type': 'application/json'})
        try:
            with _urlreq.urlopen(req, timeout=20) as resp:
                if resp.status == 200:
                    archived += 1
                else:
                    failed += 1
        except Exception as exc:
            failed += 1
            print(f'  [archive] id={r["id"]} failed: {exc}', file=sys.stderr)
    print(f'  archived {archived} row(s), {failed} failed'
          f'  (reversible: POST /v1/fact/<id>/restore)')
    return 0 if not failed else 1


def cmd_write(args) -> int:
    """Write a fact."""
    from ..bus import astor_bus, astor_reset_bus
    from ..forge import astor_extract_facts

    # 2026-08-15 ship: CLI write must specify tier. Default 'private' so
    # `am write <text>` writes to admin private db (the common case for
    # admin authoring). Use --tier public/source for cross-user writes.
    tier = getattr(args, 'tier', 'private')
    user_id = args.user if tier == 'private' else None

    # v1.17.15: a public-tier write goes through the same door as an
    # HTTP one -- the PII gate and the host-local path scrub. The
    # server has had both since v1.16 and v1.17.4; the CLI publish
    # paths had neither, and `am write` defaults to --tier public
    # while `am learn` and `am fail` publish there by design. An
    # unqualified write, or any published lesson, landed in the shared
    # tier with whatever it carried. That is how a path like
    # ~/.tmp_wechat.html reached the public tier in v1.17.5.
    if tier == 'public' and os.environ.get('ASTOR_PII_PUBLIC_FORCE', '1') == '1':
        from ..nest.memory_defense import scan_policy as _md_scan
        from ..nest.public_scrub import scrub_local_identifiers as _scrub_pub
        from ..bus.store import _node_user_names
        _md_text, _md_matches = _md_scan(args.text, policy='block')
        if (_md_matches and not getattr(args, 'allow_pii', False)
                and any(m.severity in ('block', 'redact') for m in _md_matches)):
            _names = sorted({m.name for m in _md_matches
                             if m.severity in ('block', 'redact')})
            print(f'[write] refused: {len(_md_matches)} PII match(es) '
                  f'including {_names}. A public-tier fact is readable by '
                  f'every peer. Write it to your own tier, or pass '
                  f'--allow-pii to override.', file=sys.stderr)
            return 1
        args.text, _scrub_changes = _scrub_pub(_md_text, _node_user_names())
        for _c in _scrub_changes:
            print('[write] scrubbed a machine-local identifier from the '
                  'public fact')
    # v1.17.15: the operator writing their own private bucket. The
    # CLI binds the ACL as admin:admin, and admin cannot open
    # private_<admin> -- the strict-privacy model wants a grant even
    # there. Bind as the owner to take the bus.
    if tier == 'private':
        from .._internal.acl import open_own_private as _own_priv
        bus = _own_priv(user_id)
    else:
        bus = astor_bus(tier=tier, user_id=user_id)
    # 1. Append event
    event_id = bus.append_event(
        namespace=args.user,
        agent_id='cli',
        source='cli.write',
        action='write',
        content=args.text,
    )
    # 2. Extract facts
    facts = astor_extract_facts(args.text, mode=args.mode or 'auto')
    if not facts:
        print(f'� Saved event (no facts extracted): event_id={event_id}')
        return 0
    # 3. Insert candidates + promote
    fact_ids = []
    for f in facts:
        cand_id = bus.insert_candidate(
            event_id=event_id,
            namespace=args.user,
            content=f.content,
            kind=f.kind,
            confidence=f.confidence,
            importance=f.importance,
            tags=f.tags or [],
            # v1.2.0: thread A-MEM-style structured fields from extractor.
            keywords=f.keywords or [],
            context=f.context or '',
        )
        # v1.17.15: a fact that belongs in the public tier has to be
        # shareable. The store refuses a personal fact there, so the
        # command decides where it goes: a personal fact is written to
        # the caller's own private bucket, and `am mine-public` mines
        # the private tier back into the public one later. The write
        # succeeds either way; nothing is lost by going private first.
        _vis = 'personal'
        if tier == 'public':
            try:
                from ..nest.visibility_classifier import (
                    classify_visibility as _cv,
                )
                _vis = (_cv(text=f.content, kind=f.kind, hint='auto',
                            admin_allow_commons=True,
                            confidence=f.confidence).get('visibility')
                        or 'personal')
            except Exception:
                _vis = 'personal'
            if _vis != 'commons':
                _priv = astor_bus(tier='private', user_id=args.user)
                _pev = _priv.append_event(
                    namespace=args.user, agent_id='cli', source='cli.write',
                    action='write', content=args.text,
                )
                _pcand = _priv.insert_candidate(
                    event_id=_pev, namespace=args.user, content=f.content,
                    kind=f.kind, confidence=f.confidence,
                    importance=f.importance, tags=f.tags or [],
                    keywords=f.keywords or [], context=f.context or '',
                )
                fact_ids.append(_priv.promote_candidate(
                    _pcand, promoted_by='cli.write', user_id=args.user,
                    tier='private', visibility='personal',
                ))
                continue
        canon_id = bus.promote_candidate(
            cand_id, promoted_by='cli.write', user_id=args.user, tier=tier,
            visibility=_vis,
        )
        fact_ids.append(canon_id)
    print(f'[OK] Wrote {len(fact_ids)} fact(s): {fact_ids}')
    return 0


def cmd_learn(args) -> int:
    """v1.13.0 (2026-09-02): write a fact + auto-detect success pattern +
    optionally auto-promote recurring successes to tier='public'.

    Flow:
    1. Detect if `args.text` matches a success-phrase regex (zh + en).
    2. If yes → outcome='success'; else → outcome='neutral'.
    3. Write the fact via bus (with tags including outcome marker).
    4. If outcome=success and --no-promote not set → check if similar
       success-tagged facts recur ≥threshold times. If yes → promote
       this fact's tier to 'public' and write audit row.
    5. Print summary (text, fact_id, tier, promoted?, count).
    """
    from ..bus import astor_bus
    from ..forge import astor_extract_facts
    from ..forge.pattern_detector import (
        astor_detect_success_pattern,
        astor_score_success_strength,
        astor_promote_recurring_success,
    )

    # 1. Detect success.
    is_success = astor_detect_success_pattern(args.text)
    strength = astor_score_success_strength(args.text)
    outcome = 'success' if is_success else 'neutral'
    why = (
        f'auto-detected success-phrase (strength={strength:.2f})'
        if is_success else None
    )

    # 2-3. Write the fact via bus.
    tier = getattr(args, 'tier', 'private')
    user_id = args.user if tier == 'private' else None

    # v1.17.15: a public-tier write goes through the same door as an
    # HTTP one -- the PII gate and the host-local path scrub. The
    # server has had both since v1.16 and v1.17.4; the CLI publish
    # paths had neither, and `am write` defaults to --tier public
    # while `am learn` and `am fail` publish there by design. An
    # unqualified write, or any published lesson, landed in the shared
    # tier with whatever it carried. That is how a path like
    # ~/.tmp_wechat.html reached the public tier in v1.17.5.
    if tier == 'public' and os.environ.get('ASTOR_PII_PUBLIC_FORCE', '1') == '1':
        from ..nest.memory_defense import scan_policy as _md_scan
        from ..nest.public_scrub import scrub_local_identifiers as _scrub_pub
        from ..bus.store import _node_user_names
        _md_text, _md_matches = _md_scan(args.text, policy='block')
        if (_md_matches and not getattr(args, 'allow_pii', False)
                and any(m.severity in ('block', 'redact') for m in _md_matches)):
            _names = sorted({m.name for m in _md_matches
                             if m.severity in ('block', 'redact')})
            print(f'[write] refused: {len(_md_matches)} PII match(es) '
                  f'including {_names}. A public-tier fact is readable by '
                  f'every peer. Write it to your own tier, or pass '
                  f'--allow-pii to override.', file=sys.stderr)
            return 1
        args.text, _scrub_changes = _scrub_pub(_md_text, _node_user_names())
        for _c in _scrub_changes:
            print('[write] scrubbed a machine-local identifier from the '
                  'public fact')
    # v1.17.15: the operator writing their own private bucket. The
    # CLI binds the ACL as admin:admin, and admin cannot open
    # private_<admin> -- the strict-privacy model wants a grant even
    # there. Bind as the owner to take the bus.
    if tier == 'private':
        from .._internal.acl import open_own_private as _own_priv
        bus = _own_priv(user_id)
    else:
        bus = astor_bus(tier=tier, user_id=user_id)

    event_id = bus.append_event(
        namespace=args.user,
        agent_id='cli.learn',
        source='cli.learn',
        action='write',
        content=args.text,
    )

    facts = astor_extract_facts(
        args.text, mode='auto',
        tier=tier, user_id=user_id,
        actor='cli.learn',
        outcome=outcome,  # type: ignore[arg-type]
        why=why,
    )
    if not facts:
        print(f'[astor] Saved event (no facts extracted): event_id={event_id}')
        return 0

    fact_ids = []
    for f in facts:
        cand_id = bus.insert_candidate(
            event_id=event_id,
            namespace=args.user,
            content=f.content,
            kind=f.kind,
            confidence=f.confidence,
            importance=f.importance,
            tags=f.tags or [],
        )
        canon_id = bus.promote_candidate(
            cand_id,
            promoted_by='cli.learn',
            user_id=args.user if tier == 'private' else None,
            tier=tier,
            # v1.17.15: sharing is explicit. This path publishes
            # curated knowledge -- a success pattern is a method that
            # worked, and that is what the public tier is for. The
            # store refuses a fact it cannot see, so say so.
            visibility=('commons' if tier == 'public' else 'personal'),
        )
        fact_ids.append(canon_id)

    # 4. Auto-promote if success + recurrence threshold met.
    promoted = False
    promotion_count = 0
    if is_success and not getattr(args, 'no_promote', False):
        threshold = args.threshold
        # v1.13.1 fix (2026-09-14, Ship H): `_user_bus_path` was imported
        # here but never defined in config.py — am learn has been broken
        # since that import was added. Use _internal.acl_layout.get_db_path
        # which is the canonical path resolver (fact 11938 setup).
        from .._internal.acl_layout import get_db_path
        if tier == 'private':
            db_path = get_db_path('private', 'bus', args.user)
        else:
            db_path = get_db_path(tier, 'bus')
        db_path = Path(str(db_path)) if db_path else None

        for fid in fact_ids:
            ok = astor_promote_recurring_success(
                fid,
                tier='public',
                user_id=args.user if tier == 'private' else None,
                db_path=db_path,
                actor='cli.learn',
                threshold=threshold,
            )
            if ok:
                promoted = True
                promotion_count += 1

    # 5. Summary.
    print(f'[astor] learn: outcome={outcome} strength={strength:.2f}')
    print(f'   tier={tier} fact_ids={fact_ids}')
    if promoted:
        print(f'   PROMOTED to tier=public ({promotion_count}/{len(fact_ids)} facts crossed threshold)')
    elif is_success and not getattr(args, 'no_promote', False):
        print(f'   (similar success facts below threshold {args.threshold}; not promoted)')
    return 0


def cmd_fail(args) -> int:
    """v1.13.1 (2026-09-14, Ship E): mirror of cmd_learn for failure_pattern.

    Detects failure phrases (zh + en), tags outcome='failure', forces
    kind='failure_pattern' with importance=0.90. Defaults to tier='public'
    so the failure is visible to the agent on next attempt.
    """
    from ..bus import astor_bus
    from ..forge import astor_extract_facts
    from ..forge.pattern_detector import (
        astor_detect_failure_pattern,
        astor_score_failure_strength,
    )

    is_failure = astor_detect_failure_pattern(args.text)
    strength = astor_score_failure_strength(args.text)
    outcome = 'failure' if is_failure else 'neutral'
    why = (
        f'auto-detected failure-phrase (strength={strength:.2f})'
        if is_failure else None
    )
    if not is_failure:
        print(
            f'[WARN] text did not match any failure pattern '
            f'(strength={strength:.2f}). Writing anyway as failure_pattern — '
            f'review before relying on this fact for future recall.',
            file=sys.stderr,
        )

    tier = getattr(args, 'tier', 'public')
    user_id = args.user if tier == 'private' else None
    bus = astor_bus(tier=tier, user_id=user_id)

    event_id = bus.append_event(
        namespace=args.user,
        agent_id='cli.fail',
        source='cli.fail',
        action='write',
        content=args.text,
    )

    facts = astor_extract_facts(
        args.text, mode='auto',
        tier=tier, user_id=user_id,
        actor='cli.fail',
        outcome=outcome,
        why=why,
    )
    if not facts:
        print(f'[astor] Saved event (no facts extracted): event_id={event_id}')
        return 0

    fact_ids = []
    for f in facts:
        # v1.13.1 fix (Ship E): override kind to failure_pattern + importance
        # to 0.90 (matches the iron-rule convention from fact 3752). The
        # extractor's auto-detected kind/importance is intentionally bypassed
        # so `am fail` always lands in the right zone.
        cand_id = bus.insert_candidate(
            event_id=event_id,
            namespace=args.user,
            content=f.content,
            kind='failure_pattern',
            confidence=f.confidence,
            importance=0.90,
            tags=(f.tags or []) + ['failure', 'auto-detected' if is_failure else 'manual'],
        )
        canon_id = bus.promote_candidate(
            cand_id, promoted_by='cli.fail',
            user_id=args.user if tier == 'private' else None,
            tier=tier,
            # v1.17.15: sharing is explicit. This path publishes
            # curated knowledge -- a success pattern is a method that
            # worked, and that is what the public tier is for. The
            # store refuses a fact it cannot see, so say so.
            visibility=('commons' if tier == 'public' else 'personal'),
        )
        fact_ids.append(canon_id)

    print(f'[astor] fail: outcome={outcome} strength={strength:.2f}')
    print(f'   tier={tier} fact_ids={fact_ids}')
    print(f'   kind=failure_pattern importance=0.90 (forced)')
    return 0


# v1.13.1 (2026-09-14, Ship E stdout discipline): when --quiet is NOT set,
# cmd_fail/cmd_postmortem return ONLY the 3-line summary above. Long output
# (full fact content) requires `--verbose` or going through `am recall`.
# Rationale: Hermes client truncates large stdout buffers (fact 10795);
# the agent already has the input it typed and doesn't need it echoed back.


def cmd_postmortem(args) -> int:
    """v1.13.1 (2026-09-14, Ship E): LESSON zone writer.

    Detects lesson pattern (error + root cause + fix). Forces kind to
    'lesson' (or 'postmortem' if text starts with that keyword),
    importance=0.99, tier='private'. Prefixes content with 'LESSON '
    per astor iron rule (fact 3752).
    """
    from ..bus import astor_bus
    from ..forge import astor_extract_facts
    from ..forge.pattern_detector import (
        astor_detect_lesson_pattern,
        astor_score_lesson_strength,
    )

    is_lesson = astor_detect_lesson_pattern(args.text)
    strength = astor_score_lesson_strength(args.text)
    if not is_lesson:
        print(
            f'[WARN] text didn\'t match lesson pattern '
            f'(needs error + root cause + fix; score={strength:.2f}). '
            f'Writing anyway as lesson — verify before relying on this.',
            file=sys.stderr,
        )

    tier = getattr(args, 'tier', 'private')
    user_id = args.user if tier == 'private' else None

    # v1.17.15: a public-tier write goes through the same door as an
    # HTTP one -- the PII gate and the host-local path scrub. The
    # server has had both since v1.16 and v1.17.4; the CLI publish
    # paths had neither, and `am write` defaults to --tier public
    # while `am learn` and `am fail` publish there by design. An
    # unqualified write, or any published lesson, landed in the shared
    # tier with whatever it carried. That is how a path like
    # ~/.tmp_wechat.html reached the public tier in v1.17.5.
    if tier == 'public' and os.environ.get('ASTOR_PII_PUBLIC_FORCE', '1') == '1':
        from ..nest.memory_defense import scan_policy as _md_scan
        from ..nest.public_scrub import scrub_local_identifiers as _scrub_pub
        from ..bus.store import _node_user_names
        _md_text, _md_matches = _md_scan(args.text, policy='block')
        if (_md_matches and not getattr(args, 'allow_pii', False)
                and any(m.severity in ('block', 'redact') for m in _md_matches)):
            _names = sorted({m.name for m in _md_matches
                             if m.severity in ('block', 'redact')})
            print(f'[write] refused: {len(_md_matches)} PII match(es) '
                  f'including {_names}. A public-tier fact is readable by '
                  f'every peer. Write it to your own tier, or pass '
                  f'--allow-pii to override.', file=sys.stderr)
            return 1
        args.text, _scrub_changes = _scrub_pub(_md_text, _node_user_names())
        for _c in _scrub_changes:
            print('[write] scrubbed a machine-local identifier from the '
                  'public fact')
    # v1.17.15: the operator writing their own private bucket. The
    # CLI binds the ACL as admin:admin, and admin cannot open
    # private_<admin> -- the strict-privacy model wants a grant even
    # there. Bind as the owner to take the bus.
    if tier == 'private':
        from .._internal.acl import open_own_private as _own_priv
        bus = _own_priv(user_id)
    else:
        bus = astor_bus(tier=tier, user_id=user_id)

    # v1.13.1 fix (Ship E): LESSON prefix per iron rule. Detect existing
    # prefix to avoid double-prefix when user already wrote 'LESSON '.
    content = args.text
    if not content.upper().startswith('LESSON '):
        content = f'LESSON {content}'

    event_id = bus.append_event(
        namespace=args.user,
        agent_id='cli.postmortem',
        source='cli.postmortem',
        action='write',
        content=content,
    )

    # Detect kind: text starting with POSTMORTEM → 'postmortem',
    # else 'lesson'. Both belong to LESSON zone.
    kind = 'postmortem' if content.upper().startswith('LESSON POSTMORTEM') else 'lesson'

    facts = astor_extract_facts(
        content, mode='auto',
        tier=tier, user_id=user_id,
        actor='cli.postmortem',
        outcome='lesson',
        why=(
            f'auto-detected lesson-pattern (strength={strength:.2f})'
            if is_lesson else None
        ),
    )
    if not facts:
        # Even with no extracted sub-facts, the user-typed text is the lesson.
        # Write it as a single candidate via direct API (same pattern as
        # bus_reflect.py's --mode none bypass).
        from ..bus import astor_bus as _ab
        bus2 = astor_bus(tier=tier, user_id=user_id)
        cand_id = bus2.insert_candidate(
            event_id=event_id,
            namespace=args.user,
            content=content,
            kind=kind,
            confidence=0.95,
            importance=0.99,
            tags=['lesson', 'auto-detected' if is_lesson else 'manual'],
            metadata={'__lesson_zone__': True, '__severity__': 'high'},
        )
        canon_id = bus2.promote_candidate(
            cand_id, promoted_by='cli.postmortem',
            user_id=args.user if tier == 'private' else None,
            tier=tier,
            # v1.17.15: sharing is explicit. This path publishes
            # curated knowledge -- a success pattern is a method that
            # worked, and that is what the public tier is for. The
            # store refuses a fact it cannot see, so say so.
            visibility=('commons' if tier == 'public' else 'personal'),
        )
        print(f'[astor] postmortem: lesson={is_lesson} strength={strength:.2f}')
        print(f'   tier={tier} fact_ids=[{canon_id}]')
        print(f'   kind={kind} importance=0.99 (forced, LESSON zone)')
        return 0

    fact_ids = []
    for f in facts:
        cand_id = bus.insert_candidate(
            event_id=event_id,
            namespace=args.user,
            content=f.content if not f.content.upper().startswith('LESSON ') else f.content,
            kind=kind,
            confidence=0.95,
            importance=0.99,
            tags=(f.tags or []) + ['lesson', 'auto-detected' if is_lesson else 'manual'],
            metadata={'__lesson_zone__': True, '__severity__': 'high'},
        )
        canon_id = bus.promote_candidate(
            cand_id, promoted_by='cli.postmortem',
            user_id=args.user if tier == 'private' else None,
            tier=tier,
            # v1.17.15: sharing is explicit. This path publishes
            # curated knowledge -- a success pattern is a method that
            # worked, and that is what the public tier is for. The
            # store refuses a fact it cannot see, so say so.
            visibility=('commons' if tier == 'public' else 'personal'),
        )
        fact_ids.append(canon_id)

    print(f'[astor] postmortem: lesson={is_lesson} strength={strength:.2f}')
    print(f'   tier={tier} fact_ids={fact_ids}')
    print(f'   kind={kind} importance=0.99 (forced, LESSON zone)')
    return 0


def cmd_recall(args) -> int:
    """Recall facts.

    v1.13.1 (2026-09-14, Ship G): --kinds filter for zone-prioritized recall.
    After getting semantic top-k from nest, optionally filter to only kinds
    in the user's zone list (e.g. user_preference + failure_pattern).
    """
    from .. import astor_nest  # wrapper from __init__.py (defaults tier='public')
    from ..nest.embeddings import astor_get_embedding_model
    from ..bus import astor_bus

    # 2026-08-16 fix: use the wrapper astor_nest() from astor_memory top-level
    # (defaults tier='public') rather than the lower-level (which requires tier).
    nest = astor_nest()
    model = astor_get_embedding_model()
    embeddings = list(model.embed([args.query]))
    query_emb = embeddings[0]

    # v1.13.1 (2026-09-14, Ship G): oversample by 4x when a kind filter is
    # given, so post-filter still gives ~top_k matches even if most candidates
    # land in the wrong zone. Cap at 100 to avoid runaway queries.
    # v1.17.39: --zone implies a kind filter too, so it must oversample as
    # well -- otherwise `--zone lesson` and `--kinds postmortem,lesson`
    # (the same kind set) returned different counts.
    _filtering = bool(args.kinds) or (
        getattr(args, 'zone', None) and args.zone != 'none')
    limit = min(args.top_k * 4, 100) if _filtering else args.top_k
    results = nest.search(query_emb, limit=limit)

    # v1.17.15: search the caller's own private bucket as well.
    # `am write` puts a personal fact in the user's private tier, and
    # a recall that reads only the public tier cannot see what was
    # just written -- the two commands did not compose. The tier
    # split is right; the recall just was not looking in the half of
    # the store that belongs to the caller.
    _priv_bus = None
    _recall_user = getattr(args, 'user', None)
    if _recall_user:
        try:
            from .._internal.acl import open_own_private as _own_priv
            _priv_bus = _own_priv(_recall_user)
            _priv_nest = astor_nest(tier='private', user_id=_recall_user)
            _priv_hits = _priv_nest.search(query_emb, limit=limit)
            if _priv_hits:
                _merged = {fid: sim for fid, sim in results}
                for fid, sim in _priv_hits:
                    if fid not in _merged or sim > _merged[fid]:
                        _merged[fid] = sim
                results = sorted(_merged.items(), key=lambda kv: -kv[1])[:limit]
        except Exception as e:
            print(f'[WARN] private recall failed: {e}',
                  file=sys.stderr, flush=True)

    # v1.15.4 (2026-09-22, jev pass e): opt-in jev relevance rerank.
    # When --jev-relevance=on, take the top-*N* hits and ask jev to score
    # them. Reorder by jev's relevance verdict. Errors degrade silently:
    # any exception in jev_call (timeout, missing typesafe_sdk, etc.) is
    # caught and the original hybrid ranking is returned unchanged.
    if getattr(args, 'jev_relevance', 'off') == 'on' and results:
        try:
            # Lazy import — jev_client lives in $ASTOR_SCRIPTS_DIR/jev/ (default: ~/astor-scripts/jev/), not
            # on the astor package path. Caller is responsible for adding
            # it to PYTHONPATH if they want live rerank.
            import importlib.util as _ilu
            import sys as _sys
            _jev_path = _sys.path
            # Try several candidate paths for the jev_client module.
            _scripts_dir = _os.environ.get('ASTOR_SCRIPTS_DIR') or _os.path.expanduser('~/astor-scripts')
            _candidates = [
                _os.path.join(_scripts_dir, 'jev'),
                _scripts_dir,
                _os.path.expanduser('~/astor-scripts'),  # legacy default
            ]
            _spec = None
            for _cand in _candidates:
                try:
                    _spec = _ilu.spec_from_file_location(
                        'jev_client', _cand + '/jev_client.py')
                    break
                except Exception:
                    continue
            if _spec and _spec.loader:
                _mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                # Build question for jev: ask for each top-K candidate,
                # is it relevant to the query?
                from ..bus import astor_bus as _bus_factory
                _bus = _bus_factory(tier='public')
                _top_n = min(len(results), max(args.top_k * 2, 10))
                _cand_ids = [r[0] for r in results[:_top_n]]
                _ph = ','.join('?' for _ in _cand_ids)
                _rows = _bus.conn.execute(
                    f"SELECT id, content FROM memory_canonical "
                    f"WHERE id IN ({_ph}) AND visibility = 'commons'",
                    _cand_ids,
                ).fetchall()
                _facts = {r[0]: (r[1] or '')[:200] for r in _rows}
                _state = {'query': args.query, 'candidates': [
                    {'id': fid, 'snippet': _facts.get(fid, '')}
                    for fid, _ in results[:_top_n]
                ]}
                _questions = {
                    'relevance': {
                        'type': 'choice',
                        'criteria': {
                            'top': 'highly relevant to the query',
                            'mid': 'somewhat relevant',
                            'low': 'not relevant / noise',
                        },
                    },
                }
                _jev_res = _mod.jev_call(_state, _questions, timeout=2.0, log=True)
                if not _jev_res.error and _jev_res.answers.get('relevance'):
                    _relevance = _jev_res.answers['relevance']
                    _value = _relevance.get('value', '') if isinstance(_relevance, dict) else ''
                    # 'top' → boost, 'mid' → keep, 'low' → demote
                    # For now we just record the call; full reorder is
                    # deferred to v1.15.5 — jev returns a SINGLE verdict for
                    # the whole candidate set, not per-candidate. Logging
                    # the call site gives us data to design per-candidate
                    # rerank in the next pass.
                    import os as _os
                    _scripts_dir = _os.environ.get('ASTOR_SCRIPTS_DIR') or _os.path.expanduser('~/astor-scripts')
                    _log = _os.path.join(_scripts_dir, 'logs', 'jev_recall_rerank.jsonl')
                    try:
                        with open(_log, 'a', encoding='utf-8') as _f:
                            import json as _json, time as _t
                            _f.write(_json.dumps({
                                'ts': _t.strftime('%Y-%m-%dT%H:%M:%S'),
                                'query': args.query,
                                'n_candidates': len(_cand_ids),
                                'verdict': _value,
                                'audit': _jev_res.audit,
                                'elapsed_ms': _jev_res.elapsed_ms,
                            }, ensure_ascii=False) + '\n')
                    except Exception:
                        pass
        except Exception:
            # Silent degrade: jev not installed / API down / import error →
            # return the original ranking untouched.
            pass

    # v1.13.1 Ship G: post-filter by --kinds if given. Build fact_kind map
    # by reading canonical directly (faster than re-querying nest).
    # v1.13.1 fix (post-Ship G): astor_bus() requires tier arg — legacy
    # single-file fallback was removed 2026-08-15. Default to 'public'
    # since --kinds is most useful for cross-user zone facts (which live
    # in public tier per the 3-zone architecture). If caller wants
    # private, they should query directly via astor_bus(tier='private', ...).
    kinds_filter = None
    # v1.15.1 (2026-09-22, Ship a): --zone shortcut. --kinds always wins
    # when both are passed (escape hatch); --zone wins when --kinds absent.
    # v1.15.2 (2026-09-22, Ship a): --zone default = 'success'; --zone=none
    # disables zone filtering (raw fact rows).
    if args.kinds:
        kinds_filter = set(k.strip() for k in args.kinds.split(',') if k.strip())
    elif getattr(args, 'zone', None) and args.zone != 'none':
        kinds_filter = set(k.strip() for k in ZONE_KINDS[args.zone].split(',') if k.strip())
    if kinds_filter and results:
        fact_ids = [r[0] for r in results]
        placeholders = ','.join('?' for _ in fact_ids)
        fact_kind_map = {}
        # v1.17.15: look in both tiers. A private fact has a kind too,
        # and the filter used to be blind to it -- a fact the caller
        # could recall but not filter.
        _buses = [astor_bus(tier='public')]
        if _priv_bus is not None:
            _buses.append(_priv_bus)
        for bus in _buses:
            try:
                # v1.13.1 fix (post-Ship G re-verification): AstorBus exposes
                # `conn` (sqlite3 connection) directly, not `_connect`. Use
                # the public attribute -- bus.conn is the canonical accessor
                # in astor_memory/bus/store.py:75.
                _c = bus.conn.cursor()
                for row in _c.execute(
                    f"SELECT id, kind FROM memory_canonical WHERE id IN ({placeholders})",
                    fact_ids,
                ).fetchall():
                    fact_kind_map[row[0]] = row[1]
            except Exception as e:
                print(f'[WARN] --kinds filter lookup failed: {e}',
                      file=sys.stderr, flush=True)
        results = [(fid, sim) for fid, sim in results
                   if fact_kind_map.get(fid) in kinds_filter]
        results = results[:args.top_k]

    if not results:
        print('No results found.')
        return 0
    print(f'[astor] Top {len(results)} results for "{args.query}":')
    for i, (fact_id, sim) in enumerate(results):
        print(f'  [{i+1}] fact_id={fact_id} similarity={sim:.3f}')
    return 0


def cmd_recall_auto(args) -> int:
    """Auto-classify an error / tool-output string into the right recall zone.

    v1.15.2 (2026-09-22, Ship b). Idea: instead of forcing the agent to
    guess which zone a problem maps to, paste the error message and let
    this command walk failure -> lesson -> success zones with the most
    informative tokens. First non-empty zone wins and is printed with a
    short hint of the top result.

    Usage:
        am recall-auto "<error message or tool output>"
        cat err.log | am recall-auto -

    Returns rc=0 on any zone hit, rc=2 on no hit (caller decides fallback).
    """
    import re
    import sys as _sys

    raw = args.text
    if raw == '-':
        raw = _sys.stdin.read()
    if not raw or not raw.strip():
        print('[recall-auto] empty input — pass an error string or pipe via stdin', file=_sys.stderr)
        return 2

    # v1.15.2 (2026-09-22, Ship b): token extractor — keep alphanumeric
    # runs of length >= 2, drop file paths, hex addresses, digits-only
    # tokens, and Python-style module refs. Goal is keywords that map to
    # semantic recall, not literal substring match.
    text = re.sub(r'[A-Za-z]:\\\S+|\S*[/\\]\S+\.\w{1,5}', ' ', raw)
    text = re.sub(r'0x[0-9a-fA-F]+', ' ', text)
    tokens = re.findall(r'[A-Za-z_][A-Za-z0-9_]{1,}', text)
    # Drop pure-numeric / pure-underscore noise and common stopwords.
    noise = {'the', 'and', 'for', 'with', 'from', 'this', 'that', 'have',
             'into', 'your', 'file', 'line', 'value', 'error', 'errors'}
    seen = set()
    keywords = []
    for t in tokens:
        if t.lower() in noise:
            continue
        if t in seen:
            continue
        seen.add(t)
        keywords.append(t)
        if len(keywords) >= 12:
            break
    if not keywords:
        print('[recall-auto] no usable keywords extracted from input', file=_sys.stderr)
        return 2
    query = ' '.join(keywords)

    # Walk failure -> lesson -> success. All-zones last as a catch-all.
    # Use top_k=3 per zone so we get a focused list to surface.
    zone_order = ['failure', 'lesson', 'success', 'all-zones']
    from .. import astor_nest as _astor_nest_fn
    from ..nest.embeddings import astor_get_embedding_model as _embed_fn
    nest = _astor_nest_fn()
    try:
        model = _embed_fn()
        emb = list(model.embed([query]))[0]
    except Exception as e:
        print(f'[recall-auto] embed failed: {e}', file=_sys.stderr)
        return 2

    for z in zone_order:
        kinds_set = set(ZONE_KINDS[z].split(','))
        # 4x oversample then filter to zone (matches cmd_recall pattern)
        raw_hits = nest.search(emb, limit=12)
        if not raw_hits:
            continue
        from ..bus import astor_bus as _astor_bus_fn
        bus = _astor_bus_fn(tier='public')
        ids = [r[0] for r in raw_hits]
        ph = ','.join('?' for _ in ids)
        kind_map = {}
        try:
            for row in bus.conn.cursor().execute(
                f'SELECT id, kind FROM memory_canonical WHERE id IN ({ph})', ids
            ).fetchall():
                kind_map[row[0]] = row[1]
        except Exception:
            pass
        in_zone = [(fid, sim) for fid, sim in raw_hits if kind_map.get(fid) in kinds_set]
        if in_zone:
            print(f'[recall-auto] zone={z} keywords="{query}"')
            print(f'[recall-auto] top {min(3, len(in_zone))} hits:')
            for fid, sim in in_zone[:3]:
                print(f'  fact_id={fid} similarity={sim:.3f}')
            return 0

    print(f'[recall-auto] no hits across failure/lesson/success for keywords="{query}"')
    return 2


def cmd_doctor(args) -> int:
    """Comprehensive health check.

    Checks: schema, canonical counts, embedding coverage, bot-binding.db,
    6 invariants, version.
    """
    import os
    from pathlib import Path
    # v1.16.76: psutil moved to [project.dependencies] (it is imported here
    # unconditionally, so it was always a runtime dep, not a dev extra). The
    # guard stays anyway: a health check that dies with a bare
    # ModuleNotFoundError tells the operator nothing about the thing they
    # asked it to check, and the memory/RSS lines are a nicety, not the point.
    try:
        import psutil
        process = psutil.Process()
    except Exception as _v1676_ps:
        process = None
        log(f"[doctor] process metrics unavailable ({_v1676_ps}); continuing")
    # v1.16.76: process may be None when psutil is unavailable — report the
    # check we can still make rather than dereferencing it.
    mem_mb = (process.memory_info().rss / 1024 / 1024) if process else None

    # v1.16.77: check the Visual C++ runtime BEFORE anything can crash on it.
    #
    # onnxruntime >= 1.21 will not import on a host whose vcruntime140_1.dll
    # predates the VS2022 toolchain, and the failure is a native fault
    # (exit 139) that Python cannot raise, catch, or trace — the process is
    # simply gone and the only visible symptom is a port that never listens.
    # Known upstream as microsoft/onnxruntime#16116, reported against Python
    # 3.8 through 3.13.
    #
    # Putting the check here means an operator finds out from `am doctor` —
    # which runs, unlike the server — instead of from a dead server.
    from .._vcruntime import _read_vcruntime_version, _VCRUNTIME_BACKLINK
    _v1677_ver, _v1677_old = _read_vcruntime_version()
    if _v1677_ver is None:
        print('   Visual C++ runtime: NOT FOUND in System32')
        print('      -> onnxruntime will not import; the server cannot start.')
        print(f'      -> install the x64 redistributable: {_VCRUNTIME_BACKLINK}')
    elif _v1677_old:
        print(f'   Visual C++ runtime: {_v1677_ver}  [TOO OLD for onnxruntime >= 1.21]')
        print('      -> the server will die with exit 139 at import, before it')
        print('         binds its port. This looks like a crash with no cause.')
        print(f'      -> fix: install the x64 redistributable: {_VCRUNTIME_BACKLINK}')
        print('         (the currently installed one is VS2019-era; onnxruntime')
        print('          needs VS2022-era 14.3x or newer)')
    else:
        print(f'   Visual C++ runtime: {_v1677_ver}  [ok]')

    # v1.16.77: a stale VC++ runtime is the one condition that makes the server
    # unstartable rather than merely unhealthy, so it gets its own exit code.
    # 2 is distinct from the 1 that means "installed but something's wrong",
    # which lets an installer or CI gate on it directly.
    _v1677_fatal = (_v1677_ver is None) or _v1677_old

    print(f'[astor] astor-memory v{__version__} health check')
    if process:
        print(f'   PID: {process.pid}  Memory RSS: {mem_mb:.1f} MB')
    else:
        print(f'   PID: {os.getpid()}  Memory RSS: n/a (psutil unavailable)')

    astor_dir = get_default_astor_dir()
    print(f'   ASTOR_DIR: {astor_dir}')
    bb_path = Path(astor_dir) / 'bot-binding.db'
    print(f'   bot-binding.db: {"EXISTS" if bb_path.exists() else "MISSING"} ({bb_path.stat().st_size if bb_path.exists() else 0} bytes)')

    # 9-db canonical + embedded counts
    try:
        from .._internal.acl_layout import get_db_path, Tier, Store, list_user_ids
        import sqlite3
        total_canon = 0
        total_emb = 0
        coverage = []
        locs = []
        locs.append(('source', Tier.SOURCE, None))
        locs.append(('admin', Tier.PRIVATE, 'admin'))
        # The users are the ones ON DISK, not four names typed in here.
        # A doctor that reports on alice/bob/carol/dave reports on
        # nobody: those are not users of this install, and every real
        # user is missing from the report.
        #
        # bot-binding.db is the SSoT for "who is a user": user_meta
        # with active = 1. The directories on disk include internal
        # ones (hook-audit, demo_external_agent, the acl probe) that
        # are not people, and the dashboard filters those out for the
        # same reason. So the report is built from user_meta, and the
        # disk is the fallback when there is no binding db to ask.
        users = []
        try:
            from .._internal.bot_binding import list_users
            users = [u.get('user_id') for u in list_users(active_only=True)
                     if u.get('user_id')]
        except Exception:
            users = []
        if not users:
            from .._internal.acl_layout import list_user_ids
            users = list_user_ids()
        for u in users:
            if u == 'admin':
                continue  # already listed above
            locs.append((u, Tier.PRIVATE, u))
        for label, tier, user_id in locs:
            try:
                bus_p = get_db_path(tier, Store.BUS, user_id)
                nest_p = get_db_path(tier, Store.NEST, user_id)
                if bus_p.exists():
                    c = sqlite3.connect(str(bus_p)).execute('SELECT COUNT(*) FROM memory_canonical').fetchone()[0]
                else:
                    c = 0
                if nest_p.exists():
                    e = sqlite3.connect(str(nest_p)).execute('SELECT COUNT(*) FROM embeddings').fetchone()[0]
                else:
                    e = 0
                total_canon += c
                total_emb += e
                ratio = f'{e/c*100:.0f}%' if c else 'n/a'
                coverage.append((label, c, e, ratio))
            except Exception as e_inner:
                coverage.append((label, '?', '?', f'ERR: {e_inner}'))
        print(f'   9-db canonical: {total_canon}, embedded: {total_emb}')
        for label, c, e, r in coverage:
            if isinstance(c, int):
                print(f'     {label:8s}: {c:5d} canonical, {e:5d} embedded ({r})')
            else:
                print(f'     {label:8s}: ERR')
        # The ratio above counts EVERY canonical row, including the
        # tombstoned ones. A tombstoned fact is not in the store -- it is
        # a fact that was written and then withdrawn -- and it has no
        # business in the denominator of "how much of what is stored can
        # be found by meaning". On this install that read 31% when every
        # live fact had a vector.
        #
        # And "embedded" counts embedding ROWS, not facts: a fact can
        # have a vector from more than one model (a 768-dim and a
        # 1024-dim one, from different eras), so the row count can
        # exceed the fact count and a ratio above 100% is not a
        # contradiction -- it is the wrong denominator and the wrong
        # numerator. The number that answers "can semantic recall find
        # what is stored" is facts-with-a-vector over live facts.
        live_canon = 0
        tomb = 0
        for label, tier, user_id in locs:
            try:
                bus_p = get_db_path(tier, Store.BUS, user_id)
                if not bus_p.exists():
                    continue
                co = sqlite3.connect(str(bus_p))
                try:
                    live_canon += co.execute(
                        'SELECT COUNT(*) FROM memory_canonical '
                        'WHERE COALESCE(tombstoned, 0) = 0').fetchone()[0]
                    tomb += co.execute(
                        'SELECT COUNT(*) FROM memory_canonical '
                        'WHERE COALESCE(tombstoned, 0) = 1').fetchone()[0]
                finally:
                    co.close()
            except Exception:
                continue
        # Distinct facts that have a vector AND are still live. A vector
        # for a tombstoned fact is a vector for a fact that was
        # withdrawn, and one for a fact that no longer exists at all is
        # a vector with nothing behind it. Neither counts as coverage.
        embedded_live = 0
        for label, tier, user_id in locs:
            try:
                bus_p = get_db_path(tier, Store.BUS, user_id)
                nest_p = get_db_path(tier, Store.NEST, user_id)
                if not (bus_p.exists() and nest_p.exists()):
                    continue
                co = sqlite3.connect(str(bus_p))
                try:
                    live_ids = {r[0] for r in co.execute(
                        'SELECT id FROM memory_canonical '
                        'WHERE COALESCE(tombstoned, 0) = 0')}
                finally:
                    co.close()
                co = sqlite3.connect(str(nest_p))
                try:
                    emb_ids = {r[0] for r in co.execute(
                        'SELECT DISTINCT fact_id FROM embeddings')}
                finally:
                    co.close()
                embedded_live += len(emb_ids & live_ids)
            except Exception:
                continue
        live_ratio = f'{embedded_live/live_canon*100:.0f}%' if live_canon else 'n/a'
        print(f'   live canonical: {live_canon} (+{tomb} tombstoned), '
              f'{embedded_live} live facts with a vector -> live coverage {live_ratio}')
    except Exception as e:
        print(f'   9-db check failed: {e}')

    # bot-binding invariants
    print()
    print('[astor] bot-binding.db invariants:')
    if bb_path.exists():
        # Inline check (avoid subprocess)
        import sqlite3
        con = sqlite3.connect(str(bb_path))
        problems = []
        # 1 TG/DC exactly 1 row
        for r in con.execute("SELECT platform_kind, COUNT(*) FROM platforms WHERE platform_kind IN ('telegram','discord','feishu','webchat') GROUP BY platform_kind HAVING COUNT(*) > 1"):
            problems.append(f'INV1: {r[0]} duplicated')
        # 5 enabled token non-empty
        for r in con.execute("SELECT platform_id FROM platforms WHERE enabled=1 AND (account_token IS NULL OR account_token='')"):
            problems.append(f'INV5: {r[0]} empty token')
        # 6 weixin base_url
        for r in con.execute("SELECT platform_id FROM platforms WHERE platform_kind='weixin' AND (base_url IS NULL OR base_url='')"):
            problems.append(f'INV6: {r[0]} no base_url')
        con.close()
        if not problems:
            print('   [OK] all 6 invariants pass')
        else:
            for p in problems:
                print(f'   [ERR] {p}')
    else:
        print('   [WARN] no bot-binding.db (run `am platform ...` to initialize)')

    # version check
    print()
    print(f'   astor-memory version: {__version__}')

    # v1.16.79: unroutable user_meta values — ONLY when explicitly asked.
    #
    # This ran unconditionally at first, which meant every `am doctor` opened a
    # second SQLite handle to bot-binding.db that the rest of the command had
    # no reason to touch. Two handles to one file is the precondition for the
    # "database is locked" / "Cannot operate on a closed database" family of
    # errors (astor R-class 12953), and it broke two tests in the full suite
    # that pass in isolation — a check nobody asked for should not be able to
    # destabilise the command they did ask for.
    if getattr(args, 'migrate_user_meta', False):
        try:
            from .._internal.bot_binding import (
                scan_user_meta_values, migrate_user_meta_values,
            )
            _v1679_scan = scan_user_meta_values()
            if _v1679_scan['bad_tier'] or _v1679_scan['bad_plan']:
                print(f'[WARN]  user_meta: {_v1679_scan["checked"]} users checked, '
                      f'{len(_v1679_scan["bad_tier"])} with an unroutable '
                      f'default_tier and {len(_v1679_scan["bad_plan"])} with '
                      f'an unroutable subscription_plan.')
                for u, v in _v1679_scan['bad_tier']:
                    print(f'         default_tier={v!r} for user {u!r}')
                for u, v in _v1679_scan['bad_plan']:
                    print(f'         subscription_plan={v!r} for user {u!r}')
                if getattr(args, 'apply', False):
                    _v1679_mig = migrate_user_meta_values(dry_run=False)
                    print(f'[OK]    repaired {_v1679_mig["default_tier"]} '
                          f'default_tier and {_v1679_mig["subscription_plan"]} '
                          f'subscription_plan values.')
                else:
                    print('         (dry run — re-run with --apply to write)')
            else:
                print(f'[OK]    user_meta: all routing values valid '
                      f'({_v1679_scan["checked"]} users)')
        except Exception as _v1679_umeta:
            print(f'[WARN]  user_meta check failed: {_v1679_umeta}')

    return 0


def cmd_config(args) -> int:
    """View / modify config."""
    cfg = load_config()
    if args.action == 'show':
        import json
        print(json.dumps(cfg, indent=2))
    elif args.action == 'get':
        # Navigate dotted key
        parts = args.key.split('.') if args.key else []
        val = cfg
        for p in parts:
            val = val.get(p, {}) if isinstance(val, dict) else None
        print(val)
    elif args.action == 'set':
        if not args.key or args.value is None:
            print('Usage: am config set <key> <value>')
            return 1
        from ..config import save_config
        # Navigate / set
        parts = args.key.split('.')
        target = cfg
        for p in parts[:-1]:
            target = target.setdefault(p, {})
        target[parts[-1]] = args.value
        save_config(cfg)
        print(f'[OK] Set {args.key} = {args.value}')
    else:
        print(f'Unknown action: {args.action}')
        return 1
    return 0


def _recheck_after_fix() -> bool:
    """Re-test the native stack after an automatic repair. Returns still_blocked.

    The installer's own exit code is not taken at face value: it can report
    success while the running process is still mapped against the previous
    DLLs, and onnxruntime's import is the only thing that settles it. That
    import is safe to attempt here precisely because the VC++ runtime is now
    known to be current — that was the crash precondition.
    """
    import platform
    if platform.system() != 'Windows':
        return False
    try:
        import onnxruntime as _ort
        print(f'       re-check: onnxruntime {_ort.__version__} imports successfully')
        return False
    except Exception as _e:
        print(f'       re-check: onnxruntime still fails ({_e})')
        if 'vcruntime140_1.dll' in str(_e) or 'DLL load failed' in str(_e):
            print('       This process is still running against the old DLL.')
            print('       Restart Windows, then re-run `am preflight`.')
        return True


def _probe_subprocess(code: str, timeout: int = 60):
    """Run an import probe in a child process. Returns (ok, detail).

    v1.16.79: on a host with a stale Visual C++ runtime, importing numpy or
    onnxruntime is a NATIVE fault (access violation). A native fault cannot be
    caught, so an in-process try/except around it protects nothing — the
    parent dies at exit 139 with no output, which is exactly the failure this
    command exists to prevent.

    A child process can die safely. Its exit code is readable, and the parent
    survives to print a diagnosis and continue to the repair path.
    """
    import subprocess
    import sys as _sys
    try:
        p = subprocess.run([_sys.executable, "-c", code],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"probe timed out after {timeout}s"
    except Exception as _e:
        return False, f"probe could not run: {_e}"
    if p.returncode == 0:
        return True, (p.stdout or "").strip().splitlines()[-1] if p.stdout else "ok"
    detail = (p.stderr or "").strip().splitlines()
    # Windows reports 0xC0000005 as a negative return code under CPython.
    if p.returncode in (-1073741819, 139):
        return False, ("native access violation in the child probe "
                       "(exit 139) — the Visual C++ runtime above is the cause")
    return False, detail[-1] if detail else f"exit {p.returncode}"


def cmd_preflight(args) -> int:
    """v1.16.77: host-capability check, safe to run anywhere.

    Deliberately narrow and dependency-free. It answers exactly one question
    — "will the server start on this machine?" — before any of the moving
    parts (databases, models, agents) are involved. Everything it prints is
    actionable, and it never guesses: an unreadable value is reported as
    unreadable rather than assumed good.

    Exit codes, chosen so a script can branch on them:
        0  ready
        2  blocked — astor cannot start, and the reason is printed
    """
    import platform
    import sys as _sys

    print('[astor] host preflight')
    print(f'   python     : {platform.python_version()}  ({sys.executable})')
    print(f'   platform   : {platform.system()} {platform.release()} {platform.machine()}')
    blocked = False

    # --- native embedding stack ------------------------------------------------
    # The one that kills installs silently. onnxruntime >= 1.21 needs a
    # VS2022-generation VC++ runtime; on a VS2019-era one the import is a
    # native fault (exit 139) with no traceback, and the server dies before it
    # binds a port. Upstream microsoft/onnxruntime#16116.
    from .._vcruntime import _read_vcruntime_version, _VCRUNTIME_BACKLINK
    _ver, _old = _read_vcruntime_version()
    if getattr(args, 'simulate_vcruntime', None):
        # Used by the test suite and by anyone who wants to see what the
        # blocked path actually prints. Without it, verifying the message means
        # downgrading a working machine's VC++ runtime, which is not a test
        # anyone should run on their production host.
        _ver = str(args.simulate_vcruntime)
        _old = tuple(int(x) for x in _ver.split('.')[:2]) < (14, 31)
        print(f'   (simulating vcruntime140_1.dll = {_ver})')
    if _ver is None:
        print('   VC++ runtime: MISSING')
        print('      BLOCKER — onnxruntime cannot import. Install the x64')
        print(f'      redistributable: {_VCRUNTIME_BACKLINK}')
        blocked = True
    elif _old:
        print(f'   VC++ runtime: {_ver}  [TOO OLD]')
        print('      BLOCKER — onnxruntime >= 1.21 needs 14.31+ (VS2022). With this')
        print('      DLL the server dies at import with exit 139 and no traceback.')
        print(f'      fix: {_VCRUNTIME_BACKLINK}')
        blocked = True
    else:
        print(f'   VC++ runtime: {_ver}  [ok]')

    # v1.16.79: DO NOT import onnxruntime here while the runtime is unverified.
    #
    # v1.16.78 had this block before the repair step, guarded by a comment
    # that said the import must only happen "once the runtime is known good" —
    # and then performed it unconditionally. On exactly the machine it was
    # written for, `import onnxruntime` is a native access violation: control
    # never returns to the interpreter, the try/except never fires, and the
    # process is gone at exit 139 before reaching the --fix branch below. The
    # repair code was unreachable on every host that needed it.
    #
    # The ordering is the whole point: repair the runtime FIRST, then let the
    # import act as the confirmation that the repair worked.
    _v1679_verified_runtime = (_ver is not None) and not _old
    if _v1679_verified_runtime:
        # Safe now: a current runtime means the crash precondition is absent,
        # so this import raises a catchable exception if anything is still
        # wrong rather than killing the process.
        # Probed out-of-process for the same reason as numpy: even with a
        # current runtime, a broken wheel can still fault natively, and this
        # command must survive that in order to report it.
        _v1679_ort = _probe_subprocess("import onnxruntime; print(onnxruntime.__version__)")
        if _v1679_ort[0]:
            print(f'   onnxruntime : {_v1679_ort[1]}  [ok]')
        else:
            print(f'   onnxruntime : FAILED TO IMPORT — {_v1679_ort[1]}')
            print('      The VC++ runtime is current, so this is the wheel.')
            print('      pip install --force-reinstall --no-cache-dir onnxruntime')
            blocked = True
    else:
        print('   onnxruntime : not tested — the Visual C++ runtime above is the blocker')
        print('                  (importing it now would crash this process)')

    # numpy ships its own compiled extensions but depends on the same
    # redistributable, so it is subject to the same crash precondition. Probe
    # it in a subprocess rather than in-process: if it does fault natively,
    # losing this process is survivable (the operator has already been told
    # what is wrong above), whereas taking it down loses the fix path.
    _v1679_np = _probe_subprocess("import numpy; print(numpy.__version__)")
    if _v1679_np[0] is True:
        print(f'   numpy       : {_v1679_np[1]}  [ok]')
    else:
        print(f'   numpy       : FAILED — {_v1679_np[1]}')
        blocked = True

    # v1.16.78: offer the repair rather than only describing it. The whole
    # point is that an operator staring at a dead server should not have to
    # know that a system DLL is the cause.
    if blocked and getattr(args, 'fix', False):
        from .._vcruntime import install_vcredist
        print()
        print('[fix] attempting automatic repair...')
        result = install_vcredist(dry_run=False)
        status = result.get('status')
        detail = result.get('detail', '')
        print(f'       status: {status}')
        if detail:
            print(f'       {detail}')
        if status in ('installed', 'needs_reboot'):
            print()
            print('[fix] the Visual C++ redistributable is now current.')
            print('       Re-run `am preflight` after restarting Windows; this')
            print('       process is still mapped against the previous DLL.')
            return 2
        if status == 'already_current':
            blocked = _recheck_after_fix()
        else:
            print()
            print('[fix] automatic repair did not complete. Manual fallback:')
            print(f'       {_VCRUNTIME_BACKLINK}')
            print('       Download the x64 package, install it, restart Windows,')
            print('       then re-run `am preflight`.')

    print()
    if blocked:
        print('[BLOCKED] astor cannot start on this host yet. Fix the item(s)')
        print('           marked BLOCKER above, then re-run `am preflight`.')
        return 2
    print('[READY] the host can run astor. Next: `am doctor` for full health.')
    return 0


def cmd_install(args) -> int:
    """Install Astor-Memory into another agent (per Plan Insight 18)."""
    from pathlib import Path
    from ..installer import astor_install
    from ..installer.registry import astor_verify_agent

    agent_dir = Path(args.agent_dir).expanduser()

    if args.mode == 'verify':
        report = astor_verify_agent(args.ide)
        print(f"Agent: {report['agent']}")
        print(f"Tier: {report['tier']} — {report.get('tier_meaning', report.get('reason', ''))}")
        if report['supported']:
            print(f"Modes supported: {', '.join(report['modes_supported'])}")
            print(f"Recommended: --mode={report['recommended_mode']}")
        else:
            print(f"Reason: {report['reason']}")
        return 0 if report['supported'] else 1

    result = astor_install(args.ide, agent_dir, args.mode)

    if 'error' in result:
        print(f"[ERR] {result['error']}")
        if 'report' in result:
            print('   Verify report:')
            print(f"   {result['report']}")
        return 1

    if 'fallback' in result:
        print(f"[WARN]  {result['note']}")


    final = result.get('result', result)
    print(f"Agent: {final['agent']}")
    print(f"Mode: {final['mode']}")
    print(f"Tier: {final['tier']}")
    if not final.get('changes'):
        print('No file changes planned.')
    else:
        print(f"Changes ({len(final['changes'])}):")
        for ch in final['changes']:
            action = ch.get('action', '?')
            path = ch.get('path', '?')
            exec_ = ' (executable)' if ch.get('executable') else ''
            print(f"  [{action}] {path}{exec_}")
    if final.get('notes'):
        print('Notes:')
        for note in final['notes']:
            print(f"  - {note}")

    if final.get('requires_restart'):
        print('[WARN]  Restart required for changes to take effect.')

    if not args.apply:
        print('(Dry-run. Pass --apply to write files.)')
    else:
        # Actually write files
        for ch in final.get('changes', []):
            p = Path(ch['path'])
            p.parent.mkdir(parents=True, exist_ok=True)
            if ch.get('action') == 'create':
                p.write_text(ch['content'], encoding='utf-8')
                if ch.get('executable'):
                    p.chmod(0o755)
                print(f"  [OK] Wrote {p}")
            elif ch.get('action') in ('append', 'patch_or_create'):
                if p.exists():
                    existing = p.read_text(encoding='utf-8')
                    if ch['content'].strip() not in existing:
                        with open(p, 'a', encoding='utf-8') as f:
                            f.write(ch['content'])
                        print(f"  [OK] Appended {p}")
                    else:
                        print(f"  �️  Already present in {p}")
                else:
                    p.write_text(ch['content'], encoding='utf-8')
                    print(f"  [OK] Created {p}")
    return 0


def cmd_reembed(args) -> int:
    """Re-compute embeddings for canonical facts that don't have one yet.

    Used after `am migrate` (legacy data doesn't have embeddings in new format).
    Idempotent: skips facts that already have an embedding for current model.

    9-db mode (turn 2026-08-15): walks each (tier, user_id) combination, opens
    the corresponding bus + nest via `astor_bus_for(tier, user_id)`,
    `astor_nest_for(tier, user_id)`. Reads facts from bus, writes embeddings
    to nest, all under ACL check.
    """
    from .._internal.acl import astor_init_acl, astor_check_write
    from .._internal.acl_layout import (
        Tier, Store, get_db_path, list_user_ids,
    )

    # CLI must run as admin (re-embedding is system-wide).
    # Allow actor='am_cli' for stand-alone `am` invocations.
    try:
        astor_init_acl(actor='admin:admin', role='admin', tier='public')
    except Exception:
        pass

    from ..nest.embeddings import astor_get_embedding_model, astor_get_model_name_for_ram

    model_name = astor_get_model_name_for_ram()
    model = astor_get_embedding_model()

    # Enumerate all (tier, user_id) pairs.
    targets = []
    for tier in (Tier.PUBLIC, Tier.SOURCE):
        targets.append((tier, None))
    for user_id in list_user_ids():
        targets.append((Tier.PRIVATE, user_id))

    grand_total = 0
    for tier, user_id in targets:
        # v1.17.76: writing into a private scope needs the OWNER
        # identity -- the same invariant the write path established in
        # v1.17.36. Without it the check raises for every private tier
        # and the whole tier is skipped. That is where most of the
        # facts live, and it is where every fact missing an embedding
        # lived: `am reembed` reported "0 facts" while skipping all of
        # them, because the tiers it did reach had nothing to do.
        try:
            if tier.value == 'private' and user_id:
                from .._internal.acl import own_private_scope as _own_scope
                with _own_scope(user_id):
                    astor_check_write(tier.value, user_id)
            else:
                astor_check_write(tier.value, user_id)
        except Exception as e:
            # Name the skip. A silent skip reads as "nothing to do",
            # which is how a repair command reports success having
            # repaired nothing.
            print(f'[astor] [{tier.value}/{user_id or "-"}] skipped: {e}')
            continue

        bus_path = get_db_path(tier, Store.BUS, user_id)
        nest_path = get_db_path(tier, Store.NEST, user_id)
        if not bus_path.exists() or not nest_path.exists():
            continue

        import sqlite3 as _sq
        bus_con = _sq.connect(str(bus_path))
        nest_con = _sq.connect(str(nest_path))
        # Apply nest schema if it's still empty (no embeddings table)
        from ..nest.schema import astor_init_nest_schema
        try:
            astor_init_nest_schema(nest_con)
        except Exception:
            pass

        rows = bus_con.execute(
            "SELECT id, content FROM memory_canonical WHERE tombstoned = 0"
        ).fetchall()
        if not rows:
            bus_con.close(); nest_con.close()
            continue

        existing = set(r[0] for r in nest_con.execute(
            "SELECT fact_id FROM embeddings"
        ).fetchall())
        to_embed = [(fid, content) for fid, content in rows if fid not in existing]

        if args.limit:
            # Honor limit across the entire run; only first N unprocessed
            remaining = args.limit - grand_total
            if remaining <= 0:
                bus_con.close(); nest_con.close()
                continue
            to_embed = to_embed[:remaining]

        if not to_embed:
            bus_con.close(); nest_con.close()
            continue

        where = f'{tier.value}/{user_id or "-"}'
        print(f'[astor] [{where}] re-embedding {len(to_embed)} facts (batch={args.batch_size})...')

        n_done = 0
        for i in range(0, len(to_embed), args.batch_size):
            batch = to_embed[i:i+args.batch_size]
            texts = [content for fid, content in batch]
            try:
                embeddings = list(model.embed(texts))
                for (fid, content), emb in zip(batch, embeddings):
                    # Store into nest at this tier/user
                    emb_bytes = bytes(np.asarray(emb).astype('float32').tobytes())
                    embedding_dim = len(emb)
                    user_id_for_nest = user_id or '_system'
                    tier_str = tier.value
                    try:
                        nest_con.execute(
                            """INSERT OR REPLACE INTO embeddings
                               (fact_id, embedding, model_name, dim, user_id, tier, publishable)
                               VALUES (?, ?, ?, ?, ?, ?, 0)""",
                            (fid, emb_bytes, model_name, embedding_dim,
                             user_id_for_nest, tier_str),
                        )
                        n_done += 1
                    except Exception:
                        pass
                nest_con.commit()
                print(f'   ... {n_done}/{len(to_embed)} done')
            except Exception as e:
                print(f'   Batch {i}-{i+len(batch)} failed: {e}')
                continue
        grand_total += n_done
        bus_con.close(); nest_con.close()

    print(f'[OK] Re-embedded {grand_total} facts across all tiers')
    return 0


def cmd_mm_list(args):
    """List mental_model facts for tier."""
    import sqlite3 as _sq
    from astor_memory.nest.mental_models import list_mental_models as _mm_list
    from pathlib import Path as _P
    import os as _os
    _tier = getattr(args, 'tier', 'public') or 'public'
    _user = getattr(args, 'user_id', None)
    _rt_dir = str(get_default_astor_dir())
    if _tier.startswith('private'):
        _bus_db = str(_P(_rt_dir) / "users" / (_user or 'admin') / "memory" / f"astor_bus_{_user or 'admin'}.db")
    else:
        _bus_db = str(_P(_rt_dir) / _tier / "memory" / f"astor_bus_{_tier}.db")
    if not _os.path.exists(_bus_db):
        print(f"   bus db not found: {_bus_db}")
        return 1
    # v1.15.36: use bus instance (not raw conn — list_mental_models
    # signature changed to take bus).
    from astor_memory.bus import astor_bus as _mm_bus_factory
    _bus = _mm_bus_factory(tier=_tier, user_id=_user)
    _items = _mm_list(_bus, tier=_tier, user_id=_user)
    if not _items:
        print(f"   no mental_models for tier={getattr(args, 'tier', 'public')} user={getattr(args, 'user_id', None)}")
        if _v1677_fatal:
            print()
            print('[FATAL] the Visual C++ runtime is the blocker above — the')
            print('        server cannot start until it is updated. Everything')
            print('        else in this report is moot until then.')
            return 2
        return 0
    print(f"   {len(_items)} mental_model(s):")
    for _mm in _items:
        print(f"   - fid={_mm.fact_id} conf={_mm.confidence:.2f} updated={_mm.updated_at}")
        print(f"     Q: {_mm.question}")
        print(f"     A: {_mm.answer[:120]}{'...' if len(_mm.answer) > 120 else ''}")
    return 0


def cmd_mm_rebuild(args):
    """Upsert a mental_model (tombstones prior)."""
    import sqlite3 as _sq
    from astor_memory.nest.mental_models import upsert_mental_model, _ensure_sources_table
    from pathlib import Path as _P
    import os as _os
    _rt_dir = str(get_default_astor_dir())
    _tier = getattr(args, 'tier', 'public')
    _user = getattr(args, 'user_id', None)
    if _tier.startswith('private'):
        _bus_db = str(_P(_rt_dir) / "users" / (_user or 'admin') / "memory" / f"astor_bus_{_user or 'admin'}.db")
    else:
        _bus_db = str(_P(_rt_dir) / _tier / "memory" / f"astor_bus_{_tier}.db")
    if not _os.path.exists(_bus_db):
        print(f"   bus db not found: {_bus_db}")
        return 1
    # v1.15.36: pass bus instance (handles append_event + insert_candidate
    # + promote_candidate plumbing automatically).
    from astor_memory.bus import astor_bus as _mm_bus_factory
    _bus = _mm_bus_factory(tier=_tier, user_id=_user)
    _ensure_sources_table(_bus.conn)
    _fid = upsert_mental_model(
        _bus,
        question=args.question,
        answer=args.answer,
        tier=_tier,
        user_id=_user,
        confidence=getattr(args, 'confidence', 0.7),
        source_facts=getattr(args, 'source_fact', []) or [],
    )
    print(f"   upserted mental_model fid={_fid} Q='{args.question}'")
    return 0



def cmd_kp_upsert(args):
    """Upsert a knowledge_page (tombstones prior same-slug)."""
    from pathlib import Path as _P
    import os as _os
    from astor_memory.bus import astor_bus as _kp_bus_factory
    from astor_memory.nest.knowledge_pages import (
        upsert_knowledge_page as _kp_upsert,
    )
    _tier = getattr(args, 'tier', 'public')
    _user = getattr(args, 'user_id', None)
    _bus = _kp_bus_factory(tier=_tier, user_id=_user)
    _parent_ids_raw = getattr(args, 'parent_ids', '') or ''
    _parent_ids = [int(p) for p in _parent_ids_raw.split(',') if p.strip().isdigit()]
    _fid = _kp_upsert(
        _bus,
        slug=args.slug, title=args.title, body=args.body,
        tier=_tier, user_id=_user,
        parent_fact_ids=_parent_ids,
        confidence=getattr(args, 'confidence', 0.7),
    )
    print(f"   upserted knowledge_page fid={_fid} slug='{args.slug}' "
          f"parents={len(_parent_ids)}")
    return 0


def cmd_kp_list(args):
    """List knowledge_pages for tier."""
    from pathlib import Path as _P
    import os as _os
    from astor_memory.bus import astor_bus as _kp_bus_factory
    from astor_memory.nest.knowledge_pages import (
        list_knowledge_pages as _kp_list,
    )
    _tier = getattr(args, 'tier', 'public')
    _user = getattr(args, 'user_id', None)
    _bus = _kp_bus_factory(tier=_tier, user_id=_user)
    _pages = _kp_list(_bus, tier=_tier, user_id=_user)
    if not _pages:
        print(f"   no knowledge_pages for tier={_tier} user={_user}")
        return 0
    print(f"   {len(_pages)} knowledge_page(s):")
    for _p in _pages:
        print(f"   - fid={_p.fact_id} slug='{_p.slug}' title='{_p.title}' "
              f"parents={len(_p.parent_fact_ids)} updated={_p.updated_at}")
    return 0


def cmd_kp_get(args):
    """Get a knowledge_page by slug."""
    from astor_memory.bus import astor_bus as _kp_bus_factory
    from astor_memory.nest.knowledge_pages import (
        get_knowledge_page as _kp_get,
        get_linked_facts as _kp_linked,
    )
    _tier = getattr(args, 'tier', 'public')
    _user = getattr(args, 'user_id', None)
    _bus = _kp_bus_factory(tier=_tier, user_id=_user)
    _p = _kp_get(_bus, args.slug, tier=_tier, user_id=_user)
    if _p is None:
        print(f"   knowledge_page slug='{args.slug}' not found")
        return 1
    print(f"--- {_p.title} (slug={_p.slug}) ---")
    print(_p.body)
    print()
    _linked = _kp_linked(_bus, _p)
    if _linked:
        print(f"Linked facts ({len(_linked)}):")
        for _lf in _linked:
            print(f"  fid={_lf['fact_id']} {_lf['content']}")
    return 0


def cmd_cascade_replay(args) -> int:
    """v1.2.0: Replay pending cascade write queue (embed failures).

    v1.10.8 (2026-08-26): iterate every (tier, user_id) combination.
    """
    from ..bus import astor_bus, cascade as _cascade
    from .._internal.acl_layout import enumerate_scopes_for_actor
    scopes = enumerate_scopes_for_actor()
    limit = int(getattr(args, 'limit', 100) or 100)
    max_attempts = int(getattr(args, 'max_attempts', 5) or 5)
    aggregate = {'processed': 0, 'succeeded': 0, 'failed': 0,
                 'still_pending': 0, 'results': [], 'by_scope': []}
    for tier, user_id in scopes:
        bus = astor_bus(tier=tier, user_id=user_id)
        per_scope = _cascade.replay_pending(bus, limit=limit, max_attempts=max_attempts)
        for k in ('processed', 'succeeded', 'failed', 'still_pending'):
            aggregate[k] += per_scope.get(k, 0)
        aggregate['results'].extend(per_scope.get('results', []))
        aggregate['by_scope'].append({'tier': tier, 'user_id': user_id, **per_scope})
    import json as _json
    print(_json.dumps(aggregate, indent=2, ensure_ascii=False))
    if aggregate['failed'] > 0:
        print(f"[cascade] {aggregate['failed']} row(s) still failing; check "
              "`am cascade stats` and recent log entries.", file=__import__('sys').stderr)
    return 0


def cmd_cascade_stats(args) -> int:
    """v1.2.0: Show cascade queue counts (all scopes, v1.10.8)."""
    from ..bus import astor_bus, cascade as _cascade
    from .._internal.acl_layout import enumerate_scopes_for_actor
    scopes = enumerate_scopes_for_actor()
    aggregate = {
        'pending': 0, 'processing': 0, 'succeeded': 0, 'failed': 0,
        'last_attempt_at': None, 'by_scope': [],
    }
    import json as _json
    for tier, user_id in scopes:
        try:
            bus = astor_bus(tier=tier, user_id=user_id)
            stats = _cascade.stats(bus)
        except Exception as e:
            stats = {'error': str(e)}
        aggregate['pending'] += stats.get('pending', 0)
        aggregate['processing'] += stats.get('processing', 0)
        aggregate['succeeded'] += stats.get('succeeded', 0)
        aggregate['failed'] += stats.get('failed', 0)
        last = stats.get('last_attempt_at')
        if last and (aggregate['last_attempt_at'] is None or last > aggregate['last_attempt_at']):
            aggregate['last_attempt_at'] = last
        aggregate['by_scope'].append({'tier': tier, 'user_id': user_id, **stats})
    print(_json.dumps(aggregate, indent=2, ensure_ascii=False))
    return 0

def cmd_cascade_requeue(args) -> int:
    """v1.10.8 (2026-08-26): requeue failed cascade rows after recovery."""
    from ..bus import astor_bus, cascade as _cascade
    from .._internal.acl_layout import enumerate_scopes_for_actor
    row_id = getattr(args, 'row_id', None)
    threshold = int(getattr(args, 'max_attempts_threshold', 5) or 5)
    aggregate = {'requeued': [], 'by_scope': []}
    if row_id is not None:
        for tier, user_id in enumerate_all_scopes():
            bus = astor_bus(tier=tier, user_id=user_id)
            res = _cascade.requeue(bus, row_id=int(row_id))
            if res.get('ok'):
                aggregate['requeued'].extend(res.get('requeued', []))
                aggregate['by_scope'].append({'tier': tier, 'user_id': user_id, **res})
                break
    else:
        for tier, user_id in enumerate_all_scopes():
            bus = astor_bus(tier=tier, user_id=user_id)
            res = _cascade.requeue(bus, all_failed=True,
                                    max_attempts_threshold=threshold)
            aggregate['requeued'].extend(res.get('requeued', []))
            aggregate['by_scope'].append({'tier': tier, 'user_id': user_id, **res})
    import json as _json
    print(_json.dumps(aggregate, indent=2, ensure_ascii=False))
    return 0


def cmd_reflection_run(args) -> int:
    """v1.2.2: Run episodic reflection (merge + tombstone).

    Finds clusters of similar canonical facts in a tier, merges them
    into a single winner + tombstones losers. First_admin only (destructive).
    """
    from ..bus import astor_bus
    from ..nest import reflection as _reflection
    tier = getattr(args, 'tier', 'public') or 'public'
    user_id = getattr(args, 'user_id', None) or None
    min_size = int(getattr(args, 'min_size', 2) or 2)
    max_clusters = int(getattr(args, 'max_clusters', 50) or 50)
    kinds_raw = getattr(args, 'kinds', None)
    kinds = None
    if kinds_raw:
        kinds = [k.strip() for k in kinds_raw.split(',') if k.strip()]
    bus = astor_bus(tier=tier, user_id=user_id)
    result = _reflection.run_reflection(
        bus, tier=tier, user_id=user_id,
        min_size=min_size, max_clusters=max_clusters, kinds=kinds,
        actor='cli',
    )
    import json as _json
    print(_json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_auto_link_backfill(args) -> int:
    """v1.2.3: Backfill auto-link edges for existing facts.

    Reads the most recent N non-tombstoned facts in a tier, runs
    auto_link_for_fact on each, returns aggregate counts. Idempotent —
    re-running finds 0 new edges (existing parent_fact_ids already
    contain the discovery).
    """
    from ..bus import astor_bus
    from ..nest import auto_link as _auto_link
    tier = getattr(args, 'tier', 'public') or 'public'
    user_id = getattr(args, 'user_id', None) or None
    limit = int(getattr(args, 'limit', 500) or 500)
    cosine_threshold = float(getattr(args, 'cosine_threshold', 0.85) or 0.85)
    max_links = int(getattr(args, 'max_links_per_fact', 5) or 5)
    bus = astor_bus(tier=tier, user_id=user_id)
    result = _auto_link.backfill_all(
        bus, tier=tier, user_id=user_id,
        cosine_threshold=cosine_threshold,
        max_links_per_fact=max_links,
        limit=limit,
    )
    import json as _json
    print(_json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def cmd_cascade_purge(args) -> int:
    """v1.2.0: Delete old cascade rows by status + age (all scopes, v1.10.8)."""
    from ..bus import astor_bus, cascade as _cascade
    from .._internal.acl_layout import enumerate_scopes_for_actor
    status = str(getattr(args, 'status', 'succeeded'))
    older_than_days = int(getattr(args, 'older_than_days', 7) or 7)
    total = 0
    for tier, user_id in enumerate_all_scopes():
        bus = astor_bus(tier=tier, user_id=user_id)
        total += _cascade.purge(bus, status=status, older_than_days=older_than_days)
    print(f"[cascade] purged {total} row(s) across all scopes")
    return 0


def cmd_mcp_serve(args) -> int:
    """v1.1: Minimal MCP stdio server (JSON-RPC 2.0 over stdin/stdout).

    Implements the smallest subset of MCP needed to be useful as an astor
    tool provider:
      - initialize              -> server info + capabilities
      - tools/list              -> expose astor_recall, astor_write, astor_status
      - tools/call              -> dispatch to existing helpers
      - notifications/cancelled -> graceful exit

    No external deps. Run via `am mcp serve` (default transport=stdio).
    Claude Desktop / Cursor can launch this as a subprocess to gain access
    to astor memory through MCP. Per Plan v1.1 MCP integration.

    P2-fix (2026-08-16): Python 3.11 on Windows returns EOF immediately on
    subprocess stdin pipe, so readline() can't probe readiness. Use
    PeekNamedPipe via ctypes to poll for data without blocking. This is a
    known Windows + py3.11 subprocess issue (fixed in py3.12).
    """
    import sys as _sys
    import json as _json
    import threading as _threading
    from types import SimpleNamespace
    import time as _time
    import ctypes as _ctypes

    def _send(obj):
        """Emit one JSON-RPC response.

        The MCP stdio spec is newline-delimited JSON: one complete JSON
        object per line. The previous implementation wrapped every
        response in LSP-style "Content-Length: N\r\n\r\n" headers,
        which is a different protocol -- hosts that follow the spec parse
        one line and fail on a header. stderr stays clean because a host
        treats any non-JSON stdout byte as a protocol error.
        """
        line = _json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
        _sys.stdout.buffer.write(line)
        _sys.stdout.buffer.flush()

    def _read_message():
        """Read one MCP message from stdin.

        v1.16.76 (2026-10-16): the previous implementation polled
        `_pipe_ready()`, which called PeekNamedPipe on sys.stdin's fd.
        On Windows that call returns ok=0 for a pipe Python created, the
        fallback compared tell() against fstat().st_size (both 0 for a
        pipe, which has no size), so `_pipe_ready` returned False forever
        and the server sat in its 60s deadline loop then exited silently.
        Verified: no response to either LSP-style Content-Length framing
        or the newline-delimited framing the MCP spec actually uses.

        Blocking readline() is correct here and needs no readiness probe:
        an MCP host writes one complete request and waits, and the
        process lifetime belongs to the host. `initialized` and other
        notifications legitimately have no `id`, so they are skipped
        rather than answered.

        Both framings are accepted, because hosts differ: newline-JSON is
        what the MCP spec specifies, while Content-Length headers are
        what some clients still emit.
        """
        import re as _re

        deadline = _time.time() + 300.0
        while _time.time() < deadline:
            try:
                raw = _sys.stdin.buffer.readline()
            except Exception:
                return None
            if not raw:
                return None# EOF: host closed the pipe
            stripped = raw.strip()
            if not stripped:
                continue

            # LSP-style: "Content-Length: N"
            m = _re.match(rb'Content-Length:\s*(\d+)', stripped, _re.I)
            if m:
                body = b""
                want = int(m.group(1))
                while len(body) < want:
                    chunk = _sys.stdin.buffer.read(want - len(body))
                    if not chunk:
                        break
                    body += chunk
                try:
                    return _json.loads(body.decode('utf-8'))
                except Exception:
                    continue

            # MCP spec: one JSON object per line
            try:
                return _json.loads(stripped.decode('utf-8'))
            except Exception:
                continue
        return None

    SERVER_INFO = {'name': 'astor-memory', 'version': '0.3.0'}
    CAPABILITIES = {'tools': {}}
    TOOLS = [
        {
            'name': 'astor_recall',
            'description': (
                'Semantic recall from astor-memory. Returns top-k facts '
                'matching the query across public/source/private/repo tiers.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string'},
                    'top_k': {'type': 'integer', 'default': 5},
                    'user': {
                        'type': 'string', 'default': 'admin',
                        'description': (
                            'Whose memory to search. Recall spans every '
                            'tier the caller may read; results are labelled '
                            'with their tier. Pass an explicit user to '
                            'target one account.'),
                    },
                },
                'required': ['query'],
            },
        },
        {
            'name': 'astor_write',
            'description': (
                'Write a fact to astor-memory. The fact is appended as a '
                'bus event, extracted into candidates, and promoted to the '
                'canonical store.'),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'text': {'type': 'string',
                             'description': 'The fact to store.'},
                    'tier': {
                        'type': 'string', 'default': 'public',
                        'enum': ['public', 'source', 'private', 'repo'],
                        'description': (
                            "Target tier. 'private' writes the caller's own "
                            "store (pair with 'user'); ACL denies "
                            "cross-user writes. 'source' is admin-only."),
                    },
                    'scope': {
                        'type': 'string', 'default': 'long_term',
                        'enum': ['long_term', 'short_term', 'profile'],
                        'description': (
                            'Retention scope. Currently all scopes persist '
                            'to the same canonical store; scope is recorded '
                            'but does not yet partition reads or writes.'),
                    },
                    'user': {
                        'type': 'string', 'default': 'admin',
                        'description': 'username (private) or repo_id (repo)',
                    },
                },
                'required': ['text'],
            },
        },
        {
            'name': 'astor_status',
            'description': (
                'Content-free stats from astor-memory (counts only, '
                'NO fact content per MemoraX Viewer principle).'
            ),
            'inputSchema': {'type': 'object', 'properties': {}},
        },
        {
            'name': 'astor_inject_feedback',
            'description': (
                'Report what you did with a lesson that astor_recall '
                'injected. Call this when a lesson at the top of recall '
                'results was actually used, was something you already '
                'knew, or is now wrong. Without these reports astor '
                'cannot tell a useful injection from noise, and the same '
                'failure keeps recurring. Do not invent verdicts: if you '
                'have nothing to say about a lesson, do not call this.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'verdict': {
                        'type': 'string',
                        'enum': ['used', 'already_knew', 'all_clear',
                                 'outdated'],
                        'description': (
                            "'used' = it changed what you did. "
                            "'already_knew' = you knew it already. "
                            "'all_clear' = nothing to report. "
                            "'outdated' = it is now wrong; recorded for a "
                            'human to act on, never auto-suppressed.'
                        ),
                    },
                    'fact_ids': {
                        'type': 'array',
                        'items': {'type': 'integer'},
                        'description': 'The fact_id of each injected lesson.',
                    },
                    'query': {
                        'type': 'string',
                        'description': (
                            'The query that produced the lesson. Optional, '
                            'but without it the recorded row cannot answer '
                            'which kind of query led to a useful injection.'
                        ),
                    },
                },
                'required': ['verdict', 'fact_ids'],
            },
        },
    ]

    def _handle_request(msg):
        method = msg.get('method')
        req_id = msg.get('id')
        params = msg.get('params') or {}

        if method == 'initialize':
            _send({
                'jsonrpc': '2.0', 'id': req_id,
                'result': {
                    'protocolVersion': '2024-11-05',
                    'serverInfo': SERVER_INFO,
                    'capabilities': CAPABILITIES,
                },
            })
            return
        if method == 'notifications/initialized':
            return
        if method == 'tools/list':
            _send({
                'jsonrpc': '2.0', 'id': req_id,
                'result': {'tools': TOOLS},
            })
            return
        if method == 'tools/call':
            tool_name = params.get('name')
            args = params.get('arguments') or {}
            # v1.17.54: an MCP client must not choose whose memory it
            # reads or writes.
            #
            # astor_recall and astor_write both took a `user` argument
            # straight from the request and handed it to cmd_recall /
            # cmd_write, which open that user's private bucket
            # (open_own_private(user_id)) without checking that the
            # caller may act for them. A local MCP client could
            # therefore read another user's private facts, or write into
            # their bucket as them.
            #
            # The MCP server has no per-client identity of its own, so
            # the scope it may use is the server's own identity
            # (ASTOR_USER_ID, admin by default). A client that needs
            # another scope goes through the REST API, which binds the
            # caller's declared identity.
            #
            # The repo tier is exempt: there `user` is the repo_id,
            # not a person.
            _mcp_user = str(args.get('user') or '').strip()
            _mcp_tier = str(args.get('tier') or 'public').strip()
            _mcp_self = os.environ.get('ASTOR_USER_ID') or 'admin'
            if (_mcp_tier != 'repo' and _mcp_user
                    and _mcp_user != _mcp_self):
                _send({
                    'jsonrpc': '2.0', 'id': req_id,
                    'result': {
                        'content': [{'type': 'text',
                                     'text': 'cross_user_forbidden'}],
                        'isError': True,
                    },
                })
                return
            try:
                # v1.16.76 (2026-10-16): all three handlers called
                # functions that do not exist. `from .. import astor_read`
                # and `astor_write` resolve to nothing in
                # astor_memory/__init__.py (it exports only bus/nest/forge),
                # so every tools/call returned
                #   "cannot import name 'astor_write' from 'astor_memory'".
                # astor_status built a whole Flask app per call, which
                # also printed to stdout and broke the JSON stream.
                # All three now reuse the CLI's own cmd_* entry points, so
                # MCP and `am` exercise one code path.
                import argparse as _ap
                import contextlib as _cl
                import io as _io

                class _NS(SimpleNamespace):
                    # cmd_recall/cmd_write read a wide spread of flags
                    # depending on the code path; anything not supplied
                    # must read as None rather than raise AttributeError.
                    def __getattr__(self, _k):
                        return None

                if tool_name == 'astor_recall':
                    buf = _io.StringIO()
                    # v1.16.76: 'tier' was removed from this tool's schema.
                    # Verified by probe: recall spans every readable tier
                    # regardless of a tier argument, so advertising the
                    # enum was a promise the server did not keep. 'user'
                    # is honoured and does scope the search.
                    ns = _NS(query=args.get('query', ''),
                             user=args.get('user', 'admin'),
                             top_k=int(args.get('top_k', 5) or 5),
                             zone='none', kinds=None)
                    with _cl.redirect_stdout(buf):
                        rc = cmd_recall(ns)
                    content = [{'type': 'text', 'text':
                                buf.getvalue().strip() or 'No results found.'}]
                elif tool_name == 'astor_write':
                    buf = _io.StringIO()
                    ns = _NS(text=args.get('text', ''),
                             user=args.get('user', 'admin'),
                             tier=args.get('tier', 'public'), mode=None)
                    with _cl.redirect_stdout(buf):
                        rc = cmd_write(ns)
                    content = [{'type': 'text',
                                'text': buf.getvalue().strip() or 'ok'}]
                elif tool_name == 'astor_status':
                    buf = _io.StringIO()
                    with _cl.redirect_stdout(buf):
                        rc = cmd_doctor(_NS())
                    content = [{'type': 'text',
                                'text': buf.getvalue().strip() or '{}'}]
                elif tool_name == 'astor_inject_feedback':
                    # v1.17.131: goes through the REST route rather than
                    # the audit logger directly, so an MCP client and an
                    # HTTP client write identical rows. A server that is
                    # not running is reported as such, not as a verdict
                    # that was dropped.
                    import json as _json
                    import urllib.request as _url
                    _base = (os.environ.get('ASTOR_SERVER_URL')
                             or 'http://127.0.0.1:7803').rstrip('/')
                    _payload = {
                        'verdict': str(args.get('verdict') or ''),
                        'fact_ids': list(args.get('fact_ids') or []),
                        'tier': 'public',
                        'query': str(args.get('query') or ''),
                    }
                    _req = _url.Request(
                        _base + '/v1/inject/feedback',
                        data=_json.dumps(_payload).encode('utf-8'),
                        headers={'Content-Type': 'application/json',
                                 'X-Actor': _mcp_self})
                    try:
                        with _url.urlopen(_req, timeout=30) as _r:
                            _res = _json.loads(_r.read() or b'{}')
                        _txt = ('recorded %s verdict on %s fact(s)'
                                % (_res.get('verdict'),
                                   _res.get('recorded')))
                    except Exception as _fb_exc:
                        _txt = ('feedback not recorded: %s: %s'
                                % (type(_fb_exc).__name__, _fb_exc))
                    content = [{'type': 'text', 'text': _txt}]
                else:
                    _send({
                        'jsonrpc': '2.0', 'id': req_id,
                        'error': {
                            'code': -32601,
                            'message': 'Unknown tool ' + repr(tool_name),
                        },
                    })
                    return
                _send({
                    'jsonrpc': '2.0', 'id': req_id,
                    'result': {'content': content, 'isError': False},
                })
            except Exception as exc:
                _send({
                    'jsonrpc': '2.0', 'id': req_id,
                    'result': {
                        'content': [{'type': 'text', 'text': 'error: ' + str(exc)}],
                        'isError': True,
                    },
                })
            return
        if method == 'ping':
            _send({'jsonrpc': '2.0', 'id': req_id, 'result': {}})
            return
        # Unknown method
        _send({
            'jsonrpc': '2.0', 'id': req_id,
            'error': {
                'code': -32601,
                'message': 'Unknown method ' + repr(method),
            },
        })

    # Main loop. Each iteration: wait for stdin ready, read one MCP
    # message, dispatch to handler. On stdin EOF, exit cleanly.
    _sys.stderr.write(
        '[astor-mcp] server starting (tid=' + str(_threading.get_ident()) + ')\n'
    )
    _sys.stderr.flush()

    while True:
        msg = _read_message()
        if msg is None:
            break
        _handle_request(msg)

    return 0


def _read_install_state() -> dict:
    """Load install-state.json or return defaults."""
    from .._internal.acl_layout import get_install_state_path
    p = get_install_state_path()
    if not p.exists():
        return {
            "version": 1,
            "mode": "single-user",
            "admin_user_id": "admin",
            "trial_users": [],
            "platform_bindings": {},
        }
    import json
    return json.loads(p.read_text())


def _write_install_state(state: dict) -> None:
    from .._internal.acl_layout import get_install_state_path
    p = get_install_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    import json
    p.write_text(json.dumps(state, indent=2, ensure_ascii=False))


def _require_admin() -> None:
    """All `am bot ...` and `am admin ...` require admin role.

    2026-09-02: admin role has no plan (plan is for users only — free/vip/power).
    """
    from .._internal.acl import astor_init_acl
    astor_init_acl(actor='admin:admin', role='admin', tier='public')


def cmd_bot_on(args) -> int:
    """Enable multi-user mode."""
    _require_admin()
    state = _read_install_state()
    state["mode"] = "multi-user"
    state.setdefault("tier", "multi-user")
    _write_install_state(state)
    print(f'[OK] Multi-user mode ENABLED. install-state.json updated.')
    return 0


def cmd_bot_off(args) -> int:
    """Disable multi-user mode (rollback to single-user)."""
    _require_admin()
    state = _read_install_state()
    state["mode"] = "single-user"
    _write_install_state(state)
    print(f'[WARN]  Multi-user mode DISABLED. Existing user dbs NOT deleted (use `am uninstall --purge-data` to clean).')
    return 0


def _astor_root() -> Path:
    """The active data directory (ASTOR_DIR, else ~/.astor).

    Used for reporting paths relative to the data root rather than to the
    process working directory, which is wherever the operator happened to be.
    """
    import os as _os
    return Path(get_default_astor_dir())


def cmd_bot_add_user(args) -> int:
    """Create empty 9-db layout for a new user."""
    _require_admin()
    from .._internal.acl_layout import (
        Tier, Store, ensure_layout, _validate_user_id,
    )
    try:
        _validate_user_id(args.user_id)
    except ValueError as e:
        print(f'[ERR] {e}')
        return 1
    paths = []
    for store in Store:
        p = ensure_layout(Tier.PRIVATE, store, args.user_id)
        # v1.16.79: report paths relative to the data directory.
        #
        # This was `p.relative_to(ensure_layout.__module__ and Path.cwd())`.
        # `ensure_layout.__module__` is a non-empty string, so `X and Y`
        # evaluates to Y and the expression happened to reduce to
        # `Path.cwd()` — it "worked" only by accident, and it would raise
        # ValueError outright the moment the layout lived outside the current
        # working directory, which is the normal case for a real install
        # (ASTOR_DIR=/var/lib/astor while cwd is wherever the operator typed
        # the command). The `and` chain reads as an intent to guard against a
        # None module name; it guarded nothing.
        try:
            paths.append(str(p.relative_to(_astor_root())))
        except ValueError:
            # Outside ASTOR_DIR — show the path as-is rather than failing a
            # command whose real job is to create the layout.
            paths.append(str(p))
    # Apply schemas via dedupe store
    from ..bus.schema import astor_init_schema
    from ..nest.schema import astor_init_nest_schema
    from ..forge.schema import astor_init_forge_schema
    import sqlite3
    p_bus = ensure_layout(Tier.PRIVATE, Store.BUS, args.user_id)
    p_nest = ensure_layout(Tier.PRIVATE, Store.NEST, args.user_id)
    p_forge = ensure_layout(Tier.PRIVATE, Store.FORGE, args.user_id)
    for p, init in [(p_bus, astor_init_schema), (p_nest, astor_init_nest_schema), (p_forge, astor_init_forge_schema)]:
        con = sqlite3.connect(str(p))
        init(con)
        con.close()
    # Update install-state
    state = _read_install_state()
    users = state.setdefault("trial_users", [])
    if args.user_id not in users:
        users.append(args.user_id)
    state["mode"] = state.get("mode", "single-user")  # ensure bot on/off not required
    if state["mode"] != "multi-user":
        state["mode"] = "multi-user"
    # Add role hints
    roles = state.setdefault("roles", {})
    roles[args.user_id] = args.role
    _write_install_state(state)

    # v1.16.79: also register the user in bot-binding.db user_meta.
    #
    # `am bot add-user` reported success while creating only the per-user
    # SQLite layout and an install-state.json entry. The dashboard's
    # _is_real_user() counts a user as real only when user_meta.active = 1 in
    # bot-binding.db, so a user added this way was invisible: the CLI printed
    # OK, total_users stayed 0, and the operator had no way to see the
    # discrepancy except by comparing two commands that were supposed to mean
    # the same thing.
    #
    # `am platform add-user` was the command that wrote user_meta. Two
    # commands with the same name and different effects is the actual defect,
    # so this one does both.
    _v1679_meta_ok = False
    try:
        from .._internal.bot_binding import upsert_user
        upsert_user(args.user_id, short_alias=args.short_alias or args.user_id,
                    role=args.role)
        _v1679_meta_ok = True
    except Exception as _v1679_meta_err:
        print(f'[WARN] per-user layout created, but user_meta registration '
              f'failed: {_v1679_meta_err}')
        print(f'       the dashboard will not count this user until it exists '
              f'in bot-binding.db. Register it with:')
        print(f'         am platform add-user {args.user_id} --role {args.role}')
    print(f'[OK] Added user {args.user_id!r} as {args.role}. 9-db layout created at users/{args.user_id}/memory/')
    if _v1679_meta_ok:
        # Say the thing the operator will want to check next. The bug this
        # fixes was invisible precisely because the old message implied the
        # user was fully registered.
        print(f'     user_meta registered — the dashboard now counts this user '
              f'(alias={args.short_alias or args.user_id})')
    return 0


def cmd_bot_list_users(args) -> int:
    """List users on disk + their roles."""
    _require_admin()
    from .._internal.acl_layout import list_user_ids, get_install_state_path
    users_on_disk = sorted(list_user_ids())
    state = _read_install_state()
    roles = state.get("roles", {})
    print(f'   install-state.json: {get_install_state_path()}')
    print(f'   mode: {state.get("mode", "(unset)")}')
    print(f'   admin: {state.get("admin_user_id", "(none)")}')
    print()
    print(f'   {"USER_ID":24s} {"ROLE":8s} {"ON_DISK":8s}')
    for u in users_on_disk:
        role = roles.get(u, "(default user)")
        on_disk = "yes"
        print(f'   {u:24s} {role:8s} {on_disk:8s}')
    # Also list trial users in install-state but not on disk
    trial = state.get("trial_users", [])
    for u in trial:
        if u not in users_on_disk:
            role = roles.get(u, "(default user)")
            print(f'   {u:24s} {role:8s} {"no (dir missing)":8s}')
    return 0


def cmd_bot_apikey_issue(args) -> int:
    """Issue a runtime key for one user. The plaintext is printed once."""
    _require_admin()
    from .._internal import bot_binding as bb
    try:
        k = bb.issue_api_key(
            args.user_id,
            label=args.label,
            platform=args.platform,
            chat_id=args.chat_id,
            scope=args.scope,
            expires_at=args.expires,
            actor="cli:admin",
        )
    except ValueError as exc:
        print(f"[ERR] {exc}")
        return 1
    print(f"[OK] key_id      {k['key_id']}")
    print(f"     user_id     {k['user_id']}")
    print(f"     scope       {', '.join(k['scope'])}")
    print(f"     fingerprint {k['fingerprint']}")
    if k["expires_at"]:
        print(f"     expires     {k['expires_at']}")
    print()
    print(f"  {k['api_key']}")
    print()
    print("  This is the only time the key is shown. Store it now; the server")
    print("  keeps only its sha256, so it cannot be recovered later.")
    return 0


def cmd_bot_apikey_list(args) -> int:
    """List keys. Secrets are not stored, so they cannot be listed."""
    _require_admin()
    from .._internal import bot_binding as bb
    keys = bb.list_api_keys(args.user_id, include_revoked=args.all)
    if not keys:
        print("[OK] no keys")
        return 0
    print(f"{'key_id':22} {'user_id':12} {'scope':46} {'fingerprint':14} state")
    for k in keys:
        state = "revoked" if k["revoked_at"] else (
            "expired" if k["expires_at"] and k["expires_at"] <= _utc_now_iso()
            else "active"
        )
        print(f"{k['key_id']:22} {k['user_id']:12} {','.join(k['scope']):46} "
              f"{k['fingerprint']:14} {state}")
    return 0


def cmd_bot_apikey_revoke(args) -> int:
    """Revoke a key. Takes effect on the next request."""
    _require_admin()
    from .._internal import bot_binding as bb
    if not bb.revoke_api_key(args.key_id, actor="cli:admin"):
        print(f"[ERR] {args.key_id!r} is unknown or already revoked")
        return 1
    print(f"[OK] revoked {args.key_id}")
    return 0


def _utc_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_bot_promote(args) -> int:
    """Promote user -> admin."""
    _require_admin()
    state = _read_install_state()
    if args.user_id == state.get("admin_user_id"):
        print(f'[ERR] {args.user_id!r} is already admin (cannot promote — admin is permanent).')
        return 1
    roles = state.setdefault("roles", {})
    roles[args.user_id] = "admin"
    _write_install_state(state)
    print(f'[OK] Promoted {args.user_id!r} to admin role. Note: admin still cannot read source.db (plan §2624).')
    return 0


def cmd_bot_demote(args) -> int:
    """Demote admin -> user."""
    _require_admin()
    state = _read_install_state()
    if args.user_id == state.get("admin_user_id"):
        print(f'[ERR] {args.user_id!r} is admin (cannot demote — admin is permanent root, plan §2632).')
        return 1
    roles = state.setdefault("roles", {})
    roles[args.user_id] = "user"
    _write_install_state(state)
    # v1.17.62: that was the whole demotion. The runtime reads the role
    # from user_meta.role in bot-binding.db, so a demoted admin kept
    # admin authority -- the business rule (demotion takes effect) was
    # bypassed. Write the runtime role as well.
    from .._internal.bot_binding import get_user as _get_user
    from .._internal.bot_binding import upsert_user as _upsert_user
    _meta = _get_user(args.user_id)
    if _meta:
        _upsert_user(
            user_id=args.user_id,
            short_alias=_meta.get('short_alias') or args.user_id,
            role='user',
            # 'admin' is a ROLE, not a plan; a demoted user is not on
            # the admin plan. upsert_user validates the pair.
            subscription_plan=(
                _meta.get('subscription_plan')
                if _meta.get('subscription_plan') in ('trial', 'vip', 'power')
                else 'trial'),
            active=bool(_meta.get('active', 1)),
            source='cli:bot_demote',
        )
    else:
        print(f'[WARN] {args.user_id!r} has no user_meta row -- only the '
              f'install state was demoted.')
    print(f'[OK] Demoted {args.user_id!r} to user.')
    return 0


def cmd_bot_bind_platform(args) -> int:
    """Lock platform chat_id -> user_id for incoming messages."""
    _require_admin()
    state = _read_install_state()
    bindings = state.setdefault("platform_bindings", {})
    key = f"{args.platform}:{args.chat_id}"
    if key in bindings and bindings[key] != args.user_id:
        print(f'[WARN]  {key} was already bound to {bindings[key]!r}, replacing with {args.user_id!r}.')
    bindings[key] = args.user_id
    _write_install_state(state)
    print(f'[OK] {key} -> {args.user_id!r}')
    return 0


def cmd_bot_unbind(args) -> int:
    """Remove a platform binding (e.g. feishu revoke)."""
    _require_admin()
    state = _read_install_state()
    bindings = state.setdefault("platform_bindings", {})
    key = f"{args.platform}:{args.chat_id}"
    if key not in bindings:
        print(f'[ERR] No binding for {key}')
        return 1
    del bindings[key]
    _write_install_state(state)
    print(f'[OK] Unbound {key}')
    return 0


def cmd_bot_status(args) -> int:
    """Show bot on/off + all platform bindings."""
    _require_admin()
    state = _read_install_state()
    print(f"   mode: {state.get('mode', '(unset)')}")
    print(f"   admin: {state.get('admin_user_id', '(none)')}")
    print()
    print("   platform_bindings:")
    bindings = state.get("platform_bindings", {})
    if not bindings:
        print("     (none)")
    else:
        for k, v in sorted(bindings.items()):
            print(f"     {k:50s} -> {v}")
    return 0


# ============================================================
# am admin ... (admin system operations)
# ============================================================

def cmd_admin_audit_log(args) -> int:
    """Read audit rows. admin only."""
    _require_admin()
    from .._internal.audit_logger import astor_query_audit
    rows = astor_query_audit(
        actor=args.actor, user_id=args.user, action=args.action,
        since_ts=args.since, limit=args.limit,
    )
    if not rows:
        print("   (no matching audit rows)")
        return 0
    print(f"   {'ts':30s} {'actor':16s} {'tier':10s} {'user':18s} {'action':10s} target")
    for r in rows:
        meta = r.get('metadata') or {}
        meta_str = f" reason={r['reason'][:40]!r}" if r.get('reason') else ""
        print(f"   {r['ts']:30s} {r['actor']:16s} {r['tier']:10s} {r['user_id'] or '-':18s} {r['action']:10s} {r['target'] or '-':30s}{meta_str}")
    return 0


def cmd_admin_demote(args) -> int:
    """Move public fact(s) to private_<user> (admin only).

    Workflow:
      1. Look up each fact_id in public bus; verify it currently lives there.
      2. Read the fact text (admin has read access to public).
      3. Insert copy into private_<to_user> via direct DB write (bypassing
         bus open() which would require grant).
      4. Tombstone the public fact (so future reads skip it).
      5. Audit each demotion.
    """
    from .._internal.audit_logger import astor_audit
    from .._internal.bot_binding import _open_bus_for_user
    _require_admin()

    # Open public bus directly (admin always has read on public).
    from ..bus.store import _open_bus_db as _open_public_db
    src_db = _open_public_db(tier='public', user_id=None)
    # Open target user's private bus via direct path (no ACL gate).
    import os as _os
    from pathlib import Path as _P
    astor_dir = get_default_astor_dir()
    dst_db_path = astor_dir / 'users' / args.to_user / 'memory' / 'astor_bus_private.db'
    if not dst_db_path.exists():
        print(f'[ERR] target user private db missing: {dst_db_path}')
        return 1
    import sqlite3 as _sq
    dst = _sq.connect(str(dst_db_path))

    moved, skipped = [], []
    for fid in args.fact_ids:
        try:
            fact_id = int(fid)
        except ValueError:
            skipped.append((fid, 'not an int'))
            continue
        rows = list(src_db.execute(
            'SELECT text, metadata, stable_id FROM memory_canonical WHERE id = ?',
            (fact_id,),
        ))
        if not rows:
            skipped.append((fid, 'not found in public'))
            continue
        text, metadata_json, stable_id = rows[0]
        # Insert into private_<user> as new fact (preserve stable_id)
        cur = dst.execute(
            'INSERT INTO memory_canonical (text, metadata, stable_id, scope_type, created_at) '
            'VALUES (?, ?, ?, ?, ?)',
            (text, metadata_json or 'null', stable_id, 'long_term',
             __import__('datetime').datetime.utcnow().isoformat() + 'Z'),
        )
        new_id = cur.lastrowid
        dst.commit()
        # Tombstone public fact
        src_db.execute(
            'UPDATE memory_canonical SET tombstoned_at = ? WHERE id = ?',
            (__import__('datetime').datetime.utcnow().isoformat() + 'Z', fact_id),
        )
        src_db.commit()
        astor_audit(
            actor='admin:admin',
            tier='public->private',
            action='admin_op',
            user_id=args.to_user,
            target=f'fact_id={fact_id}->{new_id}',
            reason=args.reason,
            metadata={'operation': 'demote', 'old_fact_id': fact_id,
                      'new_fact_id': new_id, 'stable_id': stable_id,
                      'to_user': args.to_user},
        )
        moved.append((fact_id, new_id))

    src_db.close()
    dst.close()

    if moved:
        print(f'[OK] demoted {len(moved)} fact(s) to private_<{args.to_user}>:')
        for old, new in moved:
            print(f'   public#{old} -> private<{args.to_user}>#{new}')
    if skipped:
        print(f'[WARN] skipped {len(skipped)}:')
        for fid, why in skipped:
            print(f'   {fid}: {why}')
    return 0 if not skipped else 1


def cmd_admin_whoami(args) -> int:
    """Show current admin lock."""
    from .._internal.acl_layout import get_admin_lock_path
    p = get_admin_lock_path()
    if not p.exists():
        print(f'[ERR] No admin lock at {p}')
        return 1
    import json
    print(f"   lockfile: {p}")
    print(f"   contents: {json.dumps(json.loads(p.read_text()), indent=2)}")
    return 0


# ============================================================
# am platform ... (bot-binding.db CRUD)
# ============================================================

def cmd_platform_list(args) -> int:
    """List platforms from bot-binding.db."""
    from .._internal.bot_binding import list_platforms
    _require_admin()
    rows = list_platforms(enabled_only=False)
    if not rows:
        print('No platforms in bot-binding.db. Run am platform token-set or am platform add (out of scope).')
        return 0
    print(f'   {"platform_id":40s} {"kind":10s} {"account_id":30s} {"enabled":7s} {"source":25s}')
    for p in rows:
        print(f'   {p["platform_id"]:40s} {p["platform_kind"]:10s} {p["account_id"]:30s} {p["enabled"]:7d} {(p.get("source") or ""):25s}')
    return 0


def cmd_platform_list_users(args) -> int:
    """`am platform list-users` — print all user_meta rows."""
    from .._internal.bot_binding import list_users
    _require_admin()
    rows = list_users(active_only=False)
    if not rows:
        print('No user_meta rows in bot-binding.db.')
        return 0
    print(f'   {"primary_id":12s} {"short_alias":20s} {"real_name":14s} {"role":6s} {"plan":10s} {"active":7s}')
    for u in rows:
        rn = (u.get('real_name') or '')
        plan = (u.get('subscription_plan') or '')
        print(f'   {u["user_id"]:12s} {u["short_alias"]:20s} {rn:14s} {u["role"]:6s} {plan:10s} {u["active"]:7d}')
    return 0


def cmd_platform_list_bindings(args) -> int:
    """`am platform list-bindings` — print all chat_id→user_id bindings."""
    from .._internal.bot_binding import list_bindings
    _require_admin()
    rows = list_bindings(active_only=not args.all)
    if not rows:
        print('No bindings found.')
        return 0
    print(f'   {"platform":40s} {"chat_id":42s} -> {"user_id":12s} ({"role_inherit":12s}) {"active":6s}')
    for b in rows:
        plat_kind = b.get('platform_kind', '?')
        chat = b.get('chat_id', '?')[:40]
        user = b.get('user_id', '?')
        print(f'   {b["platform_id"]:40s} {chat:42s} -> {user:12s} ({b.get("role_inherit", "?"):12s}) {b["active"]:6d}')
    return 0


def cmd_platform_resolve(args) -> int:
    """`am platform resolve <plat_id> <chat_id>` — reverse-lookup: chat_id → user_id."""
    from .._internal.bot_binding import resolve_chat_to_user
    _require_admin()
    r = resolve_chat_to_user(args.platform_id, args.chat_id)
    if r is None:
        print(f'[ERR] no active binding for {args.platform_id} : {args.chat_id}')
        return 1
    print(f'   platform_id:  {args.platform_id}')
    print(f'   chat_id:      {args.chat_id}')
    print(f'   user_id:      {r["user_id"]}')
    print(f'   role_inherit: {r["role_inherit"]}')
    print(f'   scope:        {r.get("scope", "?")}')
    print(f'   allow_from:   {(r.get("allow_from") or "-")[:40]}')
    print(f'   active:       {r["active"]}')
    print(f'   binding_id:   {r["binding_id"]}')
    return 0


def cmd_platform_token_get(args) -> int:
    """`am platform token-get <platform_kind>` — print token, write audit row."""
    from .._internal.platform_bridge import astor_get_token
    from .._internal.bot_binding import get_platform
    _require_admin()
    # Try as plain platform_id (e.g. "telegram:hermes_bot") FIRST
    p = get_platform(args.platform_id)
    if p is None and ':' in args.platform_id:
        # Fallback: parse as kind:account_id
        kind, account_id = args.platform_id.split(':', 1)
        r = astor_get_token(kind, account_id)
        if not r.token:
            print(f'[ERR] no token found for {args.platform_id} (source={r.source})')
            return 1
        print(f'[OK] {args.platform_id}')
        print(f'   source:  {r.source}')
        print(f'   token:   {r.token[:12]}...{r.token[-6:]} (len={len(r.token)})')
        print(f'   account: {r.account_id}')
        return 0
    if p is None:
        print(f'[ERR] no platform row for {args.platform_id}')
        return 1
    # Direct row hit
    if not p.get('account_token'):
        print(f'[ERR] platform {args.platform_id} has empty token')
        return 1
    print(f'[OK] {args.platform_id}')
    print(f'   source:  db (direct row lookup, no audit)')
    print(f'   token:   {p["account_token"][:12]}...{p["account_token"][-6:]} (len={len(p["account_token"])})')
    print(f'   account: {p["account_id"]}')
    return 0


def cmd_platform_token_set(args) -> int:
    """`am platform token-set <platform_kind> <token>` — upsert token into bot-binding.db."""
    from .._internal.bot_binding import get_platform, upsert_platform
    _require_admin()
    if ':' not in args.platform_id:
        print(f'[ERR] bad platform_id: {args.platform_id}')
        return 1
    kind, account_id = args.platform_id.split(':', 1)
    existing = get_platform(account_id)
    notes = 'manual:cli token-set'
    if existing:
        notes = (existing.get('notes') or '') + ' | token-set via CLI'
    pid = upsert_platform(
        platform_kind=kind,
        account_id=account_id,
        account_token=args.token,
        base_url=(existing or {}).get('base_url'),
        enabled=True,
        notes=notes,
        source='cli:token-set',
    )
    print(f'[OK] {args.platform_id} token updated (len={len(args.token)})')
    return 0


def cmd_platform_bind(args) -> int:
    """`am platform bind <platform_id> <chat_id> <user_id>` — create a chat→user binding."""
    from .._internal.bot_binding import upsert_binding
    _require_admin()
    bid = upsert_binding(
        platform_id=args.platform_id,
        chat_id=args.chat_id,
        user_id=args.user_id,
        scope=args.scope,
        allow_from=args.allow_from or args.chat_id,
        bound_by='admin',
        notes='cli bind',
    )
    print(f'[OK] binding created: {bid[:8]}... ({args.platform_id} : {args.chat_id} -> {args.user_id})')
    return 0


def cmd_platform_unbind(args) -> int:
    """`am platform unbind <binding_id>` — revoke a binding (soft delete; audit row written)."""
    from .._internal.bot_binding import resolve_chat_to_user, revoke_binding
    _require_admin()
    # find binding_id from chat_id
    r = resolve_chat_to_user(args.platform_id, args.chat_id)
    if r is None:
        print(f'[ERR] no active binding for {args.platform_id} : {args.chat_id}')
        return 1
    revoke_binding(r['binding_id'], revoked_by='admin')
    print(f'[OK] unbound: {args.platform_id} : {args.chat_id} (binding_id={r["binding_id"][:8]}...)')
    return 0


def cmd_platform_add_user(args) -> int:
    """`am platform add-user <user_id> --role <role>` — create a user_meta row + per-user private db layout."""
    from .._internal.bot_binding import upsert_user
    from .._internal.acl_layout import _validate_user_id
    _require_admin()
    try:
        _validate_user_id(args.user_id)
    except ValueError as e:
        print(f'[ERR] invalid user_id: {e}')
        return 1
    upsert_user(
        user_id=args.user_id,
        short_alias=args.short_alias,
        real_name=args.real_name,
        role=args.role,
        subscription_plan=args.plan,
        source='cli:add-user',
    )
    print(f'[OK] user_meta upserted: {args.user_id} (alias={args.short_alias}, role={args.role})')
    # NOTE: 9-db layout creation = call `am bot add-user` (different subcommand).
    # We could call cmd_bot_add_user programmatically but skip here to avoid audit duplication.
    print('   (run `am bot add-user <user_id>` separately to create 9-db layout)')
    return 0


def cmd_platform_set_plan(args) -> int:
    """`am platform set-plan <user_id> <plan>` — update subscription_plan (admin only).

    Writes an audit row recording the change. Cannot self-demote (admin role
    stays regardless of plan; only user role is affected).
    """
    import sqlite3
    from datetime import datetime
    _require_admin()
    db_path = get_default_astor_dir() / 'bot-binding.db'
    if not db_path.exists():
        print(f'[ERR] bot-binding.db not found: {db_path}')
        return 1
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    row = con.execute(
        'SELECT user_id, role, subscription_plan FROM user_meta WHERE user_id = ?',
        (args.user_id,),
    ).fetchone()
    if row is None:
        print(f'[ERR] user not found: {args.user_id}')
        return 1
    old_plan = row['subscription_plan']
    if old_plan == args.plan:
        print(f'[OK] {args.user_id} already on plan={args.plan} (no change)')
        return 0
    now = datetime.utcnow().isoformat() + 'Z'
    con.execute(
        'UPDATE user_meta SET subscription_plan = ?, updated_at = ? WHERE user_id = ?',
        (args.plan, now, args.user_id),
    )
    # Audit
    from .._internal.audit_logger import astor_audit
    reason = args.reason or f'set plan {old_plan} -> {args.plan}'
    astor_audit(
        actor='admin:admin',
        tier='public',
        action='admin_op',
        user_id=args.user_id,
        target=f'user_meta/{args.user_id}',
        reason=reason,
        metadata={
            'operation': 'set_plan',
            'old_plan': old_plan,
            'new_plan': args.plan,
            'role_unchanged': row['role'],
        },
    )
    con.commit()
    con.close()
    print(f'[OK] {args.user_id}: plan {old_plan} -> {args.plan} (role={row["role"]} unchanged)')
    return 0


def cmd_platform_verify(args) -> int:
    """Run 6 invariants on bot-binding.db."""
    import sqlite3
    _require_admin()
    db_path = get_default_astor_dir() / 'bot-binding.db'
    if not db_path.exists():
        print(f'WARN: bot-binding.db not found at {db_path}', file=__import__('sys').stderr)
        print('Run `am init` to bootstrap a fresh astor dir before running verify.', file=__import__('sys').stderr)
        return 1
    con = sqlite3.connect(str(db_path))
    # Defensive: ensure tables exist (test fixtures may not have called _init_schema)
    try:
        existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.OperationalError:
        existing = set()
    if not {'platforms', 'bindings', 'user_meta'}.issubset(existing):
        missing = {'platforms', 'bindings', 'user_meta'} - existing
        print(f'WARN: bot-binding.db missing tables: {missing}', file=__import__('sys').stderr)
        print('Run `am init` to bootstrap schema, or check the db is a valid astor bot-binding.db.', file=__import__('sys').stderr)
        con.close()
        return 1
    problems = []
    # Inv 1: TG/DC/feishu/webchat exactly 1 row
    for r in con.execute("SELECT platform_kind, COUNT(*) as n FROM platforms WHERE platform_kind IN ('telegram','discord','feishu','webchat') GROUP BY platform_kind HAVING n > 1"):
        problems.append(f'INV1: {r["platform_kind"]} has {r["n"]} rows (expected 1)')
    # Inv 2: unique active (platform,chat)
    for r in con.execute("SELECT platform_id, chat_id, COUNT(*) as n FROM bindings WHERE active=1 GROUP BY platform_id, chat_id HAVING n > 1"):
        problems.append(f'INV2: {r["platform_id"]}:{r["chat_id"][:24]} has {r["n"]} active bindings')
    # Inv 3: every binding.user_id has user_meta
    for r in con.execute("SELECT b.user_id, b.binding_id FROM bindings b LEFT JOIN user_meta u ON b.user_id=u.user_id WHERE u.user_id IS NULL"):
        problems.append(f'INV3: binding {r["binding_id"][:8]} -> user {r["user_id"]} (no user_meta)')
    # Inv 4: no empty user_id
    for r in con.execute("SELECT binding_id FROM bindings WHERE user_id IS NULL OR user_id=''"):
        problems.append(f'INV4: binding {r[0][:8]} empty user_id')
    # Inv 5: enabled platforms have non-empty token
    for r in con.execute("SELECT platform_id FROM platforms WHERE enabled=1 AND (account_token IS NULL OR account_token='')"):
        problems.append(f'INV5: enabled {r["platform_id"]} empty token')
    # Inv 6: weixin base_url
    for r in con.execute("SELECT platform_id FROM platforms WHERE platform_kind='weixin' AND (base_url IS NULL OR base_url='')"):
        problems.append(f'INV6: weixin {r["platform_id"]} no base_url')
    con.close()
    if problems:
        print(f'[ERR] {len(problems)} violations:')
        for p in problems:
            print(f'  - {p}')
        return 1
    print('[OK] all 6 invariants pass')
    return 0


# ---------------------------------------------------------------------------
# Phase E1: LOCK rule CLI (am lock-rule add|list|delete|test)
# ---------------------------------------------------------------------------

def _open_lock_rule_bus():
    """Open the public tier canonical DB for LOCK rule CRUD.

    Bypasses the astor_bus() ACL check (read-side guard) so admin-only
    writes from the CLI don't fail when no request context is bound.
    """
    import sqlite3 as _sqlite3
    from .._internal.acl_layout import get_astor_dir as _get_astor_dir
    from pathlib import Path as _Path
    db = _get_astor_dir() / 'public' / 'memory' / 'astor_bus_public.db'
    if not db.exists():
        raise SystemExit(
            f"[ERR] public tier bus DB not found: {db}\n"
            "  run `am install` first or set ASTOR_DIR to your runtime root."
        )
    con = _sqlite3.connect(str(db))
    con.row_factory = _sqlite3.Row
    return con


def cmd_lock_rule_add(args) -> int:
    """Seed a new LOCK rule fact in the public tier bus DB."""
    _require_admin()
    con = _open_lock_rule_bus()
    try:
        from .._internal.lock_rules import seed_lock_rule, VALID_TARGET_TIERS
        if args.tier not in VALID_TARGET_TIERS:
            raise SystemExit(f"[ERR] invalid tier {args.tier!r}")
        rule_id = seed_lock_rule(
            con,
            topic=args.topic,
            keywords=list(args.keyword),
            target_tier=args.tier,
            scope=args.scope,
            priority=args.priority,
            action=args.action,
            description=args.description,
            tags_extra=list(args.tag),
            user_id=args.user,
        )
        print(f'[OK] LOCK rule {rule_id} ({args.topic!r}) seeded '
              f'tier={args.tier} scope={args.scope} priority={args.priority} '
              f'keywords={list(args.keyword)}')
        return 0
    except Exception as e:
        print(f'[ERR] {type(e).__name__}: {e}')
        return 1
    finally:
        con.close()


def cmd_lock_rule_list(args) -> int:
    """List LOCK rules in the public tier bus DB."""
    _require_admin()
    con = _open_lock_rule_bus()
    try:
        from .._internal.lock_rules import fetch_lock_rules
        scope = None if args.scope == 'all' else args.scope
        rules = fetch_lock_rules(con, user_id=None, scope=scope)
        if not rules:
            print('[OK] no LOCK rules found.')
            return 0
        print(f'[OK] {len(rules)} LOCK rule(s):')
        for r in rules:
            print(
                f"  id={r.rule_id:<5} {r.rule_name:<40} "
                f"tier={r.target_tier:<10} scope={r.scope:<7} "
                f"prio={r.priority} action={r.action:<6} "
                f"keywords={list(r.keywords)}"
            )
        return 0
    finally:
        con.close()


def cmd_lock_rule_delete(args) -> int:
    """Soft-delete a LOCK rule by setting tombstoned=1."""
    _require_admin()
    con = _open_lock_rule_bus()
    try:
        cur = con.execute(
            "UPDATE memory_canonical SET tombstoned = 1, "
            "invalidated_reason = 'lock_rule_removed' "
            "WHERE id = ? AND tags LIKE '%LOCK%'",
            (args.rule_id,),
        )
        con.commit()
        if cur.rowcount == 0:
            print(f'[ERR] no LOCK rule with id={args.rule_id} (or already deleted)')
            return 1
        print(f'[OK] LOCK rule {args.rule_id} tombstoned.')
        return 0
    finally:
        con.close()


def cmd_lock_rule_test(args) -> int:
    """Evaluate text against current LOCK rules (dry-run /v1/classify Path 2)."""
    con = _open_lock_rule_bus()
    try:
        from .._internal.lock_rules import fetch_lock_rules, evaluate_text
        rules = fetch_lock_rules(con, user_id=args.user, scope=None)
        match = evaluate_text(args.text, rules)
        if match is None:
            print(f'[OK] no LOCK rule matches text: {args.text!r}')
            return 0
        print(f'[OK] matched LOCK rule {match["rule_id"]} ({match["rule_name"]!r})')
        print(f'     tier={match["target_tier"]} '
              f'(effective={match["target_tier"] if match["target_tier"] != "rule_ship" else "public"})')
        print(f'     action={match["action"]} priority={match["priority"]}')
        print(f'     description={match["description"]!r}')
        return 0
    finally:
        con.close()


def cmd_consult(args) -> int:
    """v1.16.x: reactive consult — surface success_pattern / failure_pattern /
    lesson hits for a stuck query.

    Uses direct SQL via astor_bus so no HTTP layer is needed. Mirrors the
    POST /v1/consult server endpoint but CLI-level for ad-hoc admin use.
    """
    from .._internal.acl import astor_init_acl, astor_current_acl
    try:
        ctx = astor_current_acl()
    except Exception:
        astor_init_acl(actor=f'admin:{args.user}', role='admin', tier=args.tier)
    from ..bus import astor_bus

    user = args.user
    tier = args.tier
    if tier.startswith('private') and user == 'admin':
        user = 'admin'
    elif tier.startswith('private'):
        pass
    else:
        user = None  # public/source: no user namespace

    bus = astor_bus(tier=tier, user_id=user)
    query = args.query.strip()
    words = [w for w in query.split() if len(w.strip()) >= 3]
    if not words:
        print('(query too short — need 3+ char tokens)', file=sys.stderr)
        return 1
    like_clauses = ' AND '.join(['content LIKE ?' for _ in words])
    like_params = [f'%{w}%' for w in words]
    top_k = args.top_k

    # Success + failure (kind IN list)
    # v1.17.16: the shared tier serves commons only. The CLI binds the
    # admin role, so this is not a cross-user leak -- but the same rule
    # as the server read path keeps one answer to "what is in public".
    _vis_where = (" AND visibility = 'commons'"
                  if tier == 'public' else "")
    rows = bus.conn.execute(
        f"SELECT id, kind, content, importance FROM memory_canonical "
        f"WHERE tombstoned=0 AND kind IN ('success_pattern','failure_pattern') "
        f"AND ({like_clauses}) {_vis_where} "
        f"ORDER BY importance DESC, created_at DESC LIMIT ?",
        tuple(like_params) + (top_k * 2,),
    ).fetchall()
    successes = [r for r in rows if r[1] == 'success_pattern'][:top_k]
    failures = [r for r in rows if r[1] == 'failure_pattern'][:top_k]

    # Lessons
    lesson_rows = bus.conn.execute(
        f"SELECT id, kind, content, importance FROM memory_canonical "
        f"WHERE tombstoned=0 AND kind='lesson' "
        f"AND ({like_clauses}) "
        f"ORDER BY importance DESC, created_at DESC LIMIT ?",
        tuple(like_params) + (top_k,),
    ).fetchall()

    def _show(label, hits):
        print(f'\n[{label}] {len(hits)} hit(s):')
        for r in hits:
            snippet = (r[2] or '')[:140].replace('\n', ' ')
            print(f'  fid={r[0]} importance={r[3]:.2f} {snippet}')

    _show('success', successes)
    _show('failure', failures)
    _show('lesson', list(lesson_rows))
    return 0


def cmd_recall_history(args) -> int:
    """v1.14.65 P7 (2026-09-17, end-to-end completeness): list recent
    recall queries from the per-runtime usage log so users can find
    what they (or another user) asked in past recall calls. Solves
    the "I forget what I asked" / "I don't know what's in memory"
    dead-ends.

    Reads $ASTOR_DIR/astor/metrics/recall_log.jsonl. The query text
    is truncated to 256 chars at log time so PII exposure is bounded.
    Filters: --tier, --user, --hours (last N hours), --contains
    (substring on query), --reverse (oldest first), --limit (cap rows).
    """
    import json as _jh
    import datetime as _dt_h
    from pathlib import Path as _Path_h

    astor_dir = get_default_astor_dir()  # cross-platform default
    log_path = _Path_h(astor_dir) / 'astor' / 'metrics' / 'recall_log.jsonl'
    if not log_path.exists():
        print(f'[ERR] recall_log not found at {log_path}')
        print('  no /v1/read calls have been logged yet')
        return 1
    cutoff = None
    if args.hours and args.hours > 0:
        cutoff = (_dt_h.datetime.now(_dt_h.timezone.utc)
                  - _dt_h.timedelta(hours=args.hours)).isoformat()
    rows = []
    try:
        with open(log_path, 'r', encoding='utf-8') as _fh:
            for line in _fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = _jh.loads(line)
                except Exception:
                    continue
                if args.tier and rec.get('tier') != args.tier:
                    continue
                if args.user and rec.get('user_id') != args.user:
                    continue
                if cutoff and rec.get('ts', '') < cutoff:
                    continue
                if args.contains:
                    if args.contains not in (rec.get('query') or ''):
                        continue
                rows.append(rec)
    except Exception as _exc:
        print(f'[ERR] failed to read {log_path}: {_exc}')
        return 1
    if args.reverse:
        rows.sort(key=lambda r: r.get('ts', ''))
    else:
        rows.sort(key=lambda r: r.get('ts', ''), reverse=True)
    rows = rows[:args.limit]
    if not rows:
        print('[OK] no recall entries match the filters.')
        return 0
    print(f'[OK] {len(rows)} recall entr{"y" if len(rows)==1 else "ies"}'
          f' (out of {len(rows)} shown, file={log_path.name}):')
    for r in rows:
        ts = (r.get('ts') or '')[:19]
        tier = r.get('tier', '?')
        uid = r.get('user_id', '?')
        qhash = r.get('qhash', '?')
        qtext = (r.get('query') or '').replace('\n', ' ')
        if len(qtext) > 80:
            qtext = qtext[:77] + '...'
        n_results = r.get('n_results', '?')
        lat_ms = r.get('latency_ms', '?')
        print(f"  {ts} tier={tier:<8} user={uid:<8} "
              f"hits={n_results:<3} lat={lat_ms}ms qhash={qhash}")
        print(f"    query: {qtext!r}")
    return 0


def cmd_recall_trail(args) -> int:
    """v1.17.14: trace where a fact came from.

    `am recall-history` answers "what was asked". This answers the
    other half -- "which of my questions brought THIS memory back?".
    Reads the `hits` array the server writes on every /v1/read and
    filters it by fact id.

    Facts recalled before v1.17.14 have no hits recorded, so they
    cannot be traced. The log keeps them; they are the record of what
    the harness used to report.
    """
    import json as _jt
    import datetime as _dt_t
    from pathlib import Path as _Path_t

    astor_dir = get_default_astor_dir()  # cross-platform default
    log_path = _Path_t(astor_dir) / 'astor' / 'metrics' / 'recall_log.jsonl'
    if not log_path.exists():
        print(f'[ERR] recall_log not found at {log_path}')
        return 1
    try:
        fid = int(args.fact_id)
    except (TypeError, ValueError):
        print(f'[ERR] fact_id must be an integer, got {args.fact_id!r}')
        return 2

    cutoff = None
    if args.hours and args.hours > 0:
        cutoff = (_dt_t.datetime.now(_dt_t.timezone.utc)
                  - _dt_t.timedelta(hours=args.hours)).isoformat()

    rows = []
    total_lines = 0
    try:
        with open(log_path, 'r', encoding='utf-8') as _ft:
            for line in _ft:
                line = line.strip()
                if not line:
                    continue
                total_lines += 1
                try:
                    rec = _jt.loads(line)
                except Exception:
                    continue
                if cutoff and rec.get('ts', '') < cutoff:
                    continue
                for h in (rec.get('hits') or []):
                    try:
                        hid = int(h.get('fact_id'))
                    except (TypeError, ValueError):
                        continue
                    if hid == fid:
                        rows.append((rec, h))
                        break
    except Exception as _exc:
        print(f'[ERR] failed to read {log_path}: {_exc}')
        return 1

    rows.sort(key=lambda p: p[0].get('ts', ''), reverse=True)
    rows = rows[:args.limit]
    if not rows:
        print(f'[OK] fact {fid} has no recorded trail in {log_path.name} '
              f'({total_lines} log entries scanned).')
        print('  Facts recalled before v1.17.14 carry no hits array, so')
        print('  they cannot be traced. Only recalls after that version')
        print('  are traceable.')
        return 0

    print(f'[OK] fact {fid} was brought back by {len(rows)} recall(s):')
    for rec, h in rows:
        ts = (rec.get('ts') or '')[:19]
        qtext = (rec.get('query') or '').replace('\n', ' ')
        if len(qtext) > 90:
            qtext = qtext[:87] + '...'
        tier = rec.get('tier', '?')
        uid = rec.get('user_id', '?')
        how = h.get('score_kind', '?')
        conf = h.get('conf', '?')
        kind = h.get('kind', '?')
        print(f"  {ts} tier={tier:<8} user={uid:<8} "
              f"via={how:<10} conf={conf} kind={kind}")
        print(f"    query: {qtext!r}")
    return 0


def cmd_peer_open_search(args) -> int:
    """`am peer open-search` -- open or close public-tier search.

    A peer behind NAT cannot be reached, so the only working direction
    is outbound from their side: they call us, we answer. This opens
    the door for that.

    --peer-id '*' opens to every signature-verified peer. Naming one
    peer_id invites just that node. Nothing is written to the peer
    table -- querying does not make someone a friend, and being
    queryable is not friendship.
    """
    from .._internal import peer_open_search as _pos
    pid = (args.peer_id or '*').strip() or '*'
    ok = _pos.set_open(pid, bool(args.allow), note=str(args.note or '')[:200])
    if not ok:
        print('[ERR] could not set open-search for %s' % pid, file=sys.stderr)
        return 1
    if args.allow:
        print('[OK] public tier is queryable by: %s' % (', '.join(_pos.open_peers()) or pid))
        print('     read-only, public tier only, rate limited')
        print('     anyone with a valid signature can now read; no friendship required')
    else:
        print('[OK] closed public-tier search for: %s' % pid)
    return 0


def cmd_peer_connect(args) -> int:
    """`am peer connect <endpoint>` -- meet a node that cannot call you.

    Reads the other side's public identity, records it, and optionally
    sends the first friend request. Works when the other node is
    behind NAT, because every step here goes outbound from this one.
    """
    from .._internal import peer_connect as _pc
    from .._internal.peer_identity import init_identity
    from .._internal.peer_relationships import add_peer, get_peer
    # A friend code (astor:<hex>@host) is accepted as well as a plain
    # URL. The code is a convenience for a human; the URL is what the
    # machine actually needs, and when the code carries an address we
    # use it instead of asking the human to retype it.
    target = (args.target or '').strip()
    if target.startswith('astor:') and '@' in target:
        target = target.split('@', 1)[1]
    try:
        ident = _pc.fetch_identity(target, timeout=args.timeout)
    except _pc.ConnectError as e:
        print('[ERR] %s' % e, file=sys.stderr)
        return 1
    pid = ident.get('peer_id')
    if not pid:
        print('[ERR] no peer_id in the identity document', file=sys.stderr)
        return 1
    endpoint = ident.get('endpoint') or target
    pubkey = ident.get('public_key') or ''
    print('[OK] reached %s' % endpoint)
    print('     peer_id  : %s' % pid)
    if pubkey:
        print('     pubkey   : %s' % pubkey[:32] + '...')
    existing = get_peer(pid)
    add_peer(pid, alias=args.alias, trust=args.trust, public_key=pubkey,
             endpoint=endpoint, kind='friend')
    print('[OK] recorded %s (trust=%d)' % (pid, args.trust))
    if existing:
        print('     (was already known)')
    if args.send:
        from .._internal.peer_identity import sign
        from .._internal.peer_relationships import send_friend_request
        try:
            note = args.note or 'hello from %s' % init_identity().get('peer_id')
        except Exception:
            note = 'hello'
        try:
            res = send_friend_request(pid, endpoint, note=note)
            print('[OK] friend request sent -> %s' % (res or 'pending'))
        except Exception as e:
            print('[WARN] could not send the friend request: %s' % e, file=sys.stderr)
    print()
    print('  next: am peer read "<query>" --peer-id %s' % pid)
    return 0


def cmd_peer_read(args) -> int:
    """`am peer read "<query>" --peer-id <id>` -- search a peer's public tier.

    Signed request, public tier only, read-only. The peer decides
    whether to answer (see `am peer open-search` on their side).
    """
    from .._internal import peer_connect as _pc
    from .._internal.peer_identity import init_identity
    from .._internal.peer_relationships import get_peer
    row = get_peer(args.peer_id)
    if not row:
        print('[ERR] peer not found: %s' % args.peer_id, file=sys.stderr)
        print('      am peer connect <endpoint> first', file=sys.stderr)
        return 1
    endpoint = (row.get('endpoint') or '').strip()
    if not endpoint:
        print('[ERR] no endpoint for %s' % args.peer_id, file=sys.stderr)
        return 1
    ident = init_identity()
    try:
        res = _pc.search_peer(
            endpoint, args.query, ident['peer_id'], ident['public_key'],
            ident['private_key'], topic=args.topic, limit=args.limit,
            timeout=args.timeout)
    except _pc.ConnectError as e:
        print('[ERR] %s' % e, file=sys.stderr)
        # The bare error code is not something the operator can act on.
        # Say what to do about it.
        msg = str(e)
        if 'open_search_closed' in msg:
            # The remote's own detail already says what is wrong; only
            # add the remedy, and only when the detail was not sent.
            if 'does not accept unsolicited' not in msg:
                print('      that node does not accept unsolicited queries.',
                      file=sys.stderr)
            print('      ask them to run: am peer open-search --allow --peer-id "*"',
                  file=sys.stderr)
        elif 'search_not_allowed' in msg:
            print('      that node has not allowed this peer to search it.',
                  file=sys.stderr)
            print('      ask them to run: am peer allow-search %s' % args.peer_id,
                  file=sys.stderr)
        elif 'bad_signature' in msg:
            print('      the signature did not verify -- the peer id or key',
                  file=sys.stderr)
            print('      you sent does not match the one they know.', file=sys.stderr)
        return 1
    results = res.get('results') or []
    print('[OK] %d result(s) from %s' % (len(results), row.get('alias') or args.peer_id))
    for r in results:
        print()
        print('  %s' % str(r.get('content', '')).strip()[:400])
        meta = []
        if r.get('relevance') is not None:
            meta.append('relevance=%.4f' % float(r['relevance']))
        if r.get('fact_id') is not None:
            meta.append('fact_id=%s' % r['fact_id'])
        if meta:
            print('  [%s]' % ' '.join(meta))
    return 0

def cmd_dashboard_passcode(args) -> int:
    """`am dashboard passcode` -- show, set, or reset the dashboard passcode.

    The dashboard is reachable from the public internet, so it needs a
    gate. This is the gate's control panel.
    """
    from .._internal import dashboard_auth as _dauth
    if args.set:
        try:
            val = _dauth.set_passcode(args.set)
        except ValueError as e:
            print('[ERR] %s' % e, file=sys.stderr)
            return 1
        print('[OK] passcode set (length %d)' % len(val))
        print('     all existing sessions were revoked')
        return 0
    if args.reset:
        val = _dauth.get_passcode()
        print('[OK] current passcode: %s' % val)
        print('     (use --set to change it)')
        return 0
    val = _dauth.get_passcode()
    print('dashboard passcode: %s' % val)
    print('  path   : %s' % _dauth.passcode_path())
    print('  header : %s' % _dauth.HDR_TOKEN)
    print()
    print('  curl example:')
    print("    curl -H '%s: %s' https://<your-host>/v1/dashboard" % (_dauth.HDR_TOKEN, val))
    return 0



def cmd_peer_status(args) -> int:
    """v1.14.67 (2026-09-17): print this peer's identity.

    Reads from $ASTOR_DIR/identity/. Initializes on first run (idempotent).
    Default output hides private key; pass --reveal-private to print it
    (DANGEROUS, only when explicitly backing up the key).
    """
    from .._internal.peer_identity import init_identity
    identity = init_identity()
    print(f'[OK] peer identity:')
    print(f'     peer_id      : {identity["peer_id"]}')
    print(f'     first_run_ts : {identity["first_run_ts"]}')
    print(f'     db_path      : {identity["db_path"]}')
    print(f'     public_key   : {identity["public_key"]}')
    if args.reveal_private:
        print(f'     private_key  : {identity["private_key"]}')
        print(f'     [WARNING] private key revealed — keep this output secure')
    print()
    print(f'  Storage: $ASTOR_DIR/identity/')
    print(f'  Phase 1: status only. Phase 2 ships friend list, gossip, rekey.')
    return 0


def cmd_peer_init(args) -> int:
    """v1.14.67: explicitly initialize peer identity (idempotent)."""
    from .._internal.peer_identity import init_identity
    identity = init_identity()
    print(f'[OK] identity ready: peer_id={identity["peer_id"]}')
    return 0


def cmd_peer_sign(args) -> int:
    """v1.14.67: sign a payload with the peer's private key. Test helper."""
    from .._internal.peer_identity import init_identity, sign
    init_identity()
    sig = sign(args.payload.encode('utf-8'))
    print(f'payload    : {args.payload!r}')
    print(f'signature  : {sig}')
    return 0


def cmd_peer_verify(args) -> int:
    """v1.14.67: verify a signature. Returns 0 if valid, 1 if invalid."""
    from .._internal.peer_identity import verify
    ok = verify(args.payload.encode('utf-8'),
                args.signature_b64, args.public_key_b64)
    if ok:
        print('[OK] signature valid')
        return 0
    print('[ERR] signature INVALID')
    return 1


def cmd_peer_friend_add(args) -> int:
    """v1.14.68 (Phase 2): add or update a friend.

    v1.16.83: accepts a friend code ("astor:<32hex>[@host:port]") as well as
    a bare peer_id. The code carries the address, so one pasted string is
    enough to both record the peer and reach them.
    """
    from .._internal.peer_relationships import add_peer
    from .._internal.peer_identity import parse_friend_code
    peer_id = args.peer_id
    code_endpoint = None
    try:
        peer_id, code_endpoint = parse_friend_code(args.peer_id)
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1
    # An explicit --endpoint wins over the one carried by the code.
    endpoint = args.endpoint or code_endpoint
    try:
        result = add_peer(
            peer_id,
            alias=args.alias,
            trust=args.trust,
            public_key=args.pubkey,
            endpoint=endpoint,
            kind='friend',
        )
        alias_str = f' alias={result.get("alias")!r}' if result.get('alias') else ''
        ep_str = f' endpoint={result.get("endpoint")}' if result.get('endpoint') else ''
        print(f'[OK] added friend: {peer_id} trust={args.trust}'
              f'{alias_str}{ep_str}')
        if not (endpoint or result.get('endpoint')) and not args.no_send:
            print(f'[WARN] {peer_id} has no address, so no friend request '
                  f'was sent and they will not see a prompt. Their friend '
                  f'code carries the address — ask them for the full code '
                  f'(astor:<32-hex>@host:port), or pass --endpoint.', file=sys.stderr)
        # v1.16.83: sending is the default when the peer is reachable.
        # Requiring an extra --send flag is what made 'I added them and
        # nothing happened' reproducible: the flag was off, the request was
        # never sent, and the failure looked like a broken feature rather
        # than an unset option. --no-send opts out.
        want_send = args.send or (bool(endpoint or result.get('endpoint'))
                                  and not args.no_send)
        if want_send:
            from .._internal.peer_relationships import send_friend_request
            target = endpoint or result.get('endpoint')
            if not target:
                print(f'[ERR] no address known for {peer_id}, so no friend '
                      f'request can be sent. Their friend code carries the '
                      f'address — ask for the full code, or pass '
                      f'--endpoint http://host:port', file=sys.stderr)
                return 1
            sent = send_friend_request(
                peer_id, target,
                alias=args.alias or '', note=args.note,
            )
            if sent.get('sent'):
                st = sent.get('status')
                print(f'[OK] friend request sent to {target}'
                      + (f' -> {st}' if st else ''))
            else:
                print(f'[WARN] friend request not delivered: '
                      f'{sent.get("error")}', file=sys.stderr)
        return 0
    except (ValueError, Exception) as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1


def cmd_peer_friend_code(args) -> int:
    """v1.16.83: print this install's friend code.

    One string the other person pastes into their dashboard. It carries the
    peer_id (identity, which is what gets signed) and the address (routing),
    so a single paste is enough to both record the peer and reach them.
    """
    from .._internal.peer_identity import local_friend_code
    try:
        code = local_friend_code()
    except Exception as e:
        print(f'[ERR] could not build the friend code: {e}', file=sys.stderr)
        return 1
    print(code)
    return 0


def cmd_peer_friend_requests(args) -> int:
    """v1.16.83: list inbound friend requests awaiting the operator."""
    from .._internal.peer_relationships import list_friend_requests
    status = None if args.all else "pending"
    rows = list_friend_requests(status)
    if not rows:
        print(f'(no friend requests{"" if args.all else " pending"})')
        return 0
    label = 'PENDING' if status else 'ALL'
    print(f'[{label}] {len(rows)} friend request(s):')
    for r in rows:
        who = r.get('alias') or r.get('from_peer_id')
        note = f' - {r["note"]}' if r.get('note') else ''
        print(f'  #{r["id"]}  from {who!r}{note}  '
              f'since {r.get("received_at", "?")}')
    print('accept: am peer friend accept <id>   '
          'reject: am peer friend reject <id>')
    return 0


def cmd_peer_friend_accept(args) -> int:
    """v1.16.83: accept a pending friend request by id."""
    from .._internal.peer_relationships import resolve_friend_request
    try:
        out = resolve_friend_request(
            args.request_id, accept=True,
            trust=args.trust, alias=args.alias,
        )
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1
    print(f'[OK] accepted friend request #{args.request_id} -> '
          f'{out["peer_id"]}')
    print('Run am peer endpoint set <peer-id> <url> so the two instances '
          'can actually reach each other.')
    return 0


def cmd_peer_friend_reject(args) -> int:
    """v1.16.83: reject a pending friend request by id."""
    from .._internal.peer_relationships import resolve_friend_request
    try:
        out = resolve_friend_request(args.request_id, accept=False)
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1
    print(f'[OK] rejected friend request #{args.request_id}')
    return 0


def cmd_peer_friend_list(args) -> int:
    """v1.14.68 (Phase 2): list peer relationships."""
    from .._internal.peer_relationships import list_peers
    peers = list_peers(kind=args.kind, min_trust=args.min_trust)
    if not peers:
        kind_str = f' kind={args.kind}' if args.kind else ''
        print(f'(no peers{kind_str})')
        return 0
    print(f'[OK] {len(peers)} peer(s):')
    for p in peers:
        alias = p.get('alias') or '(no alias)'
        chain = p.get('rekey_chain') or []
        chain_str = f' rekey_chain={chain}' if chain else ''
        ep = p.get('endpoint') or ''
        ep_str = f' endpoint={ep}' if ep else ''
        print(f'  {p["peer_id"]}  alias={alias!r}  '
              f'kind={p["kind"]}  trust={p["trust"]}{chain_str}{ep_str}')
    return 0


def cmd_peer_friend_remove(args) -> int:
    """v1.14.68 (Phase 2): remove a peer."""
    from .._internal.peer_relationships import remove_peer
    if remove_peer(args.peer_id):
        print(f'[OK] removed peer: {args.peer_id}')
        return 0
    print(f'[ERR] peer not found: {args.peer_id}')
    return 1


def cmd_peer_trust(args) -> int:
    """v1.14.68 (Phase 2): set trust for a peer. Registered as `trust set`."""
    from .._internal.peer_relationships import update_trust
    try:
        result = update_trust(args.peer_id, args.score)
        if result:
            print(f'[OK] trust updated: {args.peer_id} = {args.score}')
            return 0
        print(f'[ERR] peer not found: {args.peer_id}')
        return 1
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1


def cmd_peer_blacklist(args) -> int:
    """v1.14.68 (Phase 2): blacklist a peer (trust=0)."""
    from .._internal.peer_relationships import add_peer
    metadata = {'blacklist_reason': args.reason} if args.reason else None
    add_peer(args.peer_id, kind='blacklist', trust=0, metadata=metadata)
    reason_str = f' reason={args.reason!r}' if args.reason else ''
    print(f'[OK] blacklisted: {args.peer_id}{reason_str}')
    return 0


def cmd_peer_fanout(args) -> int:
    """v1.17.2: the node-level auto peer-search switch.

    /v1/read falls back to the peer network when local recall found
    nothing. Local hits are never affected; a miss may cost up to 10s
    asking peers (3s per peer). Default is ON.
    """
    from .._internal import peer_fanout as _pf
    if getattr(args, 'on', False) or getattr(args, 'off', False):
        want = bool(getattr(args, 'on', False)) and not bool(getattr(args, 'off', False))
        _pf.set_enabled(want)
    st = _pf.status()
    print(f'[fanout] enabled={st["enabled"]} source={st["source"]}')
    print('           local hits unaffected; a local miss may cost up to 10s')
    print('           this is the GLOBAL switch. Per peer, use:')
    print('             am peer outbound-search <peer_id> --off')
    print('           (allow-search is the other direction: that peer may')
    print('            search my public tier.)')
    return 0


def cmd_peer_allow_search(args) -> int:
    """v1.14.73 (2026-09-27) Phase 4 PPS: mark a friend as allowing MY searches.

    This is the RECEIVER-side opt-in: running `am peer allow-search <peer_id>`
    sets metadata.allow_search=True on that peer, which is what the friend
    needs before they can include me in their demand-driven search.
    """
    from .._internal.peer_relationships import set_allow_search, get_peer
    row = get_peer(args.peer_id)
    if not row:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        print('      add it first: am peer add <peer_id> ...', file=sys.stderr)
        return 1
    want = not bool(getattr(args, 'off', False))
    ok = set_allow_search(args.peer_id, want)
    if not ok:
        print(f'[ERR] failed to set allow-search for {args.peer_id}', file=sys.stderr)
        return 1
    print(f'[OK] allow-search={want} for {args.peer_id}')
    if want:
        print('     they can now search your PUBLIC tier (max 20 facts per query)')
    else:
        print('     they can no longer search your PUBLIC tier')
    return 0


def cmd_peer_endpoints(args) -> int:
    """v1.17.3: list or replace the addresses for a peer.

    With no URLs it prints the current list. With URLs it replaces the
    list; the first is the primary endpoint and the rest are alternates
    tried in order when the primary does not answer.

    A peer on the LAN and the same peer reachable by its public name can
    both be configured:

        am peer endpoints astor:xxx http://192.168.1.x:7803 \
            https://peer.example.com
    """
    from .._internal.peer_relationships import (
        get_peer_endpoints, set_peer_endpoints, get_peer,
    )
    if not get_peer(args.peer_id):
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    if not args.urls:
        for i, ep in enumerate(get_peer_endpoints(args.peer_id)):
            print(f'  {i + 1}. {ep}')
        return 0
    try:
        ok = set_peer_endpoints(args.peer_id, list(args.urls))
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1
    if not ok:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    print(f'[OK] endpoints for {args.peer_id}:')
    for i, ep in enumerate(get_peer_endpoints(args.peer_id)):
        print(f'  {i + 1}. {ep}')
    print('     they are tried in this order; the first that answers wins')
    return 0


def cmd_peer_test(args) -> int:
    """v1.17.22: run a real search against one peer and say where it stopped."""
    from .._internal.peer_test import test_peer
    out = test_peer(args.peer_id, mode=getattr(args, 'mode', 'direct') or 'direct')
    stage = out.get('stage')
    mark = 'OK ' if out.get('ok') else 'FAIL'
    print(f"[{mark}] {args.peer_id} ({out.get('mode')}) "
          f"stage={stage} {out.get('latency_ms')}ms")
    detail = out.get('detail') or ''
    if detail:
        print(f'       {detail}')
    if out.get('error'):
        print(f"       error: {out['error']}")
    return 0 if out.get('ok') else 1


def cmd_peer_connect_mode(args) -> int:
    """v1.17.21: direct or relay.

    A peer's endpoint means two different things depending on the mode:
    in direct mode it is the peer's own address, in relay mode it is
    the relay's base url. The two are not mixed and there is no
    automatic fallback -- when a search does not come back, the log has
    to say which path was tried.
    """
    from .._internal.peer_relationships import (
        set_connect_mode, get_peer, _read_connect_mode,
    )
    row = get_peer(args.peer_id)
    if not row:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    try:
        set_connect_mode(args.peer_id, args.mode)
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 2
    if args.mode == 'relay':
        ep = (row.get('endpoint') or '').strip()
        if not ep:
            print(f'[ERR] relay mode needs the relay url as the endpoint: '
                  f'am peer endpoint {args.peer_id} <relay-url>',
                  file=sys.stderr)
            return 2
        if not (ep.startswith('http://') or ep.startswith('https://')):
            print(f'[ERR] the relay url must be http(s): {ep}',
                  file=sys.stderr)
            return 2
        from .._internal.peer_relationships import _read_x25519_public_key
        if not _read_x25519_public_key(row):
            print(f'[WARN] this peer has no encryption key yet -- relay '
                  f'messages to it cannot be sealed. Fetch it from the '
                  f'peer: am peer relay-key {args.peer_id} <x25519-pubkey>')
    print(f'[OK] {args.peer_id} is now in {args.mode} mode')
    return 0


def cmd_peer_relay_key(args) -> int:
    """Record a peer's encryption key (the one that is not the signing key)."""
    from .._internal.peer_relationships import set_peer_x25519_key, get_peer
    if not get_peer(args.peer_id):
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    set_peer_x25519_key(args.peer_id, args.public_key.strip())
    print(f'[OK] encryption key recorded for {args.peer_id}')
    return 0


def cmd_peer_relay_status(args) -> int:
    """Show the relay-related state of every peer."""
    from .._internal.peer_relationships import (
        list_peers, _read_connect_mode, _read_x25519_public_key,
    )
    from .._internal.relay_crypto import key_id_for
    rows = list_peers()
    if not rows:
        print('  no peers')
        return 0
    print(f'  {"peer":<34} {"mode":<7} {"key_id":<17} enc-key')
    for row in rows:
        pid = row.get('peer_id') or ''
        mode = _read_connect_mode(row)
        x_pub = _read_x25519_public_key(row)
        kid = ''
        pk = row.get('public_key') or ''
        if pk:
            try:
                kid = key_id_for(pk)
            except Exception:
                kid = ''
        print(f'  {pid[:34]:<34} {mode:<7} {kid:<17} '
              f'{"yes" if x_pub else "no"}')
    return 0


def cmd_peer_outbound_search(args) -> int:
    """v1.17.3: set whether I may search a peer.

    The mirror of `allow-search`. That one is inbound -- it says "that
    peer may search my public tier". This one is outbound -- "may I
    search that peer". The two are independent: a node can be a library
    for one peer and a reader of another.

    Default is on. A peer you added, trusted and gave an endpoint to is
    someone you meant to talk to; this exists to turn one peer off, not
    to opt in to each one.
    """
    from .._internal.peer_relationships import set_outbound_search, get_peer
    row = get_peer(args.peer_id)
    if not row:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        print('      add it first: am peer add <peer_id> ...', file=sys.stderr)
        return 1
    want = not bool(getattr(args, 'off', False))
    ok = set_outbound_search(args.peer_id, want)
    if not ok:
        print(f'[ERR] failed to set outbound-search for {args.peer_id}',
              file=sys.stderr)
        return 1
    print(f'[OK] outbound-search={want} for {args.peer_id}')
    if want:
        print('     you will search this peer when your local recall misses')
    else:
        print('     you will NOT search this peer')
    return 0


def cmd_peer_search(args) -> int:
    """v1.14.73 (2026-09-27) Phase 4 PPS: demand-driven search across friends.

    Read-only: results are displayed, nothing written to local DB.
    Manual adopt (future ship) will write chosen results into source tier.
    """
    from .._internal.peer_identity import init_identity
    from .._internal.peer_relationships import list_peers
    from .._internal.peer_search import (
        build_search_request, select_search_targets,
        dispatch_search_to_peers,
    )
    me = init_identity()
    peers = list_peers()
    # v1.15.27 Ship K: --topic / --topic-min-weight filter
    topic = getattr(args, 'topic', None) or None
    topic_min_weight = float(getattr(args, 'topic_min_weight', 0.5) or 0.5)
    targets = select_search_targets(
        peers, topic=topic, topic_min_weight=topic_min_weight,
    )
    if not targets:
        print('[INFO] no eligible search targets.')
        if topic:
            print(f'       topic filter: {topic!r} (min_weight={topic_min_weight})')
        print('       eligibility: trust>=50, has endpoint, '
              'not blacklisted, allow_search=True (on THEIR side)')
        eligible_near = [
            p for p in peers
            if (p.get('trust') or 0) >= 50 and p.get('endpoint')
               and (p.get('kind') or 'friend') != 'blacklist'
        ]
        if eligible_near:
            print('       close-but-not-opted-in peers:')
            for p in eligible_near:
                print(f"         {p['peer_id']}  alias={p.get('alias')!r}  "
                      f"trust={p.get('trust')}")
        return 0
    request = build_search_request(
        query=args.query,
        requestor_peer_id=me['peer_id'],
        requestor_pubkey=me['public_key'],
        requestor_private_key=me['private_key'],
        topic=args.topic,
        limit=args.limit,
    )
    responses = dispatch_search_to_peers(request, targets)
    total = 0
    for f, resp in zip(targets, responses):
        alias = f.get('alias') or ''
        header = f"{f['peer_id']}" + (f" ({alias})" if alias else "")
        if resp.error:
            print(f'\n[{header}] ERROR: {resp.error}')
            continue
        print(f'\n[{header}] {len(resp.results)} result(s)'
              + (' (truncated)' if resp.truncated else ''))
        for r in resp.results:
            total += 1
            tags = ','.join(r.tags) if r.tags else '-'
            print(f'  #{r.fact_id} [{r.kind}] sim={r.relevance:.3f} '
                  f'tags={tags}')
            print(f'      {r.content[:200]}')
            print(f'      created={r.created_at} '
                  f'trust={r.source_trust}')
    print(f'\n[OK] {total} result(s) across {len(targets)} peer(s). '
          f'No local DB writes (read-only).')
    return 0


def cmd_peer_export(args) -> int:
    """v1.14.68 (Phase 2): export social_graph to YAML bundle."""
    from .._internal.peer_relationships import list_peers
    import datetime as _dt
    import yaml as _yaml
    peers = list_peers()
    bundle = {
        'version': '1.0',
        'exported_at': _dt.datetime.now(_dt.timezone.utc).isoformat()
            .replace('+00:00', 'Z'),
        'friend_count': sum(1 for p in peers if p['kind'] == 'friend'),
        'blacklist_count': sum(1 for p in peers if p['kind'] == 'blacklist'),
        'friends': [p for p in peers if p['kind'] == 'friend'],
        'blacklist': [p for p in peers if p['kind'] == 'blacklist'],
        'whitelist': [p for p in peers if p['kind'] == 'whitelist'],
        'pending': [p for p in peers if p['kind'] == 'pending'],
    }
    out_path = args.out
    if not out_path:
        ts = _dt.datetime.now().strftime('%Y%m%d_%H%M%S')
        astor_dir = os.environ.get('ASTOR_DIR', '')
        out_path = (
            os.path.join(astor_dir, f'peer_social_{ts}.yaml')
            if astor_dir else f'peer_social_{ts}.yaml'
        )
    with open(out_path, 'w', encoding='utf-8') as f:
        _yaml.safe_dump(bundle, f, allow_unicode=True, sort_keys=False)
    print(f'[OK] exported {len(peers)} peer(s) to {out_path}')
    print(f'   friends={bundle["friend_count"]} '
          f'blacklist={bundle["blacklist_count"]}')
    return 0


def cmd_peer_import(args) -> int:
    """v1.14.68 (Phase 2): import social_graph from YAML bundle."""
    from .._internal.peer_relationships import add_peer
    import yaml as _yaml
    with open(args.path, 'r', encoding='utf-8') as f:
        bundle = _yaml.safe_load(f)
    if not bundle or bundle.get('version') != '1.0':
        print(f'[ERR] unsupported bundle version: {bundle.get("version")}')
        return 1
    sections = ('friends', 'blacklist', 'whitelist', 'pending')
    added = 0
    skipped = 0
    overwritten = 0
    for section in sections:
        for entry in bundle.get(section, []):
            existing = (section == 'friends' and
                        entry.get('kind') == 'friend')
            if args.strategy == 'skip' and existing:
                skipped += 1
                continue
            if args.strategy == 'overwrite' and existing:
                overwritten += 1
            add_peer(
                entry['peer_id'],
                kind=entry.get('kind', section[:-1] if section != 'friends'
                              else 'friend'),
                trust=entry.get('trust', 30),
                alias=entry.get('alias'),
                public_key=entry.get('public_key'),
                topic_weights=entry.get('topic_weights'),
                metadata=entry.get('metadata'),
            )
            added += 1
    print(f'[OK] imported {added} peer(s) from {args.path}')
    print(f'   strategy={args.strategy} skipped={skipped} '
          f'overwritten={overwritten}')
    return 0


def cmd_peer_rekey(args) -> int:
    """v1.14.68 (Phase 2): build a signed REKEY message."""
    from .._internal.peer_identity import build_rekey_message
    msg = build_rekey_message(old_peer_id=args.old, new_peer_id='')
    json_str = json.dumps(msg, indent=2, ensure_ascii=False)
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as f:
            f.write(json_str)
        print(f'[OK] rekey message written to {args.out}')
    else:
        print(json_str)
    return 0


def cmd_peer_rekey_apply(args) -> int:
    """v1.14.68 (Phase 2): apply a received REKEY message."""
    from .._internal.peer_identity import (
        verify_rekey_message, decide_rekey_action,
    )
    from .._internal.peer_relationships import (
        get_peer, record_rekey, update_rekey_status, apply_rekey,
    )
    with open(args.path, 'r', encoding='utf-8') as f:
        msg = json.load(f)
    # Step 1: verify signature
    if not verify_rekey_message(msg):
        print('[ERR] rekey signature INVALID — refusing to apply')
        record_rekey(
            msg.get('old_peer_id', ''), msg.get('new_peer_id', ''),
            msg.get('signature', ''), msg.get('signer_pubkey', ''),
            status='rejected', note='signature_invalid',
        )
        return 1
    # Step 2: look up existing relationship
    existing = get_peer(msg['old_peer_id'])
    trust = existing['trust'] if existing else None
    # Step 3: decide
    action = decide_rekey_action(msg, trust)
    print(f'[INFO] rekey action: {action} '
          f'(old_trust={trust}, new_peer_id={msg["new_peer_id"][:24]}...)')
    # Step 4: record + apply (if auto)
    rid = record_rekey(
        msg['old_peer_id'], msg['new_peer_id'],
        msg['signature'], msg['signer_pubkey'],
        status=('auto_accepted' if action == 'auto_accept'
                else 'manual_pending' if action == 'manual_pending'
                else 'rejected'),
    )
    if action == 'auto_accept':
        result = apply_rekey(rid)
        print(f'[OK] auto-applied: trust preserved at {result.get("trust_preserved")}')
    elif action == 'manual_pending':
        if args.auto:
            print('[INFO] --auto specified but action is manual_pending; '
                  'requires admin confirmation')
            return 0
        print(f'[INFO] pending admin confirmation. '
              f'Run: am peer rekey-apply {args.path} --auto (after manual check)')
    else:  # reject
        print(f'[OK] rejected (trust={trust}, threshold=30)')
    return 0


def cmd_peer_rekey_log(args) -> int:
    """v1.14.68 (Phase 2): show REKEY audit log."""
    from .._internal.peer_relationships import get_rekey_log
    entries = get_rekey_log(status=args.status)
    if not entries:
        print('(no rekey log entries)')
        return 0
    print(f'[OK] {len(entries)} rekey log entries:')
    for e in entries:
        print(f'  id={e["id"]} {e["old_peer_id"][:20]}... → '
              f'{e["new_peer_id"][:20]}... status={e["status"]} '
              f'at={e["applied_at"]}')
    return 0


def cmd_peer_topic_set(args) -> int:
    """v1.14.70 + v1.14.71 (S1 multi): set topic weight(s) for a peer.

    Accepts either:
      - single topic + single weight (default 1.0)
      - comma-separated topics + comma-separated weights via --weights
      - if --weights is omitted but topic is comma-separated, all topics
        get the same weight (--weight or 1.0 default)
    """
    from .._internal.peer_relationships import set_topic
    # Parse topics
    if ',' in args.topic:
        topics = [t.strip() for t in args.topic.split(',') if t.strip()]
    else:
        topics = [args.topic]
    # Parse weights
    if args.weights:
        try:
            weights = [float(w.strip()) for w in args.weights.split(',')]
        except ValueError as e:
            print(f'[ERR] invalid --weights: {e}', file=sys.stderr)
            return 1
    elif args.weight is not None:
        weights = [args.weight]
    else:
        weights = [1.0] * len(topics)
    if len(weights) == 1 and len(topics) > 1:
        weights = weights * len(topics)
    if len(weights) != len(topics):
        print(f'[ERR] topic count ({len(topics)}) != weight count ({len(weights)})',
              file=sys.stderr)
        return 1
    # Apply each
    try:
        for topic, weight in zip(topics, weights):
            result = set_topic(topic, args.peer_id, weight=weight)
            print(f'[OK] topic={topic!r} peer={args.peer_id[:20]}... '
                  f'weight={result.get("weight")}')
        if len(topics) > 1:
            print(f'   ({len(topics)} topics set in one call)')
        return 0
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1


def cmd_peer_topic_list(args) -> int:
    """v1.14.70 (S1): list topics for a peer OR all topics."""
    from .._internal.peer_relationships import (
        list_topics_for_peer, list_all_topics,
    )
    if args.peer:
        entries = list_topics_for_peer(
            args.peer, min_weight=args.min_weight,
        )
        if not entries:
            print(f'(no topics for peer {args.peer[:20]}...)')
            return 0
        print(f'[OK] {len(entries)} topic(s) for {args.peer[:20]}...:')
        for e in entries:
            print(f'  {e["topic"]:<20} weight={e["weight"]:.2f} '
                  f'fact_count={e["fact_count"]} last_seen={e["last_seen_at"]}')
    else:
        entries = list_all_topics(min_weight=args.min_weight)
        if not entries:
            print('(no topics in topic_index)')
            return 0
        print(f'[OK] {len(entries)} topic(s) across all peers:')
        for e in entries:
            print(f'  {e["topic"]:<20} '
                  f'avg_weight={e["avg_weight"]:.2f} '
                  f'max_weight={e["max_weight"]:.2f} '
                  f'peers={e["peer_count"]} '
                  f'most_recent={e["most_recent"]}')
    return 0


def cmd_peer_topic_list_peers(args) -> int:
    """v1.14.70 (S1): list peers that have a given topic."""
    from .._internal.peer_relationships import list_peers_for_topic
    entries = list_peers_for_topic(args.topic, min_weight=args.min_weight)
    if not entries:
        print(f'(no peers have topic {args.topic!r})')
        return 0
    print(f'[OK] {len(entries)} peer(s) for topic={args.topic!r}:')
    for e in entries:
        print(f'  {e["peer_id"][:20]}... weight={e["weight"]:.2f} '
              f'fact_count={e["fact_count"]} last_seen={e["last_seen_at"]}')
    return 0


def cmd_peer_topic_remove(args) -> int:
    """v1.14.70 (S1): remove a topic entry."""
    from .._internal.peer_relationships import remove_topic
    if remove_topic(args.topic, args.peer_id):
        print(f'[OK] removed topic={args.topic!r} peer={args.peer_id[:20]}...')
        return 0
    print(f'[ERR] topic entry not found')
    return 1


def cmd_peer_topic_bump(args) -> int:
    """v1.14.70 (S1): bump last_seen_at + fact_count for (topic, peer)."""
    from .._internal.peer_relationships import bump_topic_seen
    bump_topic_seen(args.topic, args.peer_id)
    print(f'[OK] bumped topic={args.topic!r} peer={args.peer_id[:20]}...')
    return 0


# v1.14.72 (2026-09-17) — Phase 3 transport handlers


def cmd_peer_endpoint_set(args) -> int:
    """v1.14.72 (Phase 3): set endpoint URL for a peer.

    v1.17.3 (2026-10-27): an endpoint that the other node cannot reach is
    silent. The peer row looks configured, the dashboard shows it, and
    every search against that peer times out -- so the fanout returns
    nothing and the operator concludes the feature is broken. A LAN
    address (192.168.x.x) is the usual mistake: it works from the
    machine that owns the peer and from nowhere else.

    Probe the endpoint before storing it. A failure is a warning, not an
    error -- the operator may be configuring a peer before it is up, or
    behind a firewall that blocks the probe but not the real request.
    """
    from .._internal.peer_relationships import (
        update_endpoint, add_peer_endpoint, get_peer_endpoints,
    )
    try:
        result = update_endpoint(args.peer_id, args.url)
        if result:
            print(f'[OK] endpoint set: {args.peer_id[:20]}... → {args.url}')
            _warn_if_unreachable(args.url)
            # v1.17.3: keep any alternates. A peer reachable at both a
            # LAN address and a public name needs both, and replacing
            # the primary must not drop the fallback.
            alt = [e for e in get_peer_endpoints(args.peer_id)
                   if e != args.url.rstrip('/')]
            if alt:
                print(f'     alternates kept: {", ".join(alt)}')
            return 0
        print(f'[ERR] peer not found: {args.peer_id}')
        return 1
    except ValueError as e:
        print(f'[ERR] {e}', file=sys.stderr)
        return 1


def _warn_if_unreachable(url: str, timeout: float = 3.0) -> None:
    """Probe a peer endpoint and warn if it does not answer.

    A private address is the giveaway: 10.x / 172.16-31.x / 192.168.x
    work only on the LAN the peer is on.
    """
    try:
        import urllib.request
        import urllib.error
        req = urllib.request.Request(
            url.rstrip('/') + '/v1/peer/identity', method='GET')
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(256)
    except Exception as e:
        print(f'[WARN] endpoint did not answer /v1/peer/identity: '
              f'{type(e).__name__}: {e}')
        import re as _re
        m = _re.match(r'https?://(\d+\.\d+\.\d+\.\d+)', url or '')
        if m:
            print(f'       {m.group(1)} is a private address — it only works '
                  'from the same LAN as the peer.')
        print('       The peer row is saved, but searches against it will '
              'time out until it is reachable.')


def cmd_peer_endpoint_get(args) -> int:
    """v1.14.72 (Phase 3): get endpoint URL for a peer."""
    from .._internal.peer_relationships import get_peer
    p = get_peer(args.peer_id)
    if not p:
        print(f'[ERR] peer not found: {args.peer_id}')
        return 1
    ep = p.get('endpoint')
    if ep:
        print(f'  {args.peer_id}  endpoint={ep}')
    else:
        print(f'  {args.peer_id}  endpoint=(not set)')
    return 0


def cmd_peer_endpoint_clear(args) -> int:
    """v1.14.72 (Phase 3): clear endpoint URL for a peer."""
    from .._internal.peer_relationships import update_endpoint
    result = update_endpoint(args.peer_id, '')
    if result:
        print(f'[OK] endpoint cleared: {args.peer_id[:20]}...')
        return 0
    print(f'[ERR] peer not found: {args.peer_id}')
    return 1


def cmd_peer_send_rekey(args) -> int:
    """v1.14.72 (Phase 3): build signed REKEY msg + POST to peer's /v1/peer/recv."""
    from .._internal.peer_identity import build_rekey_message
    from .._internal.peer_relationships import get_peer
    import urllib.request, urllib.error
    peer = get_peer(args.peer_id)
    if not peer:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    endpoint = peer.get('endpoint')
    if not endpoint:
        print(f'[ERR] no endpoint for peer {args.peer_id}; '
              f'run: am peer endpoint set {args.peer_id} <url>',
              file=sys.stderr)
        return 1
    # Build signed msg
    msg = build_rekey_message(old_peer_id=args.old, new_peer_id='')
    if args.dry_run:
        print(json.dumps(msg, indent=2, ensure_ascii=False))
        print('[INFO] --dry-run: msg built + verified but not sent')
        return 0
    # POST
    url = endpoint.rstrip('/') + '/v1/peer/recv'
    data = json.dumps({
        "msg_type": "rekey",
        "msg": msg,
    }).encode('utf-8')
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode('utf-8')
            print(f'[OK] sent rekey to {url}')
            print(f'   response ({resp.status}): {body[:200]}')
        return 0
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='replace')
        print(f'[ERR] HTTP {e.code} from peer: {body[:200]}', file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError) as e:
        print(f'[ERR] cannot reach peer at {url}: {e}', file=sys.stderr)
        return 1


def cmd_peer_send_topic(args) -> int:
    """v1.14.72 (Phase 3): build + POST my topic_index to a peer."""
    from .._internal.peer_identity import init_identity
    from .._internal.peer_relationships import (
        get_peer, list_topics_for_peer,
    )
    import urllib.request, urllib.error
    peer = get_peer(args.peer_id)
    if not peer:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    endpoint = peer.get('endpoint')
    if not endpoint:
        print(f'[ERR] no endpoint for peer {args.peer_id}', file=sys.stderr)
        return 1
    # Build topic_index msg (my local topics)
    me = init_identity()
    my_peer_id = me['peer_id']
    # NOTE: my own topic_index entries are usually empty (we track topics
    # for OTHER peers). For broadcast, we tag myself as the source.
    topics = list_topics_for_peer(my_peer_id)
    msg = {
        "sender_peer_id": my_peer_id,
        "sender_pubkey": me['public_key'],
        "topics": [
            {"topic": t["topic"], "weight": t["weight"],
             "fact_count": t["fact_count"]}
            for t in topics
        ],
        "timestamp": (datetime.datetime.now(datetime.timezone.utc)
                       .isoformat(timespec="seconds").replace("+00:00", "Z")),
    }
    if args.dry_run:
        print(json.dumps(msg, indent=2, ensure_ascii=False))
        print('[INFO] --dry-run: msg built but not sent')
        return 0
    url = endpoint.rstrip('/') + '/v1/peer/recv'
    data = json.dumps({"msg_type": "topic_index", "msg": msg}).encode('utf-8')
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode('utf-8')
            print(f'[OK] sent topic_index ({len(msg["topics"])} topics) to {url}')
            print(f'   response ({resp.status}): {body[:200]}')
        return 0
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='replace')
        print(f'[ERR] HTTP {e.code} from peer: {body[:200]}', file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError) as e:
        print(f'[ERR] cannot reach peer at {url}: {e}', file=sys.stderr)
        return 1

def cmd_peer_rl_status(args) -> int:
    """v1.15.22 Ship E: show per-peer rate limit summary (one peer or all)."""
    from .._internal.peer_rate_limit import (
        snapshot as _prl_snap, status_summary as _prl_sum, all_snapshots,
    )
    if args.peer_id:
        s = _prl_snap(args.peer_id)
        print(f'peer_id={s["peer_id"]} count={s["count"]}/{s["cap"]} '
              f'window_hours={s["window_hours"]} '
              f'last={s["last_request_iso"]} oldest={s["oldest_iso"]} '
              f'retry_after={s["retry_after_seconds"]}s')
        return 0
    summary = _prl_sum()
    print(f'peers_tracked={summary["peers_tracked"]} '
          f'requests_in_window={summary["requests_in_window"]} '
          f'cap_per_peer={summary["cap_per_peer_per_24h"]}/24h '
          f'window={summary["window_hours"]}h')
    rows = all_snapshots()
    if not rows:
        print('  (no peers in window)')
        return 0
    rows.sort(key=lambda r: r['count'], reverse=True)
    for r in rows:
        print(f'  peer_id={r["peer_id"]} count={r["count"]}/{r["cap"]} '
              f'last={r["last_request_iso"]}')
    return 0


def cmd_peer_rl_reset(args) -> int:
    """v1.15.22 Ship E: clear one peer's PPS rate-limit bucket (admin escape)."""
    from .._internal.peer_rate_limit import reset as _prl_reset
    n = _prl_reset(args.peer_id)
    print(f'[OK] cleared {n} entries for {args.peer_id}')
    return 0


def cmd_peer_rl_rebuild(args) -> int:
    """v1.15.22 Ship E: re-derive buckets from audit log (post-restart recovery)."""
    from .._internal.peer_rate_limit import (
        rebuild_from_audit as _prl_rebuild,
    )
    n = _prl_rebuild()
    print(f'[OK] rebuilt {n} entries from last-24h audit log')
    return 0


def cmd_peer_trust_bump(args) -> int:
    """v1.15.23 Ship F: add delta to a peer's trust (clamp 0..100)."""
    from .._internal.peer_relationships import bump_trust
    new = bump_trust(args.peer_id, args.delta)
    if new is None:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    print(f'[OK] trust={new} for {args.peer_id} (delta={args.delta:+d})')
    return 0


def cmd_peer_trust_decay(args) -> int:
    """v1.15.23 Ship F: decay stale peers (>30 days since updated_at, trust>30)
    by 5. Admin sweep; safe to run anytime."""
    from .._internal.peer_relationships import (
        list_peers, decay_peer_trust, DEFAULT_TRUST, DECAY_DAYS,
    )
    peers = list_peers(kind='friend')
    decayed = 0
    for p in peers:
        new = decay_peer_trust(p['peer_id'])
        if new is not None and new != int(p.get('trust') or 0):
            print(f'  {p["peer_id"]}: {p["trust"]} -> {new}')
            decayed += 1
    print(f'[OK] decayed {decayed} peer(s) (default_trust={DEFAULT_TRUST}, '
          f'decay_days={DECAY_DAYS})')
    return 0


def cmd_peer_trust_show(args) -> int:
    """v1.15.23 Ship F: show a peer's trust, error counter, last update."""
    from .._internal.peer_relationships import (
        get_peer, _error_count_path, DEFAULT_TRUST, DECAY_DAYS,
    )
    import datetime as _dt
    p = get_peer(args.peer_id)
    if not p:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    meta = p.get('metadata') or {}
    err_count = _error_count_path(meta)
    print(f'peer_id={args.peer_id}')
    print(f'  trust={p["trust"]} (default={DEFAULT_TRUST}, max=100)')
    print(f'  consecutive_error_count={err_count}')
    print(f'  updated_at={p.get("updated_at") or "?"}')
    print(f'  decay_threshold_days={DECAY_DAYS}')
    # Days since updated_at
    if p.get('updated_at'):
        try:
            ts = _dt.datetime.fromisoformat(
                p['updated_at'].replace('Z', '+00:00'))
            age = (_dt.datetime.now(_dt.timezone.utc) - ts).total_seconds() / 86400.0
            print(f'  age_days={age:.1f}')
            if age >= DECAY_DAYS and int(p['trust']) > DEFAULT_TRUST:
                print(f'  -> eligible for decay (next sweep would set '
                      f'trust={max(DEFAULT_TRUST, int(p["trust"]) - 5)})')
        except Exception:
            pass
    return 0



def cmd_peer_audit(args) -> int:
    """v1.15.25 (2026-09-28) Ship I: per-peer audit feed.

    Shows recent audit log entries for a peer_id. Useful for ops:
    - "what did peer X do in the last 24h?"
    - "did the rate limit fire on peer Y?"
    - "show me all adopt events for trust forensics"
    """
    from .._internal.audit_logger import astor_query_peer_audit
    rows = astor_query_peer_audit(
        args.peer_id,
        action=args.action or None,
        since=args.since or None,
        until=args.until or None,
        limit=int(args.limit or 50),
    )
    if not rows:
        print(f'(no audit rows for peer {args.peer_id} matching filters)')
        return 0
    print(f'[OK] {len(rows)} audit row(s) for {args.peer_id}:')
    for r in rows:
        md = r.get("metadata") or {}
        md_str = f' meta={json.dumps(md, ensure_ascii=False)[:80]}' if md else ''
        print(f'  [{r["ts"]}] action={r["action"]:<16} '
              f'tier={r["tier"]:<8} target={r.get("target") or "-"!s:<24} '
              f'reason={r.get("reason") or "-"!s}{md_str}')
    return 0



def cmd_peer_health(args) -> int:
    """v1.15.26 (2026-09-28) Ship J: per-peer health status.

    Shows aggregated health signals (relationship, audit last-seen,
    rate limit, error count, health classification) for one peer or
    all known peers. Useful for ops dashboards / cron sanity checks.
    """
    from .._internal.peer_health import (
        peer_health as _ph_one, all_peer_health as _ph_all,
    )
    if args.all:
        rows = _ph_all()
        if not rows:
            print('(no known peers)')
            return 0
        # Sort by health: healthy first, then degraded, then unreachable, then unknown
        order = {'healthy': 0, 'degraded': 1, 'unreachable': 2, 'unknown': 3}
        rows.sort(key=lambda r: (order.get(r.get('health', 'unknown'), 9),
                                  r.get('alias') or r.get('peer_id', '')))
        print(f'[OK] {len(rows)} peer(s):')
        for r in rows:
            pid = r.get('peer_id', '?')
            alias = r.get('alias') or '-'
            health = r.get('health', 'unknown')
            trust = r.get('trust', 0)
            online = '🟢' if r.get('online') else '⚪'
            rl = r.get('rate_limit') or {}
            rl_count = rl.get('count', 0)
            rl_cap = rl.get('cap', 0)
            last_seen = r.get('last_seen_iso') or 'never'
            last_action = r.get('last_action') or '-'
            print(f'  {online} {pid:<42} {health:<12} trust={trust:<3} '
                  f'rl={rl_count}/{rl_cap} last={last_seen[:19]} '
                  f'last_action={last_action}')
        return 0
    h = _ph_one(args.peer_id)
    if not h.get('found'):
        print(f'[WARN] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    print(f'peer_id   = {h.get("peer_id")}')
    print(f'alias     = {h.get("alias") or "(none)"}')
    print(f'kind      = {h.get("kind")}')
    print(f'trust     = {h.get("trust")} (default 30, max 100)')
    print(f'endpoint  = {h.get("endpoint") or "(not set)"}')
    print(f'has_pubkey= {h.get("has_pubkey")}')
    print(f'allow_search = {h.get("allow_search")}')
    rl = h.get('rate_limit') or {}
    if rl:
        print(f'rate_limit = {rl.get("count")}/{rl.get("cap")} '
              f'(oldest={rl.get("oldest_iso") or "?"}, '
              f'retry_after={rl.get("retry_after_seconds", 0)}s)')
    else:
        print('rate_limit = (no data)')
    print(f'last_seen = {h.get("last_seen_iso") or "never"}')
    print(f'last_action = {h.get("last_action") or "-"}')
    print(f'error_count = {h.get("error_count")}')
    print(f'online    = {h.get("online")}')
    print(f'health    = {h.get("health")}')
    return 0



def cmd_peer_quarantine(args) -> int:
    """v1.15.28 (2026-09-28) Ship L: quarantine a peer (auto-isolate).

    Quarantine excludes the peer from fanout + sets trust=0. The peer
    record is preserved (NOT deleted) so it can be unquarantined later.
    Use --list to show currently quarantined peers. Use --unquarantine
    to restore. Use --reason to record why (visible in metadata + audit).
    """
    from .._internal.peer_relationships import (
        quarantine_peer, unquarantine_peer, list_quarantined_peers,
        list_peers, get_peer,
    )
    if args.list:
        rows = list_quarantined_peers()
        if not rows:
            print('(no quarantined peers)')
            return 0
        print(f'[OK] {len(rows)} quarantined peer(s):')
        for r in rows:
            meta = r.get("metadata") or {}
            reason = meta.get("quarantine_reason") or "(no reason recorded)"
            at = meta.get("quarantined_at") or "?"
            print(f'  {r["peer_id"]} alias={r.get("alias") or "-"} '
                  f'trust={int(r.get("trust") or 0)} '
                  f'at={at[:19]} reason={reason!r}')
        return 0
    if args.unquarantine:
        if not args.peer_id:
            print('[ERR] --unquarantine requires peer_id', file=sys.stderr)
            return 1
        result = unquarantine_peer(args.peer_id, restore_trust=not args.no_restore)
        if not result:
            print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
            return 1
        print(f'[OK] unquarantined: {args.peer_id} '
              f'kind={result["kind"]} trust={int(result["trust"])}')
        return 0
    # Default: quarantine
    if not args.peer_id:
        print('[ERR] peer_id required (or use --list)', file=sys.stderr)
        return 1
    existing = get_peer(args.peer_id)
    if not existing:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    result = quarantine_peer(args.peer_id, reason=args.reason or "")
    if not result:
        print(f'[ERR] quarantine failed: {args.peer_id}', file=sys.stderr)
        return 1
    meta = result.get("metadata") or {}
    print(f'[OK] quarantined: {args.peer_id}')
    print(f'   reason={meta.get("quarantine_reason") or "(none)"}')
    print(f'   quarantined_at={meta.get("quarantined_at")}')
    print(f'   original_trust preserved: {meta.get("original_trust")}')
    return 0



def cmd_peer_export_config(args) -> int:
    """v1.15.29 (2026-09-28) Ship M: full peer-config export (v1.1 bundle).

    Includes all peer kinds (friend, blacklist, whitelist, pending,
    quarantine), topic_index per peer, and rate-limit snapshots.
    Public keys are stripped (re-add via `am peer add` after import).
    """
    from .._internal.peer_config_io import export_full_config
    import datetime as _dt
    import yaml as _yaml
    bundle = export_full_config()
    out_path = args.out
    if not out_path:
        ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        astor_dir = os.environ.get("ASTOR_DIR", "")
        out_path = (
            os.path.join(astor_dir, f"peer_config_{ts}.yaml")
            if astor_dir else f"peer_config_{ts}.yaml"
        )
    with open(out_path, "w", encoding="utf-8") as f:
        _yaml.safe_dump(bundle, f, allow_unicode=True, sort_keys=False)
    s = bundle.get("summary") or {}
    s = bundle.get("summary") or {}
    tp = s.get("total_peers", 0)
    fc = s.get("friend_count", 0)
    bc = s.get("blacklist_count", 0)
    qc = s.get("quarantine_count", 0)
    tc = s.get("topics_count", 0)
    print("[OK] exported " + str(tp) + " peer(s) to " + out_path)
    print("   friends=" + str(fc) + " blacklist=" + str(bc) + " quarantine=" + str(qc) + " topics=" + str(tc))
    return 0


def cmd_peer_import_config(args) -> int:
    """v1.15.29 Ship M: import a peer-config bundle (v1.0 or v1.1).

    Strategies:
      --strategy skip:        leave existing peers as-is (default; safest)
      --strategy overwrite:   replace trust/alias/metadata/kind
      --strategy add_only:    only add NEW peers
    """
    from .._internal.peer_config_io import import_full_config
    import yaml as _yaml
    with open(args.path, "r", encoding="utf-8") as f:
        bundle = _yaml.safe_load(f)
    if not bundle or not isinstance(bundle, dict):
        print("[ERR] not a valid YAML bundle", file=sys.stderr)
        return 1
    result = import_full_config(bundle, strategy=args.strategy)
    if "error" in result:
        print(f"[ERR] {result['error']}", file=sys.stderr)
        return 1
    v = result.get("version") or bundle.get("version")
    print("[OK] imported bundle version " + str(v))
    print("[OK] imported bundle version " + str(v))
    a = result.get("added", 0)
    s = result.get("skipped", 0)
    o = result.get("overwritten", 0)
    print("   added=" + str(a) + " skipped=" + str(s) + " overwritten=" + str(o))
    if result.get("topics_restored"):
        print("   topics_restored=" + str(result["topics_restored"]))
    if result.get("quarantined_restored"):
        print("   quarantined_restored=" + str(result["quarantined_restored"]))
    return 0



def cmd_peer_rekey_accept(args) -> int:
    """v1.15.30 (2026-09-28) Ship N: accept a pending rekey by id.

    Looks up the rekey record (by id), verifies the stored message
    signature, then applies it (updates pubkey etc.). Use `am peer
    rekey-log --status manual_pending` first to see what's pending.
    """
    from .._internal.peer_relationships import apply_rekey_by_id
    rid = int(args.rekey_id)
    result = apply_rekey_by_id(rid)
    if result is None:
        print(f"[ERR] rekey not found: {rid}", file=sys.stderr)
        return 1
    if "error" in result:
        print(f"[ERR] {result['error']}", file=sys.stderr)
        if "hint" in result:
            print(f"  hint: {result['hint']}", file=sys.stderr)
        return 1
    if result.get("already_applied"):
        print(f"[OK] rekey {rid} already applied (idempotent)")
        return 0
    print(f"[OK] rekey {rid} accepted and applied")
    inner = result.get("result") or {}
    if inner.get("trust_preserved") is not None:
        print(f"   trust_preserved={inner['trust_preserved']}")
    return 0


def cmd_peer_rekey_reject(args) -> int:
    """v1.15.30 Ship N: reject a pending rekey by id."""
    from .._internal.peer_relationships import reject_rekey_by_id
    rid = int(args.rekey_id)
    result = reject_rekey_by_id(rid, reason=args.reason or "")
    if result is None:
        print(f"[ERR] rekey not found or not in pending state: {rid}",
              file=sys.stderr)
        return 1
    if "error" in result:
        print(f"[ERR] {result['error']}", file=sys.stderr)
        return 1
    print(f"[OK] rekey {rid} rejected (reason=" + repr(args.reason or "(none)") + ")")
    return 0


def cmd_peer_rekey_pending(args) -> int:
    """v1.15.30 Ship N: list rekey entries awaiting admin confirmation."""
    from .._internal.peer_relationships import get_rekey_log
    rows = get_rekey_log(status='manual_pending')
    if not rows:
        print('(no pending rekey requests)')
        return 0
    print(f'[OK] {len(rows)} pending rekey(s):')
    for r in rows:
        old = r.get("old_peer_id", "")[:24]
        new = r.get("new_peer_id", "")[:24]
        at = (r.get("applied_at") or "?")[:19]
        note = r.get("note") or "-"
        has_msg = "+msg" if r.get("message") else "no-msg"
        rid_str = str(r.get("id"))
        line = ("  id=" + rid_str.rjust(4) + " " + old + "... -> " + new + "... at=" + at + " [" + has_msg + "] note=" + repr(note[:60]))
        print(line)
    print("Use `am peer rekey-accept <id>` to accept, "
          "`am peer rekey-reject <id> --reason X` to reject.")
    return 0


def cmd_peer_unallow_search(args) -> int:
    """v1.14.73 (2026-09-27) Phase 4 PPS: revoke a friend's search opt-in."""
    from .._internal.peer_relationships import set_allow_search, get_peer
    row = get_peer(args.peer_id)
    if not row:
        print(f'[ERR] peer not found: {args.peer_id}', file=sys.stderr)
        return 1
    ok = set_allow_search(args.peer_id, False)
    if not ok:
        print(f'[ERR] failed to revoke allow-search for {args.peer_id}', file=sys.stderr)
        return 1
    print(f'[OK] allow-search=False for {args.peer_id}')
    return 0


def cmd_decay_sweep_run(args) -> int:
    """v1.14.73 (2026-09-18): Auto soft-tombstone facts matching decay policy.

    Inspired by WeChat article "Alan 的记录与分享 - Agent Memory Lifecycle":
        "哪些信息应该被遗忘" → not what-age-based decay alone solves.
    Spec for this implementation:
        importance <= --max-importance
        AND (last_confirmed_at IS NULL OR last_confirmed_at < (now - --idle-days))
        AND access_count <= --low-access-count
        AND tombstoned = 0
    Soft-tombstone (UPDATE tombstoned=1, tombstoned_at=now) — keeps the row
    but excludes it from recall. Reversible via `POST /v1/fact/<id>/restore`. Logs to audit.

    Default: dry-run only. Pass --execute to actually write.
    """
    from ..bus import astor_bus
    from .._internal.audit_logger import astor_audit
    from datetime import datetime, timedelta, timezone

    tier = args.tier
    user_id = getattr(args, "user_id", None) or None
    max_imp = float(args.max_importance)
    idle_days = int(args.idle_days)
    max_access = int(args.low_access_count)
    limit = int(args.limit)
    # v1.15.8 (RRSI pass c): --max-sweep-size is an alias for --limit.
    # If the caller passed --max-sweep-size explicitly, prefer it.
    max_sweep = int(getattr(args, "max_sweep_size", None) or 0)
    if max_sweep > 0:
        limit = min(limit, max_sweep)
    execute = bool(getattr(args, "execute", False))
    reason = getattr(args, "reason", "decay_sweep_v1.14.73") or "decay_sweep_v1.14.73"
    # v1.15.3 (2026-09-22, MemTensor learning): incremental sweep via
    # --since-canonical-id. Default 0 = full sweep (legacy behavior).
    since_id = int(getattr(args, "since_canonical_id", 0) or 0)
    # v1.15.7 (2026-09-22, RRSI pass b): noise-floor gate.
    # --require-no-recall-days N: also require last_confirmed_at to be
    # older than now - N days (NULL counts as never-confirmed, eligible).
    # 0 = off (legacy: only importance + access_count gate).
    require_no_recall_days = int(getattr(args, "require_no_recall_days", 0) or 0)

    bus = astor_bus(tier=tier, user_id=user_id)
    # v1.14.73: idle-days is no longer used in query (last_confirmed_at reset on every read).
    # Keeping --idle-days argument for backwards compatibility but it has no effect.
    # cutoff = (datetime.now(timezone.utc) - timedelta(days=idle_days)).isoformat()  # disabled

    # v1.14.73 update: drop last_confirmed_at from decay criteria. last_confirmed_at
    # is reset on every read (fact 12055), so it can't serve as an "idle" proxy.
    # Decay now keys on importance + access_count alone (low-importance AND low-read).
    # v1.15.3: add `AND id > ?` for incremental sweep (MemTensor learning:
    # event-driven maintenance over full-table scan).
    # v1.15.7 (RRSI pass b): noise-floor — if --require-no-recall-days > 0,
    # also require last_confirmed_at to be NULL (never-confirmed) OR older
    # than now - N days. This is the RRSI "noise floor" gate: a fact
    # touched at least once in the window is too useful to be noise.
    cutoff_sql = ""
    cutoff_params: list = []
    if require_no_recall_days > 0:
        from datetime import timedelta as _td
        cutoff_iso = (datetime.now(timezone.utc) - _td(days=require_no_recall_days)).isoformat(timespec="seconds").replace("+00:00", "Z")
        cutoff_sql = "  AND (last_confirmed_at IS NULL OR last_confirmed_at < ?) "
        cutoff_params = [cutoff_iso]
    sql = (
        "SELECT id, content, importance, access_count, last_confirmed_at, "
        "       tombstoned, user_id, kind, namespace "
        "FROM memory_canonical "
        "WHERE tombstoned = 0 "
        "  AND id > ? "
        "  AND importance <= ? "
        "  AND access_count <= ?"
        + cutoff_sql +
        "LIMIT ?"
    )
    rows = list(bus.conn.execute(
        sql, tuple([since_id, max_imp, max_access] + cutoff_params + [limit])))
    eligible = [{"id": r[0], "content": (r[1] or "")[:120],
                 "importance": r[2], "access_count": r[3],
                 "last_confirmed_at": r[4], "kind": r[7],
                 "namespace": r[8], "user_id": r[6]} for r in rows]

    print(f"   tier={tier} user_id={user_id or '(default)'}  max_importance={max_imp}  max_access={max_access}")
    print(f"   eligible for soft-tombstone: {len(eligible)}")
    for f in eligible[:20]:
        print(f"     - id={f['id']:>5} imp={f['importance']:.2f} acc={f['access_count']:>3}  "
              f"last_confirmed={f['last_confirmed_at'] or 'NULL':<32}  "
              f"content={f['content']}")
    if len(eligible) > 20:
        print(f"     ... and {len(eligible) - 20} more")

    if not execute:
        print(f"[INFO] Dry-run only. Pass --execute to soft-tombstone {len(eligible)} facts.")
        return 0

    if not eligible:
        print("[OK] Nothing to soft-tombstone.")
        return 0

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    soft_tombstoned = 0
    for f in eligible:
        bus.conn.execute(
            # v1.16.98: keep the reason on the row, not just in the audit log.
            "UPDATE memory_canonical SET tombstoned = 1, tombstoned_at = ?, "
            "invalidated_reason = ?, verdict = 'forgotten' "
            "WHERE id = ? AND tombstoned = 0",
            (now_iso, "cli_decay_sweep", f["id"]),
        )
        astor_audit(
            actor="cli:decay-sweep",
            tier=tier,
            action="decay_sweep",
            user_id=user_id,
            target=f"fact_id={f['id']}",
            reason=reason,
            # v1.15.12 (2026-09-22): include kind / namespace / user_id in
            # audit metadata so `am decay-sweep stagnation` (v1.15.11) has
            # real dimensions to analyze. Without these, the stagnation
            # detector only saw "none" for every dimension.
            metadata={"importance": f["importance"], "access_count": f["access_count"],
                      "last_confirmed_at": f["last_confirmed_at"],
                      "kind": f.get("kind"), "namespace": f.get("namespace"),
                      "user_id": f.get("user_id"),
                      "eligible_for_decay": True},
            )
    print("   Reversible via: POST /v1/fact/<id>/restore")
    return 0


def cmd_consolidate(args) -> int:
    """v1.17.88: `am consolidate` -- ADR-0007 option C, the sleep-period
    memory maintenance pass (dedup / upgrade / classify / promote).

    The module (astor_memory/consolidate.py) shipped with ADR-0007 but the
    CLI subcommand was never wired, so the tool had no entry point and no
    callers -- the consolidation pass this ADR describes simply never ran.

    Default is a dry-run report. --execute applies the changes.
    """
    from ..consolidate import consolidate as _consolidate

    actions = [a.strip() for a in str(args.actions).split(',') if a.strip()]
    known = {'dedup', 'upgrade', 'classify', 'promote'}
    unknown = [a for a in actions if a not in known]
    if unknown:
        print(f'[ERR] unknown action(s): {", ".join(unknown)}. '
              f'Known: {", ".join(sorted(known))}', file=sys.stderr)
        return 2

    report = _consolidate(
        actions=actions,
        age_days=int(args.age_days),
        dry_run=not bool(getattr(args, 'execute', False)),
        user_id=args.user,
        tier=args.tier,
        cap=int(args.cap),
    )
    out = report.to_dict()
    print(json.dumps(out, ensure_ascii=False, indent=2))

    report_path = getattr(args, 'report', None)
    if report_path:
        try:
            Path(report_path).parent.mkdir(parents=True, exist_ok=True)
            Path(report_path).write_text(
                json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
            print(f'report written: {report_path}', file=sys.stderr)
        except OSError as exc:
            print(f'[ERR] could not write report: {exc}', file=sys.stderr)
            return 1
    return 0 if not report.errors else 1


def cmd_decay_sweep_stats(args) -> int:
    """Count facts that would qualify for decay sweep, no mutation."""
    from ..bus import astor_bus
    from datetime import datetime, timedelta, timezone

    tier = args.tier
    user_id = getattr(args, "user_id", None) or None
    max_imp = float(args.max_importance)
    idle_days = int(args.idle_days)
    max_access = int(args.low_access_count)
    # v1.15.3 (MemTensor learning): incremental counter, mirrors run flag.
    since_id = int(getattr(args, "since_canonical_id", 0) or 0)
    # v1.15.7 (RRSI pass b): mirror noise-floor on stats so the count
    # matches what `run` would actually sweep.
    require_no_recall_days = int(getattr(args, "require_no_recall_days", 0) or 0)

    bus = astor_bus(tier=tier, user_id=user_id)
    # v1.14.73: idle-days is no longer used in query (last_confirmed_at reset on every read).
    # Keeping --idle-days argument for backwards compatibility but it has no effect.
    # cutoff = (datetime.now(timezone.utc) - timedelta(days=idle_days)).isoformat()  # disabled

    # v1.14.73 update: same criteria as cmd_decay_sweep_run (idle criterion removed).
    # v1.15.3: add `AND id > ?` for incremental counter.
    # v1.15.7 (RRSI pass b): add noise-floor cut if --require-no-recall-days > 0.
    cutoff_sql = ""
    cutoff_params: list = []
    if require_no_recall_days > 0:
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=require_no_recall_days)).isoformat(timespec="seconds").replace("+00:00", "Z")
        cutoff_sql = " AND (last_confirmed_at IS NULL OR last_confirmed_at < ?)"
        cutoff_params = [cutoff_iso]
    eligible_count = list(bus.conn.execute(
        "SELECT COUNT(*) FROM memory_canonical "
        "WHERE tombstoned = 0 AND id > ? AND importance <= ? AND access_count <= ?"
        + cutoff_sql,
        tuple([since_id, max_imp, max_access] + cutoff_params),
    ))[0][0]

    # Reference: total in tier
    total_count = list(bus.conn.execute(
        "SELECT COUNT(*) FROM memory_canonical", ()
    ))[0][0]
    tombstoned_count = list(bus.conn.execute(
        "SELECT COUNT(*) FROM memory_canonical WHERE tombstoned = 1", ()
    ))[0][0]

    print(f"   tier={tier} user_id={user_id or '(default)'}")
    print(f"   eligible_for_decay: {eligible_count}")
    print(f"   total facts: {total_count} (active={total_count - tombstoned_count}, tombstoned={tombstoned_count})")
    return 0







def cmd_decay_sweep_stagnation(args) -> int:
    """v1.15.11 (2026-09-22, RRSI pass c deferred #3): read-only stagnation
    detector. Scans the last --window decay-sweep audit-log entries for
    the same (tier, kind, namespace, user_id) signature. If --thresh of
    the most recent entries share the same dimension, print a warning
    with the dominant dimension so the operator can widen the next
    sweep manually. Does NOT auto-change anything — pure observation.
    """
    import json
    import sqlite3
    import os
    from collections import Counter
    from pathlib import Path

    tier = args.tier
    user_id = getattr(args, "user_id", None) or None
    window = int(getattr(args, "window", 5))
    thresh = int(getattr(args, "thresh", 4))

    astor_dir = get_default_astor_dir()
    audit_db = Path(astor_dir) / "audit" / "astor_audit.db"
    if not audit_db.exists():
        print(f"[stagnation] audit db not found: {audit_db}")
        return 2

    try:
        conn = sqlite3.connect(str(audit_db))
    except sqlite3.Error as e:
        print(f"[stagnation] sqlite error: {e}")
        return 2

    # Pull last `window` decay-sweep audit rows for this tier/user_id.
    # Schema (v1.14.32+): audit(id, ts, actor, tier, action, user_id, target, reason, metadata_json).
    sql = (
        "SELECT ts, target, reason, metadata FROM audit "
        "WHERE action = 'decay_sweep' AND tier = ? "
        "ORDER BY id DESC LIMIT ?"
    )
    params: list = [tier, window]
    if user_id:
        sql += " AND user_id = ?"
        params.append(user_id)
    rows = list(conn.execute(sql, params))

    # Each row represents ONE swept fact in a run. Group by sweep-run
    # via reason prefix (we tag `--reason` with the wrapper name + since_id).
    # Simpler grouping: each row's `reason` shares the same prefix within
    # a single sweep call.
    sweep_groups: dict[str, list[dict]] = {}
    for ts, target, reason, mj in rows:
        try:
            meta = json.loads(mj or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
        # Reason prefix (before first space) — wrapper auto-fills:
        # "<caller> incremental sweep since_id=N". Caller is the run id.
        prefix = (reason or "").split(" ", 1)[0] or "unknown"
        sweep_groups.setdefault(prefix, []).append({
              "ts": ts, "target": target, "kind": meta.get("kind"),
              "namespace": meta.get("namespace"), "user_id": meta.get("user_id"),
              "reason": reason, "metadata": meta,
        })

    # Stagnation = at least --thresh of the last --window runs share
    # the same dominant kind/namespace/user_id.
    dominant_dims: dict[str, Counter] = {"kind": Counter(), "namespace": Counter(), "user_id": Counter()}
    per_run_dim: dict[str, dict] = {}
    for prefix, entries in sweep_groups.items():
        cnt_kind = Counter(e["kind"] for e in entries if e.get("kind"))
        cnt_ns = Counter(e["namespace"] for e in entries if e.get("namespace"))
        cnt_uid = Counter(e["user_id"] for e in entries if e.get("user_id"))
        per_run_dim[prefix] = {
              "kind": cnt_kind.most_common(1)[0] if cnt_kind else ("none", 0),
              "namespace": cnt_ns.most_common(1)[0] if cnt_ns else ("none", 0),
              "user_id": cnt_uid.most_common(1)[0] if cnt_uid else ("none", 0),
              "n_entries": len(entries),
        }
        if cnt_kind:
            dominant_dims["kind"][cnt_kind.most_common(1)[0][0]] += 1
        if cnt_ns:
            dominant_dims["namespace"][cnt_ns.most_common(1)[0][0]] += 1
        if cnt_uid:
            dominant_dims["user_id"][cnt_uid.most_common(1)[0][0]] += 1

    n_runs = len(sweep_groups)
    if n_runs == 0:
        print(f"[stagnation] no decay-sweep audit rows in window={window} for tier={tier}")
        return 0

    print(f"[stagnation] window={window} thresh={thresh} tier={tier} "
          f"user_id={user_id or '(default)'} -> {n_runs} sweep runs")
    stagnation_flagged: list[str] = []
    for dim, counter in dominant_dims.items():
        if not counter:
            continue
        top_value, top_count = counter.most_common(1)[0]
        if top_count >= thresh:
            stagnation_flagged.append(dim)
            print(f"  [STAGNATION] {dim}={top_value} in {top_count}/{n_runs} runs")
    if not stagnation_flagged:
        print(f"  [OK] no stagnation: dominant dimensions are well-distributed")
    print(f"  per-run dominant: {json.dumps(per_run_dim, ensure_ascii=False)}")
    conn.close()
    return 0 if not stagnation_flagged else 1


if __name__ == '__main__':
    sys.exit(main())
