#!/usr/bin/env python3
"""Report the tokens used on this computer or in this account. No project is named in the output.

  collect.py --key KEY                       every log on this computer (Codex and Claude Code), or,
                                             in a Claude Code cloud session, the get_session results
  collect.py --key KEY --map PATH=owner/repo when a folder was moved or deleted (repeatable)
  collect.py --key KEY --push                for a schedule on this computer: get the latest version
                                             first, then commit and push the one file it wrote
  collect.py manual --key KEY --repo owner/repo --agent cursor --date 2026-01-31 \
             --input 1000 --output 200 [--cache-read N] [--cache-write N] [--cost 1.23 --cost-basis billed]

Each project becomes an id that only the owner of the key can turn back into a name. Names and
folders are printed on the screen for the user and are never written to a file. Run it as often
as you like: the same day is replaced, not added.
"""
import argparse
import collections
import contextlib
import glob
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as c  # noqa: E402
import validate  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRICES = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"


# ---------- which project ----------

def tidy(path):
    return (path or "").replace("\\", "/").rstrip("/")


class Repos:
    """Finds the repository of a folder, and remembers the folders that have none."""

    def __init__(self, mapped=()):
        self.mapped = sorted(((tidy(os.path.expanduser(p)).lower(), r) for p, r in mapped), key=lambda x: -len(x[0]))
        self.cache, self.unknown = {}, collections.Counter()

    def of(self, folder, recorded=None):
        """An explicit --map wins, then the address in the log, then the folder's own git remote."""
        if (folder, recorded) not in self.cache:
            low = tidy(folder).lower()
            chosen = next((r for base, r in self.mapped if low == base or low.startswith(base + "/")), None)
            self.cache[folder, recorded] = chosen or c.repo_path(recorded) or self.remote(folder)
        return self.cache[folder, recorded]

    @staticmethod
    def remote(folder):
        while folder and not os.path.isdir(folder) and os.path.dirname(folder) != folder:
            folder = os.path.dirname(folder)  # a removed worktree still lies inside its repository
        if not folder or not os.path.isdir(folder):
            return None

        def git(*args):
            done = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, errors="replace")
            return done.stdout.split("\n")[0].strip() if done.returncode == 0 else ""
        name = "origin" if git("remote", "get-url", "origin") else git("remote")
        return c.repo_path(git("remote", "get-url", name)) if name else None

    def label(self, folder, recorded, tokens):
        repo = self.of(folder, recorded)
        if not repo:
            self.unknown[folder or "(no folder recorded)"] += tokens
        return repo or c.NO_REPO


# ---------- logs ----------

def price_list():
    """A public list of API prices. It is only read: nothing about this computer is sent."""
    try:
        with urllib.request.urlopen(PRICES, timeout=30) as reply:
            return json.load(reply)
    except (OSError, ValueError):
        print("The price list could not be read, so this report has tokens but no cost. Run again later.")
        return {}


def list_cost(prices, model, usage):
    """The API list price of one message, or None when the list does not have its model."""
    price = prices.get(model) or prices.get(re.sub(r"-\d{8}$", "", model or ""))
    number = lambda name: usage.get(name) or 0  # noqa: E731
    long = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
    try:
        cost = (number("input_tokens") * price["input_cost_per_token"] + number("output_tokens") * price["output_cost_per_token"]
                + (number("cache_creation_input_tokens") - long) * price["cache_creation_input_token_cost"]
                + (long * price["cache_creation_input_token_cost_above_1hr"] if long else 0)
                + number("cache_read_input_tokens") * price["cache_read_input_token_cost"])
        for option in (usage.get("speed"), usage.get("inference_geo")):  # fast mode and a fixed region cost more
            cost *= (price.get("provider_specific_entry") or {}).get(option, 1)
        return float(cost)
    except (KeyError, TypeError):
        return None


def collect_claude(files, repos, prices):
    """Local Claude Code logs. One message can span several lines that repeat its usage,
    so usage is keyed by message id and request id, and the largest output is kept. A cloud
    session that was continued here brings its old messages along: the cloud counts those."""
    messages, cloud, unpriced = {}, set(), set()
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
                values = [usage.get("input_tokens") or 0, usage.get("output_tokens") or 0,
                          usage.get("cache_creation_input_tokens") or 0, usage.get("cache_read_input_tokens") or 0]
                key = (message.get("id"), row.get("requestId"))
                if row.get("entrypoint") == "remote":
                    cloud.add(key)
                elif key not in messages or values[1] >= messages[key][2][1]:
                    messages[key] = (c.closes(row["timestamp"]), row.get("cwd"), values, row.get("sessionId"), message.get("model"), usage)
    items, costs = [], {}
    for day, cwd, values, sid, model, usage in messages.values():
        items.append((day, repos.label(cwd, None, sum(values)), values, sid))
        key, cost = (day, items[-1][1].lower()), list_cost(prices, model, usage)
        costs[key] = None if cost is None or costs.get(key, 0) is None else costs.get(key, 0) + cost
        if cost is None:
            unpriced.add(model or "(no model recorded)")
    if cloud:
        print(f"\nLeft out {len(cloud):,} messages of cloud sessions that were continued here.")
    if prices and unpriced:
        print(f"\nNot in the price list, so their days have no cost: {', '.join(sorted(unpriced))}")
    return aggregate(items), costs


