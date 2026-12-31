"""Shared helpers: transcript parsing, file formats, task classification.

This repository is public. Nothing in it may name a project, a session title or a
session id. Those live only in the private state file, which is never committed.
"""
import csv
import glob
import hashlib
import hmac
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone

TAIPEI = timezone(timedelta(hours=8))
TOKENS = ["input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens"]

SNAPSHOT_FIELDS = ["session", "project", "kind", "status", *TOKENS, "cost_usd"]
SNAPSHOT_KINDS = {"cloud", "routine", "coordinator", "local"}
SNAPSHOT_STATUS = {"measured", "events", "unavailable"}

REPORT_FIELDS = ["date", "project", "agent", "kind", *TOKENS, "cost_usd", "cost_basis", "sessions"]
REPORT_AGENTS = {"claude-code-local", "claude-code-cloud", "codex-local", "codex-cloud",
                 "cursor", "gemini", "copilot", "other"}
REPORT_KINDS = {"daily", "cumulative"}
COST_BASIS = {"list_price", "billed", "none"}

PROJECT_RE = re.compile(r"^P\d{2}$")
REPORT_PROJECT_RE = re.compile(r"^(P\d{2}|X[0-9a-f]{10})$")
SESSION_RE = re.compile(r"^S\d{3,4}$")
REPORTER_RE = re.compile(r"^[a-z][a-z0-9-]{2,23}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def local_date(text):
    return parse_time(text).astimezone(TAIPEI).strftime("%Y-%m-%d")


def closes(text):
    """The day that a moment belongs to: a day ends at six in the morning, Taipei."""
    return local_date((parse_time(text) - timedelta(hours=6)).isoformat())


# ---------- project ids in reports ----------

NO_REPO = "@none"


def make_key(secret):
    return f"tk-{secret}-{hashlib.sha256(secret.encode()).hexdigest()[:4]}"


def key_ok(key):
    parts = (key or "").split("-")
    return len(parts) == 3 and len(parts[1]) >= 20 and make_key(parts[1]) == key


def repo_id(key, repo):
    """A project's id in public reports. Only a holder of the key can tell which project it is."""
    return "X" + hmac.new(key.encode(), repo.lower().encode(), hashlib.sha256).hexdigest()[:10]


def repo_path(url):
    """owner/repo from any form of git address."""
    text = re.sub(r"\.git/?$", "", (url or "").strip()).rstrip("/")
    text = re.sub(r"^[a-z+]+://[^/]+/", "", text, flags=re.I) if "://" in text else re.sub(r"^[^/:]+:", "", text)
    return text if re.fullmatch(r"[^/\s\\]+(/[^/\s\\]+)+", text) else None


# ---------- transcripts ----------

def transcript_files(root=None):
    root = root or os.path.expanduser("~/.claude/projects")
    return sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True), key=os.path.getmtime)


def tool_results(files, suffixes, since=None):
    """Yield (tool name, result text) in order, for MCP tools whose name ends in a suffix.

    Numbers are taken from the raw tool result that the harness stored, so no model
    ever retypes them. With since, results stored at or before that time are left out: a
    conversation that takes the snapshot every day still holds the results of earlier days.
    """
    names = {}
    start = parse_time(since) if since else None
    for path in files:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                    content = (record.get("message") or {}).get("content")
                except (json.JSONDecodeError, AttributeError):
                    continue
                old = start and not (record.get("timestamp") and parse_time(record["timestamp"]) > start)
                if not isinstance(content, list):
                    continue
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        names[block["id"]] = block["name"]
                    elif block.get("type") == "tool_result":
                        name = names.get(block.get("tool_use_id"), "")
                        short = name.split("__")[-1]
                        if name.startswith("mcp__") and short in suffixes and not old:
                            body = block.get("content")
                            if isinstance(body, list):
                                body = "".join(b.get("text", "") for b in body if isinstance(b, dict))
                            yield short, body or ""


def first_json(text, marker):
    at = text.find(marker)
    if at < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[at:])[0]
    except json.JSONDecodeError:
        return None


