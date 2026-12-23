#!/usr/bin/env python3
"""Check that everything published here is codes and numbers only."""
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as c  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _numbers(row, where, blank_ok):
    out = []
    for field in c.TOKENS:
        value = row.get(field) or ""
        if value == "" and blank_ok:
            continue
        if not value.isdigit():
            out.append(f"{where}: {field} must be a whole number")
    cost = row.get("cost_usd") or ""
    if cost:
        try:
            if not 0 <= float(cost) < 1e7:
                raise ValueError
        except ValueError:
            out.append(f"{where}: cost_usd must be a number, 0 or more")
    return out


def _rows(path, fields):
    with open(path, encoding="utf-8") as fh:
        header = fh.readline().rstrip("\r\n")
    if header != ",".join(fields):
        return None, [f"{path}: the header must be exactly {','.join(fields)}"]
    rows = c.read_csv(path)
    if any(None in r or None in r.values() for r in rows):
        return None, [f"{path}: a row has too many or too few columns"]
    return rows, []


def check_report(path):
    name = os.path.splitext(os.path.basename(path))[0]
    if not c.REPORTER_RE.match(name):
        return [f"{path}: the reporter name is not allowed"]
    rows, out = _rows(path, c.REPORT_FIELDS)
    seen = set()
    for i, row in enumerate(rows or [], 2):
        where = f"{path}:{i}"
        if not c.DATE_RE.match(row["date"]):
            out.append(f"{where}: date must be YYYY-MM-DD")
        if not c.REPORT_PROJECT_RE.match(row["project"]):
            out.append(f"{where}: project must be the id that collect.py writes, never a name")
        if row["agent"] not in c.REPORT_AGENTS:
            out.append(f"{where}: agent is not one of {sorted(c.REPORT_AGENTS)}")
        if row["kind"] not in c.REPORT_KINDS:
            out.append(f"{where}: kind is not one of {sorted(c.REPORT_KINDS)}")
        if row["cost_basis"] not in c.COST_BASIS or (row["cost_basis"] == "none") != (row["cost_usd"] == ""):
            out.append(f"{where}: cost_basis does not fit cost_usd")
        if not row["sessions"].isdigit():
            out.append(f"{where}: sessions must be a whole number")
        out += _numbers(row, where, blank_ok=False)
        key = (row["date"], row["project"], row["agent"], row["kind"])
        if key in seen:
            out.append(f"{where}: repeated row")
        seen.add(key)
    return out


def check_snapshot(path):
    if not c.DATE_RE.match(os.path.splitext(os.path.basename(path))[0]):
        return [f"{path}: the file name must be a date"]
    rows, out = _rows(path, c.SNAPSHOT_FIELDS)
    seen = set()
    for i, row in enumerate(rows or [], 2):
        where = f"{path}:{i}"
        if not c.SESSION_RE.match(row["session"]) or not c.PROJECT_RE.match(row["project"]):
            out.append(f"{where}: session and project must be codes")
        if row["kind"] not in c.SNAPSHOT_KINDS or row["status"] not in c.SNAPSHOT_STATUS:
            out.append(f"{where}: unknown kind or status")
        out += _numbers(row, where, blank_ok=row["status"] == "unavailable")
        if row["session"] in seen:
            out.append(f"{where}: repeated session")
        seen.add(row["session"])
    return out


def check_tree(root=ROOT):
    out = []
    for folder, check in (("reports", check_report), ("snapshots", check_snapshot)):
        for path in sorted(glob.glob(os.path.join(root, folder, "**", "*"), recursive=True)):
            if os.path.isdir(path):
                continue
            if os.path.basename(path) == ".gitkeep":
                continue
            if not path.endswith(".csv"):
                out.append(f"{path}: only .csv files belong here")
            else:
                out += check(path)
    return out


if __name__ == "__main__":
    found = check_tree()
    print("\n".join(found) or "ok: only codes and numbers")
    sys.exit(1 if found else 0)