@contextlib.contextmanager
def open_log(path):
    """Codex compresses logs older than a week to .jsonl.zst."""
    if not path.endswith(".zst"):
        with open(path, encoding="utf-8", errors="replace") as fh:
            yield fh
        return
    for name in ("compression.zstd", "backports.zstd", "zstandard"):
        try:
            module = __import__(name, fromlist=["open"])
        except ImportError:
            continue
        with module.open(path, "rb") as raw:
            yield io.TextIOWrapper(raw, encoding="utf-8", errors="replace")
        return
    if not shutil.which("zstd"):
        sys.exit("Codex logs older than a week are compressed and this Python cannot read them. Nothing was written.\n"
                 "Install a reader, then run again:  python3 -m pip install zstandard")
    data = subprocess.run(["zstd", "-dcq", path], capture_output=True, check=True).stdout
    yield io.StringIO(data.decode("utf-8", "replace"))


def codex_files(root):
    found = {}
    for path in sorted(glob.glob(os.path.join(root, "**", "rollout-*.jsonl*"), recursive=True)):
        if path.endswith((".jsonl", ".jsonl.zst")):
            found.setdefault(os.path.basename(path).removesuffix(".zst"), path)  # the plain copy sorts first
    return sorted(found.values())


def collect_codex(files, repos):
    """Codex rollout logs. token_count events carry a running total, so each event adds
    its increase. input_tokens includes cached input there, so it is taken out. The first
    total of a forked thread belongs to its parent and is used only as the starting point."""
    items = []
    names = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    for path in files:
        home = cwd = recorded = previous = session = None
        forked = False
        with open_log(path) as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = row.get("payload") if isinstance(row, dict) else None
                if not isinstance(payload, dict):
                    continue
                if row.get("type") == "session_meta" and session is None:
                    session, forked = payload.get("id") or path, bool(payload.get("forked_from_id"))
                    home = cwd = payload.get("cwd")
                    recorded = (payload.get("git") or {}).get("repository_url")
                elif row.get("type") == "turn_context" and payload.get("cwd"):
                    cwd = payload["cwd"]
                elif row.get("type") == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info") or {}
                    total, last = info.get("total_token_usage"), info.get("last_token_usage") or {}
                    if not total:
                        continue
                    now = [total.get(n) or 0 for n in names]
                    if previous is None:
                        step = [0] * 4 if forked else now
                    elif now[0] < previous[0] or now[3] < previous[3]:
                        step = [last.get(n) or 0 for n in names]
                    else:
                        step = [max(0, a - b) for a, b in zip(now, previous)]
                    previous = now
                    if any(step):
                        inside = tidy(cwd) == tidy(home) or tidy(cwd).startswith(tidy(home) + "/")
                        values = [max(0, step[0] - step[1] - step[2]), step[3], step[2], step[1]]
                        label = repos.label(cwd, recorded if inside else None, sum(values))
                        items.append((c.closes(row["timestamp"]), label, values, session or path))
    return aggregate(items)


def aggregate(items):
    sums = collections.defaultdict(lambda: [0, 0, 0, 0])
    sessions = collections.defaultdict(set)
    for day, repo, values, session in items:
        for i, value in enumerate(values):
            sums[day, repo.lower()][i] += value
        sessions[day, repo.lower()].add(session)
    return {key: (values, len(sessions[key])) for key, values in sums.items()}


def collect_cloud(files, today):
    """Cloud sessions of this account, from the get_session results in this conversation."""
    sums, costs = {}, {}
    covered = {tuple(int(r[t]) for t in c.TOKENS) for path in glob.glob(os.path.join(ROOT, "snapshots", "*.csv"))
               for r in c.read_csv(path) if r["input_tokens"]}
    for session in c.sessions_from_transcripts(files).values():
        usage = c.usage_of(session)
        if not usage:
            continue
        if tuple(usage[:4]) in covered:
            sys.exit("This account is already recorded by the daily snapshot. Nothing was written.")
        key = today, (c.repos_of(session) or [c.NO_REPO])[0].lower()
        values, count = sums.get(key, ([0, 0, 0, 0], 0))
        sums[key] = ([a + b for a, b in zip(values, usage)], count + 1)
        costs[key] = costs.get(key, 0) + usage[4]
    return sums, costs