def sessions_from_transcripts(files, since=None):
    """Latest get_session result per session id."""
    found = {}
    for _, text in tool_results(files, {"get_session"}, since):
        doc = first_json(text, '{"ccr"')
        if doc and isinstance(doc["ccr"], dict) and doc["ccr"].get("id"):
            found[doc["ccr"]["id"]] = doc["ccr"]
    return found


def usage_of(session):
    usage = (session.get("external_metadata") or {}).get("usage")
    if not usage:
        return None
    return [int(usage.get(k, 0)) for k in TOKENS] + [round(float(usage.get("cost_usd", 0)), 6)]


def repos_of(session):
    out = []
    for source in (session.get("session_context") or {}).get("sources") or []:
        url = (source.get("git_repository") or {}).get("url", "")
        if url:
            path = re.sub(r"\.git$", "", re.sub(r"^https?://[^/]+/", "", url))
            out.append(path)
    return out


# ---------- csv ----------

def write_csv(path, fields, rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(buf.getvalue())


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


# ---------- task types ----------

def _rules(pairs):
    return [(name, re.compile(rx, re.I)) for name, rx in pairs]


# What the subject declares about itself. A commit that answers a review is review work
# whatever its prefix says, and moving a task card is paperwork even when it names a bug.
DECLARED = _rules([
    ("review", r"address review|address .*review|review (finding|fix|p\d)|re-?review|\(#\d+ review\)|#\d+ review|依.{0,6} ?review|review 修正|independent review|review:"),
    ("docs", r"^docs?[(:!]|^doc-\d|^tasks?[(:]|^chore\(tasks?\)|\bin progress\b|^readme|hand-?off|^notes?:|task board|^research:"),
    ("test", r"^tests?[(:!]|^test-\d|^e2e\b"),
    ("fix", r"^fix[(:!]|^bug[- ]?\d|^hotfix"),
    ("ops", r"^(chore|build|ci|release|infra)[(:!]|^infra-\d|^v\d+\.\d+|^release\b"),
    ("refactor", r"^(refactor|perf|style)[(:!]"),
    ("feature", r"^feat[(:!]|^feature\b"),
])
# Otherwise, what its words suggest.
SUGGESTED = _rules([
    ("test", r"\be2e\b|\btests?\b|webkit|playwright|coverage|測試"),
    ("fix", r"\bfix(es|ed)?\b|\bbug\b|\bbug-\d|\brepair|\bcorrect(s|ed)?\b|\bcrash|no longer|instead of|^stop\b|^prevent\b|^keep\b|修正|修復|修掉"),
    ("ops", r"\brelease|deploy|migration|\bbump\b|dependabot|\bCI\b|dry run|版本|部署|發布"),
    ("docs", r"\breadme\b|\bdocs?\b|\bplan\b|\badr\b|changelog|\brecord (the|a|that)\b|\bproposal|紀錄|記錄|文件|整理"),
    ("refactor", r"\bsplit\b|\brename\b|clean ?up|simplif|重構"),
    ("asset", r"\bicons?\b|\bart\b|sprite|texture|\b3d\b|sticker|\bpictures?\b|\brender|backdrop|music|\bsound|\bmesh|\basset|\bpalette|貼圖|圖示|素材|模型|美術"),
    ("feature", r"^[a-z]{1,6}\d?[a-z]?-?\d+[a-z0-9]*\b|^p\d[a-z]-|^(add|new|let|show|offer|guide|ask|explain|propose|allow|support|make|give|label|compare|read|import|search|library|worker|reading)|\badds?\b|\bpage\b|\bpanel\b|新增|加入|支援"),
])


# A commit that only moves a task card. The work it names is in the commits after it.
MARKER = re.compile(r"\bin progress\b|^(docs|chore)?\(?tasks?\)?: ?(開始|start)", re.I)


def classify(subject, default=None):
    """Task type of a commit. A project whose work is mostly one kind (such as modelling)
    can name that kind as its default; only what the subject declares then overrides it."""
    for name, rx in DECLARED:
        if rx.search(subject):
            return name
    if default:
        return default
    for name, rx in SUGGESTED:
        if rx.search(subject):
            return name
    return "other"
