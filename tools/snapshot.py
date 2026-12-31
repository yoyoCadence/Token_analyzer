#!/usr/bin/env python3
"""Daily snapshot of Claude Code session usage.

  snapshot.py plan    --state S              which sessions still need get_session
  snapshot.py clone   --state S --repos DIR  fetch commit history and file names (no contents)
  snapshot.py ingest  --state S --repos DIR --site DIR
                                             update the private state, write the public
                                             snapshot and the private dashboard data
  snapshot.py share   --state S --site DIR --out DIR
                                             copy of the dashboard data for other people:
                                             codes and numbers only
  snapshot.py widget  --state S --site DIR --out DIR
                                             the few numbers that the phone widget shows (private)
  snapshot.py leakcheck --state S            stop if any private name would be published

The state file maps codes to real names. It is private: keep it out of this repository.
"""
import argparse
import collections
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as c  # noqa: E402
import validate  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUTOMATION, NO_REPO = "@automation", c.NO_REPO
# Longest gap between two commits that counts as work, in minutes. Set by comparing the sum of
# the gaps with the API time that sessions reported: 10 to 30 fits, 180 is five times too much.
# The second value is only used to show how far the estimate moves.
GAP_CAP_MIN, GAP_CAP_WIDE = 15, 60


def load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save(path, doc, records=False):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        if records:
            fh.write("[\n" + ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in doc) + "\n]\n")
        else:
            json.dump(doc, fh, ensure_ascii=False, indent=1)


def norm_id(text):
    return re.sub(r"^cse_", "session_", text)


# ---------- reading this run's tool results ----------

def listed_sessions(files, since=None):
    """Rows of every list_sessions page. The tool answers with objects or with columns."""
    rows, more, complete = {}, False, False
    for _, text in c.tool_results(files, {"list_sessions"}, since):
        doc = c.first_json(text, '{"ccr"')
        if not doc:
            continue
        page = doc["ccr"]
        more = bool(page.get("has_more"))
        complete = complete or not more
        for item in page.get("data") or []:
            if isinstance(item, list):
                item = dict(zip(page["columns"], item))
            rows[item["id"]] = item
    return rows, more and not complete


def extra_ids(files, fetched, since=None):
    """Sessions that list_sessions leaves out: the project coordinator and routine runs."""
    coordinator, routines = set(), set()
    for name, text in c.tool_results(files, {"resolve_project_session", "list_triggers"}, since):
        if name == "resolve_project_session":
            coordinator.update(re.findall(r'"session_id":\s*"(session_\w+)"', text))
        else:
            # The session that a schedule reports to. It is how a new coordinator is found.
            routines.update(re.findall(r'"persistent_session_id":\s*"(session_\w+)"', text))
            for run in re.findall(r'"last_run":\s*(\{[^{}]*\})', text):
                routines.update(norm_id(x) for x in re.findall(r'"session_id":\s*"((?:session|cse)_\w+)"', run))
    for session in fetched.values():
        for relay in (session.get("external_metadata") or {}).get("hearth_routine_relays") or []:
            if relay.get("routine_session_id"):
                routines.add(norm_id(relay["routine_session_id"]))
    return coordinator, routines - coordinator


def needed(state, files, now):
    since = state["runs"][-1]["at"] if state["runs"] else None
    fetched = c.sessions_from_transcripts(files, since)
    listed, more = listed_sessions(files, since)
    coordinator, routines = extra_ids(files, fetched, since)
    known = state["sessions"]
    coordinator |= {sid for sid, entry in known.items() if entry.get("kind") == "coordinator"}
    want = []
    for sid, row in listed.items():
        old = known.get(sid)
        if old is None or c.parse_time(row["updated_at"]) - c.parse_time(old["updated"]) >= timedelta(seconds=1):
            want.append(sid)
    want += [s for s in sorted(coordinator)]
    recent = (now - timedelta(days=2)).isoformat()
    want += [s for s in sorted(routines - set(listed)) if s not in known or known[s]["updated"] >= recent[:19]]
    unique = list(dict.fromkeys(want))
    return unique, fetched, listed, more, coordinator


def still_to_fetch(want, fetched, listed):
    """Also names a session that was looked up before the list showed newer activity."""
    def behind(sid):
        row = listed.get(sid)
        return row and c.parse_time(row["updated_at"]) - c.parse_time(fetched[sid]["updated_at"]) >= timedelta(seconds=1)
    return [s for s in want if s not in fetched or behind(s)]