# ---------- output ----------

def report_rows(key, sums, agent, kind="daily", cost=None):
    rows = []
    for (day, repo), (values, count) in sorted(sums.items()):
        amount = cost.get((day, repo)) if cost else None
        rows.append({"date": day, "project": c.repo_id(key, repo), "agent": agent, "kind": kind,
                     **dict(zip(c.TOKENS, values)),
                     "cost_usd": "" if amount is None else f"{amount:.4f}",
                     "cost_basis": "none" if amount is None else "list_price", "sessions": count})
    return rows


def merge(old, new):
    """A day is replaced as a whole, so a folder that is mapped later leaves its old row behind.
    Tools delete old logs, so a day that now shows less than before keeps what it had. So does
    a day that had its cost and now lacks it, because the price list could not be read."""
    def days(rows):
        out = collections.defaultdict(list)
        for row in rows:
            out[row["date"], row["agent"], row["kind"]].append(row)
        return out
    size = lambda rows: (sum(int(r[t]) for r in rows for t in c.TOKENS), sum(r["cost_usd"] != "" for r in rows))  # noqa: E731
    before, after = days(old), days(new)
    for key, rows in after.items():
        if size(rows) >= size(before.get(key, [])):
            before[key] = rows
    return sorted((r for rows in before.values() for r in rows), key=lambda r: (r["date"], r["project"], r["agent"], r["kind"]))


def same_elsewhere(out, own, rows):
    """The same log counted under another name, for example a synced folder or a renamed computer."""
    mark = lambda r: (r["date"], r["project"], r["agent"], *(int(r[t]) for t in c.TOKENS))  # noqa: E731
    mine = {mark(r) for r in rows if sum(int(r[t]) for t in c.TOKENS)}
    for path in sorted(glob.glob(os.path.join(out, "*.csv"))):
        if os.path.abspath(path) != os.path.abspath(own) and mine & {mark(r) for r in c.read_csv(path)}:
            return os.path.basename(path)[:-4]
    return None


