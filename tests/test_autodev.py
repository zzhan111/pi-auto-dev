"""Runner tests against a real git origin and fake claude/gh executables.

    python3 -m unittest discover -s mods/autodev/tests
"""
import fcntl
import json
import re
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid
from unittest.mock import mock_open, patch

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "autodev.py")
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import autodev  # noqa: E402

# Each call pops the next step from $FAKE_STEPS:
#   commit     commit a change first
#   report     the round report, put in the reply's last json block
#   raw        the whole reply instead (no report)
#   error      reply with is_error
#   exit       exit status after printing the reply
#   sleep      seconds to sleep before replying
#   stubborn   ignore SIGTERM, in a child process too (whose pid goes to $FAKE_CHILD)
#   orphan     leave a child that ignores SIGTERM while claude itself exits on it
#   pr_wrong   do not register the reported PR with fake gh
#   files      {path: content} to commit, "" to delete; {"mv": [src, dst]} moves
#   leave      {path: content} to write after committing, left uncommitted
#   stage      paths of those to `git add` (staged, still uncommitted)
#   result     the reply's "result" value as is, instead of text with a report
#   cost       the reply's total_cost_usd (default 1.5)
#   mode       the permission mode claude says it runs in (default: what its flags ask for)
# Without -p it plays interactive claude in a visual pane: it runs the --settings
# status line, then the Stop hook, then the status line again and waits to be killed
# (its pid goes to $FAKE_CHILD).
#   quit       exit before the Stop hook
#   mute       never run the status line (claude seems not to start)
#   trust      show the folder trust prompt on the pane and wait for its answer
# Installed as cursor-agent it plays the Cursor CLI: `--version` and `status` answer without a step
# ($FAKE_CURSOR_LOGGED_OUT fails the login check), and `-p` prints Cursor's single result object.
#   usage      the reply's token usage (Cursor reports no usd cost)
FAKE_CLAUDE = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, signal, subprocess, sys, time
    cursor = os.path.basename(sys.argv[0]) == "cursor-agent"
    if cursor and sys.argv[1:2] in (["--version"], ["status"]):
        with open(os.environ["FAKE_ARGV"], "a") as f:
            f.write("cursor " + sys.argv[1] + "\\n")
        if sys.argv[1] == "status" and os.environ.get("FAKE_CURSOR_LOGGED_OUT"):
            print("Not logged in")
            sys.exit(1)
        print("2026.10.01-test" if sys.argv[1] == "--version" else "\u2713 Logged in as t@t")
        sys.exit(0)
    path = os.environ["FAKE_STEPS"]
    steps = json.load(open(path))
    step = steps.pop(0)
    json.dump(steps, open(path, "w"))
    with open(os.environ["FAKE_PROMPTS"], "a") as f:
        f.write(json.dumps(sys.argv[-1]) + "\\n")
    with open(os.environ["FAKE_ARGV"], "a") as f:
        f.write(" ".join(sys.argv[1:-1]) + "\\n")
    args = sys.argv[1:-1]
    mode = step.get("mode") or ("bypassPermissions" if "--dangerously-skip-permissions" in args or cursor
                                else args[args.index("--permission-mode") + 1])
    visual = "-p" not in args
    if visual:
        settings = json.load(open(args[args.index("--settings") + 1]))
        def hook(command, data):
            return subprocess.run(command, shell=True, input=json.dumps(data), text=True, check=True,
                                  stdout=subprocess.PIPE).stdout
        status = lambda: step.get("mute") or hook(settings["statusLine"]["command"],
            {"session_id": "s1", "cost": {"total_cost_usd": step.get("cost", 1.5)}})
        open(os.environ["FAKE_CHILD"], "w").write(str(os.getpid()))
        if step.get("trust"):
            open(os.environ["HERDR_SCREEN"], "w").write("Quick safety check\\n ❯ No, exit\\n   Ye\\n   s, I\\n   tru\\n   st this folder\\n")
            for _ in range(200):
                if os.path.exists(os.environ["HERDR_KEYS"]):
                    break
                time.sleep(.05)
            os.remove(os.environ["HERDR_SCREEN"])
        status()
    if step.get("stubborn") or step.get("orphan"):
        if step.get("stubborn"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = subprocess.Popen([sys.executable, "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
        open(os.environ["FAKE_CHILD"], "w").write(str(child.pid))
    time.sleep(step.get("sleep", 0))
    if step.get("commit") or step.get("files"):
        files = step.get("files") or {"change.txt": "x\\n"}
        for path, content in files.items():
            if path == "mv":
                os.makedirs(os.path.dirname(content[1]) or ".", exist_ok=True)
                subprocess.run(["git", "mv", *content], check=True)
            elif content == "":
                subprocess.run(["git", "rm", "-q", path], check=True)
            else:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                open(path, "a").write(content)
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-qm", "change"], check=True)
    for path, content in step.get("leave", {}).items():
        open(path, "a").write(content)
    for path in step.get("stage", []):
        subprocess.run(["git", "add", path], check=True)
    report = step.get("report") or {}
    if report.get("pr") and not step.get("pr_wrong"):
        prs = json.load(open(os.environ["FAKE_PRS"])) if os.path.exists(os.environ["FAKE_PRS"]) else {}
        git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True).stdout.strip()
        prs[report["pr"]] = {"url": report["pr"], "isCrossRepository": False,
                             "headRefName": git("branch", "--show-current"), "baseRefName": "main",
                             "headRefOid": git("rev-parse", "HEAD")}
        json.dump(prs, open(os.environ["FAKE_PRS"], "w"))
    init = {"type": "system", "subtype": "init", "permissionMode": mode,
            "tools": ["Bash"] if "--disallowedTools=AskUserQuestion" in args else ["Bash", "AskUserQuestion"]}
    if visual:
        if step.get("quit"):
            sys.exit(0)
        text = step.get("raw") or "done\\n```json\\n" + json.dumps(report) + "\\n```"
        stop_hook = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
        if step.get("background_stuck"):
            for i in range(10):
                out = hook(stop_hook, {"session_id": "s1", "permission_mode": mode,
                           "last_assistant_message": "still waiting", "stop_hook_active": i > 0,
                           "background_tasks": [{"id": "bg1", "type": "shell", "status": "running"}]})
                status()
                if json.loads(out or "{}").get("decision") != "block":
                    time.sleep(60)
        if step.get("background"):
            out = hook(stop_hook, {"session_id": "s1", "permission_mode": mode,
                       "last_assistant_message": "Tests still running; I'll commit afterwards.",
                       "stop_hook_active": False,
                       "background_tasks": [{"id": "bg1", "type": "shell", "status": "running"}]})
            if json.loads(out or "{}").get("decision") != "block":
                time.sleep(60)
            time.sleep(.5)
            open(os.environ["FAKE_CHILD"] + ".completed", "w").write("background finished")
        # Native /loop: each iteration's Stop still has the loop's next wakeup scheduled.
        for i, wake in enumerate(step.get("loop", [])):
            hook(stop_hook, {"session_id": wake.get("session", "s1"), "permission_mode": mode,
                             "last_assistant_message": f"tick {i + 1}", "stop_hook_active": False,
                             "background_tasks": [], "session_crons": [
                                 {"id": f"w{i}", "recurring": False, "prompt": wake.get("prompt", "/loop the task")}]})
            status()
            open(os.environ["FAKE_CHILD"] + f".iteration{i + 1}", "w").write("waiting")
            if wake.get("quit"):
                sys.exit(0)
            time.sleep(wake.get("wait", .3))
        final = {"session_id": step.get("final_session", "s1"), "permission_mode": mode, "last_assistant_message": text}
        if not step.get("missing_background"):
            final["background_tasks"] = "unknown" if step.get("invalid_background") else []
        if step.get("scheduled"):
            final["session_crons"] = [{"id": "cron1", "recurring": True}]
        hook(stop_hook, final)
        time.sleep(.05)
        status()
        time.sleep(60)
    if cursor:
        text = step.get("raw") or "done\\n```json\\n" + json.dumps(report) + "\\n```"
        print(json.dumps({"type": "result", "subtype": "error" if "error" in step else "success",
                          "is_error": "error" in step, "result": step.get("error", text), "session_id": "c1",
                          "usage": step.get("usage", {"inputTokens": 100, "outputTokens": 20})}))
        sys.exit(step.get("exit", 0))
    if "error" in step:
        print(json.dumps([init, {"type": "result", "is_error": True, "subtype": "error", "result": step["error"], "total_cost_usd": step.get("cost", 1.5)}]))
    else:
        text = step.get("raw") or "done\\n```json\\n" + json.dumps(report) + "\\n```"
        outer = {"type": "result", "is_error": False, "result": step.get("result", text),
                 "total_cost_usd": step.get("cost", 1.5)}
        outer.update(step.get("outer", {}))
        for key in step.get("outer_drop", []):
            outer.pop(key, None)
        print(json.dumps([init, outer]), flush=True)
    if step.get("after_output"):
        open(os.environ["FAKE_CHILD"], "w").write(str(os.getpid()))
        time.sleep(60)
    sys.exit(step.get("exit", 0))
""")
# `gh` is this shell wrapper: it notes each call in $GH_CALLS before Python starts, which can
# take longer than a sub-second CI window, then hands over to FAKE_GH (installed as gh.py).
FAKE_GH_WRAPPER = textwrap.dedent("""\
    #!/bin/sh
    printf '%s\\n' "$*" >> "$GH_CALLS"
    exec python3 "$0.py" "$@"
""")
# $FAKE_GH_SLEEP delays every call; $FAKE_GH_PR replaces what `pr view` prints.
FAKE_GH = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys, time
    with open(os.environ["GH_LOG"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    time.sleep(float(os.environ.get("FAKE_GH_SLEEP", 0)))
    if sys.argv[1:3] == ["pr", "view"]:
        prs = json.load(open(os.environ["FAKE_PRS"])) if os.path.exists(os.environ["FAKE_PRS"]) else {}
        if sys.argv[3] not in prs:
            sys.exit("no pull requests found")
        print(os.environ.get("FAKE_GH_PR") or json.dumps(prs[sys.argv[3]]))
    if sys.argv[1:3] == ["issue", "comment"] and os.environ.get("FAKE_GH_COMMENT_FAILS"):
        sys.exit("HTTP 403")
    # `pr checks` pops the next {"out", "code", "sleep"} from $FAKE_CHECKS (none left: "no checks").
    if sys.argv[1:3] == ["pr", "checks"]:
        import time
        path = os.environ["FAKE_CHECKS"]
        steps = json.load(open(path)) if os.path.exists(path) else []
        if not steps:
            sys.exit("no checks reported on the 'x' branch")
        step = steps.pop(0)
        json.dump(steps, open(path, "w"))
        time.sleep(step.get("sleep", 0))
        if step.get("change_head"):
            prs = json.load(open(os.environ["FAKE_PRS"]))
            prs[sys.argv[3]]["headRefOid"] = "a-different-head"
            json.dump(prs, open(os.environ["FAKE_PRS"], "w"))
        print(step["raw"] if "raw" in step else json.dumps(step["out"]))
        sys.exit(step.get("code", 0))
""")


# `pane split` prints a new pane; `pane run` starts the command in a session of its own, as a shell would.
FAKE_HERDR = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, subprocess, sys
    with open(os.environ["HERDR_LOG"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    if sys.argv[1:3] == ["pane", "split"]:
        print(json.dumps({"result": {"pane": {"pane_id": "w9:pV"}}}))
    if sys.argv[1:3] == ["pane", "read"] and os.path.exists(os.environ["HERDR_SCREEN"]):
        print(open(os.environ["HERDR_SCREEN"]).read())
    if sys.argv[1:3] == ["pane", "send-keys"]:
        open(os.environ["HERDR_KEYS"], "a").write(" ".join(sys.argv[4:]) + "\\n")
    if sys.argv[1:3] == ["pane", "run"]:
        subprocess.Popen(["bash", "-c", sys.argv[4]], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
""")


def stream(outer, mode="auto"):
    """What `claude -p --output-format json --verbose` prints around a result."""
    return json.dumps([{"type": "system", "subtype": "init", "permissionMode": mode, "tools": ["Bash"]},
                       {"type": "result", **outer}])


def report(**kw):
    base = {"thinking": "Public summary. Reuse Git.", "learnings": [], "did": "did it", "pr": "https://github.com/o/r/pull/1", "verify": "tests ok", "found": "",
            "next": "more", "stop": None, "needs_human": []}
    base.update(kw)
    return base


def alive(pid):
    """True while pid runs. A zombie counts as dead: where PID 1 does not reap orphans
    (many containers), a killed child stays a zombie that signal 0 still reaches."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        t = self.tmp
        run = lambda *a, **k: subprocess.run(a, check=True, capture_output=True, **k)
        run("git", "init", "-q", "--bare", "-b", "main", f"{t}/origin.git")
        run("git", "clone", "-q", f"{t}/origin.git", f"{t}/repo")
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            run("git", "-C", f"{t}/repo", "config", k, v)
        run("git", "-C", f"{t}/repo", "commit", "-q", "--allow-empty", "-m", "init")
        run("git", "-C", f"{t}/repo", "push", "-q", "origin", "main")
        for name, body in (("claude", FAKE_CLAUDE), ("cursor-agent", FAKE_CLAUDE), ("gh", FAKE_GH_WRAPPER), ("gh.py", FAKE_GH),
                           ("herdr", FAKE_HERDR)):
            with open(f"{t}/{name}", "w") as f:
                f.write(body)
            os.chmod(f"{t}/{name}", 0o755)
        self.lock = f"{t}/repo/.git/autodev.lock"
        self.env = {"AUTODEV_CLAUDE": f"{t}/claude", "AUTODEV_CURSOR": f"{t}/cursor-agent", "AUTODEV_GH": f"{t}/gh",
                    "AUTODEV_HOME": f"{t}/home", "FAKE_STEPS": f"{t}/steps.json",
                    "FAKE_PROMPTS": f"{t}/prompts.jsonl", "FAKE_ARGV": f"{t}/argv.txt",
                    "FAKE_PRS": f"{t}/prs.json", "FAKE_CHILD": f"{t}/child.pid",
                    "GH_LOG": f"{t}/gh.jsonl", "GH_CALLS": f"{t}/gh-calls.txt", "AUTODEV_KILL_GRACE": "0.5",
                    "FAKE_CHECKS": f"{t}/checks.json", "AUTODEV_POLL": "0",
                    "AUTODEV_CI_REGISTER": "0", "AUTODEV_HERDR": f"{t}/herdr",
                    "HERDR_LOG": f"{t}/herdr.jsonl", "AUTODEV_VISUAL_SETTLE": "2",
                    "HERDR_SCREEN": f"{t}/screen.txt", "HERDR_KEYS": f"{t}/keys.txt",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def brief(self, scope=None, extra=None, **budget):
        data = {"name": "demo", "issue": "o/r#3", "repo": f"{self.tmp}/repo", "base": "main",
                "goal": "g", "acceptance": ["a"], "budget": budget or {"rounds": 3}}
        if scope:
            data["scope"] = scope
        data.update(extra or {})
        path = f"{self.tmp}/brief.md"
        with open(path, "w") as f:
            f.write("# Brief\n\nhuman part\n\n```json\n" + json.dumps(data) + "\n```\n")
        return path

    def start(self, steps, run_dir="run", env=None, checks=None, scope=None, extra=None, run_id=None,
              visual=False, **budget):
        with open(self.env["FAKE_STEPS"], "w") as f:
            json.dump(steps, f)
        if checks is not None:
            with open(self.env["FAKE_CHECKS"], "w") as f:
                json.dump(checks, f)
        return subprocess.Popen([sys.executable, SCRIPT, "run", self.brief(scope, extra, **budget),
                                 "--run-dir", f"{self.tmp}/{run_dir}",
                                 *(["--run-id", run_id] if run_id is not None else []),
                                 *(["--visual"] if visual else [])],
                                env={**os.environ, **self.env, **(env or {})},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def result(self, run_dir="run"):
        with open(f"{self.tmp}/{run_dir}/result.json") as f:
            return json.load(f)

    def run_loop(self, steps, run_dir="run", env=None, checks=None, scope=None, extra=None, run_id=None,
                 visual=False, **budget):
        p = self.start(steps, run_dir, env, checks, scope, extra, run_id, visual, **budget)
        p.stderr_text = p.communicate(timeout=60)[1]
        return p, self.result(run_dir)

    def checks_requested(self):
        """PRs `gh pr checks` was started for, noted before a deadline can kill the fake gh."""
        with open(self.env["GH_CALLS"]) as f:
            return [line.split()[2] for line in f if line.startswith("pr checks ")]

    def comments(self):
        with open(self.env["GH_LOG"]) as f:
            return [c for c in map(json.loads, f) if c[:2] == ["issue", "comment"]]

    def tags(self):
        return sorted(subprocess.run(["git", "-C", f"{self.tmp}/origin.git", "tag"],
                                     capture_output=True, text=True).stdout.split())

    def assert_lock_free(self):
        with open(self.lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_launch_identity_is_in_initial_state_and_terminal_result(self):
        run_id = "ab5d0ad3-9fcb-4b96-811b-6d4e86bc7b22"
        p = self.start([{"sleep": 1, "report": report(stop="done")}], rounds=1, run_id=run_id)
        end = time.monotonic() + 5
        initial = None
        while time.monotonic() < end:
            try:
                with open(f"{self.tmp}/run/state.json") as f:
                    initial = json.load(f)
                break
            except (FileNotFoundError, ValueError):
                time.sleep(.02)
        self.assertIsNotNone(initial)
        with open(f"/proc/{p.pid}/stat") as f:
            start_ticks = f.read().rsplit(")", 1)[1].split()[19]
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot_id = f.read().strip()
        expected = {"pid": p.pid, "boot_id": boot_id, "start_ticks": start_ticks}
        self.assertEqual(initial["run_id"], run_id)
        self.assertEqual(initial["process"], expected)
        self.assertEqual(initial["pid"], p.pid)
        self.assertRegex(initial["run"], r"^\d{8}-\d{6}-demo$")
        p.communicate(timeout=15)
        terminal = self.result()
        self.assertEqual(terminal["status"], "done")
        self.assertEqual(terminal["run_id"], run_id)
        self.assertEqual(terminal["process"], expected)
        self.assertEqual(terminal["run"], initial["run"])
        _, standalone = self.run_loop([{"report": report(stop="done")}], run_dir="standalone", rounds=1)
        self.assertEqual(str(uuid.UUID(standalone["run_id"])), standalone["run_id"])
        self.assertEqual(uuid.UUID(standalone["run_id"]).version, 4)
        self.assertNotEqual(standalone["run_id"], run_id)
        self.assertEqual(standalone["process"]["pid"], standalone["pid"])
        self.assertIsInstance(standalone["process"]["start_ticks"], str)

    # Issue #12: retry a run that failed or stopped, without losing what it already did.
    def retry(self, old="run", new="run2", steps=None, env=None, extra=()):
        if steps is not None:
            with open(self.env["FAKE_STEPS"], "w") as f:
                json.dump(steps, f)
        return subprocess.run([sys.executable, SCRIPT, "retry", f"{self.tmp}/{old}",
                               *(["--run-dir", f"{self.tmp}/{new}"] if new else []), *extra],
                              env={**os.environ, **self.env, **(env or {})},
                              capture_output=True, text=True, timeout=60)

    def test_retry_of_a_failed_run_links_it_and_goes_on_numbering(self):
        _, old = self.run_loop([{"report": report(needs_human=["decide"])}], rounds=1)
        self.assertEqual(old["status"], "failed")
        p = self.retry(steps=[{"report": report(stop="done")}])
        self.assertEqual(p.returncode, 0, p.stderr)
        new = self.result("run2")
        self.assertEqual(new["status"], "done")
        self.assertNotEqual(new["run_id"], old["run_id"])
        self.assertEqual(new["brief"], old["brief"])
        self.assertEqual(new["retry_of"], {"run_dir": f"{self.tmp}/run", "run_id": old["run_id"],
                                           "status": "failed", "rounds": [1], "cost": old["cost"],
                                           "cost_complete": old["cost_complete"]})
        self.assertEqual([r["n"] for r in new["rounds"]], [2])
        with open(f"{self.tmp}/run/retried.json") as f:
            self.assertEqual(json.load(f)["run_id"], new["run_id"])
        again = self.retry(new="run3")
        self.assertEqual(again.returncode, 2)
        self.assertIn("already retried", again.stderr)
        self.assertFalse(os.path.exists(f"{self.tmp}/run3"))

    def test_retry_of_a_cursor_run_keeps_the_executor_and_link(self):
        _, old = self.run_loop([{"report": report(needs_human=["decide"])}], rounds=1,
                               extra={"executor": "cursor"})
        self.assertEqual(old["status"], "failed")
        p = self.retry(steps=[{"report": report(stop="done"), "usage": {"inputTokens": 7, "outputTokens": 3}}])
        self.assertEqual(p.returncode, 0, p.stderr)
        new = self.result("run2")
        self.assertEqual(new["retry_of"]["run_id"], old["run_id"])
        self.assertEqual(new["executor"]["name"], "cursor")
        self.assertEqual(new["rounds"][0]["usage"], {"inputTokens": 7, "outputTokens": 3})
        self.assertFalse(new["rounds"][0]["cost_reported"])

    def test_retry_of_a_runner_that_died_without_a_result(self):
        _, old = self.run_loop([{"report": report(stop="done")}], rounds=1)
        os.remove(f"{self.tmp}/run/result.json")
        with open(f"{self.tmp}/run/state.json", "w") as f:
            json.dump({**old, "status": "running"}, f)
        p = self.retry(steps=[{"report": report(stop="done")}])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.result("run2")["retry_of"]["status"], "stopped")

    def test_retry_refuses_running_done_and_unverifiable_runs(self):
        _, done = self.run_loop([{"report": report(stop="done")}], rounds=1)
        self.assertEqual(done["status"], "done")
        p = self.retry()
        self.assertEqual(p.returncode, 2)
        self.assertIn("nothing to retry", p.stderr)
        os.makedirs(f"{self.tmp}/live")
        with open(f"{self.tmp}/live/state.json", "w") as f:
            json.dump({**done, "status": "running", "process": autodev.process_identity()}, f)
        p = self.retry(old="live")
        self.assertEqual(p.returncode, 2)
        self.assertIn("still running", p.stderr)
        os.makedirs(f"{self.tmp}/blank")
        p = self.retry(old="blank")
        self.assertEqual(p.returncode, 2)
        self.assertIn("cannot be verified", p.stderr)
        for d in ("run", "live", "blank"):
            self.assertFalse(os.path.exists(f"{self.tmp}/{d}/retried.json"), d)
        self.assertFalse(os.path.exists(f"{self.tmp}/run2"))

    def test_a_retry_that_cannot_launch_leaves_the_run_retryable(self):
        _, old = self.run_loop([{"report": report(needs_human=["decide"])}], rounds=1)
        env = {k: "" for k in ("HERDR_ENV", "HERDR_PANE_ID")}
        p = self.retry(env=env, extra=["--visual"])
        self.assertEqual(p.returncode, 2)
        self.assertIn("--visual needs herdr", p.stderr)
        self.assertFalse(os.path.exists(f"{self.tmp}/run/retried.json"))
        p = self.retry(steps=[{"report": report(stop="done")}])
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_failed_run_keeps_launch_identity(self):
        run_id = "ab5d0ad3-9fcb-4b96-811b-6d4e86bc7b22"
        with open(self.lock, "w") as f:
            json.dump({"pid": 4242, "run": "other"}, f)
            f.flush()
            fcntl.flock(f, fcntl.LOCK_EX)
            p, res = self.run_loop([{"report": report()}], rounds=1, run_id=run_id)
        self.assertEqual(res["status"], "failed")
        self.assertIn("locked by run other", res["reason"])
        self.assertEqual(res["run_id"], run_id)
        self.assertEqual(res["process"]["pid"], p.pid)
        self.assertRegex(res["process"]["start_ticks"], r"^\d+$")
        with open(f"{self.tmp}/run/state.json") as f:
            self.assertEqual(json.load(f)["process"], res["process"])

    def test_cli_rejects_invalid_or_missing_uuid_before_claim(self):
        for i, args in enumerate((["--run-id", "invalid"], ["--run-id"],
                                  ["--run-id", "ab5d0ad39fcb4b96811b6d4e86bc7b22"],
                                  ["--run-id", "ab5d0ad3-9fcb-4b96-811b-6d4e86bc7b22", "--run-id", "invalid"])):
            directory = f"{self.tmp}/invalid-{i}"
            p = subprocess.run([sys.executable, SCRIPT, "run", self.brief(rounds=1),
                                "--run-dir", directory, *args],
                               env={**os.environ, **self.env}, capture_output=True, text=True, timeout=10)
            self.assertEqual(p.returncode, 2)
            self.assertIn("UUID", p.stderr)
            self.assertFalse(os.path.exists(directory))

    def test_runs_until_round_budget(self):
        p, res = self.run_loop([{"commit": True, "report": report()}] * 3)
        self.assertEqual(p.returncode, 0, p.stderr_text)
        self.assertEqual((res["status"], len(res["rounds"])), ("done", 3))
        self.assertEqual(res["cost"], 4.5)
        self.assertEqual(res["reason"], "round budget of 3 used up")
        self.assertEqual(self.tags(), ["auto-demo-r1", "auto-demo-r2", "auto-demo-r3", "pre-auto-demo-r1"])
        bodies = [c[c.index("--body") + 1] for c in self.comments()]
        self.assertEqual(len(bodies), 3)
        self.assertTrue(bodies[0].startswith("## 第 1 轮"))
        self.assertIn("tag `auto-demo-r1`", bodies[0])
        self.assertNotIn("记账问题", bodies[0])
        self.assertIn("停止：round budget", bodies[2])
        # Every round starts from the base, so the PRs are siblings, not a stack.
        with open(self.env["FAKE_PROMPTS"]) as f:
            prompts = [json.loads(line) for line in f]
        self.assertIn("cut from origin/main", prompts[2])
        with open(self.env["FAKE_ARGV"]) as f:
            self.assertIn("-p --output-format json --verbose --dangerously-skip-permissions "
                          "--disallowedTools=AskUserQuestion", f.readline())
        self.assertIn("round 1: did it", prompts[1])
        self.assert_lock_free()

    def test_stops_when_claude_says_so(self):
        _, res = self.run_loop([{"commit": True, "report": report(stop="acceptance met")}])
        self.assertEqual(len(res["rounds"]), 1)
        self.assertEqual(res["reason"], "claude: acceptance met")

    def test_stops_for_human_decision(self):
        _, res = self.run_loop([{"report": report(needs_human=["pick a name"])}])
        self.assertEqual(res["needs_human"], ["pick a name"])
        self.assertNotIn("tag", res["rounds"][0])

    def test_two_failures_in_a_row_stop(self):
        _, res = self.run_loop([{"raw": "no report"}, {"error": "overloaded"}], rounds=5)
        self.assertEqual(len(res["rounds"]), 2)
        self.assertIn("2 rounds in a row failed", res["reason"])
        self.assertIn("本轮失败", self.comments()[0][-1])

    def test_cost_budget(self):
        _, res = self.run_loop([{"report": report()}] * 3, rounds=5, usd=2)
        self.assertEqual(len(res["rounds"]), 2)
        self.assertIn("cost budget", res["reason"])
        with open(self.env["FAKE_ARGV"]) as f:
            self.assertEqual([line.split("--max-budget-usd ")[1].strip() for line in f],
                             ["2.00", "0.50"])

    def test_result_keeps_issue_budget_planned_rounds_and_complete_cost(self):
        _, res = self.run_loop([{"report": report()}] * 2, rounds=2, usd=5)
        self.assertEqual(res["issue"], "o/r#3")
        self.assertEqual(res["budget"], {"rounds": 2, "usd": 5, "ci_minutes": 10})
        self.assertEqual(res["planned_rounds"], [1, 2])
        self.assertEqual(res["cost"], 3.0)
        self.assertIs(res["cost_complete"], True)
        self.assertEqual([r["cost_complete"] for r in res["rounds"]], [True, True])
        self.assertFalse(any("lower bound" in x for x in res["needs_human"]))

    def test_unknown_cost_marks_the_total_a_lower_bound(self):
        _, res = self.run_loop([{"report": report()}, {"report": report(), "cost": "1.5"}], rounds=3)
        self.assertEqual(res["cost"], 1.5)
        self.assertIs(res["cost_complete"], False)
        self.assertEqual([r["cost_complete"] for r in res["rounds"]], [True, False])
        self.assertIn("cost $1.5 is a lower bound: rounds 2 spent an unknown amount", res["needs_human"])

    def test_a_round_cut_before_its_cost_is_counted_is_incomplete(self):
        p = self.start([{"sleep": 30, "report": report()}], rounds=1)
        end = time.monotonic() + 10
        while time.monotonic() < end and not os.path.exists(self.env["FAKE_ARGV"]):
            time.sleep(.05)
        time.sleep(.3)
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=30)
        res = self.result()
        self.assertEqual(res["status"], "interrupted")
        self.assertIs(res["cost_complete"], False)
        self.assertIs(res["rounds"][0]["cost_complete"], False)

    def test_a_live_model_round_is_persisted_as_cost_incomplete(self):
        p = self.start([{"sleep": 30, "report": report()}], rounds=1)
        try:
            end = time.monotonic() + 10
            while time.monotonic() < end and not os.path.exists(self.env["FAKE_ARGV"]):
                time.sleep(.05)
            self.assertTrue(os.path.exists(self.env["FAKE_ARGV"]), "fake Claude did not start")
            with open(f"{self.tmp}/run/state.json", encoding="utf-8") as f:
                state = json.load(f)
            self.assertIs(state["cost_complete"], False)
            self.assertIs(state["rounds"][0]["cost_complete"], False)
        finally:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
            p.communicate(timeout=30)

    def test_live_lock_refuses_without_touching_the_holder(self):
        with open(self.lock, "w") as f:
            json.dump({"pid": 4242, "run": "other"}, f)
            f.flush()
            fcntl.flock(f, fcntl.LOCK_EX)
            p, res = self.run_loop([{"report": report(stop="x")}])
            self.assertEqual(res["status"], "failed")
            self.assertIn("locked by run other (pid 4242)", res["reason"])
        with open(self.lock) as f:
            self.assertEqual(json.load(f)["run"], "other")

    def test_a_dead_or_half_written_lock_is_no_lock(self):
        for content in (json.dumps({"pid": 2 ** 22 + 12345, "run": "dead"}), ""):
            with open(self.lock, "w") as f:
                f.write(content)
            _, res = self.run_loop([{"report": report(stop="x")}], run_dir=f"run{len(content)}")
            self.assertEqual(res["status"], "done", res["reason"])
            self.assert_lock_free()

    def test_a_run_dir_is_never_reused(self):
        self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2)
        before = self.result()
        p, _ = self.run_loop([{"commit": True, "report": report()}], rounds=1)
        self.assertEqual(p.returncode, 2)
        self.assertIn("already holds a run", p.stderr_text)
        self.assertEqual(self.result(), before)

    def test_a_rerun_goes_on_numbering(self):
        self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2)
        _, res = self.run_loop([{"commit": True, "report": report(pr="https://github.com/o/r/pull/3")}] * 2,
                               run_dir="run2", rounds=2)
        self.assertEqual(res["status"], "done", res["reason"])
        self.assertEqual([r["n"] for r in res["rounds"]], [3, 4])
        self.assertEqual(self.tags(), [f"auto-demo-r{n}" for n in range(1, 5)]
                         + ["pre-auto-demo-r1", "pre-auto-demo-r3"])
        self.assertTrue(self.comments()[2][-1].startswith("## 第 3 轮"))

    def test_numbering_counts_origin_and_tags_but_not_lookalikes(self):
        git = lambda *a: subprocess.run(["git", "-C", f"{self.tmp}/repo", *a], check=True,
                                        capture_output=True)
        self.assertEqual(autodev.first_round(f"{self.tmp}/repo", "demo", deadline=None), 1)
        # Round 4's PR was merged elsewhere: its branch is gone, only origin's tag is left.
        git("tag", "auto-demo-r4")
        git("push", "-q", "origin", "auto-demo-r4")
        git("tag", "-d", "auto-demo-r4")
        for ref in ("auto/demo-x-r9", "auto/demo-r1-fix", "auto/demox-r7"):
            git("branch", ref)
            git("push", "-q", "origin", ref)
        self.assertEqual(autodev.first_round(f"{self.tmp}/repo", "demo", deadline=None), 5)

    def test_a_concurrent_run_cannot_write_into_a_live_run_dir(self):
        first = self.start([{"sleep": 3, "report": report(stop="x")}])
        time.sleep(0.5)
        second = self.start([], rounds=1)
        self.assertEqual(second.wait(timeout=10), 2)
        with open(f"{self.tmp}/run/state.json") as f:
            self.assertEqual(json.load(f)["status"], "running")
        first.communicate(timeout=30)
        self.assertEqual(self.result()["status"], "done")

    def test_time_budget_bounds_claude(self):
        started = time.time()
        _, res = self.run_loop([{"sleep": 20, "report": report()}], rounds=1, minutes=0.02)
        self.assertLess(time.time() - started, 8)
        self.assertIn("timed out after", res["rounds"][0]["error"])

    def test_claude_ignoring_sigterm_is_killed(self):
        started = time.time()
        _, res = self.run_loop([{"stubborn": True, "sleep": 30, "report": report()}],
                               rounds=1, minutes=0.02)
        self.assertLess(time.time() - started, 8)
        self.assertIn("timed out", res["rounds"][0]["error"])
        with open(self.env["FAKE_CHILD"]) as f:
            child = int(f.read())
        time.sleep(0.2)
        self.assertFalse(alive(child), "Claude's own children are killed too")

    def assert_killed(self):
        with open(self.env["FAKE_CHILD"]) as f:
            child = int(f.read())
        time.sleep(0.2)
        self.assertFalse(alive(child), "a child that outlived claude is killed too")

    def test_a_child_left_behind_by_claude_is_killed(self):
        # Claude exits on SIGTERM at once; its child ignores it and must still get the SIGKILL.
        _, res = self.run_loop([{"orphan": True, "sleep": 30, "report": report()}],
                               rounds=1, minutes=0.05)
        self.assertIn("timed out", res["rounds"][0]["error"])
        self.assert_killed()
        p = self.start([{"orphan": True, "sleep": 30, "report": report()}], run_dir="run2", rounds=1)
        time.sleep(1.5)
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=10)
        self.assertEqual(self.result("run2")["status"], "interrupted")
        self.assert_killed()

    def test_time_budget_bounds_gh_too(self):
        started = time.time()
        _, res = self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2, minutes=0.1,
                               env={"FAKE_GH_SLEEP": "20"})
        self.assertLess(time.time() - started, 10)
        self.assertEqual(res["status"], "failed")
        self.assertIn("time budget used up during gh pr", res["reason"])
        # The round that was cut short keeps its record, cost and tag.
        self.assertEqual(len(res["rounds"]), 1)
        self.assertEqual((res["cost"], res["rounds"][0]["tag"]), (1.5, "auto-demo-r1"))
        self.assertIn("round 1 was cut short", res["needs_human"][-1])

    def test_sigterm_ends_the_run_with_a_result(self):
        p = self.start([{"stubborn": True, "sleep": 30, "report": report()}], rounds=1)
        time.sleep(1.5)
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=10)
        res = self.result()
        self.assertEqual((res["status"], res["reason"]), ("interrupted", "signal SIGTERM"))
        self.assertEqual(uuid.UUID(res["run_id"]).version, 4)
        self.assertEqual(res["process"]["pid"], p.pid)
        self.assertRegex(res["process"]["start_ticks"], r"^\d+$")
        self.assert_lock_free()

    def test_a_malformed_report_is_a_failed_round(self):
        _, res = self.run_loop([{"report": report(needs_human=42)},
                                {"report": report(did=["x"])}], rounds=2)
        self.assertEqual(res["status"], "failed")
        self.assertEqual([r["error"] for r in res["rounds"]],
                         ["round report: 'needs_human' must be a list of strings",
                          "round report: 'did' must be a string or null"])

    def test_a_single_malformed_report_cannot_end_as_done(self):
        p, res = self.run_loop([{"raw": "still working"}], rounds=1)
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))
        self.assertEqual(res["rounds"][0]["error"], "reply had no JSON round report")

    def test_claude_exiting_nonzero_is_a_failed_round(self):
        _, res = self.run_loop([{"report": report(), "exit": 7}], rounds=1)
        self.assertIn("claude exited 7", res["rounds"][0]["error"])

    def test_an_unpushed_tag_stops_for_a_human(self):
        hook = f"{self.tmp}/origin.git/hooks/pre-receive"
        with open(hook, "w") as f:
            f.write("#!/bin/sh\necho no tags here >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        _, res = self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2)
        self.assertEqual((res["status"], res["rounds"], res["cost"]), ("failed", [], 0.0))
        self.assertIn("stage tag pre-auto-demo-r1 was not pushed", res["needs_human"][0])
        self.assertFalse(os.path.exists(self.env["FAKE_PROMPTS"]))
        self.assertEqual(self.tags(), [])

    def test_an_unpushed_round_tag_stops_for_a_human(self):
        hook = f"{self.tmp}/origin.git/hooks/pre-receive"
        with open(hook, "w") as f:
            f.write('#!/bin/sh\nwhile read old new ref; do\ncase "$ref" in refs/tags/auto-*) exit 1;; esac\ndone\n')
        os.chmod(hook, 0o755)
        _, res = self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2)
        self.assertEqual(len(res["rounds"]), 1)
        self.assertIn("tag auto-demo-r1 was not pushed", res["needs_human"][0])
        self.assertIn("记账问题：tag auto-demo-r1 was not pushed", self.comments()[0][-1])
        self.assertEqual(self.tags(), ["pre-auto-demo-r1"])

    def test_a_pr_that_is_not_this_rounds_stops_for_a_human(self):
        _, res = self.run_loop([{"commit": True, "pr_wrong": True,
                                 "report": report(pr="https://github.com/o/r/pull/999")}] * 2,
                               rounds=2)
        self.assertEqual(len(res["rounds"]), 1)
        self.assertIn("cannot read PR https://github.com/o/r/pull/999", res["needs_human"][0])

    def test_a_pr_of_another_repository_stops_for_a_human(self):
        _, res = self.run_loop([{"commit": True,
                                 "report": report(pr="https://github.com/wrong/repo/pull/999")}] * 2,
                               rounds=2)
        self.assertEqual(len(res["rounds"]), 1)
        self.assertIn("is not a pull request of o/r", res["needs_human"][0])
        for pr in ('{"url": "https://github.com/o/r/pull/1", "isCrossRepository": true}', "[]"):
            _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1,
                                   run_dir=f"run{len(pr)}", env={"FAKE_GH_PR": pr})
            self.assertIn("is not this round's" if len(pr) > 2 else "no JSON object",
                          res["needs_human"][0])

    def test_malformed_claude_output_is_a_failed_round_on_record(self):
        steps = [{"result": 42}, {"result": {"did": "x"}}, {"report": report(needs_human=False)},
                 {"report": report(needs_human={})}]
        _, res = self.run_loop(steps, rounds=4)
        self.assertEqual(len(res["rounds"]), 2)  # two failures in a row stop the run
        self.assertEqual([r["error"] for r in res["rounds"]],
                         ["claude's result is a int, not text", "claude's result is a dict, not text"])
        self.assertEqual(res["cost"], 3.0)
        _, res = self.run_loop(steps[2:], rounds=2, run_dir="run2")
        self.assertEqual([r["error"] for r in res["rounds"]],
                         ["round report: 'needs_human' must be a list of strings"] * 2)

    def test_an_unusable_cost_stops_for_a_human(self):
        for i, cost in enumerate(("1.5", -1, True, {"a": 1}, float("nan"))):
            _, res = self.run_loop([{"report": report(), "cost": cost}] * 2, rounds=2,
                                   run_dir=f"cost{i}")
            self.assertEqual(len(res["rounds"]), 1, cost)
            self.assertIn("total_cost_usd", res["rounds"][0]["error"])
            self.assertIn("unusable cost", res["needs_human"][0])
            self.assertEqual(res["cost"], 0)

    def git(self, *args):
        return subprocess.run(["git", "-C", f"{self.tmp}/repo", *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_scope_violation_stops_for_a_human(self):
        _, res = self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2,
                               scope={"allow": ["src/**"]})
        self.assertEqual(len(res["rounds"]), 1)
        self.assertEqual(res["rounds"][0]["out_of_scope"], ["change.txt"])
        self.assertIn("outside the brief's scope", res["needs_human"][0])
        self.assertIn("越界改动：change.txt", self.comments()[0][-1])
        with open(self.env["FAKE_PROMPTS"]) as f:
            self.assertIn("Only change paths matching: src/**", f.readline())

    def test_scope_violation_with_learnings_does_not_publish_or_start_a_closing_round(self):
        steps = [{"commit": True, "report": report(learnings=["retain this lesson"])},
                 {"files": {"learnings.md": "1. retain this lesson\n"}, "report": report(pr=None)}]
        p, res = self.run_loop(steps, rounds=1, scope={"allow": ["src/**"]})
        self.assertEqual(len(res["rounds"]), 1, "must not start a closing round after a scope blocker")
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))
        self.assertEqual(res["learnings"], [[1, "retain this lesson"]])
        self.assertEqual(res["rounds"][0]["out_of_scope"], ["change.txt"])
        self.assertNotIn("tag", res["rounds"][0])
        self.assertEqual(self.tags(), ["pre-auto-demo-r1"])
        with open(self.env["FAKE_PROMPTS"]) as f:
            self.assertEqual(len(f.readlines()), 1, "must not launch another model after a scope blocker")

    def test_human_and_red_ci_blockers_also_skip_closing(self):
        red = {"out": [{"name": "unit", "state": "COMPLETED", "bucket": "fail"}]}
        for name, first, checks in (
                ("human", {"commit": True, "report": report(learnings=["lesson"], needs_human=["choose"])}, []),
                ("red", {"commit": True, "report": report(learnings=["lesson"])}, [red])):
            steps = [first, {"files": {"learnings.md": "1. lesson\n"}, "report": report(pr=None)}]
            _, res = self.run_loop(steps, rounds=1, run_dir=name, checks=checks)
            self.assertEqual(len(res["rounds"]), 1, name)
            self.assertEqual(res["status"], "failed", name)
            self.assertEqual(res["learnings"], [[res["rounds"][0]["n"], "lesson"]])
            self.assertTrue(any("lessons were not consolidated" in item for item in res["needs_human"]), name)

    def test_an_uncommitted_scope_violation_withholds_the_tag_of_a_clean_head(self):
        _, res = self.run_loop([{"files": {"src/ok.txt": "x\n"}, "leave": {"stray.txt": "x\n"},
                                 "report": report()}], rounds=1, scope={"allow": ["src/**"]})
        self.assertEqual((res["rounds"][0]["out_of_scope"], res["rounds"][0].get("tag")), (["stray.txt"], None))
        self.assertEqual(self.tags(), ["pre-auto-demo-r1"])

    def test_moving_a_protected_file_is_out_of_scope(self):
        with open(f"{self.tmp}/repo/secret.txt", "w") as f:
            f.write("s\n")
        self.git("add", ".")
        self.git("commit", "-qm", "secret")
        self.git("push", "-q", "origin", "main")
        _, res = self.run_loop([{"files": {"mv": ["secret.txt", "src/moved.txt"]}, "report": report()}],
                               rounds=1, scope={"allow": ["src/**"], "deny": ["secret.txt"]})
        self.assertEqual(res["rounds"][0]["out_of_scope"], ["secret.txt"])

    def test_scope_matches_paths_as_git_does(self):
        base = self.git("rev-parse", "HEAD")
        for path in ("mods/a/b.py", "README.md", "docs/README.md", "mods/x/y.lock",
                     "mods/secret/k", "mods/secret/deep/k", "src/中文.py", "src/a.py", "src/c.py"):
            os.makedirs(os.path.dirname(f"{self.tmp}/repo/{path}"), exist_ok=True)
            with open(f"{self.tmp}/repo/{path}", "w") as f:
                f.write("x\n")
        self.git("add", ".")
        self.git("commit", "-qm", "files")
        head = self.git("rev-parse", "HEAD")
        repo = f"{self.tmp}/repo"
        scope = {"allow": ["mods/**", "README.md", "src/**"],
                 "deny": ["**/*.lock", "mods/secret/*", "src/中文.py", "src/[ab].py"]}
        self.assertEqual(autodev.out_of_scope(repo, base, head, scope, deadline=None),
                         ["docs/README.md", "mods/secret/k", "mods/x/y.lock", "src/a.py", "src/中文.py"])
        self.assertEqual(autodev.out_of_scope(repo, base, head, {"allow": ["src/**"], "deny": []}, deadline=None),
                         ["README.md", "docs/README.md", "mods/a/b.py", "mods/secret/deep/k",
                          "mods/secret/k", "mods/x/y.lock"])
        self.assertEqual(autodev.out_of_scope(repo, base, head, {}, deadline=None), [])

    def test_ci_is_recorded_and_two_red_rounds_stop(self):
        red = {"out": [{"name": "unit", "state": "COMPLETED", "bucket": "fail"}, {"name": "lint", "state": "COMPLETED", "bucket": "pass"}]}
        pending = {"out": [{"name": "unit", "state": "COMPLETED", "bucket": "pending"}], "code": 8}
        _, res = self.run_loop([{"commit": True, "report": report()}] * 3, rounds=3,
                               checks=[pending, red, red])
        self.assertEqual(len(res["rounds"]), 2)
        self.assertEqual(res["reason"], "CI failed 2 rounds in a row")
        self.assertEqual(res["rounds"][0]["ci"], {"summary": "unit fail, lint pass", "failed": True, "has_pass": True})
        self.assertIn("- CI：unit fail, lint pass", self.comments()[0][-1])

    def test_a_single_red_check_cannot_end_as_done(self):
        red = {"out": [{"name": "unit", "state": "COMPLETED", "bucket": "fail"}]}
        p, res = self.run_loop([{"commit": True, "report": report()}], rounds=1, checks=[red])
        self.assertTrue(res["rounds"][0]["ci"]["failed"])
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))

    def test_passing_ci_on_unchanged_head_has_verifiable_evidence(self):
        green = {"out": [{"name": "unit", "state": "SUCCESS", "bucket": "pass"}]}
        _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1, checks=[green])
        self.assertEqual(res["rounds"][0]["ci"], {"summary": "unit pass", "failed": False,
                                                  "has_pass": True, "head_verified": True})
        self.assertTrue(autodev.acceptance_stages(res, None)["technically_verified"])

    def test_skipped_only_ci_is_not_evidence_of_passing_checks(self):
        skipped = {"out": [{"name": "unit", "state": "SKIPPED", "bucket": "skipping"}]}
        _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1, checks=[skipped])
        self.assertEqual(res["rounds"][0]["ci"].get("has_pass"), False)
        self.assertFalse(autodev.acceptance_stages(res, None)["technically_verified"])

    def test_pr_head_is_rechecked_after_ci(self):
        green = {"out": [{"name": "unit", "state": "SUCCESS", "bucket": "pass"}], "change_head": True}
        _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1, checks=[green])
        r = res["rounds"][0]
        self.assertTrue(any("headRefOid" in problem for problem in r["problems"]), r)
        self.assertFalse(autodev.acceptance_stages(res, None)["technically_verified"])

    def test_no_pr_or_no_checks(self):
        _, res = self.run_loop([{"commit": True, "report": report()},
                                {"commit": True, "report": report(pr=None, stop="done")}],
                               rounds=2, ci_minutes=0.03, env={"AUTODEV_POLL": "0.2"})
        self.assertEqual(res["rounds"][0]["ci"]["summary"], "no checks")
        self.assertEqual(res["rounds"][1]["ci"], {"summary": "未检查（无 PR）", "failed": None})
        self.assertIn("- CI：未检查（无 PR）", self.comments()[1][-1])

    def test_disabled_ci_says_so(self):
        self.run_loop([{"commit": True, "report": report()}], rounds=1, ci_minutes=0)
        self.assertIn("- CI：未检查（CI 等待已关闭）", self.comments()[0][-1])

    def test_a_leading_space_is_part_of_the_path(self):
        _, res = self.run_loop([{"files": {" secret": "x\n", "secret": "x\n"}, "report": report()}],
                               rounds=1, scope={"allow": ["secret"]})
        self.assertEqual(res["rounds"][0]["out_of_scope"], [" secret"])
        _, res = self.run_loop([{"files": {" secret": "x\n"}, "report": report()}],
                               rounds=1, run_dir="run2", scope={"deny": [" secret"]})
        self.assertEqual(res["rounds"][0]["out_of_scope"], [" secret"])

    def test_uncommitted_changes_are_audited_too(self):
        with open(f"{self.tmp}/repo/secret-dirty", "w") as f:
            f.write("s\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("push", "-q", "origin", "main")
        leave = {"secret-staged": "x\n", "secret-dirty": "x\n", "secret-untracked": "x\n",
                 "src/fine": "x\n"}
        scope = {"allow": ["src/**"], "deny": ["secret*"]}
        want = ["secret-dirty", "secret-staged", "secret-untracked"]
        for i, step in enumerate(({"files": {"src/ok": "x\n"}}, {})):
            os.makedirs(f"{self.tmp}/repo/src", exist_ok=True)
            _, res = self.run_loop([{**step, "leave": leave, "stage": ["secret-staged"],
                                     "report": report()}], rounds=1, run_dir=f"run{i}", scope=scope)
            self.assertEqual(res["rounds"][0]["out_of_scope"], want, step)
            self.assertIn("outside the brief's scope", res["needs_human"][0])

    def test_short_ci_waits_are_kept(self):
        hung = {"out": [{"name": "unit", "state": "COMPLETED", "bucket": "pass"}], "sleep": 30}
        started = time.time()
        _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1, ci_minutes=0.002,
                               checks=[hung])
        ci = res["rounds"][0]["ci"]
        self.assertLess(time.time() - started, 5)
        self.assertEqual(ci, {"summary": "time budget used up during gh pr checks", "failed": None})
        self.assertEqual(self.checks_requested(), ["https://github.com/o/r/pull/1"],
                         "one request, none after the wait")
        self.assertIn("CI of https://github.com/o/r/pull/1 is unknown", res["needs_human"][0])

    def test_unreadable_checks_stop_for_a_human(self):
        for i, out in enumerate(({"name": "unit"}, [None], [{"bucket": "pass"}],
                                 [{"name": "unit", "state": "COMPLETED", "bucket": "mystery"}],
                                 [{"name": "", "state": "COMPLETED", "bucket": "pass"}],
                                 [{"name": "unit", "bucket": "pass"}],
                                 [{"name": "unit", "state": False, "bucket": "pass"}])):
            _, res = self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2,
                                   run_dir=f"run{i}", checks=[{"out": out}])
            self.assertEqual((res["status"], len(res["rounds"])), ("failed", 1), out)
            self.assertIsNone(res["rounds"][0]["ci"]["failed"])
            self.assertIn("could not read checks", res["needs_human"][0])
            self.assertEqual(res["cost"], 1.5)
            self.assertIn("记账问题：CI of", self.comments()[-1][-1])

    def test_ci_wait_ends_with_the_time_budget(self):
        pending = {"out": [{"name": "unit", "state": "COMPLETED", "bucket": "pending"}], "code": 8}
        started = time.time()
        _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1, minutes=0.05,
                               checks=[pending] * 1000, env={"AUTODEV_POLL": "20"})
        self.assertLess(time.time() - started, 10)
        self.assertIn("still pending", res["rounds"][0]["ci"]["summary"])

    def test_a_hung_gh_cannot_outlast_the_ci_wait(self):
        hung = {"out": [{"name": "unit", "state": "COMPLETED", "bucket": "pass"}], "sleep": 30}
        started = time.time()
        _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1, ci_minutes=0.02,
                               checks=[hung])
        self.assertLess(time.time() - started, 10)
        self.assertEqual(res["rounds"][0]["ci"],
                         {"summary": "time budget used up during gh pr checks", "failed": None})

    def test_path_transport_preserves_carriage_returns_and_newlines(self):
        names = [" secret", "secret", "src/carriage\rreturn", "src/line\nbreak", "src/trailing "]
        _, res = self.run_loop([{"files": dict.fromkeys(names, "x\n"), "report": report()}],
                               rounds=1, scope={"allow": ["secret"]})
        self.assertEqual(res["rounds"][0]["out_of_scope"],
                         [" secret", "src/carriage\rreturn", "src/line\nbreak", "src/trailing "])

    def test_raw_filename_keeps_terminal_result_and_utf8_comment(self):
        raw = os.fsdecode(b"src/raw-\xff")
        names = [raw, "src/ascii", "src/中文", "src/cr\rname", "src/lf\nname"]
        p, res = self.run_loop([{"files": dict.fromkeys(names, "x\n"),
                                 "report": report(needs_human=["decision needed"])}],
                               rounds=1, scope={"allow": ["safe/**"]})
        self.assertEqual(p.returncode, 1, p.stderr_text)
        self.assertEqual((res["status"], res["cost"], res["reason"]),
                         ("failed", 1.5, "a human decision is needed"))
        r = res["rounds"][0]
        self.assertEqual(r["out_of_scope"], sorted(names))
        self.assertIn(b"src/raw-\xff", [os.fsencode(path) for path in r["out_of_scope"]])
        self.assertEqual((r["cost"], r.get("tag"), r["comment_error"]), (1.5, None, None))
        self.assertEqual(res["needs_human"], ["decision needed",
                         "round 1 changed files outside the brief's scope: " + ", ".join(sorted(names))
                         + "; its tag was withheld"])
        with open(f"{self.tmp}/run/state.json", encoding="utf-8") as f:
            self.assertEqual(json.load(f), res)
        with open(f"{self.tmp}/run/result.json", encoding="utf-8") as f:
            self.assertIn("src/中文", f.read())
        body = self.comments()[0][-1]
        self.assertIn(r"src/raw-\udcff", body)
        self.assertIn("src/中文", body)
        self.assertIn("src/cr\rname", body)
        self.assertIn("src/lf\nname", body)
        body.encode("utf-8")

    def test_surrogate_report_fields_remain_json_and_comment_safe(self):
        text = "中文 " + chr(0xd800) + " " + chr(0xdcff)
        _, res = self.run_loop([{"report": report(did=text, needs_human=[text])}], rounds=1)
        self.assertEqual(res["rounds"][0]["did"], text)
        self.assertIn(text, res["needs_human"])
        self.assertIsNone(res["rounds"][0]["comment_error"])
        self.assertIn(r"中文 \ud800 \udcff", self.comments()[0][-1])

    def test_raw_run_directory_keeps_claim_summary_and_status_json(self):
        directory = os.fsdecode(b"run-\xff")
        brief = self.brief(scope={"allow": [directory]}, rounds=1)
        raw_brief = os.path.join(self.tmp, os.fsdecode(b"brief-\xff.md"))
        os.rename(brief, raw_brief)
        with patch.object(self, "brief", return_value=raw_brief):
            p = self.start([{"report": report(stop="done")}], run_dir=directory, rounds=1,
                           env={"PYTHONIOENCODING": "utf-8:strict"})
        out, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(json.loads(out)["run_dir"], f"{self.tmp}/{directory}")
        result = self.result(directory)
        self.assertEqual(result["brief"], raw_brief)
        self.assertEqual(result["rounds"][0]["worktree"], f"{self.tmp}/{directory}/wt/r1")
        validated = subprocess.run([sys.executable, SCRIPT, "validate", raw_brief],
                                   capture_output=True, text=True, timeout=10,
                                   env={**os.environ, "PYTHONIOENCODING": "utf-8:strict"})
        self.assertEqual(validated.returncode, 0, validated.stderr)
        self.assertEqual(json.loads(validated.stdout)["scope"], {"allow": [directory]})
        status = subprocess.run([sys.executable, SCRIPT, "status", f"{self.tmp}/{directory}"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(status.returncode, 0, status.stderr)
        shown = json.loads(status.stdout)
        self.assertEqual(shown.pop("liveness"), {"state": "ended", "reason": "result.json says done"})
        self.assertEqual(shown, result)

    def test_ci_command_error_retains_cost_and_posts_unknown(self):
        _, res = self.run_loop([{"report": report()}], rounds=1,
                               checks=[{"out": [], "code": 2}])
        self.assertEqual(res["rounds"][0]["ci"], {"summary": "could not read checks: []", "failed": None})
        self.assertEqual(res["cost"], 1.5)
        self.assertIn("- CI：could not read checks: []", self.comments()[0][-1])

    def test_empty_check_output_is_unknown_not_no_checks(self):
        _, res = self.run_loop([{"report": report()}], rounds=1, checks=[{"raw": ""}])
        self.assertEqual(res["rounds"][0]["ci"], {"summary": "could not read checks: ", "failed": None})
        self.assertEqual(res["cost"], 1.5)
        self.assertIn("CI of", res["needs_human"][0])

    def test_failed_round_does_not_claim_ci_was_disabled(self):
        self.run_loop([{"raw": "no report"}], rounds=1)
        self.assertIn("- CI：未检查（无 PR）", self.comments()[0][-1])
        self.run_loop([{"pr_wrong": True, "report": report()}], rounds=1, run_dir="run2")
        self.assertIn("- CI：未检查（本轮失败或 PR 未核实）", self.comments()[-1][-1])

    def test_interrupted_ci_retains_round_cost_and_decisions(self):
        p = self.start([{"report": report(needs_human=["decision needed"], learnings=["Keep pending evidence."])}], rounds=1,
                       checks=[{"out": [], "sleep": 30}])
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if os.path.exists(self.env["GH_LOG"]):
                with open(self.env["GH_LOG"]) as f:
                    if '"checks"' in f.read():
                        break
            self.assertIsNone(p.poll())
            time.sleep(.02)
        else:
            self.fail("CI never started")
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=10)
        res = self.result()
        self.assertEqual((res["status"], res["cost"], len(res["rounds"])), ("interrupted", 1.5, 1))
        self.assertEqual(res["rounds"][0]["cost"], 1.5)
        self.assertEqual(res["rounds"][0]["ci"], {"summary": "等待检查结果", "failed": None})
        self.assertIn("decision needed", res["needs_human"])
        self.assertEqual(res["learnings"], [[1, "Keep pending evidence."]])

    def test_expired_ci_starts_no_request(self):
        with patch.object(autodev, "gh") as gh:
            result = autodev.ci_checks("https://github.com/o/r/pull/1", time.monotonic() - 1)
        self.assertEqual(result, {"summary": "the wait ended before checks could be read", "failed": None})
        gh.assert_not_called()

    def seed(self, files, symlinks=()):
        for path, content in files.items():
            with open(f"{self.tmp}/repo/{path}", "w") as f:
                f.write(content)
        for link, target in symlinks:
            os.symlink(target, f"{self.tmp}/repo/{link}")
        self.git("add", ".")
        self.git("commit", "-qm", "seed")
        self.git("push", "-q", "origin", "main")

    def test_the_comment_says_how_claude_thought(self):
        self.run_loop([{"commit": True, "report": report(thinking="- saw X\n- chose Y over Z")}], rounds=1)
        body = self.comments()[0][-1]
        self.assertTrue(body.startswith("## 第 1 轮\n**思考**\n- saw X\n- chose Y over Z\n\n- 做了什么"), body)

    def test_the_base_gets_a_stage_tag(self):
        base = self.git("rev-parse", "origin/main")
        _, res = self.run_loop([{"commit": True, "report": report()}], rounds=1)
        self.assertEqual(res["stage_tag"], "pre-auto-demo-r1")
        self.assertEqual(subprocess.run(["git", "-C", f"{self.tmp}/origin.git", "rev-parse",
                                         "pre-auto-demo-r1"], capture_output=True, text=True).stdout.strip(), base)

    def closing(self, files, **kw):
        lessons = [{"commit": True, "report": report(learnings=["git -z avoids quoting"])},
                   {"commit": True, "report": report(pr="https://github.com/o/r/pull/2", learnings=["flock beats pid files"])}]
        return self.run_loop(lessons + [{"files": files, "report": report(pr="https://github.com/o/r/pull/3")}],
                             rounds=2, **kw)

    def test_lessons_go_into_learnings_in_a_closing_round(self):
        self.seed({"AGENTS.md": "# rules\n"}, symlinks=[("CLAUDE.md", "AGENTS.md")])
        _, res = self.closing({"learnings.md": "1. git -z avoids quoting\n\n2. flock beats pid files\n",
                               "AGENTS.md": "经验见 [learnings.md](learnings.md)\n"})
        self.assertEqual(res["status"], "done", res["reason"])
        self.assertEqual([r["n"] for r in res["rounds"]], [1, 2, 3])
        closing = res["rounds"][2]
        self.assertTrue(closing["closing"])
        self.assertEqual((closing["problems"], res["needs_human"]), ([], []))
        self.assertEqual(res["learnings"], [[1, "git -z avoids quoting"], [2, "flock beats pid files"]])
        with open(self.env["FAKE_PROMPTS"]) as f:
            prompt = [json.loads(line) for line in f][2]
        self.assertIn("- round 1: git -z avoids quoting\n- round 2: flock beats pid files", prompt)
        self.assertIn("Link learnings.md once from each of AGENTS.md,", prompt)
        self.assertIn("The brief:\n\n# Brief\n\nhuman part", prompt)
        bodies = [c[-1] for c in self.comments()]
        self.assertIn("- 经验：git -z avoids quoting", bodies[0])
        self.assertTrue(bodies[2].startswith("## 第 3 轮（经验整理）"))
        self.assertIn("auto-demo-r3", self.tags())

    def test_a_guide_that_does_not_link_the_learnings_stops_for_a_human(self):
        self.seed({"AGENTS.md": "# rules\n", "CLAUDE.md": "# own rules\n"})
        _, res = self.closing({"learnings.md": "1. x\n", "AGENTS.md": "see learnings.md\n"})
        self.assertEqual(res["rounds"][2]["problems"], ["AGENTS.md does not link to learnings.md exactly once",
                                                         "CLAUDE.md does not link to learnings.md exactly once"])
        self.assertIn("CLAUDE.md does not link to learnings.md exactly once", res["needs_human"])

    def closing_prompt(self):
        with open(self.env["FAKE_PROMPTS"]) as f:
            return [json.loads(line) for line in f][2]

    def test_no_guide_is_expected_not_a_blocker(self):
        _, res = self.closing({"learnings.md": "1. git -z avoids quoting\n"})
        self.assertEqual((res["status"], res["rounds"][2]["problems"], res["needs_human"]), ("done", [], []))
        prompt = self.closing_prompt()
        self.assertIn("None of AGENTS.md, CLAUDE.md is to be linked", prompt)
        self.assertIn("leave it out of needs_human", prompt)
        self.assertIn("The brief below still binds you", prompt)

    def test_only_the_existing_guide_must_link(self):
        self.seed({"CLAUDE.md": "# rules\n"})
        _, res = self.closing({"learnings.md": "1. x\n"})
        self.assertEqual(res["rounds"][2]["problems"], ["CLAUDE.md does not link to learnings.md exactly once"])
        self.assertIn("Link learnings.md once from each of CLAUDE.md,", self.closing_prompt())

    def test_guides_the_brief_denies_are_neither_required_nor_writable(self):
        deny = {"deny": ["AGENTS.md", "CLAUDE.md"]}
        self.seed({"AGENTS.md": "# rules\n", "CLAUDE.md": "# own rules\n"})
        _, res = self.closing({"learnings.md": "1. x\n"}, scope=deny)
        self.assertEqual((res["rounds"][2]["problems"], res["needs_human"]), ([], []))
        prompt = self.closing_prompt()
        self.assertIn("Never change paths matching: AGENTS.md, CLAUDE.md.", prompt)
        self.assertIn("None of AGENTS.md, CLAUDE.md is to be linked", prompt)
        _, res = self.closing({"learnings.md": "1. x\n", "AGENTS.md": "经验见 [learnings.md](learnings.md)\n"},
                              scope=deny, run_dir="run2")
        self.assertEqual(res["rounds"][2]["out_of_scope"], ["AGENTS.md"])
        self.assertIn(f"round {res['rounds'][2]['n']} changed files outside the brief's scope: AGENTS.md; its tag was withheld",
                      res["needs_human"])

    def test_a_denied_learnings_target_is_audited_and_not_published(self):
        _, res = self.closing({"learnings.md": "1. a lesson\n"}, scope={"deny": ["learnings.md"]})
        closing = res["rounds"][2]
        self.assertEqual(closing["out_of_scope"], ["learnings.md"])
        self.assertTrue(any("learnings.md" in item for item in res["needs_human"]))
        self.assertNotIn("tag", closing)
        self.assertEqual(self.tags(), ["auto-demo-r1", "auto-demo-r2", "pre-auto-demo-r1"])
        self.assertEqual(res["status"], "failed")

    def test_deny_glob_binds_the_closing_learnings_target(self):
        target = "mods/autodev/notes.md"
        _, res = self.closing({target: "1. x\n"}, extra={"learnings": target}, scope={"deny": ["mods/**"]})
        closing = res["rounds"][2]
        self.assertEqual(closing["out_of_scope"], [target])
        self.assertNotIn("tag", closing)
        self.assertEqual(self.tags(), ["auto-demo-r1", "auto-demo-r2", "pre-auto-demo-r1"])
        self.assertEqual(res["status"], "failed")

    def test_closing_learnings_target_outside_allow_is_not_published(self):
        _, res = self.closing({"learnings.md": "1. x\n"}, scope={"allow": ["*.txt"]})
        closing = res["rounds"][2]
        self.assertEqual(closing["out_of_scope"], ["learnings.md"])
        self.assertNotIn("tag", closing)
        self.assertIn("round 3 changed files outside the brief's scope: learnings.md; its tag was withheld",
                      res["needs_human"])
        self.assertEqual(self.tags(), ["auto-demo-r1", "auto-demo-r2", "pre-auto-demo-r1"])
        self.assertEqual(res["status"], "failed")

    def test_uncommitted_denied_closing_target_withholds_the_tag(self):
        _, res = self.run_loop([
            {"commit": True, "report": report(learnings=["lesson"])},
            {"files": {"other.txt": "x\n"}, "leave": {"learnings.md": "1. lesson\n"},
             "report": report(pr="https://github.com/o/r/pull/2")}],
            rounds=1, scope={"deny": ["learnings.md"]})
        closing = res["rounds"][1]
        self.assertIn("learnings.md", closing["out_of_scope"])
        self.assertNotIn("tag", closing)
        self.assertEqual(self.tags(), ["auto-demo-r1", "pre-auto-demo-r1"])
        self.assertEqual(res["status"], "failed")

    def test_guides_outside_the_allowed_paths_are_not_required(self):
        self.seed({"AGENTS.md": "# rules\n"})
        _, res = self.closing({"learnings.md": "1. x\n"}, scope={"allow": ["*.txt", "learnings.md"]})
        self.assertEqual((res["rounds"][2]["problems"], res["needs_human"]), ([], []))

    def test_a_real_closing_blocker_still_reaches_a_human(self):
        lessons = [{"commit": True, "report": report(learnings=["git -z avoids quoting"])}]
        _, res = self.run_loop(lessons + [{"report": report(pr=None, needs_human=["push was rejected"])}], rounds=1)
        self.assertIn("push was rejected", res["needs_human"])
        self.assertIn("the closing round committed nothing, so learnings.md was not updated", res["needs_human"])

    def test_lessons_can_go_into_a_skill_where_no_guide_exists(self):
        _, res = self.closing({"skills/dev/SKILL.md": "---\nname: dev\ndescription: Use Git paths safely.\n---\n\n# Lessons\n\n1. Use NUL-delimited Git paths.\n"}, extra={"learnings": "skills/dev/SKILL.md"})
        closing = res["rounds"][2]
        self.assertEqual((closing["problems"], closing.get("out_of_scope")), ([], None))
        with open(self.env["FAKE_PROMPTS"]) as f:
            self.assertIn("Merge the lessons below into skills/dev/SKILL.md", [json.loads(l) for l in f][2])

    def test_the_closing_round_writes_the_target_and_nothing_else(self):
        _, res = self.closing({"skills/dev/SKILL.md": "1. x\n", "notes.txt": "x\n"})
        closing = res["rounds"][2]
        self.assertEqual(closing["problems"], ["the closing round did not change learnings.md",
                                                "learnings.md must be a committed regular file"])
        self.assertEqual(closing["out_of_scope"], ["notes.txt", "skills/dev/SKILL.md"])

    def test_stage_only_retry_preserves_its_recovery_point(self):
        hook = f"{self.tmp}/origin.git/hooks/post-receive"
        with open(hook, "w") as f:
            f.write(f'''#!/usr/bin/python3
import json, os, signal, sys
refs = sys.stdin.read()
marker = {self.tmp!r} + '/stage-interrupted'
if 'refs/tags/pre-auto-' in refs and not os.path.exists(marker):
    open(marker, 'w').close()
    state = json.load(open({self.tmp!r} + '/run/state.json'))
    os.kill(state['pid'], signal.SIGTERM)
''')
        os.chmod(hook, 0o755)
        _, first = self.run_loop([{"report": report(pr=None)}], rounds=1)
        old = self.git("rev-parse", "refs/tags/pre-auto-demo-r1")
        self.assertEqual((first["status"], first["rounds"]), ("interrupted", []))
        self.git("commit", "--allow-empty", "-qm", "advance base")
        self.git("push", "-q", "origin", "main")
        _, second = self.run_loop([{"report": report(pr=None)}], rounds=1, run_dir="retry")
        remote = subprocess.run(["git", "-C", f"{self.tmp}/origin.git", "rev-parse",
                                 "refs/tags/pre-auto-demo-r1"], capture_output=True, text=True, check=True)
        self.assertEqual(remote.stdout.strip(), old)
        self.assertEqual((second["stage_tag"], second["rounds"][0]["n"]), ("pre-auto-demo-r2", 2))

    def test_stage_tag_collision_refuses_to_move_remote(self):
        old = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", f"{old}:refs/tags/pre-auto-demo-r1")
        self.git("commit", "--allow-empty", "-qm", "advance")
        self.git("push", "-q", "origin", "main")
        state = {"needs_human": []}
        autodev.stage_tag(autodev.load_brief(self.brief(rounds=1)), 1, state, deadline=None)
        remote = subprocess.run(["git", "-C", f"{self.tmp}/origin.git", "rev-parse",
                                 "refs/tags/pre-auto-demo-r1"], capture_output=True, text=True, check=True)
        self.assertEqual(remote.stdout.strip(), old)
        self.assertIn("was not pushed", state["needs_human"][0])

    def test_closing_raw_paths_keep_terminal_audit_evidence(self):
        raw = os.fsdecode(b"outside-\xff")
        target = os.fsdecode(b"lessons-\xfe.md")
        p, res = self.run_loop([
            {"report": report(learnings=["Use NUL-delimited Git paths."])},
            {"files": {target: "1. Use NUL-delimited Git paths.\n", raw: "x\n"},
             "report": report(pr="https://github.com/o/r/pull/2")}],
            rounds=1, extra={"learnings": target})
        self.assertEqual((p.returncode, res["status"], res["cost"]), (1, "failed", 3.0))
        closing = res["rounds"][1]
        self.assertEqual((closing["closing"], closing["problems"], closing["out_of_scope"]),
                         (True, [], [raw]))
        self.assertEqual(os.fsencode(closing["out_of_scope"][0]), b"outside-\xff")
        self.assertEqual((closing.get("tag"), closing["comment_error"]), (None, None))
        self.assertEqual(closing["next"], "停止：经验整理需人工处理")
        self.assertIn(f"round 2 changed files besides {target}: {raw}; its tag was withheld", res["needs_human"])
        with open(f"{self.tmp}/run/state.json", encoding="utf-8") as f:
            self.assertEqual(json.load(f), res)
        body = self.comments()[-1][-1]
        self.assertIn(r"outside-\udcff", body)
        body.encode("utf-8")
        with open(self.env["FAKE_PROMPTS"]) as f:
            self.assertIn(r"lessons-\udcfe.md", json.loads(f.readlines()[-1]))

    def test_closing_error_is_not_success_and_cost_is_counted_once(self):
        p, res = self.run_loop([
            {"report": report(learnings=["Use NUL-delimited Git paths."])},
            {"files": {"learnings.md": "1. Use NUL-delimited Git paths.\n"},
             "exit": 7, "report": report()}], rounds=1)
        self.assertEqual((p.returncode, res["status"], res["cost"], len(res["rounds"])), (1, "failed", 3.0, 2))
        self.assertIn("claude exited 7", res["rounds"][1]["error"])
        self.assertEqual(res["rounds"][1]["next"], "停止：经验整理需人工处理")
        self.assertIn("closing round failed", res["needs_human"][0])
        self.assertNotIn("停止：经验已整理", self.comments()[-1][-1])

    def test_closing_uses_its_own_ci_and_rejects_red_or_unknown(self):
        for i, (checks, expected) in enumerate((
                ([{"name": "closing", "state": "FAILURE", "bucket": "fail"}], True),
                ({"not": "checks"}, None),
                ([{"name": "closing", "state": "SUCCESS", "bucket": "pass"}], False))):
            p, res = self.run_loop([
                {"report": report(learnings=["Use NUL-delimited Git paths."])},
                {"files": {"learnings.md": "1. Use NUL-delimited Git paths.\n"},
                 "report": report(pr="https://github.com/o/r/pull/2")}],
                rounds=1, run_dir=f"ci{i}", checks=[
                    {"out": [{"name": "unit", "state": "SUCCESS", "bucket": "pass"}]},
                    {"out": checks}])
            closing = res["rounds"][1]
            self.assertIs(closing["ci"]["failed"], expected)
            self.assertEqual((res["cost"], len(res["rounds"])), (3.0, 2))
            self.assertIn(f"- CI：{closing['ci']['summary']}", self.comments()[-1][-1])
            self.assertEqual((p.returncode, closing["next"]),
                             (0, "停止：经验已整理") if expected is False else (1, "停止：经验整理需人工处理"))
            with open(self.env["GH_LOG"]) as f:
                calls = [json.loads(line) for line in f]
            self.assertEqual([c[2] for c in calls if c[:2] == ["pr", "checks"]][-2:],
                             ["https://github.com/o/r/pull/1", "https://github.com/o/r/pull/2"])

    def test_symlink_learnings_are_rejected_before_any_model_launch(self):
        for kind in ("target", "ancestor"):
            with self.subTest(kind=kind):
                other = RunnerTest()
                other.setUp()
                external = f"{other.tmp}/outside"
                os.mkdir(external)
                with open(f"{external}/lesson", "w") as f:
                    f.write("outside before\n")
                target, link = (("learnings.md", ("learnings.md", f"{external}/lesson")) if kind == "target"
                                else ("escape/lesson", ("escape", external)))
                other.seed({}, symlinks=[link])
                _, res = other.run_loop([{"files": {target: "outside modified\n"}, "report": report()}],
                                        rounds=1, extra={"learnings": target})
                with open(f"{external}/lesson") as f:
                    self.assertEqual(f.read(), "outside before\n")
                self.assertIn("contains a symlink", res["needs_human"][0])
                self.assertEqual((res["cost"], os.path.exists(other.env["FAKE_PROMPTS"])), (0.0, False))

    def test_invalid_lesson_formats_are_rejected_from_commits(self):
        for i, content in enumerate(("not numbered and unrelated\n", "1. \n", "1. !!!\n",
                                     "2. Start at the wrong number.\n", "1. " + "x" * 151 + "\n",
                                     "1. " + "中" * 76 + "\n", "1. First.\n2. Second.\n")):
            _, res = self.run_loop([
                {"report": report(learnings=["Use NUL-delimited Git paths."])},
                {"files": {"learnings.md": content}, "report": report()}], rounds=1, run_dir=f"format{i}")
            self.assertEqual(res["status"], "failed", content)
            self.assertTrue(res["rounds"][1]["problems"][0].startswith("learnings.md:"), res)
            self.assertEqual(res["rounds"][1]["next"], "停止：经验整理需人工处理")

    def test_required_public_summary_and_lesson_types(self):
        for i, (key, value) in enumerate((("thinking", False), ("thinking", None), ("thinking", {}),
                                         ("learnings", False), ("learnings", {}),
                                         ("learnings", [False]), ("learnings", [{}]))):
            _, res = self.run_loop([{"report": report(**{key: value})}], rounds=1, run_dir=f"type{i}")
            expected = (f"round report: '{key}' must be a string" if key == "thinking" else
                        f"round report: '{key}' must be a list of strings")
            self.assertEqual((res["rounds"][0]["error"], res["cost"]), (expected, 1.5))

    def test_skill_frontmatter_is_checked_in_the_committed_target(self):
        bodies = ["1. Use Git paths safely.\n",
                  "---\nname: Dev\ndescription: Use Git paths safely.\n---\n\n1. Use Git paths safely.\n",
                  "---\nname: dev\ndescription: []\n---\n\n1. Use Git paths safely.\n",
                  "---\nname: dev\ndescription: [broken YAML\n---\n\n1. Use Git paths safely.\n",
                  "---\nname: dev\ndescription: broken:\n---\n\n1. Use Git paths safely.\n",
                  "---\nname: dev\ndescription:   [broken YAML\n---\n\n1. Use Git paths safely.\n",
                  "---\nname: dev\ndescription: Use Git paths safely.\n---\n\nnot numbered\n"]
        for i, body in enumerate(bodies):
            _, res = self.run_loop([
                {"report": report(learnings=["Use Git paths safely."])},
                {"files": {"skills/dev/SKILL.md": body}, "report": report()}],
                rounds=1, run_dir=f"skill{i}", extra={"learnings": "skills/dev/SKILL.md"})
            self.assertEqual(res["status"], "failed", body)
            self.assertTrue(res["rounds"][1]["problems"][0].startswith("skills/dev/SKILL.md:"), res)

    def test_only_one_real_inline_guide_link_satisfies_persistence(self):
        self.seed({"AGENTS.md": "# Rules\n"})
        for i, text in enumerate(("mention learnings.md\n", "`[lessons](learnings.md)`\n",
                                  "```md\n[lessons](learnings.md)\n```\n",
                                  "[one](learnings.md) [two](learnings.md)\n",
                                  "[lessons](https://example.test/learnings.md)\n",
                                  "\\[lessons](learnings.md)\n",
                                  "~~~md\n[lessons](learnings.md)\n~~~\n",
                                  "    [lessons](learnings.md)\n",
                                  "``[lessons](learnings.md)``\n",
                                  "[lessons](./learnings.md#lessons)\n")):
            _, res = self.run_loop([
                {"report": report(learnings=["Use Git paths safely."])},
                {"files": {"learnings.md": "1. Use Git paths safely.\n", "AGENTS.md": text},
                 "report": report()}], rounds=1, run_dir=f"link{i}")
            self.assertEqual(res["rounds"][1]["problems"], [] if i == 9 else
                             ["AGENTS.md does not link to learnings.md exactly once"])
            self.assertEqual(res["status"], "done" if i == 9 else "failed")

    def test_lesson_length_limit_accepts_the_documented_boundary(self):
        for i, content in enumerate(("x" * 150, "中" * 75)):
            _, res = self.run_loop([
                {"report": report(learnings=[content])},
                {"files": {"learnings.md": f"1. {content}\n"}, "report": report()}],
                rounds=1, run_dir=f"length{i}")
            self.assertEqual((res["status"], res["rounds"][1]["problems"]), ("done", []))

    def test_closing_pr_repository_is_verified_before_ci(self):
        _, res = self.run_loop([
            {"report": report(learnings=["Use Git paths safely."])},
            {"files": {"learnings.md": "1. Use Git paths safely.\n"},
             "report": report(pr="https://github.com/wrong/repo/pull/2")}], rounds=1,
            checks=[{"out": [{"name": "unit", "state": "SUCCESS", "bucket": "pass"}]}])
        self.assertEqual((res["status"], res["cost"]), ("failed", 3.0))
        self.assertIn("is not a pull request of o/r", res["rounds"][1]["problems"][0])
        self.assertEqual(res["rounds"][1]["ci"],
                         {"summary": "未检查（本轮失败或 PR 未核实）", "failed": None})
        with open(self.env["GH_LOG"]) as f:
            checks = [json.loads(line)[2] for line in f if '"checks"' in line]
        self.assertEqual(checks, ["https://github.com/o/r/pull/1"])

    def test_closing_ci_obeys_subsecond_window(self):
        started = time.monotonic()
        _, res = self.run_loop([
            {"report": report(pr=None, learnings=["Use Git paths safely."])},
            {"files": {"learnings.md": "1. Use Git paths safely.\n"},
             "report": report(pr="https://github.com/o/r/pull/2")}], rounds=1, ci_minutes=.002,
            checks=[{"out": [], "sleep": 30}])
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual((res["status"], res["cost"]), ("failed", 3.0))
        self.assertEqual(res["rounds"][1]["ci"],
                         {"summary": "time budget used up during gh pr checks", "failed": None})
        self.assertEqual(self.checks_requested(), ["https://github.com/o/r/pull/2"])

    def test_interrupted_closing_ci_keeps_bills_lessons_and_decisions(self):
        p = self.start([
            {"report": report(learnings=["Use Git paths safely."])},
            {"files": {"learnings.md": "1. Use Git paths safely.\n"},
             "report": report(pr="https://github.com/o/r/pull/2", needs_human=["Owner decision."])}],
            rounds=1, checks=[{"out": [{"name": "unit", "state": "SUCCESS", "bucket": "pass"}]},
                              {"out": [], "sleep": 30}])
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if os.path.exists(self.env["GH_LOG"]):
                with open(self.env["GH_LOG"]) as f:
                    calls = [json.loads(line) for line in f]
                if any(c[:3] == ["pr", "checks", "https://github.com/o/r/pull/2"] for c in calls):
                    break
            self.assertIsNone(p.poll())
            time.sleep(.02)
        else:
            self.fail("closing CI never started")
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=10)
        res = self.result()
        self.assertEqual((res["status"], res["cost"], len(res["rounds"])), ("interrupted", 3.0, 2))
        self.assertEqual(res["learnings"], [[1, "Use Git paths safely."]])
        self.assertIn("Owner decision.", res["needs_human"])
        self.assertEqual(res["rounds"][1]["ci"], {"summary": "等待检查结果", "failed": None})
        self.assertNotIn("停止：经验已整理", res["rounds"][1].get("next", ""))

    def test_no_lessons_no_closing_round(self):
        _, res = self.run_loop([{"commit": True, "report": report()}] * 2, rounds=2)
        self.assertEqual(len(res["rounds"]), 2)
        self.assertNotIn("closing", res["rounds"][-1])

    def test_a_failed_issue_comment_stops_for_a_human(self):
        _, res = self.run_loop([{"commit": True, "report": report()}] * 3, rounds=3,
                               env={"FAKE_GH_COMMENT_FAILS": "1"})
        self.assertEqual(len(res["rounds"]), 1)
        self.assertEqual(res["reason"], "the issue comment could not be posted")
        self.assertIn("HTTP 403", res["needs_human"][0])

    def test_missing_report_fields_are_failed_rounds_with_cost(self):
        for key in (*autodev.REPORT_TEXT, *autodev.REPORT_LISTS):
            missing = report()
            del missing[key]
            _, res = self.run_loop([{"report": missing}], rounds=1, run_dir=f"missing-{key}")
            self.assertEqual(res["rounds"][0]["error"], f"round report: missing '{key}'")
            self.assertEqual(res["cost"], 1.5)

    def test_missing_outer_fields_are_failed_rounds(self):
        for key in ("result", "is_error", "total_cost_usd"):
            _, res = self.run_loop([{"report": report(), "outer_drop": [key]}] * 2,
                                   rounds=2, run_dir=f"outer-{key}")
            self.assertIn("error", res["rounds"][0])
            if key == "total_cost_usd":
                self.assertEqual(len(res["rounds"]), 1)
                self.assertEqual(res["cost"], 0)
                self.assertIn("unusable cost", res["needs_human"][0])
            else:
                self.assertEqual(res["cost"], 3.0)
                self.assertEqual(len(res["rounds"]), 2)

    def test_timeout_and_signal_keep_an_emitted_bill(self):
        for how in ("timeout", "signal"):
            p = self.start([{"report": report(), "after_output": True}], run_dir=how,
                           rounds=1, **({"minutes": .05} if how == "timeout" else {}))
            if how == "signal":
                end = time.monotonic() + 5
                while not os.path.exists(self.env["FAKE_CHILD"]) and time.monotonic() < end:
                    time.sleep(.02)
                self.assertTrue(os.path.exists(self.env["FAKE_CHILD"]))
                p.send_signal(signal.SIGTERM)
            p.communicate(timeout=10)
            res = self.result(how)
            self.assertEqual(res["cost"], 1.5)
            self.assertEqual(res["rounds"][0]["cost"], 1.5)
            self.assertIn("error", res["rounds"][0])
            os.unlink(self.env["FAKE_CHILD"])

    def test_a_normal_parent_exit_still_kills_its_child(self):
        _, res = self.run_loop([{"orphan": True, "report": report(stop="done")}], rounds=1)
        self.assertEqual(res["rounds"][0]["did"], "did it")
        self.assertEqual(res["cost"], 1.5)
        self.assert_killed()

    def test_gh_numeric_false_is_not_a_boolean(self):
        pr = {"url": "https://github.com/o/r/pull/1", "isCrossRepository": 0,
              "headRefName": "auto/demo-r1", "baseRefName": "main", "headRefOid": "a" * 40}
        with patch.object(autodev, "gh", return_value=(0, json.dumps(pr), "")):
            self.assertIn("isCrossRepository is 0, expected False", autodev.check_pr(
                pr["url"], "o/r", "auto/demo-r1", "main", "a" * 40, deadline=None))
        self.assertIn("is not a pull request of o/r", autodev.check_pr(
            pr["url"] + "\n", "o/r", "auto/demo-r1", "main", "a" * 40, deadline=None))
        pr["isCrossRepository"] = False
        with patch.object(autodev, "gh", return_value=(0, json.dumps(pr), "")):
            self.assertIsNone(autodev.check_pr(
                pr["url"], "o/r", "auto/demo-r1", "main", "a" * 40, deadline=None))

    def test_brief_mode_goes_to_claude_and_askuserquestion_never_does(self):
        self.run_loop([{"report": report(stop="ok")}], extra={"permission_mode": "dontAsk"})
        with open(self.env["FAKE_ARGV"]) as f:
            argv = f.readline()
        self.assertIn("--permission-mode dontAsk --disallowedTools=AskUserQuestion", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_another_permission_mode_stops_the_run_instead_of_falling_back(self):
        _, res = self.run_loop([{"commit": True, "report": report(), "mode": "auto"}] * 2, rounds=2)
        self.assertEqual(len(res["rounds"]), 1)
        self.assertEqual(res["reason"], "a human decision is needed")
        self.assertIn("permission mode 'auto', not 'bypassPermissions'", res["needs_human"][0])
        self.assertEqual(res["cost"], 1.5)
        self.assertIn("记账问题：claude ran in permission mode 'auto'", self.comments()[0][-1])
        out = autodev.claude_output(stream({"result": "x", "total_cost_usd": 0, "is_error": False}),
                                    "", 0, "bypassPermissions")
        self.assertIn("not 'bypassPermissions'", out["problem"])
        asks = json.dumps([{"type": "system", "subtype": "init", "permissionMode": "auto",
                            "tools": ["AskUserQuestion"]},
                           {"type": "result", "result": "x", "total_cost_usd": 0, "is_error": False}])
        self.assertIn("AskUserQuestion", autodev.claude_output(asks, "", 0, "auto")["problem"])

    CURSOR = {"executor": "cursor"}

    def test_cursor_executor_runs_each_round_with_the_cursor_cli(self):
        p, res = self.run_loop([{"commit": True, "report": report(), "usage": {"inputTokens": 7, "outputTokens": 3}},
                                {"report": report(pr=None, stop="done")}], rounds=2,
                               extra={**self.CURSOR, "model": "gpt-5"})
        self.assertEqual(p.returncode, 0, p.stderr_text)
        self.assertEqual((res["status"], [r["did"] for r in res["rounds"]]), ("done", ["did it", "did it"]))
        self.assertEqual(res["executor"], {"name": "cursor", "version": "2026.10.01-test", "model": "gpt-5"})
        self.assertEqual(res["rounds"][0]["usage"], {"inputTokens": 7, "outputTokens": 3})
        self.assertEqual((res["cost"], res["cost_complete"], res["needs_human"]), (0.0, True, []))
        self.assertTrue(all(r["cost_reported"] is False for r in res["rounds"]))
        with open(self.env["FAKE_ARGV"]) as f:
            argv = f.read().splitlines()
        self.assertEqual(argv[:2], ["cursor --version", "cursor status"])
        wt = res["rounds"][0]["worktree"]
        self.assertEqual(argv[2], f"-p --output-format json --trust --force --workspace {wt} --model gpt-5")
        self.assertIn("执行器：cursor 2026.10.01-test，模型 gpt-5，用量 7 输入 / 3 输出 token", self.comments()[0][-1])

    def test_cursor_without_a_model_records_it_as_unconfirmed(self):
        p, res = self.run_loop([{"report": report(pr=None, stop="done")}], rounds=1, extra=self.CURSOR)
        self.assertEqual(p.returncode, 0, p.stderr_text)
        self.assertEqual(res["executor"]["model"], None)
        with open(self.env["FAKE_ARGV"]) as f:
            self.assertNotIn("--model", f.read())
        self.assertIn("模型 未确认（Cursor 默认）", self.comments()[0][-1])
        self.assertEqual(res["reason"], "cursor: done")

    def test_cursor_failure_is_a_failed_round_and_never_falls_back_to_claude(self):
        p, res = self.run_loop([{"error": "model unavailable"}, {"error": "model unavailable"}], rounds=2, extra=self.CURSOR)
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))
        self.assertIn("cursor-agent exited 0: model unavailable", res["rounds"][0]["error"])
        with open(self.env["FAKE_ARGV"]) as f:
            self.assertTrue(all("--dangerously-skip-permissions" not in line for line in f))

    def test_cursor_logged_out_refuses_to_start(self):
        p = self.start([{"report": report()}], extra=self.CURSOR, env={"FAKE_CURSOR_LOGGED_OUT": "1"}, rounds=1)
        err = p.communicate(timeout=60)[1]
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("cursor-agent is not logged in", err)
        self.assertFalse(os.path.exists(self.env["FAKE_PROMPTS"]))  # no model ran, neither Cursor nor Claude

    def test_cursor_refuses_what_the_runner_cannot_enforce_or_does_not_support(self):
        for name, extra, budget, visual, needle in (
                ("usd", self.CURSOR, {"rounds": 1, "usd": 5}, False, "budget.usd"),
                ("mode", {**self.CURSOR, "permission_mode": "acceptEdits"}, {"rounds": 1}, False, "permission_mode"),
                ("visual", self.CURSOR, {"rounds": 1}, True, "--visual"),
                ("native", {**self.CURSOR, "loop": "native"}, {"rounds": 1}, False, "'loop'"),
                ("claude-model", {"model": "opus"}, {"rounds": 1}, False, "'model'"),
                ("unknown", {"executor": "codex"}, {"rounds": 1}, False, "'executor'")):
            p = self.start([{"report": report()}], name, self.VISUAL if visual else None, None, None, extra,
                           None, visual, **budget)
            err = p.communicate(timeout=60)[1]
            self.assertNotEqual(p.returncode, 0, name)
            self.assertIn(needle, err, name)
        self.assertFalse(os.path.exists(self.env["FAKE_PROMPTS"]))

    VISUAL = {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:pA"}

    def test_visual_runs_interactive_claude_in_one_pane_beside_the_runner(self):
        p, res = self.run_loop([{"commit": True, "report": report(), "trust": True}, {"report": report(stop="ok")}],
                               rounds=2, visual=True, env=self.VISUAL)
        self.assertEqual(p.returncode, 0, p.stderr_text)
        self.assertEqual([r["did"] for r in res["rounds"]], ["did it", "did it"])
        self.assertEqual(res["cost"], 3.0)
        self.assertEqual(res["needs_human"], [])
        self.assertEqual(res["visual"], {"beside": "w1:pA", "pane": "w9:pV"})
        with open(self.env["HERDR_LOG"]) as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual([c[:2] for c in calls if c[1] != "read"],
                         [["pane", "split"], ["pane", "run"], ["pane", "send-keys"], ["pane", "run"]])
        self.assertEqual(calls[[c[1] for c in calls].index("send-keys")][2:], ["w9:pV", "down", "enter"])
        self.assertEqual(calls[0][2:6], ["--pane", "w1:pA", "--direction", "right"])
        with open(self.env["FAKE_ARGV"]) as f:
            argv = f.readline()
        self.assertNotIn("-p ", argv)
        self.assertTrue(argv.startswith("--dangerously-skip-permissions --disallowedTools=AskUserQuestion --settings "))
        with open(self.env["FAKE_CHILD"]) as f:
            self.assertFalse(alive(int(f.read())))  # the runner ended the waiting claude

    def test_visual_waits_for_background_tasks_before_the_final_report(self):
        p, res = self.run_loop([{"background": True, "report": report(pr=None, stop="done")}],
                               rounds=1, visual=True, env=self.VISUAL)
        self.assertEqual(p.returncode, 0, p.stderr_text)
        self.assertEqual(res["rounds"][0]["did"], "did it")
        self.assertTrue(os.path.exists(self.env["FAKE_CHILD"] + ".completed"))

    def test_visual_cannot_succeed_when_background_task_state_is_unknown(self):
        for name in ("missing_background", "invalid_background"):
            p, res = self.run_loop([{name: True, "report": report(pr=None)}],
                                   run_dir=name, rounds=1, visual=True, env=self.VISUAL)
            self.assertEqual((p.returncode, res["status"]), (1, "failed"), name)
            self.assertIn("background task state unavailable", res["rounds"][0]["error"], name)
            self.assertTrue(res["needs_human"], name)

    def test_visual_does_not_claim_success_with_a_scheduled_session_task(self):
        p, res = self.run_loop([{"scheduled": True, "report": report(pr=None, stop="done")}],
                               rounds=1, visual=True, env=self.VISUAL)
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))
        self.assertIn("scheduled", res["rounds"][0]["error"])
        self.assertTrue(res["needs_human"])

    NATIVE = {"loop": "native"}

    def test_native_loop_keeps_claude_running_until_claude_ends_its_own_loop(self):
        p, res = self.run_loop([{"loop": [{}, {}], "commit": True, "report": report(stop="done")}],
                               rounds=1, visual=True, env=self.VISUAL, extra=self.NATIVE)
        self.assertEqual(p.returncode, 0, p.stderr_text)
        self.assertEqual((res["status"], len(res["rounds"])), ("done", 1))
        self.assertEqual(res["rounds"][0]["loop"], {"iterations": 3, "session": "s1"})
        self.assertEqual(res["rounds"][0]["did"], "did it")
        for i in (1, 2):  # the runner did not end claude at an iteration's Stop
            self.assertTrue(os.path.exists(self.env["FAKE_CHILD"] + f".iteration{i}"))
        with open(self.env["FAKE_PROMPTS"]) as f:
            prompt = json.loads(f.readline())
        self.assertTrue(prompt.startswith("/loop You are round 1"))
        self.assertIn("ends its own loop", prompt)
        self.assertIn("3 次迭代", self.comments()[0][-1])

    def test_native_loop_closing_round_stays_one_shot(self):
        _, res = self.closing({"learnings.md": "1. git -z avoids quoting\n"}, visual=True, env=self.VISUAL, extra=self.NATIVE)
        self.assertEqual(res["status"], "done", res["reason"])
        self.assertEqual([r.get("loop", {}).get("iterations") for r in res["rounds"]], [1, 1, None])
        self.assertFalse(self.closing_prompt().startswith("/loop"))

    def test_native_loop_round_without_a_wakeup_is_one_iteration(self):
        p, res = self.run_loop([{"report": report(pr=None, stop="done")}],
                               rounds=1, visual=True, env=self.VISUAL, extra=self.NATIVE)
        self.assertEqual(p.returncode, 0, p.stderr_text)
        self.assertEqual(res["rounds"][0]["loop"], {"iterations": 1, "session": "s1"})

    def test_native_loop_fails_if_the_session_changes_between_iterations(self):
        for name, step in (("mid", {"loop": [{}, {"session": "s2"}]}), ("final", {"loop": [{}], "final_session": "s2"})):
            p, res = self.run_loop([{**step, "report": report(pr=None, stop="done")}], run_dir=name,
                                   rounds=1, visual=True, env=self.VISUAL, extra=self.NATIVE)
            self.assertEqual((p.returncode, res["status"]), (1, "failed"), name)
            self.assertIn("session changed", res["rounds"][0]["error"], name)

    def test_native_loop_still_refuses_scheduled_tasks_that_are_not_its_loop(self):
        p, res = self.run_loop([{"loop": [{"prompt": "check the deploy"}], "report": report(pr=None, stop="done")}],
                               rounds=1, visual=True, env=self.VISUAL, extra=self.NATIVE)
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))
        self.assertIn("scheduled", res["rounds"][0]["error"])

    def test_native_loop_reports_claude_exiting_between_iterations(self):
        p, res = self.run_loop([{"loop": [{"quit": True}], "report": report(pr=None, stop="done")}],
                               rounds=1, visual=True, env=self.VISUAL, extra=self.NATIVE)
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))
        self.assertIn("exited", res["rounds"][0]["error"])

    def test_native_loop_waiting_for_a_wakeup_is_bounded_by_the_time_budget(self):
        p, res = self.run_loop([{"loop": [{"wait": 60}], "report": report(pr=None, stop="done")}],
                               rounds=1, minutes=0.05, visual=True, env=self.VISUAL, extra=self.NATIVE)
        self.assertEqual(res["status"], "failed", p.stderr_text)
        self.assertIn("time", json.dumps(res).lower())
        self.assertNotIn("loop", res["rounds"][0])

    def test_native_loop_needs_the_visual_session_and_a_known_mode(self):
        p = subprocess.run([sys.executable, SCRIPT, "run", self.brief(extra=self.NATIVE), "--run-dir", f"{self.tmp}/nv"],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("--visual", p.stderr)
        p = subprocess.run([sys.executable, SCRIPT, "run", self.brief(extra={"loop": "forever"}), "--run-dir", f"{self.tmp}/bad"],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("'loop'", p.stderr)

    def test_visual_fails_closed_if_the_same_background_task_never_finishes(self):
        p, res = self.run_loop([{"background_stuck": True, "report": report(pr=None)}],
                               rounds=1, visual=True, env=self.VISUAL)
        self.assertEqual((p.returncode, res["status"]), (1, "failed"))
        self.assertIn("background tasks did not finish", res["rounds"][0]["error"])
        self.assertTrue(res["needs_human"])

    def test_visual_pane_is_on_record_while_its_first_round_runs(self):
        p = self.start([{"report": report(stop="ok"), "sleep": 2}], visual=True, env=self.VISUAL, rounds=1)
        for _ in range(100):
            if os.path.exists(f"{self.tmp}/run/visual/r1.pid"):
                break
            time.sleep(.05)
        with open(f"{self.tmp}/run/state.json") as f:
            self.assertEqual(json.load(f)["visual"]["pane"], "w9:pV")
        p.communicate(timeout=60)

    def test_visual_refuses_to_start_outside_herdr(self):
        p = self.start([], visual=True, env={"HERDR_ENV": "", "HERDR_PANE_ID": ""})
        _, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--visual needs herdr", err)
        self.assertFalse(os.path.exists(f"{self.tmp}/run/state.json"))

    def test_visual_failures_are_failed_rounds_on_record(self):
        for name, step, env, why in (
                ("quit", {"quit": True}, {}, "exited in pane w9:pV before finishing"),
                ("mute", {"mute": True, "sleep": 30}, {"AUTODEV_VISUAL_START": "0.5"}, "did not start"),
                ("mode", {"report": report(), "mode": "auto"}, {}, "permission mode 'auto'")):
            _, res = self.run_loop([step], rounds=1, run_dir=name, visual=True, env={**self.VISUAL, **env})
            self.assertIn(why, res["rounds"][0]["error"], name)
            self.assertTrue(res["needs_human"], name)
            with open(self.env["FAKE_CHILD"]) as f:
                self.assertFalse(alive(int(f.read())), name)

    def test_visual_stops_claude_at_the_usd_budget(self):
        _, res = self.run_loop([{"report": report(), "cost": 5, "sleep": 30}], visual=True,
                               env=self.VISUAL, rounds=1, usd=3)
        self.assertIn("remaining usd budget ($3.00)", res["rounds"][0]["error"])
        self.assertEqual(res["cost"], 5)


class AcceptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = self.tmp.name
        self.shot = os.path.join(self.run_dir, "shot.png")
        with open(self.shot, "w") as f:
            f.write("png")

    PR = "https://github.com/o/r/pull/1"
    GREEN = {"n": 1, "pr": PR, "problems": [], "needs_human": [], "ended": "t",
             "ci": {"summary": "unit pass", "failed": False, "has_pass": True, "head_verified": True}}

    def result(self, **extra):
        autodev.write_json(os.path.join(self.run_dir, "result.json"),
                           {"run_id": "r", "status": "done", "needs_human": [], "rounds": [self.GREEN], **extra})

    def cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, "accept", self.run_dir, *args],
                              capture_output=True, text=True)

    def verdicts(self):
        return autodev.read_json(os.path.join(self.run_dir, "acceptance.json"))["verdicts"]

    def test_explicit_pass_keeps_words_version_scope_and_evidence(self):
        self.result()
        p = self.cli("--verdict", "pass", "--said", "看过了，面板显示正确，通过", "--version", "abc123",
                     "--scope", "status pane", "--evidence", self.shot)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), {"loop_ended": True, "technically_verified": True,
                                                "technical_gaps": [], "human": "passed", "human_passed": True,
                                                "recording": "pending", "recording_passed": False,
                                                "accepted": True, "accepted_by": "human"})
        [v] = self.verdicts()
        self.assertEqual((v["said"], v["version"], v["scope"], v["evidence"]),
                         ("看过了，面板显示正确，通过", "abc123", "status pane", [self.shot]))

    def test_stages_stay_apart_before_and_after_a_human_verdict(self):
        self.result(needs_human=["CI unknown"])
        self.assertEqual(autodev.acceptance_stages(autodev.read_json(os.path.join(self.run_dir, "result.json")), None),
                         {"loop_ended": True, "technically_verified": False,
                          "technical_gaps": ["1 open question(s) for a human"], "human": "pending",
                          "human_passed": False, "recording": "pending", "recording_passed": False,
                          "accepted": False, "accepted_by": None})
        stages = autodev.accept(self.run_dir, "defer", "明天再看", "abc", "all", [])
        self.assertEqual((stages["human"], stages["human_passed"]), ("deferred", False))

    # Screenshot/video acceptance stands in for a human's, kept apart from it.
    def evidence(self, name, body="x"):
        path = os.path.join(self.run_dir, name)
        with open(path, "w") as f:
            f.write(body)
        return path

    def test_recording_pass_needs_a_capture_and_a_scene_list(self):
        self.result()
        cast, scenes = self.evidence("demo.cast", '{"version": 2}'), self.evidence("scenes.md", "1. status pane -> acceptance 1")
        p = self.cli("--source", "recording", "--verdict", "pass", "--said", "pi replayed the status pane; it matches acceptance 1",
                     "--version", "abc123", "--scope", "status pane", "--evidence", cast, "--evidence", scenes)
        self.assertEqual(p.returncode, 0, p.stderr)
        stages = json.loads(p.stdout)
        self.assertEqual({k: stages[k] for k in ("human", "human_passed", "recording", "recording_passed", "accepted", "accepted_by")},
                         {"human": "pending", "human_passed": False, "recording": "passed", "recording_passed": True,
                          "accepted": True, "accepted_by": "recording"})
        [v] = self.verdicts()
        self.assertEqual((v["source"], v["evidence"]), ("recording", [cast, scenes]))
        screen = self.evidence("pane.ansi", "\x1b[1mstatus\x1b[0m")
        stages = autodev.accept(self.run_dir, "pass", "matches", "abc123", "status pane", [screen, scenes], source="recording")
        self.assertTrue(stages["recording_passed"])

    def test_recording_pass_without_real_captures_is_refused(self):
        self.result()
        scenes, png, log = self.evidence("scenes.md"), self.evidence("a.png"), self.evidence("run.log")
        empty = self.evidence("empty.png", "")
        cases = {"scene list": [png], "screenshot or recording": [scenes, log], "empty": [empty, scenes],
                 "not found": [png, scenes, os.path.join(self.run_dir, "gone.mp4")]}
        for message, files in cases.items():
            p = self.cli("--source", "recording", "--verdict", "pass", "--said", "checked", "--version", "v",
                         "--scope", "s", *[x for f in files for x in ("--evidence", f)])
            self.assertEqual(p.returncode, 2, message)
            self.assertIn(message, p.stderr)
        p = self.cli("--source", "recording", "--verdict", "pass", "--said", "继续", "--version", "v",
                     "--scope", "s", "--evidence", png, "--evidence", scenes)
        self.assertEqual(p.returncode, 2)
        p = self.cli("--source", "robot", "--verdict", "pass", "--said", "ok", "--version", "v", "--scope", "s")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--source", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "acceptance.json")))

    def test_the_latest_verdict_decides_and_old_records_count_as_human(self):
        self.result()
        png, scenes = self.evidence("a.png"), self.evidence("scenes.json", "[]")
        autodev.accept(self.run_dir, "pass", "matches", "v1", "all", [png, scenes], source="recording")
        stages = autodev.accept(self.run_dir, "reject", "the footer is cut off", "v1", "all", [])
        self.assertEqual((stages["human"], stages["recording"], stages["accepted"], stages["accepted_by"]),
                         ("rejected", "passed", False, None))
        legacy = {"run_id": "r", "verdicts": [{"verdict": "passed", "said": "通过", "version": "v", "scope": "s",
                                               "evidence": [png], "at": "t"}]}
        stages = autodev.acceptance_stages(autodev.read_json(os.path.join(self.run_dir, "result.json")), legacy)
        self.assertEqual((stages["human"], stages["accepted_by"], stages["recording"]), ("passed", "human", "pending"))

    def test_done_alone_is_not_technically_verified(self):
        # The sample that used to report technically_verified: true.
        stages = autodev.acceptance_stages({"status": "done", "needs_human": [],
                                            "rounds": [{"error": "unit tests failed"}]}, None)
        self.assertIs(stages["technically_verified"], False)
        self.assertIn("round 1 failed: unit tests failed", stages["technical_gaps"])
        green = self.GREEN
        cases = {
            "no rounds": [],
            "failed round": [green, {**green, "n": 2, "error": "claude exited 1"}],
            "interrupted round": [{**green, "error": "signal SIGTERM"}],
            "round not ended": [{k: v for k, v in green.items() if k != "ended"}],
            "problems": [{**green, "problems": ["tag was not pushed"]}],
            "open question": [{**green, "needs_human": ["pick a name"]}],
            "out of scope": [{**green, "out_of_scope": ["settings.json"]}],
            "ci failed": [{**green, "ci": {"summary": "unit fail", "failed": True}}],
            "ci unknown": [{**green, "ci": {"summary": "could not read checks: ", "failed": None}}],
            "ci pending": [{**green, "ci": {"summary": "still pending when the wait ended: unit", "failed": None}}],
            "ci not checked": [{k: v for k, v in green.items() if k != "ci"}],
            "no checks": [{**green, "ci": {"summary": autodev.NO_CHECKS, "failed": False}}],
            "no PR": [{**green, "pr": None, "ci": {"summary": "未检查（无 PR）", "failed": None}}],
            "one green, one unknown": [green, {**green, "n": 2, "ci": {"summary": "x", "failed": None}}],
        }
        for case, rounds in cases.items():
            stages = autodev.acceptance_stages({"status": "done", "needs_human": [], "rounds": rounds}, None)
            self.assertIs(stages["technically_verified"], False, case)
            self.assertTrue(stages["technical_gaps"], case)
        for status in ("failed", "interrupted", "running"):
            stages = autodev.acceptance_stages({"status": status, "needs_human": [], "rounds": [green]}, None)
            self.assertIs(stages["technically_verified"], False, status)

    def test_malformed_human_decisions_are_not_verified(self):
        stages = autodev.acceptance_stages({"status": "done", "needs_human": True, "rounds": [self.GREEN]}, None)
        self.assertFalse(stages["technically_verified"])
        self.assertIn("invalid human-decision record", stages["technical_gaps"])

    def test_passing_ci_on_every_pr_is_technically_verified(self):
        green = self.GREEN
        for rounds in ([green], [green, {**green, "n": 2, "pr": None, "ci": {"summary": "未检查（无 PR）", "failed": None}}],
                       [green, {**green, "n": 2, "pr": self.PR[:-1] + "2"}]):
            stages = autodev.acceptance_stages({"status": "done", "needs_human": [], "rounds": rounds}, None)
            self.assertEqual((stages["technically_verified"], stages["technical_gaps"]), (True, []))
        # A human verdict neither grants nor takes away technical verification.
        self.result(rounds=[{**green, "ci": {"summary": autodev.NO_CHECKS, "failed": False}}])
        stages = autodev.accept(self.run_dir, "pass", "看过了，通过", "abc", "all", [self.shot])
        self.assertEqual((stages["technically_verified"], stages["human_passed"]), (False, True))

    def test_technical_verification_requires_actual_ci_evidence(self):
        good = {"n": 1, "pr": "https://github.com/o/r/pull/1", "ended": "t", "problems": []}
        for ci in (None, {}, {"failed": False}, {"failed": False, "summary": ""},
                   {"failed": False, "summary": "no checks"}, {"failed": True, "summary": "unit fail"},
                   {"failed": None, "summary": "pending"},
                   {"failed": False, "summary": "unit skipping", "has_pass": False, "head_verified": True},
                   {"failed": False, "summary": "unit pass", "has_pass": True}):
            self.result(rounds=[{**good, "ci": ci}])
            result = autodev.read_json(os.path.join(self.run_dir, "result.json"))
            self.assertFalse(autodev.acceptance_stages(result, None)["technically_verified"], ci)
        self.result(rounds=[{**good, "ci": {"failed": False, "summary": "unit pass", "has_pass": True,
                                            "head_verified": True}}])
        result = autodev.read_json(os.path.join(self.run_dir, "result.json"))
        self.assertTrue(autodev.acceptance_stages(result, None)["technically_verified"])

    def test_unreadable_acceptance_history_is_not_overwritten(self):
        self.result()
        path = os.path.join(self.run_dir, "acceptance.json")
        for original in ("{unfinished history", "{}", '{"run_id":"other","verdicts":[]}'):
            with open(path, "w", encoding="utf-8") as f:
                f.write(original)
            p = self.cli("--verdict", "reject", "--said", "需要修改", "--version", "v", "--scope", "s")
            self.assertNotEqual(p.returncode, 0, original)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), original)

    def test_concurrent_acceptance_writes_keep_both_verdicts(self):
        self.result()
        lock = os.path.join(self.run_dir, "acceptance.json.lock")
        children = []
        try:
            with open(lock, "a+") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                for said in ("first", "second"):
                    children.append(subprocess.Popen([sys.executable, SCRIPT, "accept", self.run_dir,
                        "--verdict", "reject", "--said", said, "--version", "v", "--scope", "s"],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                time.sleep(.3)
                self.assertTrue(all(p.poll() is None for p in children), "writers must wait for the lock")
            for p in children:
                _, err = p.communicate(timeout=10)
                self.assertEqual(p.returncode, 0, err)
            self.assertEqual(sorted(v["said"] for v in self.verdicts()), ["first", "second"])
        finally:
            for p in children:
                if p.poll() is None:
                    p.terminate()
                p.communicate(timeout=10)

    def test_navigation_words_and_missing_evidence_are_not_a_pass(self):
        self.result()
        for said in ("继续", "Continue.", " next ", "下一步！"):
            p = self.cli("--verdict", "pass", "--said", said, "--version", "v", "--scope", "s",
                         "--evidence", self.shot)
            self.assertEqual(p.returncode, 2, said)
            self.assertIn("does not pass", p.stderr)
        p = self.cli("--verdict", "pass", "--said", "通过", "--version", "v", "--scope", "s")
        self.assertEqual(p.returncode, 2)
        self.assertIn("--evidence", p.stderr)
        p = self.cli("--verdict", "pass", "--said", "通过", "--version", "v", "--scope", "s",
                     "--evidence", os.path.join(self.run_dir, "missing.png"))
        self.assertIn("evidence not found", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "acceptance.json")))

    def test_running_run_and_missing_fields_are_refused(self):
        p = self.cli("--verdict", "pass", "--said", "通过", "--version", "v", "--scope", "s",
                     "--evidence", self.shot)
        self.assertEqual(p.returncode, 2)
        self.assertIn("no ended run", p.stderr)
        self.result(status="running")
        self.assertIn("no ended run", self.cli("--verdict", "reject", "--said", "x", "--version", "v",
                                                "--scope", "s").stderr)
        self.result()
        for args, error in ((("--verdict", "maybe", "--said", "x", "--version", "v", "--scope", "s"), "--verdict"),
                            (("--verdict", "reject", "--said", " ", "--version", "v", "--scope", "s"), "--said"),
                            (("--verdict", "reject", "--said", "x", "--scope", "s"), "--version"),
                            (("--verdict", "reject", "--said", "x", "--said", "y"), "twice"),
                            (("--verdict",), "unexpected")):
            p = self.cli(*args)
            self.assertEqual(p.returncode, 2, args)
            self.assertIn(error, p.stderr)

    def test_reject_then_fix_then_pass_keeps_the_history(self):
        self.result()
        autodev.accept(self.run_dir, "reject", "颜色不对", "v1", "pane", [])
        stages = autodev.accept(self.run_dir, "pass", "修好了，通过", "v2", "pane", [self.shot])
        self.assertTrue(stages["human_passed"])
        self.assertEqual([(v["verdict"], v["version"]) for v in self.verdicts()],
                         [("rejected", "v1"), ("passed", "v2")])


