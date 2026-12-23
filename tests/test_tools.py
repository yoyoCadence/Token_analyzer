import json
import os
import sys
import tempfile
import unittest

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


class Collect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.addCleanup(self.tmp.cleanup)

    def run_collect(self, *args):
        collect.main([*args, "--reporter", "test-box", "--out", self.dir + "/out"])
        return c.read_csv(self.dir + "/out/test-box.csv")

    def test_claude_counts_each_message_once_and_uses_taipei_dates(self):
        write_lines(self.dir + "/logs/a/x.jsonl", [assistant("1", 1), assistant("1", 50), assistant("2", 7),
                                                    assistant("3", 999, cwd="/w/application")])
        rows = self.run_collect("claude", "--project", "P07=/w/app", "--logs", self.dir + "/logs")
        self.assertEqual([(r["date"], r["input_tokens"], r["output_tokens"]) for r in rows], [("2026-01-02", "20", "57")])

    def test_codex_uses_increases_and_takes_cached_input_out(self):
        write_lines(self.dir + "/logs/sessions/rollout-1.jsonl", [
            {"type": "session_meta", "timestamp": "", "payload": {"id": "t1", "cwd": "/w/app"}},
            codex_total(100, 40, 10), codex_total(100, 40, 10), codex_total(300, 200, 30),
            codex_total(50, 0, 5, last=(50, 0, 5))])
        row = self.run_collect("codex", "--project", "P07=/w/app", "--logs", self.dir + "/logs")[0]
        self.assertEqual((row["input_tokens"], row["cache_read_tokens"], row["output_tokens"]), ("150", "200", "35"))

    def test_codex_fork_does_not_count_its_parent_again(self):
        write_lines(self.dir + "/logs/rollout-2.jsonl", [
            {"type": "session_meta", "timestamp": "", "payload": {"id": "t2", "forked_from_id": "t1", "cwd": "/w/app"}},
            codex_total(1000, 0, 100), codex_total(1100, 0, 120)])
        row = self.run_collect("codex", "--project", "P07=/w/app", "--logs", self.dir + "/logs")[0]
        self.assertEqual((row["input_tokens"], row["output_tokens"]), ("100", "20"))

    def test_running_twice_changes_nothing_and_old_rows_stay(self):
        args = ["manual", "--project", "P07", "--agent", "cursor", "--input", "5"]
        self.run_collect(*args, "--date", "2026-01-01")
        self.run_collect(*args, "--date", "2026-01-02")
        self.assertEqual(len(self.run_collect(*args, "--date", "2026-01-02")), 2)

    def test_cloud_adds_up_the_sessions_of_one_repository(self):
        write_lines(self.dir + "/logs/a.jsonl", tool_call("1", "get_session", {"ccr": session("session_a", 1.5)})
                    + tool_call("2", "get_session", {"ccr": session("session_b", 2)}))
        row = self.run_collect("cloud", "--project", "P07=me/secret-app", "--logs", self.dir + "/logs", "--date", "2026-01-03")[0]
        self.assertEqual((row["cost_usd"], row["sessions"], row["kind"]), ("3.5000", "2", "cumulative"))
        with open(self.dir + "/out/test-box.csv") as fh:
            self.assertNotIn("secret", fh.read())


class Validate(unittest.TestCase):
    def check(self, line, name="codex-a.csv", header=",".join(c.REPORT_FIELDS)):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, name)
            with open(path, "w") as fh:
                fh.write(header + "\n" + line + "\n")
            return validate.check_report(path)

    def test_accepts_codes_and_numbers_only(self):
        good = "2026-01-01,P07,codex-local,daily,1,2,0,3,,none,1"
        self.assertEqual(self.check(good), [])
        for bad in (good.replace("P07", "my-app"), good.replace("codex-local", "my-app"), good + ",note",
                    good.replace(",1,2,", ",one,2,"), good.replace(",,none", ",5,none"), good + "\n" + good):
            self.assertTrue(self.check(bad), bad)
        self.assertTrue(self.check(good, header="note," + ",".join(c.REPORT_FIELDS)))
        self.assertTrue(self.check(good, name="My App.csv"))


class Snapshot(unittest.TestCase):
    def state(self):
        return {"projects": {}, "sessions": {}, "history": {}, "runs": []}

    def test_daily_increase_starts_after_the_first_balance(self):
        state = self.state()
        snapshot.update_sessions(state, {"session_a": session("session_a", 10)}, set(), "2026-01-02T01:00:00Z")
        state["runs"].append({"at": "2026-01-02T01:00:00Z"})
        later = {"session_a": session("session_a", 14, updated="2026-01-03T00:00:00Z"),
                 "session_b": session("session_b", 3, created="2026-01-02T20:00:00Z", updated="2026-01-03T00:00:00Z")}
        changed, odd = snapshot.update_sessions(state, later, set(), "2026-01-03T21:17:00Z")  # 05:17 on the 4th
        self.assertEqual((changed, odd), (2, []))
        self.assertEqual([(d["date"], d["usd"]) for d in snapshot.daily_deltas(state)], [("2026-01-03", 7)])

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