# ---------- projects ----------

def project_code(state, repo):
    for code, project in state["projects"].items():
        if project["repo"].lower() == repo.lower():
            return code
    number = max([int(k[1:]) for k in state["projects"]] or [0]) + 1
    code = f"P{number:02d}"
    label = {AUTOMATION: "自動化與總管", NO_REPO: "未掛 repo"}.get(repo, repo.split("/")[-1])
    state["projects"][code] = {"repo": repo, "label": label}
    return code


def session_kind(session, coordinator):
    if session["id"] in coordinator or session.get("origin") == "claude-in-hearth" or "hearth_routine_relays" in (session.get("external_metadata") or {}):
        return "coordinator"
    if session.get("origin") in ("scheduled_trigger", "force_run_trigger"):
        return "routine"
    return "local" if session.get("environment_kind") == "bridge" else "cloud"


def session_details(session):
    """What only the private dashboard shows: how a session ran and where it stands."""
    context, meta = session.get("session_context") or {}, session.get("external_metadata") or {}
    turn, used = session.get("post_turn_summary") or {}, meta.get("context_usage") or {}
    return {"effort": context.get("effort_level") or "",
            "state": session.get("status_bucket", "").replace("SESSION_STATUS_BUCKET_", "").lower(),
            "needs": turn.get("needs_action") or (turn.get("status_detail") or "" if turn.get("status_category") == "failed" else ""),
            "branch": next(iter((meta.get("current_branches") or {}).values()), ""),
            "context": [used["used_tokens"], used["max_tokens"]] if used.get("max_tokens") else None}


def update_sessions(state, fetched, coordinator, at):
    changed, anomalies = 0, []
    for sid, session in fetched.items():
        old = state["sessions"].get(sid)
        if old and c.parse_time(session["updated_at"]) < c.parse_time(old["updated"]):
            continue
        kind = session_kind(session, coordinator)
        if old:
            entry = old
        else:
            repos = c.repos_of(session)
            repo = repos[0] if repos else (AUTOMATION if kind in ("routine", "coordinator") else NO_REPO)
            number = max([int(e["code"][1:]) for e in state["sessions"].values()] or [0]) + 1
            entry = state["sessions"][sid] = {"code": f"S{number:03d}", "project": project_code(state, repo),
                                              "status": "unavailable"}
        if kind in ("routine", "coordinator") and state["projects"][entry["project"]]["repo"] == NO_REPO:
            entry["project"] = project_code(state, AUTOMATION)
        context = session.get("session_context") or {}
        entry.update({
            "title": session.get("title") or "(無標題)", "kind": kind,
            "model": (session.get("external_metadata") or {}).get("last_served_model") or context.get("model") or "",
            "created": session["created_at"][:19] + "Z", "updated": session["updated_at"],
            "summary": (session.get("post_turn_summary") or {}).get("recent_action") or entry.get("summary", ""),
            **session_details(session),
        })
        usage = c.usage_of(session)
        if not usage:
            continue
        past = state["history"].setdefault(sid, [])
        if past and usage[4] < past[-1][5] - 0.01:
            anomalies.append(entry["code"])
        if not past or past[-1][1:] != usage:
            past.append([at, *usage])
            changed += 1
        entry["status"] = "measured"
    return changed, anomalies


# ---------- commits ----------

CLONE_FILTER = "blob:none"  # commits and file names, no file contents
TRAILER = re.compile(r"(?im)^(?:co-authored-by|signed-off-by|claude-session):.*$|^.*generated with \[?claude code.*$|^https://claude\.ai/code/\S+$")


def tidy_body(body):
    return re.sub(r"\n{3,}", "\n\n", TRAILER.sub("", body)).strip()[:2000]


def areas(files):
    """The folders a commit touched most, two levels deep."""
    count = collections.Counter("/".join(f.split("/")[:-1][:2]) or "(根目錄)" for f in files)
    return [f"{name} ({n})" for name, n in count.most_common(5)]