class LivenessTest(unittest.TestCase):
    """`status` tells running, ended, stopped and unverifiable apart from the launch identity."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def write(self, name, data):
        with open(os.path.join(self.dir, name), "w") as f:
            json.dump(data, f)

    def state(self, process, status="running"):
        self.write("state.json", {"run_id": str(uuid.uuid4()), "status": status, "process": process})

    def status(self):
        p = subprocess.run([sys.executable, SCRIPT, "status", self.dir],
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["liveness"]["state"]

    def test_live_recorded_runner_is_running(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        ref = self.identity(child.pid)
        self.state(ref)
        self.assertEqual(self.status(), "running")
        self.write("result.json", {"status": "done", "process": ref})
        self.assertEqual(self.status(), "ended")

    def identity(self, pid):
        with open(f"/proc/{pid}/stat") as f:
            ticks = f.read().rsplit(")", 1)[1].split()[19]
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        return {"pid": pid, "boot_id": boot, "start_ticks": ticks}

    def test_dead_runner_without_result_is_stopped(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        ref = self.identity(child.pid)
        child.wait()
        self.state(ref)
        self.assertEqual(self.status(), "stopped")

    def test_result_written_as_runner_exits_is_ended(self):
        ref = {**autodev.process_identity(), "pid": 2147483647}
        self.state(ref)
        real = open

        def exits(path, *args, **kwargs):
            if str(path) == f"/proc/{ref['pid']}/stat":
                self.write("result.json", {"status": "done", "process": ref})
                raise FileNotFoundError(path)
            return real(path, *args, **kwargs)

        with patch("builtins.open", side_effect=exits):
            self.assertEqual(autodev.liveness(self.dir)["state"], "ended")

    def test_result_written_before_reused_pid_is_detected_is_ended(self):
        ref = autodev.process_identity()
        ref["start_ticks"] = str(int(ref["start_ticks"]) + 1)
        self.state(ref)
        real = open

        def reused(path, *args, **kwargs):
            if str(path) == f"/proc/{ref['pid']}/stat":
                self.write("result.json", {"status": "done", "process": ref})
            return real(path, *args, **kwargs)

        with patch("builtins.open", side_effect=reused):
            self.assertEqual(autodev.liveness(self.dir)["state"], "ended")

    def test_reused_pid_or_other_boot_is_stopped_not_running(self):
        me = autodev.process_identity()
        self.state({**me, "start_ticks": str(int(me["start_ticks"]) + 1)})
        self.assertEqual(self.status(), "stopped")
        self.state({**me, "boot_id": "another-boot"})
        self.assertEqual(self.status(), "stopped")

    def test_missing_or_bad_identity_is_unverifiable(self):
        for process in (None, {}, {"pid": True, "boot_id": "b", "start_ticks": "1"},
                        {"pid": 1, "boot_id": "", "start_ticks": "1"},
                        {"pid": 1, "boot_id": "b", "start_ticks": 1}):
            self.state(process)
            self.assertEqual(self.status(), "unverifiable", process)

    def test_unreadable_proc_is_unverifiable(self):
        self.state(autodev.process_identity())
        real = open

        def blocked(path, *a, **k):
            if str(path).startswith("/proc/"):
                raise PermissionError(13, "denied", path)
            return real(path, *a, **k)
        with patch("builtins.open", side_effect=blocked):
            self.assertEqual(autodev.liveness(self.dir)["state"], "unverifiable")

    def test_running_status_in_result_is_not_taken_as_ended(self):
        self.state({})
        self.write("result.json", {"status": "running"})
        self.assertEqual(autodev.liveness(self.dir)["state"], "unverifiable")


class RunOptionsTest(unittest.TestCase):
    def test_rejects_malformed_arguments_before_run(self):
        with patch.object(autodev, "run") as run:
            for args in ("", "--visual brief.md", "brief.md --visul", "brief.md --run-dir",
                         "brief.md --run-id --visual", "brief.md --run-dir --visual",
                         "brief.md extra", "brief.md --run-dir a --run-dir b",
                         "brief.md --visual --visual"):
                with self.subTest(args=args), self.assertRaises(autodev.BriefError):
                    autodev.main(["run", *args.split()])
            run.assert_not_called()

    def test_forwards_options_in_any_order_after_brief(self):
        run_id = str(uuid.uuid4())
        with patch.object(autodev, "run") as run:
            autodev.main(["run", "brief.md", "--visual", "--run-id", run_id, "--run-dir", "out"])
            run.assert_called_once_with("brief.md", "out", run_id=run_id, visual=True)


class CommandTest(unittest.TestCase):
    def test_process_identity_parses_field22_after_parenthesized_name(self):
        stat = "123 (runner ) with spaces) S " + " ".join(str(n) for n in range(4, 53))
        files = [mock_open(read_data=stat).return_value,
                 mock_open(read_data="boot-id\n").return_value]
        with patch("builtins.open", side_effect=files), patch.object(autodev.os, "getpid", return_value=123):
            self.assertEqual(autodev.process_identity(),
                             {"pid": 123, "boot_id": "boot-id", "start_ticks": "22"})

    def test_invalid_uuid_is_rejected_by_imported_run_before_reading_brief(self):
        for value in (False, 42, "bad", "", "{ab5d0ad3-9fcb-4b96-811b-6d4e86bc7b22}"):
            with self.assertRaisesRegex(autodev.BriefError, "UUID"):
                autodev.run("missing-brief", run_id=value)

    def test_expired_command_never_starts_and_deadlines_do_not_leak(self):
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "started")
            argv = [sys.executable, "-c", f"open({marker!r}, 'w').write('started')"]
            with self.assertRaises(autodev.OutOfTime):
                autodev.execute(argv, deadline=time.monotonic() - 1, cap=None)
            self.assertFalse(os.path.exists(marker))
            for deadline in (time.monotonic() + 5, None):
                p = autodev.execute(argv, deadline=deadline, cap=None)
                self.assertEqual(p.returncode, 0)
                with open(marker) as f:
                    self.assertEqual(f.read(), "started")
                os.unlink(marker)

    def test_subsecond_timeout_ignores_wall_clock_changes(self):
        started = time.monotonic()
        with patch.object(autodev.time, "time", side_effect=[1e12, -1e12]):
            with self.assertRaises(subprocess.TimeoutExpired):
                autodev.execute([sys.executable, "-c", "import time; time.sleep(30)"],
                                deadline=started + .2, cap=None)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_outer_validation_keeps_known_cost_and_refuses_unknown_cost(self):
        good = {"result": "reply", "total_cost_usd": .25, "is_error": False}
        for key, bad in (("result", None), ("result", False), ("is_error", 0),
                         ("is_error", {}), ("is_error", "false")):
            out = autodev.claude_output(stream({**good, key: bad}), "", 0, "auto")
            self.assertEqual(out["cost"], .25)
            self.assertIn("error", out)
        for key in ("result", "is_error", "total_cost_usd"):
            missing = dict(good)
            del missing[key]
            out = autodev.claude_output(stream(missing), "", 0, "auto")
            self.assertIn("error", out)
            if key == "total_cost_usd":
                self.assertIn("unusable cost", out["problem"])
            else:
                self.assertEqual(out["cost"], .25)
        self.assertEqual(autodev.claude_output(stream(good), "", 0, "auto")["text"], "reply")
        for value in (None, False, [], {}, -1, True, float("nan"), float("inf"), "0"):
            out = autodev.claude_output(stream({**good, "total_cost_usd": value}), "", 0, "auto")
            self.assertEqual(out["cost"], 0)
            self.assertIn("unusable cost", out["problem"])

    def test_timeout_preserves_an_emitted_cost_record(self):
        payload = stream({"result": "reply", "total_cost_usd": .75, "is_error": False})
        code = f"import time; print({payload!r}, flush=True); time.sleep(30)"
        with patch.dict(os.environ, {"AUTODEV_CLAUDE": f"{sys.executable} -c {__import__('shlex').quote(code)}"}):
            out = autodev.run_claude("prompt", os.getcwd(), deadline=time.monotonic() + .5,
                                    mode="auto", usd_left=None)
        self.assertEqual(out["cost"], .75)
        self.assertIn("timed out", out["error"])


class BriefTest(unittest.TestCase):
    def write(self, text):
        fd, path = tempfile.mkstemp(suffix=".md")
        with os.fdopen(fd, "w") as f:
            f.write(text)
        return path

    def test_rejects_missing_fields_and_bad_values(self):
        ok = {"name": "n", "issue": "o/r#1", "repo": "/", "base": "main", "goal": "g",
              "acceptance": [], "budget": {"rounds": 1}}
        cases = [({}, "'name'"), ({**ok, "name": "Bad Name"}, "lowercase"),
                 ({**ok, "issue": "3"}, "owner/repo#123"),
                 ({**ok, "acceptance": [1]}, "list of strings"),
                 ({**ok, "budget": {"rounds": 0}}, "budget.rounds"),
                 ({**ok, "budget": {"rounds": True}}, "budget.rounds"),
                 ({**ok, "budget": {"rounds": 1, "minutes": 0}}, "budget.minutes"),
                 ({**ok, "budget": {"rounds": 1, "minutes": -5}}, "budget.minutes"),
                 ({**ok, "budget": {"rounds": 1, "minutes": float("nan")}}, "budget.minutes"),
                 ({**ok, "budget": {"rounds": 1, "usd": "3"}}, "budget.usd"),
                 ({**ok, "permission_mode": "manual"}, "permission_mode"),
                 ({**ok, "permission_mode": "plan"}, "permission_mode"),
                 ({**ok, "scope": {"allow": "x"}}, "'scope'"),
                 ({**ok, "learnings": "/etc/x"}, "'learnings'"),
                 ({**ok, "learnings": "../x.md"}, "'learnings'"),
                 ({**ok, "learnings": "CLAUDE.md"}, "'learnings'"),
                 ({**ok, "budget": {"rounds": 1, "ci_minutes": -1}}, "ci_minutes"),
                 ({**ok, "budget": {"rounds": 1, "ci_minutes": False}}, "ci_minutes"),
                 ([ok], "JSON object")]
        for data, msg in cases:
            with self.assertRaisesRegex(autodev.BriefError, msg):
                autodev.load_brief(self.write("```json\n" + json.dumps(data) + "\n```"))
        with self.assertRaisesRegex(autodev.BriefError, "no ```json"):
            autodev.load_brief(self.write("just prose"))

    def test_report_is_the_last_json_block(self):
        expected = report(did="x")
        text = '```json\n{"a": 1}\n```\nthen\n```json\n' + json.dumps(expected) + "\n```"
        self.assertEqual(autodev.parse_report(text), (expected, None))
        self.assertEqual(autodev.parse_report("```json\n[1]\n```"),
                         (None, "round report is not a JSON object"))



class ExampleBriefTest(unittest.TestCase):
    EXAMPLE = os.path.join(HERE, "..", "brief.example.md")

    def test_example_validates_and_leads_with_goal_then_check_then_background(self):
        with open(self.EXAMPLE, encoding="utf-8") as f:
            text = f.read()
        # The example names a placeholder repo; point it at a real folder to validate the rest.
        with tempfile.TemporaryDirectory() as repo:
            brief = os.path.join(repo, "brief.md")
            with open(brief, "w", encoding="utf-8") as f:
                f.write(re.sub(r'"repo": "[^"]*"', json.dumps({"repo": repo})[1:-1], text, count=1))
            p = subprocess.run([sys.executable, "-I", SCRIPT, "validate", brief],
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        heads = [text.index(f"## {h}\n") for h in ("目标", "怎么算做对", "背景", "边界", "机器可读")]
        self.assertEqual(heads, sorted(heads))
        self.assertIn("Pass/Fail", text)


if __name__ == "__main__":
    unittest.main()