def git(*args):
    """Neutral name and address, because the repository is public. It never waits for an answer."""
    return subprocess.run(["git", "-C", ROOT, "-c", "user.name=usage report", "-c", "user.email=report@localhost",
                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, errors="replace",
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def update():
    if git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != "main":
        sys.exit("--push works only on the branch main. Nothing was written.")
    done = git("pull", "--rebase", "--autostash", "origin", "main")
    if done.returncode:
        sys.exit("The latest version could not be read. Nothing was written.\n" + done.stderr.strip())


def push(path):
    git("add", "--", path)
    git("commit", "-m", "report: usage update", "--", path)
    changed = git("diff", "--name-only", "origin/main..HEAD").stdout.split()
    if not changed:  # an earlier report that could not be pushed counts as new
        return print("Nothing new since the last report.")
    if any(not name.startswith("reports/") for name in changed):
        sys.exit("This folder has other commits that are not on GitHub, so nothing was pushed.")
    for _ in range(3):
        done = git("push", "origin", "HEAD:main")
        if not done.returncode:
            return print("Pushed.")
        git("pull", "--rebase", "--autostash", "origin", "main")  # another agent reported first
    sys.exit("The report was written but could not be pushed.\n" + done.stderr.strip())


def machine_name(key, cloud):
    """The same computer or account always gets the same name, and the name tells nothing."""
    who = os.environ.get("CLAUDE_CODE_ACCOUNT_UUID", "") if cloud else "|".join(
        [platform.system(), platform.node().split(".")[0], os.path.expanduser("~")])
    if not who:
        sys.exit("This account cannot be told apart from others. Add --reporter with a short name of your own.")
    return ("cloud-" if cloud else "pc-") + c.repo_id(key, who)[1:7]


def show(sums, title):
    totals = collections.defaultdict(lambda: [0, "9", ""])
    for (day, repo), (values, _) in sums.items():
        row = totals[repo]
        row[0], row[1], row[2] = row[0] + sum(values), min(row[1], day), max(row[2], day)
    print(f"\n{title}")
    for repo, (tokens, first, last) in sorted(totals.items(), key=lambda x: -x[1][0]):
        print(f"  {'(no repository)' if repo == c.NO_REPO else repo}: {tokens:,} tokens, {first} to {last}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", nargs="?", choices=["auto", "manual"], default="auto")
    parser.add_argument("--key", required=True, help="the project key that the user gave you")
    parser.add_argument("--map", action="append", default=[], metavar="PATH=owner/repo")
    parser.add_argument("--push", action="store_true", help="commit and push the report, for a schedule on this computer")
    parser.add_argument("--reporter", help="only to override the automatic file name")
    parser.add_argument("--repo", help="manual: the project's owner/repo")
    parser.add_argument("--agent", choices=sorted(c.REPORT_AGENTS))
    parser.add_argument("--date")
    parser.add_argument("--kind", choices=sorted(c.REPORT_KINDS), default="daily")
    for name in ("input", "output", "cache-write", "cache-read", "sessions"):
        parser.add_argument("--" + name, type=int, default=1 if name == "sessions" else 0)
    parser.add_argument("--cost", type=float)
    parser.add_argument("--cost-basis", choices=["list_price", "billed"])
    parser.add_argument("--out", default=os.path.join(ROOT, "reports"), help=argparse.SUPPRESS)
    parser.add_argument("--claude-logs", help=argparse.SUPPRESS)
    parser.add_argument("--codex-logs", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not c.key_ok(args.key):
        parser.error("--key is not complete. Copy it again from the user's message.")
    if args.reporter and not c.REPORTER_RE.match(args.reporter):
        parser.error("--reporter: 3-24 characters, lower-case letters, digits and hyphens")
    mapped = [m.rpartition("=")[::2] for m in args.map]
    if any(not p or not c.repo_path(r) for p, r in mapped):
        parser.error("--map must look like /old/folder=owner/repo")

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a folder name must not stop a run on an old console
    if args.push:
        update()
    cloud = bool(os.environ.get("CLAUDE_CODE_REMOTE")) and args.source == "auto"
    repos, rows = Repos([(p, c.repo_path(r)) for p, r in mapped]), []
    if args.source == "manual":
        if not args.agent or not args.date or not c.repo_path(args.repo):
            parser.error("manual needs --repo owner/repo, --agent and --date")
        if (args.cost is None) != (args.cost_basis is None):
            parser.error("--cost and --cost-basis go together")
        rows = report_rows(args.key, {(args.date, c.repo_path(args.repo)): (
            [args.input, args.output, args.cache_write, args.cache_read], args.sessions)}, args.agent, args.kind)
        if args.cost is not None:
            rows[0].update(cost_usd=f"{args.cost:.4f}", cost_basis=args.cost_basis)
    elif cloud:
        sums, costs = collect_cloud(c.transcript_files(args.claude_logs), args.date or c.closes(datetime.now(c.TAIPEI).isoformat()))
        show(sums, "Claude Code cloud sessions of this account:")
        rows = report_rows(args.key, sums, "claude-code-cloud", "cumulative", costs)
    else:
        codex = codex_files(os.path.expanduser(args.codex_logs or os.environ.get("CODEX_HOME") or "~/.codex"))
        claude = c.transcript_files(args.claude_logs or (os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects")
                                                         if os.environ.get("CLAUDE_CONFIG_DIR") else None))
        sums = collect_codex(codex, repos)
        show(sums, f"Codex on this computer ({len(codex)} log files):")
        rows += report_rows(args.key, sums, "codex-local")
        sums, costs = collect_claude(claude, repos, price_list() if claude else {})
        show(sums, f"Claude Code on this computer ({len(claude)} log files):")
        rows += report_rows(args.key, sums, "claude-code-local", cost=costs)
    if not rows:
        sys.exit("No usage was found, so nothing was written. Tell the user that this tool keeps no readable record here."
                 + (" In a cloud session, call list_sessions and then get_session for every session first." if cloud else ""))
    name = args.reporter or machine_name(args.key, cloud)
    path = os.path.join(args.out, name + ".csv")
    other = same_elsewhere(args.out, path, rows)
    if other:
        sys.exit(f"The same usage is already in {other}.csv. Nothing was written. Run again with --reporter {other}")
    old = c.read_csv(path) if os.path.exists(path) else []
    if args.source == "manual":  # one entered row replaces only itself
        mark = lambda r: (r["date"], r["project"], r["agent"], r["kind"])  # noqa: E731
        merged = sorted([r for r in old if mark(r) != mark(rows[0])] + rows, key=mark)
    else:
        merged = merge(old, rows)
    c.write_csv(path, c.REPORT_FIELDS, merged)
    problems = validate.check_report(path)
    if problems:
        sys.exit("\n".join(problems))
    if repos.unknown:
        print("\nCounted as (no repository). If you know the project of a folder, run again with --map FOLDER=owner/repo:")
        for folder, tokens in repos.unknown.most_common(20):
            print(f"  {folder}: {tokens:,} tokens")
    print(f"\nWrote reports/{name}.csv. The names and folders above are for the user only: do not put them in a file or a commit.")
    if args.push:
        push(path)


if __name__ == "__main__":
    main()
