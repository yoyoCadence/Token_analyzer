#!/usr/bin/env python3
"""Report the tokens that an agent used, without naming the project.

Writes reports/<reporter>.csv. Run it again at any time: rows with the same date,
project, agent and kind are replaced, and older rows that the logs no longer hold stay.

  collect.py claude --reporter NAME --project P07=/path/to/checkout
  collect.py codex  --reporter NAME --project P07=/path/to/checkout
  collect.py cloud  --reporter NAME --project P07=owner/repo
  collect.py manual --reporter NAME --project P07 --agent cursor --date 2026-01-31 \
             --input 1000 --output 200 [--cache-read N] [--cache-write N] [--cost 1.23 --cost-basis billed]
"""
import argparse
import collections
import glob
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as c  # noqa: E402
import validate  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def project_map(values):
    out = []
    for value in values:
        code, _, target = value.partition("=")
        if not c.PROJECT_RE.match(code) or not target:
            sys.exit("--project must look like P07=/path (or P07=owner/repo for cloud)")
        out.append((code, target.rstrip("/\\")))
    return out


def match_path(cwd, projects):
    norm = (cwd or "").replace("\\", "/").rstrip("/").lower()
    best = None
    for code, target in projects:
        base = os.path.expanduser(target).replace("\\", "/").rstrip("/").lower()
        if (norm == base or norm.startswith(base + "/")) and (best is None or len(base) > best[0]):
            best = (len(base), code)
    return best and best[1]


def collect_claude(files, projects):
    """Local Claude Code logs. One message can span several lines that repeat its usage,
    so usage is keyed by message id and request id, and the largest output is kept."""
    messages, skipped = {}, 0
    for path in files:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                message = row.get("message") if isinstance(row, dict) else None
                usage = message.get("usage") if isinstance(message, dict) else None
                if not usage or row.get("type") != "assistant" or message.get("model") == "<synthetic>":
                    continue
                code = match_path(row.get("cwd"), projects)
                if not code:
                    skipped += 1
                    continue
                key = (message.get("id"), row.get("requestId"))
                values = [usage.get("input_tokens") or 0, usage.get("output_tokens") or 0,
                          usage.get("cache_creation_input_tokens") or 0, usage.get("cache_read_input_tokens") or 0]
                old = messages.get(key)
                if old is None or values[1] >= old[2][1]:
                    messages[key] = (c.local_date(row["timestamp"]), code, values, row.get("sessionId"))
    return aggregate(messages.values()), skipped


def collect_codex(files, projects):
    """Codex rollout logs. token_count events carry a running total, so each event adds
    its increase. input_tokens includes cached input there, so it is taken out. The first
    total of a forked thread belongs to its parent and is used only as the starting point."""
    items, skipped = [], 0
    for path in files:
        code = previous = session = None
        forked = False
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = row.get("payload") if isinstance(row, dict) else None
                if not isinstance(payload, dict):
                    continue
                if row.get("type") == "session_meta" and session is None:
                    session = payload.get("id") or path
                    forked = bool(payload.get("forked_from_id"))
                    code = match_path(payload.get("cwd"), projects)
                elif row.get("type") == "turn_context" and payload.get("cwd"):
                    code = match_path(payload["cwd"], projects)
                elif row.get("type") == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info") or {}
                    total = info.get("total_token_usage")
                    if not total:
                        continue
                    now = [total.get("input_tokens") or 0, total.get("cached_input_tokens") or 0,
                           total.get("output_tokens") or 0]
                    if previous is None:
                        step = [0, 0, 0] if forked else now
                    elif now[0] < previous[0] or now[2] < previous[2]:
                        last = info.get("last_token_usage") or {}
                        step = [last.get("input_tokens") or 0, last.get("cached_input_tokens") or 0,
                                last.get("output_tokens") or 0]
                    else:
                        step = [max(0, a - b) for a, b in zip(now, previous)]
                    previous = now
                    if not any(step):
                        continue
                    if not code:
                        skipped += 1
                        continue
                    items.append((c.local_date(row["timestamp"]), code,
                                  [max(0, step[0] - step[1]), step[2], 0, step[1]], session or path))
    return aggregate(items), skipped


def aggregate(items):
    sums = collections.defaultdict(lambda: [0, 0, 0, 0])
    sessions = collections.defaultdict(set)
    for day, code, values, session in items:
        for i, value in enumerate(values):
            sums[day, code][i] += value
        sessions[day, code].add(session)
    return {key: (values, len(sessions[key])) for key, values in sums.items()}