def clone_all(state, folder):
    os.makedirs(folder, exist_ok=True)
    failed = []
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for code, project in state["projects"].items():
        repo = project["repo"]
        if repo.startswith("@") or project.get("host", "github.com") != "github.com":
            continue
        path = os.path.join(folder, code + ".git")
        kept = subprocess.run(["git", "-C", path, "config", "remote.origin.partialclonefilter"],
                              capture_output=True, text=True).stdout.strip() if os.path.isdir(path) else ""
        if os.path.isdir(path) and kept != CLONE_FILTER:
            shutil.rmtree(path)  # an older clone without file names
        if os.path.isdir(path):
            command = ["git", "-C", path, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/heads/*"]
        else:
            command = ["git", "clone", "-q", "--bare", "--filter=" + CLONE_FILTER, f"https://github.com/{repo}", path]
        try:
            ok = subprocess.run(command, env=env, capture_output=True, timeout=600).returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
        if not ok:
            failed.append(repo)
    return failed


def read_commits(state, folder):
    """One record per (project, subject): a rebase or a squash keeps the subject, so
    copies of the same work on several branches count once."""
    by_code = {}
    for path in sorted(glob.glob(os.path.join(folder, "P*.git"))):
        code = os.path.basename(path)[:-4]
        text = subprocess.run(["git", "-C", path, "log", "--all", "--no-merges", "--no-renames", "--name-only",
                               "--format=%x1e%aI%x1f%s%x1f%b%x1f%H%x1f"], capture_output=True, text=True, errors="replace",
                              env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}).stdout
        seen = {}
        for record in text.split("\x1e"):
            parts = record.strip("\n").split("\x1f")
            if len(parts) < 5:
                continue
            when, subject, body, sha, files = parts
            files = [f for f in files.split("\n") if f]
            links = re.findall(r"session_[A-Za-z0-9]{20,}", body)
            known = next((s for s in links if s in state["sessions"]), None)
            if known:
                who = "measured"
            elif links:
                who = "claude_elsewhere"
            elif re.search(r"(?im)^co-authored-by:\s*claude", body):
                who = "claude_unlinked"
            else:
                who = "unsigned"
            title = re.sub(r"\s*\(#\d+\)$", "", subject).strip()
            pr = re.search(r"\(#(\d+)\)$", subject)
            old = seen.get(title)
            pr = int(pr[1]) if pr else old["pr"] if old else 0
            rank = ["measured", "claude_elsewhere", "claude_unlinked", "unsigned"]
            if old is not None and rank.index(who) >= rank.index(old["w"]):
                old["pr"] = pr
            else:
                seen[title] = {"h": sha[:10], "n": len(files), "pr": pr, "b": tidy_body(body), "a": areas(files), "p": code, "s": state["sessions"][known]["code"] if known else "",
                               "w": who, "d": when, "t": title, "k": c.classify(title, state["projects"][code].get("default_type"))}
        by_code[code] = list(seen.values())
    return by_code


def gap_weights(created, items, cap):
    last, held, weights = c.parse_time(created), 0, []
    for item in items:
        now = c.parse_time(item["d"])
        gap = min(max((now - last).total_seconds() / 60, 0.5), cap)
        last = now
        if c.MARKER.search(item["t"]):
            held = max(held, gap)
            weights.append(0)
        else:
            weights.append(max(gap, held))
            held = 0
    return weights


def spread_cost(state, commits):
    """Estimate what each commit cost: its session's measured cost, shared out by the time
    since the previous commit. A commit that only moves a task card gets nothing and passes
    its time on. e is the estimate; r (longer gaps count) and q (equal shares) show its spread."""
    groups = collections.defaultdict(list)
    for item in commits:
        item.update(e=0, r=0, q=0)
        if item["s"]:
            groups[item["s"]].append(item)
    for sid, entry in state["sessions"].items():
        items = sorted(groups.get(entry["code"], []), key=lambda x: c.parse_time(x["d"]))
        cost = state["history"][sid][-1][5] if state["history"].get(sid) else 0
        if not items or not cost:
            continue
        equal = [0 if c.MARKER.search(x["t"]) else 1 for x in items]
        for key, weights in (("e", gap_weights(entry["created"], items, GAP_CAP_MIN)),
                             ("r", gap_weights(entry["created"], items, GAP_CAP_WIDE)), ("q", equal)):
            if not sum(weights):
                weights = [1] * len(items)
            for item, weight in zip(items, weights):
                item[key] = round(cost * weight / sum(weights), 4)


# ---------- other accounts ----------

ACCOUNT_CODE = re.compile(r"^[B-H]-P\d+$")
COMPUTER = "L-"


def no_repo(state):
    return next((k for k, v in state["projects"].items() if v["repo"] == c.NO_REPO), None)


def with_accounts(state, commits, at, root=ROOT):
    """The state plus the Claude accounts that report their totals to reports/. Their sessions
    are not known one by one, so each account has one entry per project, with a code such as
    B-P07. The commits whose session this account cannot find are taken as that account's
    work. The saved state never holds any of this."""
    for x in commits:
        if ACCOUNT_CODE.match(x["s"]):  # commits kept from an earlier run
            x.update(s="", w="claude_elsewhere")
    reports, none = collections.defaultdict(list), no_repo(state)
    for row in agent_reports(state, root):
        if (row["agent"], row["kind"]) == ("claude-code-cloud", "cumulative") and row["date"] <= c.closes(at):
            reports[row["reporter"]].append(row)
    sessions, history, accounts = {}, {}, []
    order = sorted(reports, key=lambda n: (min(r["date"] for r in reports[n]), n))
    for letter, name in zip("BCDEFGH", order):
        dates = sorted({r["date"] for r in reports[name]})
        accounts.append({"a": letter, "reporter": name, "first": dates[0], "last": dates[-1]})
        totals = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0, 0, 0, 0.0, 0]))
        for r in reports[name]:
            code = r["project"] if r["project"] in state["projects"] else none
            if code:
                cell = totals[code][r["date"]]
                for i, value in enumerate([*(int(r[t]) for t in c.TOKENS), float(r["cost_usd"] or 0), int(r["sessions"])]):
                    cell[i] += value
        work = [x for x in commits if x["w"] == "claude_elsewhere" and x["p"] in totals and c.closes(x["d"]) <= dates[-1]]
        for x in work:
            x.update(s=f"{letter}-{x['p']}", w="measured")
        since = min([x["d"] for x in work] + [dates[0] + "T12:00:00Z"], key=c.parse_time)
        for project, by_date in totals.items():
            code, rows = f"{letter}-{project}", []
            for d in dates:  # a total never falls: a report that missed a session is made good by the next one
                old = rows[-1][1:] if rows else [0] * 5
                rows.append([f"{d}T12:00:00Z", *(max(a, b) for a, b in zip(by_date[d][:5], old))])
            history[code] = rows
            sessions[code] = {"code": code, "project": project, "title": "", "kind": "account", "status": "measured", "model": "",
                              "created": since, "updated": rows[-1][0],
                              "a": letter, "n": max(v[5] for v in by_date.values()), "runs": [{"at": r[0]} for r in rows]}
    return {**state, "sessions": {**state["sessions"], **sessions}, "history": {**state["history"], **history}, "accounts": accounts}


def with_computers(state, commits, at, root=ROOT):
    """The state plus the Claude Code logs on the user's computers, which the user said belong
    to this account. There is one entry per project, with a code such as L-P07, and every day
    is measured. A row without a cost stays out. In the days that the logs cover, commits that
    Claude signed without a session link are taken as this work."""
    for x in commits:
        if x["s"].startswith(COMPUTER):
            x.update(s="", w="claude_unlinked")
    days, seen, none = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0, 0, 0, 0.0])), collections.defaultdict(set), no_repo(state)
    for r in agent_reports(state, root):
        code = r["project"] if r["project"] in state["projects"] else none
        if (r["agent"], r["kind"]) == ("claude-code-local", "daily") and r["cost_usd"] and r["date"] <= c.closes(at) and code:
            seen[r["reporter"]].add(r["date"])
            for i, value in enumerate([*(int(r[t]) for t in c.TOKENS), float(r["cost_usd"])]):
                days[code][r["date"]][i] += value
    sessions, history = {}, {}
    if days:
        first, last = min(map(min, seen.values())), max(map(max, seen.values()))
        eve = (datetime.fromisoformat(first) - timedelta(days=1)).strftime("%Y-%m-%d")
        runs = [{"at": f"{d}T12:00:00Z"} for d in days_between(eve, last)]
    for project, by_date in days.items():
        code, rows, start = COMPUTER + project, [], min(by_date)
        for d in sorted(by_date):
            rows.append([f"{d}T12:00:00Z", *(a + b for a, b in zip(by_date[d], rows[-1][1:] if rows else [0] * 5))])
        for x in commits:
            if x["w"] == "claude_unlinked" and x["p"] == project and start <= c.closes(x["d"]) <= last:
                x.update(s=code, w="measured")
        history[code] = rows
        sessions[code] = {"code": code, "project": project, "title": "", "kind": "computer", "status": "measured", "model": "",
                          "created": start + "T06:00:00+08:00", "updated": rows[-1][0], "runs": runs}
    return {**state, "sessions": {**state["sessions"], **sessions}, "history": {**state["history"], **history},
            "computers": [{"reporter": n, "first": min(d), "last": max(d)} for n, d in sorted(seen.items())]}


# ---------- outputs ----------

def days_between(first, last):
    start, n = datetime.fromisoformat(first), (datetime.fromisoformat(last) - datetime.fromisoformat(first)).days
    return [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n + 1)]


def daily_deltas(state):
    """Measured increase between two snapshots, by date in Taipei. A snapshot taken before six
    in the morning closes the day before. The first snapshot of a session is a starting
    balance, unless the session began after the previous run. When days were missed, the
    increase belongs to all of them together: from is the first day it covers."""
    out = collections.defaultdict(lambda: [[0, 0, 0, 0], 0.0, None])

    for sid, rows in state["history"].items():
        entry = state["sessions"][sid]
        runs = entry.get("runs") or state["runs"]
        for i, row in enumerate(rows):
            if i:
                before = rows[i - 1]
            else:
                earlier = [r["at"] for r in runs if r["at"] < row[0]]
                if not earlier or c.parse_time(entry["created"]) < c.parse_time(earlier[-1]):
                    continue
                before = [None, 0, 0, 0, 0, 0]
            day = c.closes(row[0])
            key = day, entry["project"], entry["code"]
            seen = [r["at"] for r in runs if r["at"] < row[0] and entry["code"] not in r.get("missing", [])]
            if seen:
                start = (datetime.fromisoformat(c.closes(seen[-1])) + timedelta(days=1)).strftime("%Y-%m-%d")
                if start < day:
                    out[key][2] = min(start, out[key][2] or start)
            out[key][0] = [t + new - old for t, new, old in zip(out[key][0], row[1:5], before[1:5])]
            out[key][1] += row[5] - before[5]
    return [{"date": d, "p": p, "s": s, "u": t, "usd": round(u, 4), **({"from": f} if f else {})}
            for (d, p, s), (t, u, f) in sorted(out.items())]


def day_series(state, commits):
    """The cost and tokens of every session on every day. A day with its own snapshots is
    measured. What came before the first snapshot, and what missed days share, is measured
    only as a sum: it goes to the days of the session's commits, by their estimated cost, or
    evenly to the days on which the session was open. Those rows carry est."""
    weight = collections.defaultdict(collections.Counter)
    for x in commits:
        if x["s"]:
            weight[x["s"]][c.closes(x["d"])] += x["e"]
            if ACCOUNT_CODE.match(x["s"]):
                weight[x["s"][0]][c.closes(x["d"])] += x["e"]
    measured = collections.defaultdict(list)
    for row in daily_deltas(state):
        measured[row["s"]].append(row)
    out = []

    def spread(entry, values, first, last):
        for key in (entry["code"], entry.get("a")):  # an account's project without commits follows its other work
            share = {d: w for d, w in weight[key].items() if first <= d <= last and w > 0}
            if share:
                break
        if not share:
            begin = min(last, max(first, c.closes(entry["created"])))
            share = dict.fromkeys(days_between(begin, max(begin, min(last, c.closes(entry["updated"])))), 1)
        left, total = list(values), sum(share.values())
        for i, (d, w) in enumerate(sorted(share.items())):
            part = left if i == len(share) - 1 else [round(v * w / total, 0 if n < 4 else 4) for n, v in enumerate(values)]
            left = [a - b for a, b in zip(left, part)]
            out.append({"date": d, "p": entry["project"], "s": entry["code"], "u": [int(v) for v in part[:4]], "usd": round(part[4], 4), "est": 1})

    for sid, rows in state["history"].items():
        entry = state["sessions"][sid]
        mine = measured[entry["code"]]
        before = [t - sum([*r["u"], r["usd"]][i] for r in mine) for i, t in enumerate(rows[-1][1:])]
        if before[4] > 0.005:
            spread(entry, before, c.closes(entry["created"]), c.closes(rows[0][0]))
        for row in mine:
            if "from" in row:
                spread(entry, [*row["u"], row["usd"]], row["from"], row["date"])
            elif row["usd"] or any(row["u"]):
                out.append(row)
    return sorted(out, key=lambda r: (r["date"], r["p"], r["s"], r.get("est", 0)))


def public_snapshot(state, date, root=ROOT):
    rows = []
    for sid, entry in sorted(state["sessions"].items(), key=lambda x: x[1]["code"]):
        past = state["history"].get(sid)
        values = past[-1][1:] if past else ["", "", "", "", ""]
        rows.append({"session": entry["code"], "project": entry["project"], "kind": entry["kind"],
                     "status": entry["status"], **dict(zip(c.TOKENS, values[:4])),
                     "cost_usd": f"{values[4]:.6f}" if past else ""})
    path = os.path.join(root, "snapshots", date + ".csv")
    c.write_csv(path, c.SNAPSHOT_FIELDS, rows)
    return path


def agent_reports(state, root=ROOT):
    """Agents write keyed ids. Turn them back into codes; an id that fits no known project stays."""
    key, codes, rows = state.get("report_key"), {}, []
    for code, project in state["projects"].items() if key else []:
        for repo in [project["repo"], *project.get("aliases", [])]:
            codes[c.repo_id(key, repo)] = code
    for path in sorted(glob.glob(os.path.join(root, "reports", "*.csv"))):
        if validate.check_report(path):
            continue
        name = os.path.splitext(os.path.basename(path))[0]
        rows += [{**r, "project": codes.get(r["project"], r["project"]), "reporter": name} for r in c.read_csv(path)]
    return rows


def cost_parts(state, entry, values):
    """Split a measured cost into input, output, cache write and cache read. Cache writes have
    two prices (short and long lifetime), so they are what remains after the other three. The
    split is given only when that remainder fits between the two prices."""
    price = next((v for k, v in state.get("prices", {}).items() if entry["model"].startswith(k)), None)
    if not price or not values:
        return None
    fresh, out, write, read, cost = values
    parts = [fresh * price["input"] / 1e6, out * price["output"] / 1e6, 0, read * price["cache_read"] / 1e6]
    parts[2] = cost - sum(parts)
    low, high = price["cache_write"]
    if not low * write / 1e6 * 0.98 - 0.01 <= parts[2] <= high * write / 1e6 * 1.02 + 0.01:
        return None
    return [round(x, 4) for x in parts]


def site_data(state, commits):
    sessions = []
    count = collections.Counter(x["s"] for x in commits if x["s"])
    for sid, entry in state["sessions"].items():
        past = state["history"].get(sid)
        sessions.append({"code": entry["code"], "id": sid, "p": entry["project"], "title": entry["title"],
                         "kind": entry["kind"], "status": entry["status"], "model": entry["model"],
                         "created": entry["created"], "updated": entry["updated"][:19] + "Z",
                         "note": entry.get("note", ""), "summary": entry.get("summary", ""),
                         **{k: entry.get(k) for k in ("effort", "state", "needs", "branch", "context")},
                         **{k: entry[k] for k in ("a", "n") if k in entry},
                         "commits": count.get(entry["code"], 0), "u": past[-1][1:] if past else None,
                         "parts": cost_parts(state, entry, past[-1][1:] if past else None)})
    return {"projects": [{"code": k, "label": v["label"], "repo": v["repo"], "host": v.get("host", "github.com")} for k, v in state["projects"].items()],
            "sessions": sessions, "daily": daily_deltas(state), "series": day_series(state, commits), "runs": state["runs"][-60:],
            "reports": agent_reports(state), "report_key": state.get("report_key", ""),
            "home": state.get("home", ""), "accounts": state.get("accounts", []), "computers": state.get("computers", []), "stale_repos": state.get("stale_repos", [])}


def build_site(state, folder, repos, at):
    """Write the dashboard's data files. Projects that cannot be read keep their earlier commits."""
    old_path = os.path.join(folder, "commits.json")
    commits = collections.defaultdict(list)
    for item in load(old_path) if os.path.exists(old_path) else []:
        commits[item["p"]].append(item)
    fresh = read_commits(state, repos) if repos else {}
    commits.update(fresh)
    state["stale_repos"] = [k for k, v in state["projects"].items() if not v["repo"].startswith("@") and v.get("host", "github.com") == "github.com" and k not in fresh]
    # A commit made after the snapshot was not paid for by the cost that the snapshot read.
    flat = [x for items in commits.values() for x in items if c.parse_time(x["d"]) <= c.parse_time(at)]
    full = with_computers(with_accounts(state, flat, at), flat, at)
    spread_cost(full, flat)
    flat.sort(key=lambda x: (x["p"], x["d"]))
    # Commit messages are long, so they stand in a file of their own that the page loads on demand.
    detail_path = os.path.join(folder, "details.json")
    details = {d["h"]: d for d in (load(detail_path) if os.path.exists(detail_path) else [])}
    details.update({x["h"]: {"h": x["h"], "b": x.pop("b"), "a": x.pop("a")} for x in flat if "b" in x})
    used = {x.get("h") for x in flat}
    save(detail_path, [d for h, d in sorted(details.items()) if h in used and (d["b"] or d["a"])], records=True)
    save(old_path, flat, records=True)
    save(os.path.join(folder, "data.json"), {"at": at, **site_data(full, flat)})
    return flat


def private_words(state):
    words = {state["report_key"]} if state.get("report_key") else set()
    for project in state["projects"].values():
        if not project["repo"].startswith("@"):
            words.update({project["repo"], project["repo"].split("/")[-1], project["label"]})
    for sid, entry in state["sessions"].items():
        words.update({sid, sid.split("_", 1)[-1], entry["title"]})
    mine = set(state.get("public_words", []))
    return {w for w in words if len(w) >= 4 and w.lower() not in {m.lower() for m in mine}}


def private_rules(state):
    return {w: re.compile(r"(?<![A-Za-z0-9])" + re.escape(w) + r"(?![A-Za-z0-9])", re.I) for w in private_words(state)}


# Anyone who can open a page can read the data files beside it, whether or not the page shows
# them. So the copy for other people is built from this list, and nothing else gets in.
SHARED = {"daily": ("date", "from", "p", "s", "u", "usd"),
          "series": ("date", "p", "s", "u", "usd", "est"),
          "runs": ("at", "listed", "changed", "missing", "more_pages", "anomalies"),
          "reports": ("reporter", "project", "agent", "kind", "date", "input_tokens", "output_tokens",
                      "cache_write_tokens", "cache_read_tokens", "cost_usd"),
          "accounts": ("a", "reporter", "first", "last"), "computers": ("reporter", "first", "last"),
          "sessions": ("code", "p", "kind", "commits", "u", "parts", "a", "n")}


def shared_copy(state, data, commits):
    """The dashboard with codes in place of names: no titles, no work details, no session ids,
    no report key. Times become dates, since an exact time can be matched to a public commit."""
    def pick(row, keys):
        return {k: row[k] for k in keys if k in row}
    out = {"at": data["at"], "stale_repos": data["stale_repos"],
           **{k: [pick(r, keys) for r in data[k]] for k, keys in SHARED.items()},
           "projects": [{"code": p["code"], "label": p["label"] if p["repo"].startswith("@") else p["code"]} for p in data["projects"]]}
    for row, full in zip(out["sessions"], data["sessions"]):
        row.update(title=row["code"], updated=c.local_date(full["updated"]))
    items = [{**pick(x, ("p", "s", "w", "k", "e", "r", "q")), "d": c.local_date(x["d"])} for x in commits]
    text = json.dumps([out, items], ensure_ascii=False)
    if any(s in text for s in state["sessions"]) or any(rx.search(text) for rx in private_rules(state).values()):
        raise ValueError("the shared copy holds a private name, a session id or the report key")
    return out, items


def widget_data(data):
    """The latest day for the phone: its cost, the usual day, where it went, and the last 7 days.
    The usual day is the average of the 30 days before it. A day that is estimated is marked even.
    An account or computer that has not reported the latest day is left out of the days, or that
    day would look cheap beside the others. The total has all of them."""
    cost, est = collections.Counter(), collections.Counter()
    ends = {a["a"]: a["last"] for a in data.get("accounts", [])}
    ends["L"] = max((x["last"] for x in data.get("computers", [])), default="")
    last = max((r["date"] for r in data["series"] if "-" not in r["s"]), default="")
    series = [r for r in data["series"] if "-" not in r["s"] or ends[r["s"][0]] >= last]
    for row in series:
        cost[row["date"]] += row["usd"]
        est[row["date"]] += row["usd"] if row.get("est") else 0
    out = {"at": data["at"], "from": "", "day": "", "usd": 0, "usual": 0, "days": [], "items": [],
           "total": round(sum(s["u"][4] for s in data["sessions"] if s["u"]), 2)}
    if not cost:
        return out
    past = days_between(min(cost), last)[:-1][-30:]
    out.update({"from": last, "day": last, "usd": round(cost[last], 2),
                "usual": round(sum(cost[d] for d in past) / len(past), 2) if past else 0})
    out["days"] = [{"day": d, "usd": round(cost[d], 2), "even": est[d] > 0.01 * cost[d]} for d in [*past[-6:], last]]
    by, known = collections.Counter(), {s["code"]: s for s in data["sessions"]}
    names = {p["code"]: p["label"] for p in data["projects"]}
    for row in series:
        if row["date"] == last:
            by[row["s"]] += row["usd"]
    for code, usd in by.most_common(8):
        s = known[code]
        out["items"].append({"name": f"另一個帳號 {s['n']} 個對話" if s["kind"] == "account" else "電腦上的對話" if s["kind"] == "computer" else re.sub(r"^[^\w(「『]+|\s*\([^()]*\)$", "", s["title"])[:40], "project": names[s["p"]][:40], "usd": round(usd, 2),
                             "link": "" if s["kind"] in ("local", "account", "computer") else "https://claude.ai/code/" + s["id"]})
    return out


def leakcheck(state, root=ROOT):
    names = subprocess.run(["git", "-C", root, "ls-files", "-co", "--exclude-standard"],
                           capture_output=True, text=True).stdout.split("\n")
    words = private_rules(state)
    found = []
    for name in filter(None, names):
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = name + "\n" + fh.read()
        found += [f"{name}: contains a private name ({w[:3]}…)" for w, rx in words.items() if rx.search(text)]
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=["plan", "clone", "ingest", "share", "widget", "leakcheck"])
    parser.add_argument("--state", required=True)
    parser.add_argument("--repos")
    parser.add_argument("--site")
    parser.add_argument("--out", help="share: folder for the copy that other people may read")
    parser.add_argument("--logs")
    args = parser.parse_args(argv)
    state = load(args.state)
    now = datetime.now(timezone.utc)

    if args.step == "leakcheck":
        found = leakcheck(state) + validate.check_tree()
        print("\n".join(found) or "ok: nothing private in the public files")
        sys.exit(1 if found else 0)

    if args.step == "share":
        if not args.site or not args.out or os.path.abspath(args.site) == os.path.abspath(args.out):
            sys.exit("share needs --site and a different --out folder.")
        data, commits = shared_copy(state, *(load(os.path.join(args.site, n)) for n in ("data.json", "commits.json")))
        os.makedirs(args.out, exist_ok=True)
        save(os.path.join(args.out, "data.json"), data)
        save(os.path.join(args.out, "commits.json"), commits, records=True)
        print(f"Shared copy of {data['at']}: {len(data['sessions'])} sessions, {len(commits)} commits, codes only.")
        return

    if args.step == "widget":
        doc = widget_data(load(os.path.join(args.site, "data.json")))
        save(os.path.join(args.out, "data.json"), doc)
        print(f"Widget data: {doc['day'] or 'no day yet'}, ${doc['usd']}, {len(doc['items'])} sessions, {len(doc['days'])} days.")
        return

    if args.step == "clone":
        failed = clone_all(state, args.repos)
        print("Could not read:", *failed, sep="\n  ") if failed else print("All repositories read.")
        return

    files = c.transcript_files(args.logs)
    want, fetched, listed, more, coordinator = needed(state, files, now)
    todo = still_to_fetch(want, fetched, listed)
    if args.step == "plan":
        if not listed:
            sys.exit("No list_sessions result since the last snapshot. Call list_sessions first.")
        if more:
            print("WARNING: the last list_sessions page had more rows. Read the next page, then plan again.")
        print(f"{len(listed)} listed, {len(want)} new or changed, {len(todo)} still to fetch with get_session:")
        print("\n".join(todo))
        return

    if not listed:
        sys.exit("No list_sessions result since the last snapshot. Nothing was written.")
    if todo:
        print(f"WARNING: {len(todo)} sessions were not looked up and will be recorded as missing. Run plan first.")
    at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    changed, anomalies = update_sessions(state, fetched, coordinator, at)
    code = {s: state["sessions"][s]["code"] for s in state["sessions"]}
    state["runs"].append({"at": at, "listed": len(listed), "fetched": len(fetched), "changed": changed,
                          "missing": [code.get(s, "new") for s in todo], "more_pages": bool(more),
                          "anomalies": anomalies})
    flat = build_site(state, args.site, args.repos, at)
    save(args.state, state)
    path = public_snapshot(state, c.local_date(at))
    print(f"{changed} sessions changed; missing {len(todo)}; anomalies {anomalies or 'none'}; {len(flat)} commits; wrote {path}")


if __name__ == "__main__":
    main()
