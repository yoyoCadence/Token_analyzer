import contextlib
import collections
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import collect  # noqa: E402
import common as c  # noqa: E402
import snapshot  # noqa: E402
import validate  # noqa: E402


def write_lines(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")


def assistant(mid, out, cwd="/w/app/src", when="2026-01-01T17:00:00Z", **usage):
    return {"type": "assistant", "timestamp": when, "cwd": cwd, "requestId": "r" + mid, "sessionId": "s1",
            "message": {"id": mid, "model": "m", "usage": {"input_tokens": 10, "output_tokens": out, **usage}}}


def codex_total(inp, cached, out, when="2026-01-01T03:00:00Z", last=None):
    usage = lambda v: {"input_tokens": v[0], "cached_input_tokens": v[1], "output_tokens": v[2]}  # noqa: E731
    return {"type": "event_msg", "timestamp": when, "payload": {"type": "token_count", "info": {
        "total_token_usage": usage((inp, cached, out)), "last_token_usage": usage(last or (inp, cached, out))}}}


def tool_call(tid, name, result):
    return [{"message": {"content": [{"type": "tool_use", "id": tid, "name": "mcp__remote__" + name, "input": {}}]}},
            {"message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                      "content": [{"type": "text", "text": "wrap " + json.dumps(result) + " end"}]}]}}]


def session(sid, cost, updated="2026-01-02T00:00:00.5Z", created="2026-01-01T00:00:00Z", **extra):
    return {"id": sid, "title": "secret title", "created_at": created, "updated_at": updated,
            "environment_kind": "anthropic_cloud",
            "session_context": {"model": "m", "sources": [{"git_repository": {"url": "https://github.com/me/secret-app"}}]},
            "external_metadata": {"usage": {"input_tokens": 1, "output_tokens": 2, "cache_write_tokens": 3,
                                            "cache_read_tokens": 4, "cost_usd": cost}}, **extra}


KEY = c.make_key("0123456789abcdef0123")


class Collect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.prices = {"m": {"input_cost_per_token": 0.01, "output_cost_per_token": 0.1, "cache_creation_input_token_cost": 0.02,
                             "cache_creation_input_token_cost_above_1hr": 0.04, "cache_read_input_token_cost": 0.001,
                             "provider_specific_entry": {"fast": 2}}}
        self.addCleanup(self.tmp.cleanup)
        self.app = self.dir + "/w/app"
        os.makedirs(self.app + "/src")
        for args in (["init", "-q"], ["remote", "add", "origin", "git@github.com:Me/Secret-App.git"]):
            subprocess.run(["git", "-C", self.app, *args], check=True)

    def run_collect(self, *args, cloud="", name="test-box"):
        env = {"CLAUDE_CODE_REMOTE": cloud, "CLAUDE_CODE_ACCOUNT_UUID": "someone"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as screen, \
                mock.patch.object(collect, "price_list", return_value=self.prices):
            collect.main([*args[:1 if args[:1] == ("manual",) else 0], "--key", KEY, "--reporter", name, "--out", self.dir + "/out",
                          "--claude-logs", self.dir + "/claude", "--codex-logs", self.dir + "/codex", *args[1 if args[:1] == ("manual",) else 0:]])
        self.screen = screen.getvalue()
        with open(f"{self.dir}/out/{name}.csv") as fh:
            self.assertNotIn("secret", fh.read().lower())
        return c.read_csv(f"{self.dir}/out/{name}.csv")

    def codex_log(self, name, *events, **meta):
        write_lines(self.dir + "/codex/sessions/" + name, [
            {"type": "session_meta", "timestamp": "", "payload": {"id": name, "cwd": "/gone/app", **meta}}, *events])

    def test_claude_finds_the_project_and_counts_each_message_once(self):
        write_lines(self.dir + "/claude/a/x.jsonl", [
            assistant("1", 1, cwd=self.app + "/src"), assistant("1", 50, cwd=self.app + "/src"),
            assistant("2", 7, cwd=self.app + "/removed/worktree"), assistant("3", 999, cwd="/gone/other")])
        rows = {r["project"]: r for r in self.run_collect()}
        self.assertEqual(set(rows), {c.repo_id(KEY, "me/secret-app"), c.repo_id(KEY, c.NO_REPO)})
        row = rows[c.repo_id(KEY, "me/secret-app")]
        self.assertEqual((row["date"], row["input_tokens"], row["output_tokens"]), ("2026-01-01", "20", "57"))
        self.assertIn("/gone/other: 1,009 tokens", self.screen)
        self.assertIn("me/secret-app: 77 tokens", self.screen)

    def test_a_folder_named_later_moves_its_tokens_without_counting_twice(self):
        write_lines(self.dir + "/claude/a/x.jsonl", [assistant("1", 5, cwd="/gone/other/src")])
        self.assertEqual(self.run_collect()[0]["project"], c.repo_id(KEY, c.NO_REPO))
        rows = self.run_collect("--map", "/gone/other=Me/Secret-App")
        self.assertEqual([(r["project"], r["output_tokens"]) for r in rows], [(c.repo_id(KEY, "me/secret-app"), "5")])

    def test_a_day_whose_old_logs_were_deleted_keeps_its_numbers(self):
        log = self.dir + "/claude/a/x.jsonl"
        write_lines(log, [assistant("1", 5, cwd=self.app), assistant("2", 6, cwd=self.app)])
        self.run_collect()
        write_lines(log, [assistant("2", 6, cwd=self.app), assistant("3", 1, cwd=self.app, when="2026-01-03T17:00:00Z")])
        self.assertEqual([(r["date"], r["output_tokens"]) for r in self.run_collect()], [("2026-01-01", "11"), ("2026-01-03", "1")])

    def test_claude_logs_get_a_list_price_and_leave_cloud_messages_out(self):
        cache = {"cache_creation_input_tokens": 100, "cache_creation": {"ephemeral_1h_input_tokens": 40}, "cache_read_input_tokens": 1000}
        write_lines(self.dir + "/claude/a/x.jsonl", [
            assistant("1", 1, cwd=self.app, **cache), assistant("2", 1, cwd=self.app, speed="fast"),
            {**assistant("3", 500, cwd=self.app), "entrypoint": "remote"}])
        row = self.run_collect()[0]  # 0.1 + 0.1 + 60 * 0.02 + 40 * 0.04 + 1000 * 0.001, then 2 * 0.2
        self.assertEqual((row["cost_usd"], row["cost_basis"], row["output_tokens"]), ("4.4000", "list_price", "2"))
        self.assertIn("Left out 1 messages of cloud sessions", self.screen)
        self.prices = {}  # the list could not be read: the known cost stays
        self.assertEqual(self.run_collect()[0]["cost_usd"], "4.4000")
        new = assistant("4", 1, cwd=self.app)
        new["message"]["model"] = "unheard-of"
        write_lines(self.dir + "/claude/a/y.jsonl", [new])
        self.prices = {"m": {}, "other": {}}
        row = self.run_collect()[0]
        self.assertEqual((row["cost_usd"], row["cost_basis"], row["output_tokens"]), ("", "none", "3"))
        self.assertIn("no cost: m, unheard-of", self.screen)

    def test_a_scheduled_run_pushes_only_its_own_report(self):
        def git(where, *args):
            return subprocess.run(["git", "-C", where, "-c", "user.name=Real Name", "-c", "user.email=me@real.example", *args],
                                  check=True, capture_output=True, text=True).stdout
        hub, pc, other = self.dir + "/hub.git", self.dir + "/pc", self.dir + "/other"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", hub], check=True)
        for folder in (pc, other):
            subprocess.run(["git", "clone", "-q", hub, folder], check=True, capture_output=True)
            git(folder, "checkout", "-q", "-B", "main")
            if folder == pc:
                write_lines(pc + "/reports/.gitkeep", [])
                git(pc, "add", "."), git(pc, "commit", "-qm", "start"), git(pc, "push", "-q", "origin", "main")
        git(other, "pull", "-q", "origin", "main")
        write_lines(other + "/reports/cloud-1.csv", [])
        git(other, "add", "."), git(other, "commit", "-qm", "report"), git(other, "push", "-q", "origin", "main")
        write_lines(self.dir + "/claude/a/x.jsonl", [assistant("1", 5, cwd=self.app)])
        write_lines(pc + "/notes.txt", [])
        self.dir, home = pc, self.dir
        run = lambda: self.run_collect("--push", "--out", pc + "/reports", "--claude-logs", home + "/claude")  # noqa: E731
        with mock.patch.object(collect, "ROOT", pc):
            os.makedirs(pc + "/out")
            os.symlink(pc + "/reports/test-box.csv", pc + "/out/test-box.csv")
            run()
            self.assertIn("Pushed.", self.screen)
            run()
            self.assertIn("Nothing new", self.screen)
            self.assertEqual(git(hub, "ls-tree", "-r", "--name-only", "main").split(), ["reports/.gitkeep", "reports/cloud-1.csv", "reports/test-box.csv"])
            self.assertEqual(git(hub, "log", "-1", "--format=%an %ae %cn %ce", "main").strip(), "usage report report@localhost usage report report@localhost")
            git(pc, "add", "notes.txt"), git(pc, "commit", "-qm", "mine")
            write_lines(home + "/claude/a/y.jsonl", [assistant("2", 5, cwd=self.app)])
            with self.assertRaisesRegex(SystemExit, "other commits"):
                run()
            git(pc, "checkout", "-q", "-b", "side")
            with self.assertRaisesRegex(SystemExit, "only on the branch main"):
                run()

    def test_the_same_log_is_not_reported_under_two_names(self):
        write_lines(self.dir + "/claude/a/x.jsonl", [assistant("1", 5, cwd=self.app)])
        self.run_collect()
        with self.assertRaisesRegex(SystemExit, "already in test-box.csv"):
            self.run_collect(name="other-box")

    def test_codex_uses_increases_and_the_address_in_the_log(self):
        self.codex_log("rollout-1.jsonl", codex_total(100, 40, 10), codex_total(100, 40, 10), codex_total(300, 200, 30),
                       codex_total(50, 0, 5, last=(50, 0, 5)), git={"repository_url": "https://github.com/me/secret-app"})
        row = self.run_collect()[0]
        self.assertEqual((row["input_tokens"], row["cache_read_tokens"], row["output_tokens"]), ("150", "200", "35"))
        self.assertEqual((row["project"], row["agent"]), (c.repo_id(KEY, "me/secret-app"), "codex-local"))

    def test_codex_fork_does_not_count_its_parent_again(self):
        self.codex_log("rollout-2.jsonl", codex_total(1000, 0, 100), codex_total(1100, 0, 120), forked_from_id="t1")
        row = self.run_collect()[0]
        self.assertEqual((row["input_tokens"], row["output_tokens"]), ("100", "20"))

    def test_codex_reads_compressed_logs_or_stops(self):
        self.codex_log("rollout-3.jsonl", codex_total(10, 0, 1))
        plain = self.dir + "/codex/sessions/rollout-3.jsonl"
        if importlib.util.find_spec("zstandard"):
            import zstandard
            with open(plain, "rb") as fh, open(plain + ".zst", "wb") as out:
                out.write(zstandard.compress(fh.read()))
            self.assertEqual(self.run_collect()[0]["output_tokens"], "1")  # both copies present: counted once
            os.remove(plain)
            self.assertEqual(self.run_collect()[0]["output_tokens"], "1")
        else:
            os.rename(plain, plain + ".zst")
            with mock.patch("shutil.which", return_value=None), self.assertRaisesRegex(SystemExit, "zstandard"):
                self.run_collect()

    def test_manual_rows_replace_only_themselves(self):
        args = ["manual", "--repo", "me/secret-app", "--agent", "cursor", "--input", "5"]
        self.run_collect(*args, "--date", "2026-01-01")
        self.run_collect(*args, "--date", "2026-01-02")
        self.assertEqual(len(self.run_collect(*args, "--date", "2026-01-02")), 2)

    def test_cloud_adds_up_sessions_and_refuses_an_account_that_snapshots_cover(self):
        write_lines(self.dir + "/claude/a.jsonl", tool_call("1", "get_session", {"ccr": session("session_a", 1.5)})
                    + tool_call("2", "get_session", {"ccr": session("session_b", 2)}))
        with mock.patch.object(collect, "ROOT", self.dir):
            row = self.run_collect("--date", "2026-01-03", cloud="true")[0]
            self.assertEqual((row["cost_usd"], row["sessions"], row["kind"]), ("3.5000", "2", "cumulative"))
            line = {"session": "S001", "project": "P01", "kind": "cloud", "status": "measured", "cost_usd": "2",
                    "input_tokens": 1, "output_tokens": 2, "cache_write_tokens": 3, "cache_read_tokens": 4}
            c.write_csv(self.dir + "/snapshots/2026-01-02.csv", c.SNAPSHOT_FIELDS, [line])
            with self.assertRaisesRegex(SystemExit, "already recorded"):
                self.run_collect(cloud="true")

    def test_addresses_and_keys(self):
        for url in ("https://github.com/Me/App.git", "git@github.com:Me/App.git", "ssh://git@github.com/Me/App", "Me/App",
                    "https://user:pass@github.com/Me/App/"):
            self.assertEqual(c.repo_path(url), "Me/App", url)
        self.assertEqual([c.repo_path(x) for x in ("", None, "app", "/home/me/app")], [None] * 4)
        self.assertTrue(c.key_ok(KEY))
        self.assertFalse(c.key_ok(KEY[:-1]) or c.key_ok("") or c.key_ok(KEY.replace("0", "1", 1)))


class Validate(unittest.TestCase):
    def check(self, line, name="codex-a.csv", header=",".join(c.REPORT_FIELDS)):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, name)
            with open(path, "w") as fh:
                fh.write(header + "\n" + line + "\n")
            return validate.check_report(path)

    def test_accepts_codes_and_numbers_only(self):
        good = "2026-01-01,P07,codex-local,daily,1,2,0,3,,none,1"
        self.assertEqual(self.check(good) + self.check(good.replace("P07", "X0123456789")), [])
        for bad in (good.replace("P07", "my-app"), good.replace("codex-local", "my-app"), good + ",note",
                    good.replace(",1,2,", ",one,2,"), good.replace(",,none", ",5,none"), good + "\n" + good):
            self.assertTrue(self.check(bad), bad)
        self.assertTrue(self.check(good, header="note," + ",".join(c.REPORT_FIELDS)))
        self.assertTrue(self.check(good, name="My App.csv"))


class Snapshot(unittest.TestCase):
    def state(self):
        return {"projects": {}, "sessions": {}, "history": {}, "runs": []}

    def test_report_ids_turn_back_into_codes_and_unknown_ones_stay(self):
        state = {**self.state(), "report_key": KEY, "projects": {"P07": {"repo": "Me/New-Name", "aliases": ["me/old-name"], "label": "x"}}}
        with tempfile.TemporaryDirectory() as root:
            sums = {("2026-01-01", r): ([1, 1, 0, 0], 1) for r in ("me/new-name", "me/old-name", "me/unheard-of")}
            c.write_csv(root + "/reports/pc-a.csv", c.REPORT_FIELDS, collect.report_rows(KEY, sums, "codex-local"))
            got = sorted(r["project"] for r in snapshot.agent_reports(state, root))
        self.assertEqual(got, ["P07", "P07", c.repo_id(KEY, "me/unheard-of")])

    def test_daily_increase_starts_after_the_first_balance(self):
        state = self.state()
        snapshot.update_sessions(state, {"session_a": session("session_a", 10)}, set(), "2026-01-02T01:00:00Z")
        state["runs"].append({"at": "2026-01-02T01:00:00Z"})
        later = {"session_a": session("session_a", 14, updated="2026-01-03T00:00:00Z"),
                 "session_b": session("session_b", 3, created="2026-01-02T20:00:00Z", updated="2026-01-03T00:00:00Z")}
        changed, odd = snapshot.update_sessions(state, later, set(), "2026-01-03T21:17:00Z")  # 05:17 on the 4th
        self.assertEqual((changed, odd), (2, []))
        self.assertEqual([(d["date"], d["usd"]) for d in snapshot.daily_deltas(state)], [("2026-01-03", 4), ("2026-01-03", 3)])

    def test_missed_days_are_marked_as_one_period(self):
        state = self.state()
        first, last = "2026-01-02T21:17:00Z", "2026-01-07T21:17:00Z"  # 05:17 on the 3rd and on the 8th
        for at, cost in ((first, 10), (last, 14)):
            found = {"session_a": session("session_a", cost, updated=at)}
            snapshot.update_sessions(state, found, set(), at)
            state["runs"].append({"at": at, "missing": []})
        self.assertEqual([(d["from"], d["date"], d["usd"]) for d in snapshot.daily_deltas(state)], [("2026-01-03", "2026-01-07", 4)])
        state["runs"].insert(1, {"at": "2026-01-06T21:17:00Z", "missing": []})  # a run that saw no change closes the gap
        self.assertNotIn("from", snapshot.daily_deltas(state)[0])
        state["runs"][1]["missing"] = ["S001"]  # unless that run could not read this session
        self.assertEqual(snapshot.daily_deltas(state)[0]["from"], "2026-01-03")

    def test_series_puts_every_dollar_on_a_day(self):
        state = self.state()
        ran = ["2026-01-05T02:00:00Z", "2026-01-05T21:17:00Z", "2026-01-08T21:17:00Z"]  # 10:00 on the 5th, 05:17 on the 6th and on the 9th
        for at, cost in zip(ran, (10, 14, 20)):
            found = {"session_a": session("session_a", cost, created="2026-01-02T01:00:00Z", updated=at)}
            snapshot.update_sessions(state, found, set(), at)
            state["runs"].append({"at": at, "missing": []})
        code = state["sessions"]["session_a"]["code"]
        work = [{"s": code, "d": "2026-01-02T03:00:00Z", "e": 3}, {"s": code, "d": "2026-01-03T20:00:00Z", "e": 1}]  # the second is at 04:00 on the 4th
        got = [(r["date"], r["usd"], r.get("est", 0)) for r in snapshot.day_series(state, work)]
        self.assertEqual(got, [("2026-01-02", 7.5, 1), ("2026-01-03", 2.5, 1), ("2026-01-05", 4, 0),
                               ("2026-01-06", 2, 1), ("2026-01-07", 2, 1), ("2026-01-08", 2, 1)])
        even = [(r["date"][-2:], r["usd"]) for r in snapshot.day_series(state, []) if r.get("est")]
        self.assertEqual(even, [("02", 2.5), ("03", 2.5), ("04", 2.5), ("05", 2.5), ("06", 2), ("07", 2), ("08", 2)])

    def test_another_account_gets_its_own_days_and_commits(self):
        state = self.state()
        state["report_key"] = KEY
        state["projects"] = {"P01": {"repo": "me/app"}, "P02": {"repo": "me/quiet"}, "P03": {"repo": c.NO_REPO}}

        def row(date, repo, cost, n=1):
            return {"date": date, "project": c.repo_id(KEY, repo), "agent": "claude-code-cloud", "kind": "cumulative",
                    **dict.fromkeys(c.TOKENS, int(cost * 10)), "cost_usd": cost, "cost_basis": "list_price", "sessions": n}
        rows = [row("2026-01-05", "me/app", 10, 2), row("2026-01-05", "me/quiet", 4),
                row("2026-01-06", "me/app", 13, 2), row("2026-01-06", "me/quiet", 1),
                row("2026-01-07", "me/app", 14, 3), row("2026-01-07", "me/quiet", 5), row("2026-01-07", "me/unknown", 2),
                row("2026-01-08", "me/app", 99)]  # the last one is after the snapshot
        def commit(day, w="claude_elsewhere", s=""):
            return {"p": "P01", "s": s, "w": w, "d": day + "T12:00:00+08:00", "t": "add login", "e": 0}
        work = [commit("2026-01-02"), commit("2026-01-03"), commit("2026-01-03", "unsigned"), commit("2026-01-06", "measured", "B-P01")]
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(root + "/reports")
            c.write_csv(root + "/reports/cloud-abc123.csv", c.REPORT_FIELDS, rows)
            full = snapshot.with_accounts(state, work, "2026-01-07T21:17:00Z", root)
        self.assertEqual(full["accounts"], [{"a": "B", "reporter": "cloud-abc123", "first": "2026-01-05", "last": "2026-01-07"}])
        self.assertEqual([x["s"] for x in work], ["B-P01", "B-P01", "", "B-P01"])
        self.assertEqual((state["sessions"], full["sessions"]["B-P01"]["n"]), ({}, 3))
        snapshot.spread_cost(full, work)
        days = collections.defaultdict(list)
        for r in snapshot.day_series(full, work):
            days[r["s"]].append((r["date"][-2:], round(r["usd"], 2), r.get("est", 0)))
        self.assertEqual([d for d, _, est in days["B-P01"] if est], ["02", "03"])
        self.assertAlmostEqual(sum(u for _, u, est in days["B-P01"] if est), 10, 2)
        self.assertEqual([x for x in days["B-P01"] if not x[2]], [("06", 3, 0), ("07", 1, 0)])
        self.assertEqual([d for d, _, est in days["B-P02"] if est], ["02", "03"])  # no commits: follows the account's other work
        self.assertEqual([x for x in days["B-P02"] if not x[2] and x[1]], [("07", 1, 0)])  # the dip on the 6th is not a refund
        self.assertEqual(days["B-P03"][-1], ("07", 2, 0))  # first seen on the 7th, so all of it is new

    def test_logs_of_a_computer_count_to_this_account_day_by_day(self):
        state = self.state()
        state["report_key"] = KEY
        state["projects"] = {"P01": {"repo": "me/app"}, "P02": {"repo": c.NO_REPO}}

        def row(date, repo, cost, agent="claude-code-local"):
            return {"date": date, "project": c.repo_id(KEY, repo), "agent": agent, "kind": "daily", **dict.fromkeys(c.TOKENS, 10),
                    "cost_usd": cost, "cost_basis": "list_price" if cost else "none", "sessions": 1}

        def commit(day, w="claude_unlinked", s=""):
            return {"p": "P01", "s": s, "w": w, "d": day + "T12:00:00+08:00", "t": "add login", "e": 0}
        work = [commit("2026-01-02"), commit("2026-01-03"), commit("2026-01-05", "measured", "L-P01"), commit("2026-01-05", "unsigned"), commit("2026-01-06")]
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(root + "/reports")
            c.write_csv(root + "/reports/pc-aaa111.csv", c.REPORT_FIELDS, [row("2026-01-03", "me/app", 2), row("2026-01-05", "me/app", 3),
                        row("2026-01-04", "me/unknown", 4), row("2026-01-04", "me/app", ""), row("2026-01-04", "me/app", "", "codex-local")])
            c.write_csv(root + "/reports/pc-bbb222.csv", c.REPORT_FIELDS, [row("2026-01-05", "me/app", 1), row("2026-01-06", "me/app", 50)])
            full = snapshot.with_computers(snapshot.with_accounts(state, work, "2026-01-05T21:17:00Z", root), work, "2026-01-05T21:17:00Z", root)
        self.assertEqual(full["computers"], [{"reporter": "pc-aaa111", "first": "2026-01-03", "last": "2026-01-05"},
                                             {"reporter": "pc-bbb222", "first": "2026-01-05", "last": "2026-01-05"}])
        self.assertEqual([(x["s"], x["w"]) for x in work], [("", "claude_unlinked"), ("L-P01", "measured"), ("L-P01", "measured"), ("", "unsigned"), ("", "claude_unlinked")])
        snapshot.spread_cost(full, work)
        self.assertAlmostEqual(sum(x["e"] for x in work), 6, 3)
        self.assertEqual([(r["date"][-2:], r["s"], r["usd"], "est" in r) for r in snapshot.day_series(full, work)],
                         [("03", "L-P01", 2, False), ("04", "L-P02", 4, False), ("05", "L-P01", 4, False)])
        self.assertEqual(state["sessions"], {})

    def test_a_new_coordinator_is_found_and_filed_under_automation(self):
        now = c.parse_time("2026-01-03T00:00:00Z")
        chat = session("session_c", 1, origin="claude-in-hearth", session_context={"model": "m"})
        with tempfile.TemporaryDirectory() as folder:
            rows = tool_call("1", "list_sessions", {"ccr": {"data": [{"id": "session_a", "updated_at": "2026-01-02T00:00:00Z"}], "has_more": False}})
            rows += tool_call("2", "list_triggers", {"data": [{"persistent_session_id": "session_a"}, {"persistent_session_id": "session_c"}]})
            write_lines(folder + "/x.jsonl", rows)
            state = self.state()
            state["sessions"]["session_a"] = {"updated": "2026-01-02T00:00:00Z"}
            want, _, _, _, coordinator = snapshot.needed(state, c.transcript_files(folder), now)
        self.assertEqual((want, coordinator), (["session_c"], set()))
        state = self.state()
        wrong = snapshot.project_code(state, c.NO_REPO)
        state["sessions"]["session_c"] = {"code": "S001", "project": wrong, "status": "measured", "updated": "2026-01-01T00:00:00Z"}
        snapshot.update_sessions(state, {"session_c": chat}, set(), "2026-01-03T00:00:00Z")
        entry = state["sessions"]["session_c"]
        self.assertEqual((entry["kind"], state["projects"][entry["project"]]["repo"]), ("coordinator", "@automation"))

    def test_a_total_that_falls_is_reported_and_an_older_result_is_ignored(self):
        state = self.state()
        snapshot.update_sessions(state, {"session_a": session("session_a", 10)}, set(), "2026-01-02T01:00:00Z")
        old = session("session_a", 99, updated="2026-01-01T00:00:00Z")
        self.assertEqual(snapshot.update_sessions(state, {"session_a": old}, set(), "x"), (0, []))
        low = session("session_a", 4, updated="2026-01-03T00:00:00Z")
        self.assertEqual(snapshot.update_sessions(state, {"session_a": low}, set(), "y")[1], ["S001"])

    def test_plan_reads_both_list_formats_and_hidden_sessions(self):
        now = c.parse_time("2026-01-03T00:00:00Z")
        with tempfile.TemporaryDirectory() as folder:
            rows = tool_call("1", "list_sessions", {"ccr": {"data": [{"id": "session_a", "updated_at": "2026-01-02T00:00:00Z"}], "has_more": True}})
            rows += tool_call("2", "list_sessions", {"ccr": {"columns": ["id", "updated_at"], "data": [["session_b", "2026-01-02T00:00:00Z"]]}})
            rows += tool_call("3", "resolve_project_session", {"session_id": "session_c"})
            rows += tool_call("4", "list_triggers", {"data": [{"last_run": {"session_id": "cse_d", "status": "OK"}}]})
            write_lines(folder + "/x.jsonl", rows)
            state = self.state()
            state["sessions"]["session_a"] = {"updated": "2026-01-02T00:00:00Z"}
            want, _, listed, more, _ = snapshot.needed(state, c.transcript_files(folder), now)
        self.assertEqual((want, len(listed), more), (["session_b", "session_c", "session_d"], 2, False))

    def test_results_from_before_the_last_snapshot_are_not_used_again(self):
        row = {"id": "session_a", "updated_at": "2026-01-02T00:00:00Z"}
        rows = tool_call("1", "list_sessions", {"ccr": {"data": [row], "has_more": False}})
        rows += tool_call("2", "get_session", {"ccr": session("session_a", 10, updated="2026-01-02T00:00:00Z")})
        rows = [{**r, "timestamp": "2026-01-02T01:00:00.000Z"} for r in rows]
        later = tool_call("3", "list_sessions", {"ccr": {"data": [{**row, "updated_at": "2026-01-03T00:00:00Z"}],
                                                         "has_more": False}})
        rows += [{**r, "timestamp": "2026-01-03T01:00:00.000Z"} for r in later]
        state = self.state()
        with tempfile.TemporaryDirectory() as folder:
            write_lines(folder + "/x.jsonl", rows)
            files = c.transcript_files(folder)
            snapshot.update_sessions(state, c.sessions_from_transcripts(files), set(), "2026-01-02T02:00:00Z")
            state["runs"].append({"at": "2026-01-02T02:00:00Z"})
            want, fetched, listed, _, _ = snapshot.needed(state, files, c.parse_time("2026-01-03T02:00:00Z"))
        self.assertEqual((want, fetched, len(listed)), (["session_a"], {}, 1))
        early = {"session_a": session("session_a", 10, updated="2026-01-02T00:00:00Z")}
        self.assertEqual(snapshot.still_to_fetch(want, early, listed), ["session_a"])
        early["session_a"]["updated_at"] = "2026-01-03T00:00:00Z"
        self.assertEqual(snapshot.still_to_fetch(want, early, listed), [])

    def test_cost_is_spread_by_time_and_a_task_card_passes_its_time_on(self):
        state = self.state()
        snapshot.update_sessions(state, {"session_a": session("session_a", 9)}, set(), "t")
        at = lambda minute, text: {"s": "S001", "d": f"2026-01-01T00:{minute:02d}:00+00:00", "t": text}  # noqa: E731
        items = [at(5, "feat: a"), at(15, "T-1: in progress"), at(16, "feat: b"), at(59, "fix: c")]
        snapshot.spread_cost(state, items)
        self.assertEqual([i["e"] for i in items], [1.5, 0, 3, 4.5])
        self.assertEqual([i["q"] for i in items], [3, 0, 3, 3])

    def test_parts_need_a_cache_write_price_in_range(self):
        state = {"prices": {"m": {"input": 4, "output": 20, "cache_read": 0.2, "cache_write": [5, 8]}}}
        million = 1_000_000
        self.assertEqual(snapshot.cost_parts(state, {"model": "m"}, [0, million, million, million, 26.2]), [0, 20, 6, 0.2])
        self.assertIsNone(snapshot.cost_parts(state, {"model": "m"}, [0, million, million, million, 40]))

    def test_shared_copy_holds_codes_only(self):
        sid = "session_01AbCdEfGhIjKlMn"
        state = {"report_key": KEY, "sessions": {sid: {"title": "My private chat"}},
                 "projects": {"P01": {"repo": "me/secret-app", "label": "Secret-App"}}}
        data = {"at": "t", "report_key": KEY, "home": "https://x", "stale_repos": [], "runs": [], "reports": [], "accounts": [], "computers": [],
                "daily": [{"date": "2026-01-01", "p": "P01", "s": "S001", "u": [1, 2, 3, 4], "usd": 1}],
                "series": [{"date": "2026-01-01", "p": "P01", "s": "S001", "u": [1, 2, 3, 4], "usd": 1, "est": 1, "title": "x"}],
                "projects": [{"code": "P01", "label": "Secret-App", "repo": "me/secret-app"},
                             {"code": "P02", "label": "Automation", "repo": "@automation"}],
                "sessions": [{"code": "S001", "id": sid, "p": "P01", "title": "My private chat", "model": "m", "summary": "x",
                              "needs": "y", "u": None, "updated": "2026-01-01T20:00:00Z"}]}
        work = [{"p": "P01", "s": "S001", "w": "measured", "k": "fix", "d": "2026-01-01T20:00:00Z", "t": "fix login", "h": "abc", "e": 1}]
        out, commits = snapshot.shared_copy(state, data, work)
        self.assertEqual([p["label"] for p in out["projects"]], ["P01", "Automation"])
        self.assertEqual(out["sessions"], [{"code": "S001", "p": "P01", "u": None, "title": "S001", "updated": "2026-01-02"}])
        self.assertEqual(commits, [{"p": "P01", "s": "S001", "w": "measured", "k": "fix", "e": 1, "d": "2026-01-02"}])
        self.assertFalse({"report_key", "home"} & set(out))
        self.assertNotIn("title", out["series"][0])
        data["reports"] = [{"reporter": "secret-app"}]
        with self.assertRaises(ValueError):
            snapshot.shared_copy(state, data, work)

    def test_widget_data_has_the_last_day_and_the_usual_day(self):
        def s(code, usd):
            return {"code": code, "id": "session_" + code, "p": "P01", "title": "\u26a1 Chat " + code, "kind": "cloud", "u": [0, 0, 0, 0, usd]}
        data = {"at": "t", "projects": [{"code": "P01", "label": "App"}], "sessions": [s("A", 30), s("B", 5)],
                "series": [{"date": "2026-01-01", "p": "P01", "s": "A", "usd": 8}, {"date": "2026-01-03", "p": "P01", "s": "A", "usd": 4, "est": 1},
                           {"date": "2026-01-04", "p": "P01", "s": "A", "usd": 2}, {"date": "2026-01-04", "p": "P01", "s": "B", "usd": 5}]}
        got = snapshot.widget_data(data)
        self.assertEqual((got["day"], got["from"], got["usd"], got["usual"], got["total"]), ("2026-01-04", "2026-01-04", 7, 4, 35))
        self.assertEqual([(d["usd"], d["even"]) for d in got["days"]], [(8, False), (0, False), (4, True), (7, False)])
        self.assertEqual([(i["name"], i["usd"]) for i in got["items"]], [("Chat B", 5), ("Chat A", 2)])
        self.assertEqual(snapshot.widget_data({**data, "series": []})["items"], [])
        data["sessions"].append({**s("B-P01", 9), "kind": "account", "title": "", "n": 3})
        data["series"].append({"date": "2026-01-03", "p": "P01", "s": "B-P01", "usd": 9})
        late = snapshot.widget_data({**data, "accounts": [{"a": "B", "last": "2026-01-03"}]})
        self.assertEqual((late["usd"], late["usual"], late["total"]), (7, 4, 44))  # it has not reported the 4th
        data["series"].append({"date": "2026-01-04", "p": "P01", "s": "B-P01", "usd": 6})
        full = snapshot.widget_data({**data, "accounts": [{"a": "B", "last": "2026-01-04"}]})
        self.assertEqual((full["usd"], full["usual"], full["items"][0]["name"], full["items"][0]["link"]), (13, 7, "另一個帳號 3 個對話", ""))
        data["sessions"].append({**s("L-P01", 5), "kind": "computer", "title": ""})
        data["series"].append({"date": "2026-01-04", "p": "P01", "s": "L-P01", "usd": 90})
        full = snapshot.widget_data({**data, "accounts": [{"a": "B", "last": "2026-01-04"}], "computers": [{"last": "2026-01-04"}]})
        self.assertEqual((full["usd"], full["items"][0]["name"], full["items"][0]["link"]), (103, "電腦上的對話", ""))

    def test_commit_details_drop_attribution_and_name_the_folders(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = folder + "/P01.git"
            git = ["git", "-C", repo, "-c", "user.name=a", "-c", "user.email=a@b"]
            subprocess.run(["git", "init", "-q", repo], check=True)
            for name in ("src/ui/a.txt", "src/ui/b.txt", "c.txt"):
                write_lines(os.path.join(repo, name), [{}])
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*git, "commit", "-qm", "feat: add (#12)\n\nWhy it is needed\n\nCo-Authored-By: Claude <x@y>\nClaude-Session: https://claude.ai/code/session_x"], check=True)
            got = snapshot.read_commits({"projects": {"P01": {}}, "sessions": {}}, folder)["P01"]
        self.assertEqual([(x["t"], x["pr"], x["n"], x["b"], x["a"]) for x in got],
                         [("feat: add", 12, 3, "Why it is needed", ["src/ui (2)", "(根目錄) (1)"])])

    def test_leakcheck_finds_private_names(self):
        import subprocess
        state = self.state()
        snapshot.update_sessions(state, {"session_a": session("session_a", 9)}, set(), "t")
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["git", "init", "-q", folder], check=True)
            with open(folder + "/a.txt", "w") as fh:
                fh.write("P01 only\n")
            self.assertEqual(snapshot.leakcheck(state, folder), [])
            with open(folder + "/a.txt", "w") as fh:
                fh.write("about Secret-App\n")
            self.assertTrue(snapshot.leakcheck(state, folder))


class Classify(unittest.TestCase):
    def test_types(self):
        for text, want in {"fix(x): y": "fix", "BUG-12: in progress": "docs", "feat: a": "feature", "Address review: b": "review",
                           "TEST-3: c": "test", "chore(release): 1.2": "ops", "refactor: d": "refactor"}.items():
            self.assertEqual(c.classify(text), want, text)
        self.assertEqual((c.classify("A12: skirt", "asset"), c.classify("docs: e", "asset")), ("asset", "docs"))


if __name__ == "__main__":
    unittest.main()
