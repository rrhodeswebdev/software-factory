"""Tests for the runner's routing and the dashboard's reading of disk. Run: python3 -m unittest _tools/test_factory.py"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dashboard as D  # noqa: E402
import factory as F  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name) / "site-7"
        self.t.mkdir()
        (self.t / "TASK.md").write_text("---\nrepo: me/site\ndir: site\nissue: 7\ntitle: A: b\nurl: u\n"
                                        "branch: factory/7-a\nbase: main\n---\n# site-7\n")
        (self.t / "history.md").write_text("# History\n")
        for name in ("try_gh", "notify", "remove_worktree"):
            p = mock.patch.object(F, name)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def check(self, stage, text):
        (self.t / stage).mkdir(exist_ok=True)
        (self.t / stage / "check.md").write_text(text + "\n")


class StateTest(Base):
    def test_first_stage_without_pass_is_next(self):
        self.check("01_triage", "pass")
        self.assertEqual(F.state(self.t), ("todo", "02_spec", ""))

    def test_human_stop_and_done_and_rejected(self):
        self.check("01_triage", "fail: human - unclear")
        self.assertEqual(F.state(self.t)[0], "human")
        self.check("06_approve", "pass - merged abc")  # a person merged it: done whatever came before
        self.assertEqual(F.state(self.t)[0], "done")
        (self.t / "rejected.md").write_text("nope\n")
        self.assertEqual(F.state(self.t)[0], "rejected")

    def test_meta_keeps_colons_in_title(self):
        self.assertEqual(F.meta(self.t)["title"], "A: b")

    def test_feedback_past_a_stop_resumes_there(self):
        with mock.patch.object(F, "TASKS", self.t.parent):
            for s in ("01_triage", "02_spec"):
                self.check(s, "pass")
            self.check("03_build", "fail: human - main's bug, not this PR")
            self.check("04_preflight", "fail: human - an older stop")
            F.feedback(self.t.name, "04_preflight", "accept main's bug")
            self.assertEqual(F.state(self.t), ("todo", "04_preflight", ""))
            self.assertTrue(F.verdict(self.t, "03_build").startswith("pass - a person resumed"))
            F.feedback(self.t.name, "02_spec", "rethink it")  # going back still clears from there on
            self.assertEqual(F.state(self.t), ("todo", "02_spec", ""))
            self.assertEqual(F.verdict(self.t, "03_build"), "")
            with self.assertRaises(ValueError):  # can't jump past a stage that never ran
                F.feedback(self.t.name, "05_review", "skip ahead")


class DriveTest(Base):
    def fake(self, script):
        """A run_stage that returns the next scripted verdict for each stage and writes it like an agent."""
        calls = []

        def run(t, s, attempt):
            calls.append(s)
            v = script[s].pop(0)
            self.check(s, v)
            return v
        return run, calls

    def test_all_pass_finishes(self):
        run, calls = self.fake({s: ["pass"] for s in F.STAGES})
        self.assertEqual(F.drive(self.t, run), "done")
        self.assertEqual(calls, F.STAGES)

    def test_review_retry_reruns_build_and_preflight(self):
        script = {s: ["pass"] for s in F.STAGES}
        script["03_build"] = ["pass", "pass"]
        script["04_preflight"] = ["pass", "pass"]
        script["05_review"] = ["fail: retry 03 - blocking findings from security", "pass"]
        run, calls = self.fake(script)
        self.assertEqual(F.drive(self.t, run), "done")
        self.assertEqual(calls, ["01_triage", "02_spec", "03_build", "04_preflight", "05_review",
                                 "03_build", "04_preflight", "05_review", "06_approve"])

    def test_retry_clears_later_checks_so_a_restart_resumes_at_the_target(self):
        for s in F.STAGES[:4]:
            self.check(s, "pass")

        def run(t, s, attempt):
            raise KeyboardInterrupt  # the process dies right after routing back
        script = {"05_review": ["fail: retry 03 - x"]}
        first, _ = self.fake(script)
        with self.assertRaises(KeyboardInterrupt):
            F.drive(self.t, lambda t, s, a: first(t, s, a) if s == "05_review" else run(t, s, a))
        self.assertEqual(F.state(self.t)[1], "03_build")

    def test_retries_run_out_and_stop_for_a_person(self):
        run, calls = self.fake({"01_triage": ["fail: retry - flaky"] * 5})
        v = F.drive(self.t, run)
        self.assertTrue(v.startswith("fail: human - 01_triage ran 3 times"))
        self.assertEqual(len(calls), 3)
        self.assertEqual(F.state(self.t)[0], "human")

    def test_rebases_dont_use_up_retries_but_are_bounded(self):
        script = {s: ["pass"] * 9 for s in F.STAGES}
        script["06_approve"] = ["fail: retry 03 - rebase on main: conflicts in a.ts"] * 2 + ["pass"]
        script["03_build"] = ["fail: retry - flaky", "pass"] + ["pass"] * 9
        run, calls = self.fake(script)
        self.assertEqual(F.drive(self.t, run), "done")  # 03 ran 4 times: one real retry, two rebases
        self.assertEqual(calls.count("03_build"), 4)
        run, _ = self.fake({**{s: ["pass"] * 9 for s in F.STAGES},
                            "06_approve": ["fail: retry 03 - rebase on main: conflicts in a.ts"] * 9})
        for s in F.STAGES:
            (self.t / s / "check.md").unlink(missing_ok=True)
        self.assertTrue(F.drive(self.t, run).startswith("fail: human - "))

    def test_only_base_moves_count_as_rebases(self):
        self.assertTrue(F.BASE_MOVED.match("fail: retry 04 - branch updated; recheck CI"))
        self.assertFalse(F.BASE_MOVED.match("fail: retry 03 - test: expected 409 Conflict, got 200"))

    def test_a_rebase_git_does_alone_skips_build(self):
        script = {s: ["pass"] * 9 for s in F.STAGES}
        script["06_approve"] = ["fail: retry 03 - rebase on main: main moved", "pass"]
        run, calls = self.fake(script)
        self.assertEqual(F.drive(self.t, run, rebase=lambda t: True), "done")
        self.assertEqual(calls.count("03_build"), 1)  # only the first build; the rebase went straight to preflight
        self.assertEqual(calls.count("04_preflight"), 2)
        for s in F.STAGES:
            (self.t / s / "check.md").unlink(missing_ok=True)
        script = {s: ["pass"] * 9 for s in F.STAGES}
        script["06_approve"] = ["fail: retry 03 - rebase on main: conflicts in a.ts", "pass"]
        run, calls = self.fake(script)
        self.assertEqual(F.drive(self.t, run, rebase=lambda t: False), "done")
        self.assertEqual(calls.count("03_build"), 2)  # git couldn't: the builder rebases

    def test_a_release_never_rebases_alone(self):
        t = self.t
        (t / "TASK.md").write_text((t / "TASK.md").read_text().replace("base: main\n", "base: main\nkind: release\n"))
        script = {s: ["pass"] * 9 for s in F.RELEASE_STAGES}
        script["06_approve"] = ["fail: retry 03 - rebase on main: main moved", "pass"]
        run, calls = self.fake(script)
        tried = []
        self.assertEqual(F.drive(t, run, rebase=lambda t: tried.append(t) or True), "done")
        self.assertEqual((tried, calls.count("03_build")), ([], 2))


    def test_triage_reject(self):
        run, _ = self.fake({"01_triage": ["reject - already done at a.py:3"]})
        self.assertEqual(F.drive(self.t, run), "reject - already done at a.py:3")
        self.assertEqual(F.state(self.t)[0], "rejected")

    def test_triage_wait_holds_until_the_dependency_closes(self):
        run, calls = self.fake({"01_triage": ["wait - #5: needs its slots API"]})
        with mock.patch.object(F, "gh", return_value='{"body": "Depends on: #5\\n\\nBook it."}'):
            self.assertEqual(F.drive(self.t, run), "wait - #5: needs its slots API")
        self.assertEqual((F.state(self.t)[:2], calls), (("todo", "01_triage"), ["01_triage"]))
        run, _ = self.fake({"01_triage": ["wait - #5: needs its slots API"]})
        with mock.patch.object(F, "gh", return_value='{"body": "Depends on: #4\\n\\nBook it."}'):  # not #5
            self.assertTrue(F.drive(self.t, run).startswith("fail: human - triage said to wait"))
        self.assertEqual(F.state(self.t)[0], "human")

    def test_unknown_verdict_stops(self):
        run, _ = self.fake({"01_triage": ["looks good"]})
        self.assertTrue(F.drive(self.t, run).startswith("fail: human - unreadable verdict"))

    def test_back_to_never_goes_forward(self):
        self.assertEqual(F.back_to("fail: retry 03 - x", 4), 2)
        self.assertEqual(F.back_to("fail: retry 06 - x", 2), 2)
        self.assertEqual(F.back_to("fail: retry - x", 3), 3)


class ReviewTest(Base):
    """review() with fake seats: should findings go back to the builder; a later round reviews only what changed."""

    def setUp(self):
        super().setUp()
        trees = Path(self.tmp.name) / "trees"
        self.wt = trees / self.t.name
        self.wt.mkdir(parents=True)
        F.sh("git", "init", "-q", self.wt)
        self.commit()
        F.sh("git", "update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.wt)
        p = mock.patch.object(F, "TREES", trees)
        p.start()
        self.addCleanup(p.stop)
        self.prompts, self.seats = {}, {}

        def agent(t, stage, name, text, log_file, model=None, tag=""):
            if name == "factory-orchestrator":
                (t / stage / "panel.md").write_text("- tests: new test\n")
            else:
                self.prompts[tag] = text
                (t / stage / f"{tag}.md").write_text(self.seats[tag] + "\n")
        p = mock.patch.object(F, "agent", side_effect=agent)
        p.start()
        self.addCleanup(p.stop)
        (self.t / "05_review").mkdir()

    def commit(self):
        F.sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
             "commit", "-q", "--allow-empty", "-m", "x", cwd=self.wt)

    def test_should_findings_go_back_once_then_the_gate_judges_them(self):
        self.seats = {"code": "pass - 2 should", "tests": "pass"}
        self.assertEqual(F.review(self.t, 1), "fail: retry 03 - should findings from code to fix or dispute "
                                              "(05_review/<seat>.md)")
        self.assertNotIn("delta", self.prompts["code"])
        self.commit()  # the builder answered them
        self.assertTrue(F.review(self.t, 2).startswith("fail: retry 03 - should"))
        self.assertIn("delta round", self.prompts["code"])
        self.assertEqual(F.review(self.t, F.MAX_TRIES), "pass - code, tests")  # last round: approver's gate 8
        self.assertNotIn("delta", self.prompts["code"])  # nothing changed since: a full look

    def test_a_new_spec_or_a_persons_feedback_means_a_full_round(self):
        self.seats = {"code": "pass", "tests": "pass"}
        F.review(self.t, 1)
        self.commit()
        with mock.patch.object(F, "agent", return_value=None):
            F.run_stage(self.t, "02_spec", 1)
        F.review(self.t, 1)
        self.assertNotIn("delta", self.prompts["code"])
        self.commit()
        with mock.patch.object(F, "TASKS", self.t.parent):
            for s in F.STAGES[:4]:
                self.check(s, "pass")
            F.feedback(self.t.name, "03_build", "use the other copy")
        F.review(self.t, 1)
        self.assertNotIn("delta", self.prompts["code"])

    def test_a_moved_base_or_a_silent_seat_means_a_full_round(self):
        self.seats = {"code": "pass", "tests": ""}  # tests wrote an empty report
        F.review(self.t, 1)
        self.commit()
        self.seats["tests"] = "pass"
        F.review(self.t, 1)
        self.assertIn("delta round", self.prompts["code"])
        self.assertNotIn("delta", self.prompts["tests"])
        F.sh("git", "update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.wt)  # main moved: a rebase
        self.commit()
        F.review(self.t, 1)
        self.assertNotIn("delta", self.prompts["code"])

    def test_blocking_wins_over_should(self):
        self.seats = {"code": "pass - 1 should", "tests": "fail: 1 blocking"}
        self.assertTrue(F.review(self.t, 1).startswith("fail: retry 03 - blocking findings from tests"))


class ReleaseTest(Base):
    def make_release(self):
        t = self.t.parent / "site-8"
        F.create(t, "site", {"repo": "me/site", "base": "develop", "release": "main", "head": "release/{version}"},
                 {"number": 8, "title": "Release 1.2.0", "url": "u", "labels": [{"name": F.RELEASE}]})
        return t

    def test_issue_becomes_release_card(self):
        m = F.meta(self.make_release())
        self.assertEqual((m["kind"], m["base"], m["branch"]), ("release", "main", "release/1.2.0"))
        self.assertEqual(F.meta(self.t)["kind"], None)
        t = self.t.parent / "site-9"
        F.create(t, "site", {"repo": "me/site", "base": "main", "release": "main", "head": "rel-{version}"},
                 {"number": 9, "title": "Release v2026.11", "url": "u", "labels": [{"name": F.RELEASE}]})
        self.assertEqual(F.meta(t)["branch"], "rel-2026.11")  # each repo names and numbers its own  # cards from before releases stay ordinary tasks

    def test_release_runs_only_build_preflight_approve(self):
        t = self.make_release()
        self.assertEqual(F.state(t), ("todo", "03_build", ""))
        calls = []

        def run(t_, s, attempt):
            calls.append(s)
            v = "fail: retry 03 - bump" if s == "04_preflight" and calls.count(s) == 1 else "pass"
            (t_ / s).mkdir(exist_ok=True)
            (t_ / s / "check.md").write_text(v + "\n")
            return v
        self.assertEqual(F.drive(t, run), "done")
        self.assertEqual(calls, ["03_build", "04_preflight", "03_build", "04_preflight", "06_approve"])

    def test_merged_release_pr_waits_for_a_person(self):
        t = self.make_release()
        (t / "03_build").mkdir()
        (t / "03_build" / "build.md").write_text("PR: https://github.com/me/site/pull/9\n")
        with mock.patch.object(F, "gh", return_value='{"state": "MERGED"}'), mock.patch.object(F, "finish") as fin:
            F.reconcile(t)
            fin.assert_not_called()
        self.assertFalse((t / "06_approve" / "check.md").exists())

    def test_next_version(self):
        self.assertEqual(F.next_version("v0.7.0", ["fix: a", "chore(deps): b"]), "0.7.1")
        self.assertEqual(F.next_version("v0.7.3", ["fix: a", "feat(404): b"]), "0.8.0")
        self.assertEqual(F.next_version("0.7.3", ["feat!: drop x", "feat: y"]), "1.0.0")
        self.assertEqual(F.next_version("v1.2.3", ["fix: parser\n\nBREAKING CHANGE: new format"]), "2.0.0")
        with self.assertRaises(ValueError):  # calver and the like: the person names the version
            F.next_version("2026.11", ["feat: a"])


class ParseTest(Base):
    def test_deps(self):
        self.assertEqual(F.deps("Fix it.\n\nDepends on: #12, #14 and #3"), ["12", "14", "3"])
        self.assertEqual(F.deps("No deps; see #9"), [])
        self.assertEqual(F.deps("Depends on: #5\n\n#77 is related"), ["5"])

    def test_panel_always_has_code_and_drops_unknown_lenses(self):
        p = Path(self.tmp.name) / "panel.md"
        p.write_text("- security: login form\n- `ui-ux`: new page\n- astrology: no\n- security: twice\n")
        self.assertEqual(F.read_panel(p), ["code", "security", "ui-ux"])
        p.write_text("nothing useful")
        self.assertEqual(F.read_panel(p), F.DEFAULT_PANEL)

    def test_profile_reads_none_as_nothing_generated(self):
        with mock.patch.object(F, "REPOS", Path(self.tmp.name)):
            (Path(self.tmp.name) / "x.md").write_text("---\nrepo: me/x\ngenerated: none\nregenerate: none\n---\n")
            self.assertEqual((F.profile("x")["generated"], F.profile("x")["regenerate"]), ([], None))

    def test_models_are_aliases_so_the_latest_is_always_used(self):
        files = [*F.LENSES.glob("*.md"), *(F.ROOT / ".claude/agents").glob("*.md")]
        for f in files:  # a dated ID like claude-opus-5-5 pins a model; the alias moves with each release
            self.assertIn(F.field(f.read_text(), "model"), {"opus", "sonnet", "haiku", "fable"}, f.name)

    def test_every_lens_names_a_model_and_when(self):
        for f in F.LENSES.glob("*.md"):
            self.assertTrue(F.field(f.read_text(), "model"), f.name)
            self.assertTrue(F.field(f.read_text(), "use when"), f.name)


class DashboardTest(Base):
    def test_doing_reads_last_tool_call(self):
        log = Path(self.tmp.name) / "agent.log"
        log.write_text("\n".join(json.dumps(e) for e in [
            {"type": "system"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the spec"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                           "input": {"command": "bun run build"}}]}},
            {"type": "user", "message": {"content": []}}]) + "\nnot json\n")
        self.assertEqual(D.doing(log), "Bash: bun run build")

    def fake_agent(self, name):
        """A process whose command line names the agent, as `claude --agent <name>` does."""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--agent", name])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p.pid

    def marker(self, stage, name, pid):
        (self.t / stage).mkdir(exist_ok=True)
        f = self.t / stage / "running.json"
        f.write_text(json.dumps({"agent": name, "pid": pid, "started": 0, "log": "agent.log"}))
        return f

    def test_task_info_marks_live_agents_running(self):
        self.check("01_triage", "pass")
        self.marker("02_spec", "factory-spec", self.fake_agent("factory-spec"))
        info = D.task_info(self.t)
        self.assertEqual((info["state"], info["agents"][0]["stage"]), ("running", "02_spec"))

    def test_a_marker_whose_pid_was_reused_is_stale_and_cleared(self):
        self.check("01_triage", "pass")
        reused = self.marker("02_spec", "factory-spec", __import__("os").getpid())  # alive, but not that agent
        self.assertIsNone(F.live(reused))
        self.assertEqual(D.task_info(self.t)["agents"], [])
        dead = subprocess.Popen(["true"])
        dead.wait()
        live = self.marker("03_build", "factory-builder", self.fake_agent("factory-builder"))
        (self.t / "04_preflight").mkdir()
        (self.t / "04_preflight" / "running.json").write_text(json.dumps({"agent": "factory-preflight", "pid": dead.pid}))
        with mock.patch.object(F, "TASKS", self.t.parent):
            F.clear_stale()
        self.assertEqual(sorted(p.parent.name for p in self.t.glob("*/running*.json")), ["03_build"])
        self.assertTrue(F.live(live))


class RebaseAloneTest(Base):
    """rebase_alone against real git: a bare origin, a task worktree, and main moving under it."""

    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        trees, locks, repos = root / "trees", root / "locks", root / "repos"
        repos.mkdir()
        (repos / "site.md").write_text("---\nrepo: me/site\ndefault_branch: main\ngenerated: gen/*\n"
                                       "regenerate: cat *.txt > gen/out.txt\n---\n")
        for name, value in (("TREES", trees), ("LOCKS", locks), ("REPOS", repos)):
            p = mock.patch.object(F, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.origin, self.wt, other, self.repos = root / "origin.git", trees / "site-7", root / "other", repos

        def git(cwd, *a):
            F.sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *a, cwd=cwd)
        self.git = git
        F.sh("git", "init", "-q", "--bare", "-b", "main", self.origin)
        F.sh("git", "clone", "-q", self.origin, other)
        (other / "a.txt").write_text("one\n")
        git(other, "add", ".")
        git(other, "commit", "-qm", "base")
        git(other, "push", "-q", "origin", "HEAD:main")
        F.sh("git", "clone", "-q", "-b", "main", self.origin, self.wt)
        for k, v in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            F.sh("git", "-C", self.wt, "config", k, v)  # rebase_alone's own git calls need an identity
        git(self.wt, "checkout", "-qb", "factory/7-a")
        (self.wt / "b.txt").write_text("task\n")
        git(self.wt, "add", ".")
        git(self.wt, "commit", "-qm", "task")
        git(self.wt, "push", "-q", "origin", "HEAD:factory/7-a")
        self.other = other

    def main_moves(self, name, text):
        (self.other / name).write_text(text)
        self.git(self.other, "add", ".")
        self.git(self.other, "commit", "-qm", "main moved")
        self.git(self.other, "push", "-q", "origin", "HEAD:main")

    def pushed(self):
        return F.sh("git", "-C", self.origin, "rev-parse", "factory/7-a").strip()

    def test_clean_rebase_is_pushed(self):
        self.main_moves("c.txt", "main\n")
        self.assertTrue(F.rebase_alone(self.t))
        self.assertEqual(self.pushed(), F.sh("git", "-C", self.wt, "rev-parse", "HEAD").strip())
        F.sh("git", "-C", self.wt, "merge-base", "--is-ancestor", "origin/main", "HEAD")  # raises if not rebased

    def test_conflict_changes_nothing(self):
        (self.wt / "a.txt").write_text("task's\n")
        self.git(self.wt, "commit", "-qam", "task edits a")
        self.git(self.wt, "push", "-q", "origin", "HEAD:factory/7-a")
        before = self.pushed()
        self.main_moves("a.txt", "main's\n")
        self.assertFalse(F.rebase_alone(self.t))
        self.assertEqual(self.pushed(), before)
        self.assertEqual(F.sh("git", "-C", self.wt, "rev-parse", "HEAD").strip(), before)
        self.assertEqual(F.sh("git", "-C", self.wt, "status", "--porcelain"), "")

    def test_conflicts_only_in_generated_files_are_regenerated(self):
        (self.wt / "gen").mkdir()
        (self.wt / "gen" / "out.txt").write_text("task\n")
        self.git(self.wt, "add", ".")
        self.git(self.wt, "commit", "-qm", "task generates")
        self.git(self.wt, "push", "-q", "origin", "HEAD:factory/7-a")
        (self.other / "gen").mkdir()
        self.main_moves("gen/out.txt", "main\n")
        self.main_moves("c.txt", "main's c\n")
        self.assertTrue(F.rebase_alone(self.t))
        self.assertEqual((self.wt / "gen" / "out.txt").read_text(), "one\ntask\nmain's c\n")  # a, b, c on the new base
        self.assertEqual(self.pushed(), F.sh("git", "-C", self.wt, "rev-parse", "HEAD").strip())
        self.assertEqual(F.sh("git", "-C", self.wt, "status", "--porcelain"), "")

    def test_a_generated_file_main_deleted_is_left_to_the_builder(self):
        (self.wt / "gen").mkdir()
        (self.other / "gen").mkdir()
        (self.other / "gen" / "out.txt").write_text("v1\n")
        self.git(self.other, "add", ".")
        self.git(self.other, "commit", "-qm", "gen")
        self.git(self.other, "push", "-q", "origin", "HEAD:main")
        self.git(self.wt, "pull", "-q", "--rebase", "origin", "main")
        (self.wt / "gen" / "out.txt").write_text("task\n")
        self.git(self.wt, "commit", "-qam", "task regenerates")
        self.git(self.wt, "push", "-qf", "origin", "HEAD:factory/7-a")
        before = self.pushed()
        self.git(self.other, "rm", "-q", "gen/out.txt")
        self.git(self.other, "commit", "-qm", "drop gen")
        self.git(self.other, "push", "-q", "origin", "HEAD:main")
        self.assertFalse(F.rebase_alone(self.t))
        self.assertEqual((self.pushed(), F.sh("git", "-C", self.wt, "status", "--porcelain")), (before, ""))

    def test_local_changes_are_left_alone(self):
        self.main_moves("c.txt", "main\n")
        (self.wt / "b.txt").write_text("unpushed\n")
        before = self.pushed()
        self.assertFalse(F.rebase_alone(self.t))
        self.assertEqual(self.pushed(), before)
        self.assertEqual((self.wt / "b.txt").read_text(), "unpushed\n")

    # A stand-in for drizzle-kit generate: the next number after the last snapshot, a journal line and a snapshot.
    DRIZZLE = ('n=$(ls db/meta/*_snapshot.json | wc -l | tr -d " "); f=$(printf %04d "$n"); '
               'printf "{sql}" > "db/${{f}}_gen.sql"; echo "$f" >> db/meta/_journal.json; echo t > "db/meta/${{f}}_snapshot.json"')

    def both_add_migration_1(self, sql="CREATE TABLE t;"):
        """Base has migration 0000; the task adds 0001 (generated SQL plus a hand-written line); main takes 0001."""
        (self.repos / "site.md").write_text("---\nrepo: me/site\ndefault_branch: main\ngenerated: gen/*\n"
                                            "regenerate: cat *.txt > gen/out.txt\nmigrations: db\n"
                                            f"migrations_generate: {self.DRIZZLE.format(sql=sql)}\n---\n")
        (self.other / "db" / "meta").mkdir(parents=True)
        (self.other / "db" / "0000_init.sql").write_text("CREATE TABLE a;")
        (self.other / "db" / "meta" / "0000_snapshot.json").write_text("a\n")
        self.main_moves("db/meta/_journal.json", "0000\n")
        self.git(self.wt, "pull", "-q", "--rebase", "origin", "main")
        self.task_sql = "CREATE TABLE t;--> statement-breakpoint\nALTER TABLE t FORCE ROW LEVEL SECURITY;\n"
        (self.wt / "db" / "0001_task.sql").write_text(self.task_sql)
        (self.wt / "db" / "meta" / "_journal.json").write_text("0000\n0001\n")
        (self.wt / "db" / "meta" / "0001_snapshot.json").write_text("task\n")
        self.git(self.wt, "add", ".")
        self.git(self.wt, "commit", "-qm", "task migration")
        self.git(self.wt, "push", "-qf", "origin", "HEAD:factory/7-a")
        (self.other / "db" / "0001_main.sql").write_text("CREATE TABLE m;")
        (self.other / "db" / "meta" / "0001_snapshot.json").write_text("main\n")
        self.main_moves("db/meta/_journal.json", "0000\n0001\n")

    def test_a_taken_migration_number_is_regenerated_with_its_hand_written_tail(self):
        self.both_add_migration_1()
        self.assertTrue(F.rebase_alone(self.t))
        db = self.wt / "db"
        self.assertEqual(sorted(f.name for f in db.glob("*.sql")), ["0000_init.sql", "0001_main.sql", "0002_gen.sql"])
        self.assertEqual((db / "0002_gen.sql").read_text(), self.task_sql)
        self.assertEqual((db / "meta" / "_journal.json").read_text(), "0000\n0001\n0002\n")
        self.assertEqual((db / "meta" / "0001_snapshot.json").read_text(), "main\n")
        self.assertEqual(self.pushed(), F.sh("git", "-C", self.wt, "rev-parse", "HEAD").strip())
        self.assertEqual(F.sh("git", "-C", self.wt, "status", "--porcelain"), "")

    def test_a_migration_that_regenerates_differently_is_left_to_the_builder(self):
        self.both_add_migration_1(sql="CREATE TABLE other;")
        before = self.pushed()
        self.assertFalse(F.rebase_alone(self.t))
        self.assertEqual(self.pushed(), before)
        self.assertEqual(F.sh("git", "-C", self.wt, "rev-parse", "HEAD").strip(), before)
        self.assertEqual(F.sh("git", "-C", self.wt, "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