def report_rows(sums, agent, kind="daily", cost=None):
    rows = []
    for (day, code), (values, count) in sorted(sums.items()):
        amount = cost.get((day, code)) if cost else None
        rows.append({"date": day, "project": code, "agent": agent, "kind": kind,
                     **dict(zip(c.TOKENS, values)),
                     "cost_usd": "" if amount is None else f"{amount:.4f}",
                     "cost_basis": "none" if amount is None else "list_price", "sessions": count})
    return rows


def upsert(path, rows):
    key = lambda r: (r["date"], r["project"], r["agent"], r["kind"])  # noqa: E731
    merged = {key(r): r for r in (c.read_csv(path) if os.path.exists(path) else [])}
    merged.update({key(r): r for r in rows})
    c.write_csv(path, c.REPORT_FIELDS, [merged[k] for k in sorted(merged)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", choices=["claude", "codex", "cloud", "manual"])
    parser.add_argument("--reporter", required=True, help="your own short name, e.g. codex-laptop (no project names)")
    parser.add_argument("--project", action="append", required=True)
    parser.add_argument("--logs", help="log folder, when it is not the default one")
    parser.add_argument("--out", default=os.path.join(ROOT, "reports"))
    parser.add_argument("--agent", choices=sorted(c.REPORT_AGENTS))
    parser.add_argument("--date")
    parser.add_argument("--kind", choices=sorted(c.REPORT_KINDS), default="daily")
    for name in ("input", "output", "cache-write", "cache-read", "sessions"):
        parser.add_argument("--" + name, type=int, default=1 if name == "sessions" else 0)
    parser.add_argument("--cost", type=float)
    parser.add_argument("--cost-basis", choices=["list_price", "billed"])
    args = parser.parse_args(argv)
    if not c.REPORTER_RE.match(args.reporter):
        parser.error("--reporter: 3-24 characters, lower-case letters, digits and hyphens")

    skipped = 0
    if args.source == "claude":
        files = c.transcript_files(args.logs)
        sums, skipped = collect_claude(files, project_map(args.project))
        rows = report_rows(sums, "claude-code-local")
    elif args.source == "codex":
        root = os.path.expanduser(args.logs or os.environ.get("CODEX_HOME", "~/.codex"))
        files = sorted(set(glob.glob(os.path.join(root, "**", "rollout-*.jsonl"), recursive=True)))
        sums, skipped = collect_codex(files, project_map(args.project))
        rows = report_rows(sums, "codex-local")
    elif args.source == "cloud":
        files = c.transcript_files(args.logs)
        wanted = {target.lower(): code for code, target in project_map(args.project)}
        today = args.date or datetime.now(c.TAIPEI).strftime("%Y-%m-%d")
        sums, costs = {}, {}
        for session in c.sessions_from_transcripts(files).values():
            code = next((wanted[r.lower()] for r in c.repos_of(session) if r.lower() in wanted), None)
            usage = c.usage_of(session)
            if not code or not usage:
                skipped += 1
                continue
            values, count = sums.get((today, code), ([0, 0, 0, 0], 0))
            sums[today, code] = ([a + b for a, b in zip(values, usage)], count + 1)
            costs[today, code] = costs.get((today, code), 0) + usage[4]
        rows = report_rows(sums, "claude-code-cloud", "cumulative", costs)
    else:
        if not args.agent or not args.date or len(args.project) != 1 or not c.PROJECT_RE.match(args.project[0]):
            parser.error("manual needs --agent, --date and one --project code")
        if (args.cost is None) != (args.cost_basis is None):
            parser.error("--cost and --cost-basis go together")
        files = []
        rows = [{"date": args.date, "project": args.project[0], "agent": args.agent, "kind": args.kind,
                 "input_tokens": args.input, "output_tokens": args.output,
                 "cache_write_tokens": args.cache_write, "cache_read_tokens": args.cache_read,
                 "cost_usd": "" if args.cost is None else f"{args.cost:.4f}",
                 "cost_basis": args.cost_basis or "none", "sessions": args.sessions}]
    if not rows:
        sys.exit(f"No usage matched. Read {len(files)} log files; {skipped} records were outside the given projects.")
    path = os.path.join(args.out, args.reporter + ".csv")
    upsert(path, rows)
    problems = validate.check_report(path)
    if problems:
        sys.exit("\n".join(problems))
    print(f"Wrote {len(rows)} rows to {path}. Skipped {skipped} records outside the given projects.")


if __name__ == "__main__":
    main()
