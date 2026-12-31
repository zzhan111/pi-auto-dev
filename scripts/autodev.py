#!/usr/bin/env python3
"""Unattended Claude development loop driven by a brief.

  autodev.py validate <brief.md>     check the brief, print its machine section
  autodev.py run <brief.md> [--run-dir D] [--run-id UUID] [--visual]
  autodev.py retry <old-run-dir> [--run-dir D] [--run-id UUID] [--visual]
                                     run the old run's brief again, linked to it by
                                     "retry_of"; only a failed, interrupted or stopped run
  autodev.py status <run-dir>        print result.json or state.json, plus "liveness":
                                     running, ended, stopped (no result) or unverifiable
  autodev.py accept <run-dir> --verdict pass|reject|defer --said TEXT --version REF
                    --scope TEXT [--evidence PATH]... [--source human|recording]
                                     record an acceptance verdict: a human's, or one from
                                     screenshots/recordings of the product

The runner, not the model, owns the bookkeeping: it holds the per-repo lock,
creates one worktree and branch per round, runs `claude -p` there, tags the
round, checks the PR it reports, posts the issue comment and writes
result.json. Claude only changes code, opens the PR and ends its reply with a
JSON round report with a public decision summary and reusable lessons.

Claude runs with permission checks skipped (bypassPermissions) unless the brief
names another mode, and never has AskUserQuestion: what needs a human goes in
the report's needs_human. A round whose Claude reports another permission mode
than the one asked for stops the run instead of carrying on in it.

With --visual (inside herdr) each round runs interactive Claude in a pane to
the right of $HERDR_PANE_ID instead of `claude -p`: a Stop hook asks Claude to
finish background tasks before handing back the reply, and the status line
provides the cost. There is no --max-budget-usd there; the runner stops Claude
once the status line shows the usd budget spent. It answers Claude Code's
folder trust prompt for the round's worktree, which the runner itself checked out.

Before the first round the base gets a stage tag, pre-auto-<name>-r<first>,
to roll back to once the rounds' PRs are merged. After the last round, the
lessons the rounds reported go into the brief's learnings file in one closing
round of their own (one PR, so the rounds' sibling PRs do not all edit it).

`budget.minutes` bounds external work using one monotonic deadline. No command
starts after expiry. Cleanup grace is capped by the remaining budget. Kernel
scheduling and final local writes can exceed it; publication may be incomplete.

A run directory belongs to one run: `run` refuses one that already holds a
state.json, so a rerun never overwrites earlier evidence. Round numbers go on
from the highest round of the same name already in the repo.

Overrides for tests: AUTODEV_CLAUDE, AUTODEV_GH, AUTODEV_HERDR (command prefixes),
AUTODEV_HOME (where runs live, default ~/.cache/autodev), AUTODEV_KILL_GRACE
(seconds a command group gets before SIGKILL, capped by its deadline),
AUTODEV_POLL and AUTODEV_CI_REGISTER (seconds between CI polls, and to wait for
checks to appear), AUTODEV_VISUAL_START and AUTODEV_VISUAL_SETTLE (seconds
visual Claude gets to show its status line, and the status line to catch up
after the Stop hook).
"""
import datetime
import fcntl
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from urllib.parse import unquote, urlsplit

REQUIRED = {"name": str, "issue": str, "repo": str, "base": str, "goal": str,
            "acceptance": list, "budget": dict}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
ISSUE_RE = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
PR_RE = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/\d+$")
FAILS_TO_STOP = 2
CI_FAILS_TO_STOP = 2
# No human answers permission prompts, so the default skips them; the others stay for briefs
# that want the host's checks. "manual" and "plan" would wait for a human and are refused.
MODES = ("bypassPermissions", "auto", "acceptEdits", "dontAsk")
# The CLI each round runs. Cursor reports tokens but no usd cost, has no permission modes besides
# --force, and no visual mode here; the brief is refused where the runner could not enforce it.
EXECUTORS = ("claude", "cursor")
# "runner": the runner starts Claude once per round. "native": each round is Claude Code's own /loop,
# which only an interactive session runs, so it needs --visual.
LOOPS = ("runner", "native")
REPORT_TEXT = ("thinking", "did", "pr", "verify", "found", "next", "stop")
REPORT_LISTS = ("needs_human", "learnings")
GUIDES = ("AGENTS.md", "CLAUDE.md")
GIT_TIMEOUT = 300
GH_TIMEOUT = 60
# The part of budget.minutes Claude leaves for the round's own bookkeeping.
RESERVE_SHARE, RESERVE_MAX = 0.1, 120


class BriefError(ValueError):
    pass


class OutOfTime(RuntimeError):
    """budget.minutes ran out while a git or gh command was due."""


class Stop(BaseException):
    """A signal requested shutdown."""


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def json_blocks(text):
    return re.findall(r"```json[ \t]*\n(.*?)\n```", text, re.S)


def positive(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def time_left(limit, what, *, deadline):
    """Seconds `what` may take: `limit`, or less when budget.minutes ends sooner."""
    if deadline is None:
        return limit
    left = deadline - time.monotonic()
    if left <= 0:
        raise OutOfTime(f"time budget used up before {what}")
    return left if limit is None else min(limit, left)


def load_brief(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    blocks = json_blocks(text)
    if not blocks:
        raise BriefError("no ```json block (the machine-readable section)")
    try:
        brief = json.loads(blocks[0])
    except ValueError as e:
        raise BriefError(f"machine section is not JSON: {e}")
    if not isinstance(brief, dict):
        raise BriefError("machine section must be a JSON object")
    for key, kind in REQUIRED.items():
        if not isinstance(brief.get(key), kind):
            raise BriefError(f"'{key}' must be a {kind.__name__}")
    if not NAME_RE.match(brief["name"]):
        raise BriefError("'name' must be lowercase letters, digits and '-'")
    if not ISSUE_RE.match(brief["issue"]):
        raise BriefError("'issue' must look like owner/repo#123")
    # The GitHub repository the PRs go to; the issue's repository unless the brief says otherwise.
    brief.setdefault("github", brief["issue"].split("#")[0])
    if not isinstance(brief["github"], str) or not REPO_RE.match(brief["github"]):
        raise BriefError("'github' must look like owner/repo")
    if not all(isinstance(a, str) for a in brief["acceptance"]):
        raise BriefError("'acceptance' must be a list of strings")
    budget = brief["budget"]
    rounds = budget.get("rounds")
    if not isinstance(rounds, int) or isinstance(rounds, bool) or rounds < 1:
        raise BriefError("'budget.rounds' must be a positive integer")
    for key in ("minutes", "usd"):
        if key in budget and not positive(budget[key]):
            raise BriefError(f"'budget.{key}' must be a positive number")
    scope = brief.setdefault("scope", {})
    if not isinstance(scope, dict) or not all(
            isinstance(scope.get(k, []), list) and all(isinstance(g, str) and g for g in scope.get(k, []))
            for k in ("allow", "deny")):
        raise BriefError("'scope' must be {\"allow\": [globs], \"deny\": [globs]}")
    ci = budget.setdefault("ci_minutes", 10)
    if not valid_cost(ci):
        raise BriefError("'budget.ci_minutes' must be a positive number, or 0 to skip CI")
    target = brief.setdefault("learnings", "learnings.md")
    if (not isinstance(target, str) or not target or os.path.isabs(target)
            or any(part in ("", ".", "..") for part in target.split("/")) or target in GUIDES):
        raise BriefError("'learnings' must be a path inside the repo, e.g. learnings.md")
    brief.setdefault("permission_mode", "bypassPermissions")
    if brief["permission_mode"] not in MODES:
        raise BriefError(f"'permission_mode' must be one of {', '.join(MODES)}")
    executor = brief.setdefault("executor", "claude")
    if executor not in EXECUTORS:
        raise BriefError(f"'executor' must be one of {', '.join(EXECUTORS)}")
    if "model" in brief:
        if executor == "claude":
            raise BriefError("'model' is only for the cursor executor; claude uses Claude Code's configured model")
        if not isinstance(brief["model"], str) or not brief["model"].strip():
            raise BriefError("'model' must be a non-empty string")
    if brief.setdefault("loop", "runner") not in LOOPS:
        raise BriefError(f"'loop' must be one of {', '.join(LOOPS)}")
    if executor == "cursor":
        if "usd" in budget:
            raise BriefError("the cursor executor reports no usd cost, so 'budget.usd' cannot be enforced; "
                             "budget it by rounds and minutes")
        if brief["permission_mode"] != "bypassPermissions":
            raise BriefError("the cursor executor runs only with permission_mode bypassPermissions (cursor-agent --force)")
        if brief["loop"] != "runner":
            raise BriefError("'loop': 'native' requires interactive Claude and is not supported by the cursor executor")
    brief["repo"] = os.path.abspath(os.path.expanduser(brief["repo"]))
    if not os.path.isdir(brief["repo"]):
        raise BriefError(f"repo {brief['repo']} does not exist")
    brief["text"] = text
    return brief


def cmd(env_key, default):
    return shlex.split(os.environ.get(env_key, default))


def execute(argv, *, cwd=None, deadline, cap, text=True):
    limit = time_left(cap, argv[0], deadline=deadline)
    end = time.monotonic() + limit if limit is not None else None
    if deadline is not None:
        end = min(end, deadline)
    proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=text, start_new_session=True)
    stopped = None
    timed_out = False
    out = err = ""
    try:
        while True:
            left = None if end is None else end - time.monotonic()
            if left is not None and left <= 0:
                timed_out = True
                break
            try:
                out, err = proc.communicate(timeout=min(0.1, left) if left is not None else 0.1)
                break
            except subprocess.TimeoutExpired:
                if proc.poll() is not None:
                    break
    except Stop as e:
        stopped = e
    finally:
        terminate(proc, deadline=deadline)
        try:
            out, err = proc.communicate(timeout=0.2)
        except subprocess.TimeoutExpired as e:
            out, err = e.output or b"", e.stderr or b""
            if text:
                out, err = out.decode(errors="replace"), err.decode(errors="replace")
        proc.stdout.close()
        proc.stderr.close()
    if stopped is not None:
        stopped.output, stopped.stderr, stopped.returncode = out, err, proc.returncode
        raise stopped
    if timed_out:
        raise subprocess.TimeoutExpired(argv, limit, output=out, stderr=err)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def git(repo, *args, deadline, check=True, strip=True):
    what = f"git {' '.join(args)}"
    try:
        p = execute(["git", "-C", repo, *args], deadline=deadline, cap=GIT_TIMEOUT, text=strip)
    except subprocess.TimeoutExpired:
        if deadline is not None and time.monotonic() >= deadline:
            raise OutOfTime(f"time budget used up during {what}")
        raise RuntimeError(f"{what}: timed out after {GIT_TIMEOUT}s")
    if check and p.returncode:
        raise RuntimeError(f"{what}: {p.stderr.strip()}")
    if not check:
        return p
    return p.stdout.strip() if strip else os.fsdecode(p.stdout)


def gh(*args, deadline):
    what = f"gh {' '.join(args[:2])}"
    try:
        p = execute(cmd("AUTODEV_GH", "gh") + list(args), deadline=deadline, cap=GH_TIMEOUT)
    except subprocess.TimeoutExpired:
        if deadline is not None and time.monotonic() >= deadline:
            raise OutOfTime(f"time budget used up during {what}")
        return 124, "", f"gh timed out after {GH_TIMEOUT}s"
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def utf8_text(text):
    return text.encode("utf-8", errors="backslashreplace").decode("utf-8")


def write_json(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(utf8_text(json.dumps(data, ensure_ascii=False, indent=2)))
    os.replace(tmp, path)


class Lock:
    """One pipeline per repository: flock on a file in the git common dir.

    The kernel drops a flock when its holder dies, so there is no stale lock to
    detect. The file stays behind on release (unlinking a flock file races with
    a process that has just opened it); its content only names the holder.
    """

    def __init__(self, repo, run_id, *, deadline):
        common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir", deadline=deadline)
        self.path = os.path.join(common, "autodev.lock")
        self.run_id = run_id
        self.fd = None

    def __enter__(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                held = json.loads(os.read(fd, 4096) or b"{}")
            except ValueError:
                held = {}
            os.close(fd)
            raise BriefError(f"repo is locked by run {held.get('run', '?')} (pid {held.get('pid', '?')})")
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"pid": os.getpid(), "run": self.run_id}).encode())
        self.fd = fd
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def first_round(repo, name, *, deadline):
    branch = re.compile(rf"(?:^|/)auto/{re.escape(name)}-r(\d+)$")
    tag = re.compile(rf"(?:^|/)(?:pre-)?auto-{re.escape(name)}-r(\d+)$")
    local = git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/auto/", "refs/tags/", deadline=deadline).split()
    remote = [line.split()[-1] for line in
              git(repo, "ls-remote", "--heads", "--tags", "origin", deadline=deadline).splitlines() if line.strip()]
    rounds = [int(m.group(1)) for ref in local + remote
              for m in (branch.search(ref), tag.search(ref)) if m]
    return max(rounds, default=0) + 1


def changed(wt, base, head, globs=(), *, deadline):
    """Paths the commits touch, as git reports them with no quoting; only those matching `globs`
    if given. --no-renames makes a move a delete plus an add, so its source is a changed path too."""
    spec = ["--", *(f":(glob){g}" for g in globs)] if globs else []
    out = git(wt, "diff", "--name-only", "-z", "--no-renames", base, head, *spec, strip=False, deadline=deadline)
    return [p for p in out.split("\0") if p]


def uncommitted(wt, globs=(), *, deadline):
    """Staged, modified and untracked paths the round left in its worktree (not ignored ones)."""
    spec = ["--", *(f":(glob){g}" for g in globs)] if globs else []
    out = git(wt, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
              *spec, strip=False, deadline=deadline)
    return [e[3:] for e in out.split("\0") if e]  # each entry is "XY path"


def touched(wt, base, head, globs=(), *, deadline):
    return sorted(set(changed(wt, base, head, globs, deadline=deadline)) | set(uncommitted(wt, globs, deadline=deadline)))


def out_of_scope(wt, base, head, scope, *, deadline):
    """Changed paths the brief does not allow: outside every allow glob, or inside a deny glob.
    Committed or not: what is left in the worktree counts too. Git matches the globs (pathspec
    glob magic), so they mean what they mean to git."""
    paths = touched(wt, base, head, deadline=deadline)
    bad = set(touched(wt, base, head, scope["deny"], deadline=deadline)) if scope.get("deny") else set()
    if scope.get("allow"):
        bad |= set(paths) - set(touched(wt, base, head, scope["allow"], deadline=deadline))
    return [p for p in paths if p in bad]


CI_BUCKETS = ("pass", "fail", "pending", "skipping", "cancel")


def read_checks(out):
    """`gh pr checks --json` output as a list of checks, or None if it is not that."""
    try:
        checks = json.loads(out)
    except ValueError:
        return None
    if not isinstance(checks, list) or not all(
            isinstance(c, dict) and isinstance(c.get("name"), str) and bool(c["name"].strip())
            and isinstance(c.get("state"), str) and bool(c["state"].strip())
            and c.get("bucket") in CI_BUCKETS
            for c in checks):
        return None
    return checks


# A PR without checks is not failed, but it is no evidence that anything passed either.
NO_CHECKS = "no checks"


def ci_checks(pr, until):
    """Wait until `until` (a time.monotonic()) for the PR's checks to finish; what they say, as evidence.

    "failed" is True or False when the checks were read, None when they could not be: no
    request starts once `until` has passed, and none may run past it.
    """
    poll = float(os.environ.get("AUTODEV_POLL", "20"))
    # Checks take a moment to show up after the PR is opened.
    register = time.monotonic() + float(os.environ.get("AUTODEV_CI_REGISTER", "60"))
    pending = None
    while True:
        left = until - time.monotonic()
        if left <= 0:  # pending is None before the first read, [] after one that found no checks
            if pending == []:
                return {"summary": NO_CHECKS, "failed": False}
            names = ", ".join(c["name"] for c in pending or [])
            return {"summary": f"still pending when the wait ended: {names}" if pending
                    else "the wait ended before checks could be read", "failed": None}
        try:
            code, out, err = gh("pr", "checks", pr, "--json", "name,state,bucket",
                                deadline=until)
        except (OutOfTime, OSError) as e:
            return {"summary": str(e), "failed": None}
        if code == 124:
            return {"summary": err, "failed": None}
        no_checks = code == 1 and not out and err.startswith("no checks reported on ")
        checks = [] if no_checks else read_checks(out)
        if checks is None or (code not in (0, 8) and not no_checks):
            return {"summary": f"could not read checks: {(err or out)[-200:]}", "failed": None}
        pending = [c for c in checks if c.get("bucket") == "pending"]
        if checks and not pending:
            failed = [c["name"] for c in checks if c.get("bucket") in ("fail", "cancel")]
            summary = ", ".join(f"{c['name']} {c.get('bucket')}" for c in checks)
            return {"summary": summary, "failed": bool(failed),
                    "has_pass": any(c["bucket"] == "pass" for c in checks)}
        now_ = time.monotonic()
        if not checks and now_ >= min(register, until):
            return {"summary": NO_CHECKS, "failed": False}
        time.sleep(max(0.0, min(poll, until - now_)))


REPORT_SCHEMA = """End your reply with one ```json block, nothing after it:
{"thinking": "a concise public engineering decision summary, not private reasoning", "did": "one sentence", "pr": "PR URL or null", "verify": "commands and results", "found": "bugs, risks, open questions", "next": "plan for the next round", "stop": null or "reason to stop the loop", "needs_human": ["decisions only a human can make"], "learnings": ["a reusable lesson for whoever works here next, one sentence each"]}"""


def scope_limits(scope):
    return "".join([
        f"Only change paths matching: {', '.join(scope['allow'])}.\n" if scope.get("allow") else "",
        f"Never change paths matching: {', '.join(scope['deny'])}.\n" if scope.get("deny") else "",
    ])


def round_prompt(brief, n, last, rounds, branch, wt):
    done = "\n".join(f"- round {r['n']}: {r.get('did') or r.get('error')}" for r in rounds) or "- none yet"
    limits = scope_limits(brief["scope"])
    return f"""You are round {n} of an unattended development loop that stops at round {last} at the latest. No human is watching; never ask questions, decide and record the decision instead.

Your working directory is a fresh git worktree ({wt}) on branch {branch}, cut from origin/{brief['base']}. Work only here.

{limits}Do exactly one small, independently reviewable change that moves the brief forward:
1. Implement it with tests, run them, and commit on {branch}.
2. Push the branch and open a pull request from {branch} against {brief['base']} (never merge it). Its body must end with "Part of {brief['issue']}".
3. Do not tag, do not comment on the issue: the runner does both from your report.

Earlier rounds of this run (each is its own PR, all cut from {brief['base']}, possibly unmerged):
{done}

{REPORT_SCHEMA}
Set "stop" when the acceptance criteria are met, nothing worthwhile is left, or a human must decide first.
Put lessons in "learnings", not in a file: the runner writes them all in one closing round.

The brief:

{brief['text']}"""


NATIVE_LOOP = """

This round runs as Claude Code's own /loop, all iterations in this one session. Each iteration moves the same branch and pull request forward. While work is left, let the loop run again. When the change is done or a human must decide, schedule nothing further: that ends its own loop and the round, and only that final reply needs the JSON round report above."""


def parse_report(text):
    blocks = json_blocks(text)
    if not blocks:
        return None, "reply had no JSON round report"
    try:
        report = json.loads(blocks[-1])
    except ValueError:
        return None, "round report is not JSON"
    if not isinstance(report, dict):
        return None, "round report is not a JSON object"
    for key in (*REPORT_TEXT, *REPORT_LISTS):
        if key not in report:
            return None, f"round report: missing '{key}'"
    if not isinstance(report["thinking"], str):
        return None, "round report: 'thinking' must be a string"
    for key in REPORT_TEXT:
        if report.get(key) is not None and not isinstance(report[key], str):
            return None, f"round report: '{key}' must be a string or null"
    for key in REPORT_LISTS:
        items = report[key]
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            return None, f"round report: '{key}' must be a list of strings"
    return report, None


def learnings_prompt(brief, n, branch, wt, lessons, guides):
    target, base = brief["learnings"], brief["base"]
    listed = "\n".join(f"- round {r}: {text}" for r, text in lessons)
    if guides:
        link = (f"2. Link {target} once from each of {', '.join(guides)}, e.g. \"经验见 [{target}]({target})\". "
                "Create no guide and change no other one.")
    else:
        link = (f"2. None of {', '.join(GUIDES)} is to be linked: each is missing, a symlink, or outside the brief's scope. "
                "That is expected, not a blocker: create none, edit none, do not ask about one, and leave it out of needs_human.")
    return f"""You are round {n}, the closing round of an unattended development loop: record what its rounds learned. No human is watching; never ask questions.

Your working directory is a fresh git worktree ({wt}) on branch {branch}, cut from origin/{base}. Work only here.

{scope_limits(brief["scope"])}The brief below still binds you: its decisions, prohibitions and scope hold in this round too. Put in needs_human only what truly blocks you or what only a human can decide and the brief has not already decided.

1. Merge the lessons below into {target}. Entries are numbered "1." "2." with a blank line between them, each one reusable sentence of at most 150 characters (CJK counts 2). Rewrite an entry a lesson contradicts rather than adding a second one; skip lessons already there. If {target} does not exist, create it in that format.
For a SKILL.md target, preserve or create YAML frontmatter with a lowercase hyphenated name and a description under 1024 characters. Use unique single-line string scalars (plain or quoted); only mode and disable-model-invocation boolean fields are also supported. Put numbered lessons under Markdown headings, restarting numbering at 1 for each section. Use no other body prose.
{link}
3. Change nothing else. Commit on {branch}, push, and open a pull request against {base} whose body ends with "Part of {brief['issue']}". Do not tag, do not comment on the issue.

Lessons:
{listed}

{REPORT_SCHEMA}

The brief:

{brief['text']}"""


def linked_guides(wt, base, scope, *, deadline):
    """The guides the closing round must link the learnings from: regular files on base the brief
    lets a round change. Never more than the brief allows; a guide it denies stays as it is.
    Run before the round touches the worktree, so the index still is base."""
    guides = [g for g in GUIDES if git(wt, "ls-tree", base, "--", g, deadline=deadline).startswith("100")]
    def matching(globs):
        out = git(wt, "ls-files", "-z", "--", *(f":(glob){g}" for g in globs),
                  strip=False, deadline=deadline)
        return set(out.split("\0"))
    if scope.get("allow"):
        guides = [g for g in guides if g in matching(scope["allow"])]
    if scope.get("deny") and guides:
        guides = [g for g in guides if g not in matching(scope["deny"])]
    return guides


def learnings_path_problem(wt, target):
    root = os.path.realpath(wt)
    path = root
    for part in target.split("/"):
        path = os.path.join(path, part)
        if os.path.islink(path):
            return f"learnings path {target} contains a symlink"
    if os.path.commonpath((root, os.path.realpath(path))) != root:
        return f"learnings path {target} escapes the worktree"
    if os.path.exists(path) and not os.path.isfile(path):
        return f"learnings path {target} is not a regular file"
    return None


def lesson_format_problem(text, skill=False):
    if skill:
        front = re.match(r"\A---\n(.*?)\n---\n(.*)\Z", text, re.S)
        if not front:
            return "SKILL.md needs YAML frontmatter with name and description"
        fields = {}
        for line in front[1].splitlines():
            item = re.fullmatch(r"(name|description|mode|disable-model-invocation): (.+)", line)
            if not item or item[1] in fields:
                return "SKILL.md needs unique single-line scalar YAML fields"
            key, value = item.groups()
            value = value.strip()
            if not value:
                return "SKILL.md needs nonempty YAML fields"
            if key in ("mode", "disable-model-invocation"):
                if value not in ("true", "false"):
                    return "SKILL.md optional flags must be YAML booleans"
            else:
                if value.startswith('"'):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        return "SKILL.md has invalid quoted YAML text"
                elif value.startswith("'"):
                    if not re.fullmatch(r"'(?:[^']|'')*'", value):
                        return "SKILL.md has invalid quoted YAML text"
                    value = value[1:-1].replace("''", "'")
                elif (value[0] in "[]{}&*!|>@`%#" or ": " in value or " #" in value
                      or value.endswith(":") or value.startswith(("- ", "? "))
                      or value.lower() in ("null", "true", "false", "~", ".nan", ".inf", "-.inf", "+.inf")
                      or re.fullmatch(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", value)):
                    return "SKILL.md needs string YAML name and description"
            fields[key] = value
        if (not isinstance(fields.get("name"), str)
                or not re.fullmatch(r"[a-z0-9-]{1,64}", fields["name"])
                or not isinstance(fields.get("description"), str)
                or not 0 < len(fields["description"].strip()) < 1024):
            return "SKILL.md needs a valid name and description"
        text = front[2]
    expected, entries, previous_blank = 1, 0, True
    for line in text.splitlines():
        if not line.strip():
            previous_blank = True
            continue
        if re.fullmatch(r"#{1,6} .+", line):
            expected, previous_blank = 1, True
            continue
        item = re.fullmatch(r"([1-9]\d*)\. (\S(?:.*\S)?)", line)
        if not item or int(item[1]) != expected or not previous_blank:
            return "lessons must be consecutively numbered with blank lines between entries"
        content = item[2]
        if not any(c.isalnum() for c in content):
            return "lesson content must contain reusable text"
        if sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in content) > 150:
            return "lesson exceeds 150 characters (CJK counts 2)"
        expected, entries, previous_blank = expected + 1, entries + 1, False
    return None if entries else "learnings must contain numbered lesson entries"


def learnings_problems(wt, base, head, target, guides, *, deadline):
    paths = touched(wt, base, head, deadline=deadline)
    outside = [p for p in paths if p != target and p not in guides]
    problem = learnings_path_problem(wt, target)
    if problem:
        return [problem], outside
    if head == base:
        return [f"the closing round committed nothing, so {target} was not updated"], outside
    committed = changed(wt, base, head, deadline=deadline)
    problems = [] if target in committed else [f"the closing round did not change {target}"]
    entry = git(wt, "ls-tree", head, "--", target, deadline=deadline)
    if not entry.startswith("100"):
        problems.append(f"{target} must be a committed regular file")
    else:
        text = git(wt, "show", f"{head}:{target}", deadline=deadline)
        problem = lesson_format_problem(text, target.endswith("/SKILL.md") or target == "SKILL.md")
        if problem:
            problems.append(f"{target}: {problem}")
    for guide in guides:
        entry = git(wt, "ls-tree", head, "--", guide, deadline=deadline)
        if not entry.startswith("100"):
            problems.append(f"{guide} must remain a regular file linking to {target}")
        else:
            text = git(wt, "show", f"{head}:{guide}", deadline=deadline)
            text = re.sub(r"```.*?```|~~~.*?~~~|<!--.*?-->", "", text, flags=re.S)
            text = re.sub(r"(`+).*?\1", "", text, flags=re.S)
            text = re.sub(r"(?m)^(?: {4}|\t).*$", "", text)
            links = re.findall(r"(?<![!\\])\[[^\]\n]+\]\(<?([^\s<>]+)>?\)", text)
            matches = [link for link in links if not urlsplit(link).scheme
                       and not urlsplit(link).netloc
                       and os.path.normpath(unquote(urlsplit(link).path)) == target]
            if len(matches) != 1:
                problems.append(f"{guide} does not link to {target} exactly once")
    return problems, outside


def group_alive(proc):
    """Check the command's group after reaping its leader if it has exited."""
    proc.poll()
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        return False
    return True


def terminate(proc, *, deadline):
    """Signal surviving members of the owned group, including after its leader exits.

    Descendants that create another session are outside this process group.
    """
    grace = float(os.environ.get("AUTODEV_KILL_GRACE", "10"))
    if not valid_cost(grace):
        grace = 10
    end = time.monotonic() + grace
    if deadline is not None:
        end = min(end, deadline)
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    while group_alive(proc) and time.monotonic() < end:
        time.sleep(min(0.05, max(0, end - time.monotonic())))
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def valid_cost(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def mode_problem(seen, mode):
    if seen != mode:
        return f"claude ran in permission mode {seen!r}, not {mode!r}; the run stops rather than go on in it"
    return None


def claude_output(out, err, code, mode):
    """The events `claude -p --output-format json --verbose` printed: init, ..., result."""
    try:
        events = json.loads(out)
    except ValueError:
        events = None
    events = [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    res = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if res is None:
        return {"error": f"claude exited {code}: {(err or out).strip()[-300:]}", "cost_unknown": True,
                "problem": "claude returned no cost record; accounting is incomplete"}
    cost = res.get("total_cost_usd")
    if not valid_cost(cost):
        return {"error": f"claude reported total_cost_usd {cost!r}", "cost": 0, "cost_unknown": True,
                "problem": f"claude reported an unusable cost {cost!r}; the usd budget cannot count it"}
    if "is_error" not in res or not isinstance(res["is_error"], bool):
        return {"error": "claude's is_error must be a boolean", "cost": cost}
    if res["is_error"] or code:
        return {"error": f"claude exited {code}: {str(res.get('result'))[-300:]}", "cost": cost}
    problem = mode_problem(init.get("permissionMode"), mode)
    if problem is None and "AskUserQuestion" in init.get("tools", []):
        problem = "claude was given AskUserQuestion; the run stops rather than wait for an answer"
    if problem:
        return {"error": problem, "cost": cost, "problem": problem}
    text = res.get("result")
    if not isinstance(text, str):
        return {"error": f"claude's result is a {type(text).__name__}, not text", "cost": cost}
    return {"text": text, "cost": cost, "session": res.get("session_id")}


def claude_argv(mode, *, headless):
    argv = cmd("AUTODEV_CLAUDE", "claude")
    if headless:
        argv += ["-p", "--output-format", "json", "--verbose"]
    argv += ["--dangerously-skip-permissions"] if mode == "bypassPermissions" else ["--permission-mode", mode]
    # One token: the flag is variadic and would take the prompt after it as more tool names.
    return argv + ["--disallowedTools=AskUserQuestion"]


def cursor_preflight(brief):
    """The Cursor CLI's version and login, checked before any round; it keeps its own credentials."""
    argv = cmd("AUTODEV_CURSOR", "cursor-agent")
    try:
        version = subprocess.run(argv + ["--version"], capture_output=True, text=True, timeout=30)
        status = subprocess.run(argv + ["status"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BriefError(f"cursor-agent is not available: {e}")
    if version.returncode or not version.stdout.strip():
        raise BriefError(f"cursor-agent --version failed: {(version.stderr or version.stdout).strip()[-200:]}")
    if status.returncode or "Logged in" not in status.stdout:
        raise BriefError("cursor-agent is not logged in; log in with `cursor-agent login` yourself, "
                         "the runner neither copies nor creates credentials")
    return {"name": "cursor", "version": version.stdout.strip(), "model": brief.get("model")}


def cursor_output(out, err, code):
    """The single result object `cursor-agent -p --output-format json` prints; it has no usd cost."""
    try:
        res = json.loads(out)
    except ValueError:
        res = None
    if not isinstance(res, dict) or res.get("type") != "result":
        return {"error": f"cursor-agent exited {code}: {(err or out).strip()[-300:]}", "cost": 0}
    usage = res.get("usage")
    base = {"cost": 0, **({"usage": usage} if isinstance(usage, dict) else {})}
    if not isinstance(res.get("is_error"), bool):
        return {**base, "error": "cursor-agent's is_error must be a boolean"}
    if res["is_error"] or code:
        return {**base, "error": f"cursor-agent exited {code}: {str(res.get('result'))[-300:]}"}
    text = res.get("result")
    if not isinstance(text, str):
        return {**base, "error": f"cursor-agent's result is a {type(text).__name__}, not text"}
    return {**base, "text": text, "session": res.get("session_id")}


def run_cursor(prompt, cwd, *, deadline, model):
    argv = cmd("AUTODEV_CURSOR", "cursor-agent") + ["-p", "--output-format", "json", "--trust", "--force",
                                                    "--workspace", cwd] + (["--model", model] if model else [])
    try:
        p = execute(argv + [utf8_text(prompt)], cwd=cwd, deadline=deadline, cap=None)
    except subprocess.TimeoutExpired as e:
        out = cursor_output(e.output or "", e.stderr or "", -signal.SIGKILL)
        out["error"] = f"timed out after {e.timeout:.2f}s"
        return out
    except Stop as e:
        e.claude = cursor_output(e.output, e.stderr, e.returncode)
        raise
    return cursor_output(p.stdout, p.stderr, p.returncode)


def run_claude(prompt, cwd, *, deadline, mode, usd_left):
    argv = claude_argv(mode, headless=True)
    if usd_left is not None:
        argv += ["--max-budget-usd", f"{usd_left:.2f}"]
    try:
        p = execute(argv + [utf8_text(prompt)], cwd=cwd, deadline=deadline, cap=None)
    except subprocess.TimeoutExpired as e:
        out = claude_output(e.output or "", e.stderr or "", -signal.SIGKILL, mode)
        out["error"] = f"timed out after {e.timeout:.2f}s"
        return out
    except Stop as e:
        e.claude = claude_output(e.output, e.stderr, e.returncode, mode)
        raise
    return claude_output(p.stdout, p.stderr, p.returncode, mode)


# Claude Code asks whether to trust each new folder before it starts. The rounds' worktrees are
# the runner's own checkouts of the brief's repo, so in the visual pane it answers yes.
# Matched with whitespace removed: a narrow pane wraps the dialog every few characters.
TRUST_PROMPT = "Yes,Itrust"

# Hook and status line command: save stdin to argv[1] atomically, print the rest of argv.
SAVE_STDIN = ("import os, sys; d = sys.stdin.buffer.read(); t = sys.argv[1] + '.tmp'; "
              "open(t, 'wb').write(d); os.replace(t, sys.argv[1]); sys.argv[2:] and print(*sys.argv[2:])")

# ponytail: allow six retries for the same background tasks; use task events if long jobs need more.
SAVE_STOP = """\
import json, os, sys
path, native = sys.argv[1], sys.argv[2:3] == ['native']
try:
    event = json.load(sys.stdin)
except (ValueError, UnicodeError):
    event = {}
if not isinstance(event, dict):
    event = {}
tasks, crons = event.get('background_tasks'), event.get('session_crons')
# A native /loop iteration ends with its next wakeup scheduled: note it and let Claude wait for it.
loop = {}
if native:
    try:
        loop = json.load(open(path + '.loop', encoding='utf-8'))
    except (OSError, ValueError):
        loop = {}
    if loop and loop.get('session') != event.get('session_id'):
        event['autodev_error'] = 'the Claude session changed between /loop iterations'
waiting = (native and tasks == [] and isinstance(crons, list) and crons
           and all(isinstance(c, dict) and str(c.get('prompt', '')).startswith('/loop') for c in crons))
if event.get('autodev_error'):
    pass
elif not isinstance(tasks, list):
    event['autodev_error'] = 'background task state unavailable in Claude Stop hook'
elif waiting:
    tmp = path + '.loop.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'session': event.get('session_id'), 'iterations': loop.get('iterations', 0) + 1}, f)
    os.replace(tmp, path + '.loop')
    sys.exit(0)
elif crons:
    event['autodev_error'] = ("scheduled session tasks besides this round's /loop remain" if native else
                              'scheduled session tasks remain; native /loop handoff is not supported')
elif tasks:
    signature = sorted(str(t.get('id', '?')) if isinstance(t, dict) else repr(t) for t in tasks)
    try:
        state = json.load(open(path + '.pending', encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    count = state.get('count', 0) + 1 if state.get('tasks') == signature else 1
    if count <= 6:
        tmp = path + '.pending.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'tasks': signature, 'count': count}, f)
        os.replace(tmp, path + '.pending')
        print(json.dumps({'decision': 'block', 'reason': 'Background tasks are still running. Wait for or stop them, inspect their results, then finish with the required JSON round report.'}))
        sys.exit(0)
    event['autodev_error'] = 'background tasks did not finish after six continuations; inspect the session'
if native and not event.get('autodev_error'):
    event['autodev_loop'] = {'iterations': loop.get('iterations', 0) + 1, 'session': event.get('session_id')}
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8') as f:
    json.dump(event, f, ensure_ascii=True)
os.replace(tmp, path)
"""


def herdr(*args, deadline):
    p = execute(cmd("AUTODEV_HERDR", "herdr") + list(args), deadline=deadline, cap=GH_TIMEOUT)
    if p.returncode:
        raise RuntimeError(f"herdr {' '.join(args[:2])}: {(p.stderr or p.stdout).strip()[-200:]}")
    return p.stdout


def visual_pane(state, cwd, *, deadline, save):
    """The pane the rounds' Claude runs in: split right of the runner's pane once, then reused."""
    if not state["visual"].get("pane"):
        out = herdr("pane", "split", "--pane", state["visual"]["beside"], "--direction", "right",
                    "--cwd", cwd, "--no-focus", deadline=deadline)
        try:
            state["visual"]["pane"] = json.loads(out)["result"]["pane"]["pane_id"]
        except (ValueError, KeyError, TypeError):
            raise RuntimeError(f"herdr pane split printed no pane id: {out.strip()[-200:]}")
        save()
    return state["visual"]["pane"]


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def start_ticks(pid):
    """The process's start time in clock ticks, or None once it is gone or a zombie."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            fields = f.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return None if fields[0] in "ZX" else fields[19]


def end_visual(pid, ticks, *, deadline):
    """End the pane's Claude (and its process group when it leads one), if it is still that process."""
    def send(sig):
        if ticks is None or start_ticks(pid) != ticks:
            return False
        try:
            os.killpg(pid, sig) if os.getpgid(pid) == pid else os.kill(pid, sig)
        except ProcessLookupError:
            return False
        return True
    grace = float(os.environ.get("AUTODEV_KILL_GRACE", "10"))
    end = time.monotonic() + (grace if valid_cost(grace) else 10)
    if deadline is not None:
        end = min(end, deadline)
    if send(signal.SIGTERM):
        while start_ticks(pid) == ticks and time.monotonic() < end:
            time.sleep(0.05)
        send(signal.SIGKILL)


def run_visual(prompt, cwd, *, deadline, mode, usd_left, state, base, save, native=False):
    """One round of interactive Claude in the visual pane; same result shape as run_claude.

    native: the prompt is a /loop; the round ends only when Claude ends that loop itself."""
    files = {k: f"{base}.{k}" for k in ("pid", "stop.json", "status.json", "settings.json", "sh")}
    hook = lambda code, *a: shlex.join([sys.executable, "-I", "-c", code, *a])
    os.makedirs(os.path.dirname(base), exist_ok=True)
    write_json(files["settings.json"], {
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": hook(SAVE_STOP, files["stop.json"], *(["native"] if native else []))}]}]},
        "statusLine": {"type": "command", "command": hook(SAVE_STDIN, files["status.json"], "autodev", os.path.basename(base))}})
    argv = claude_argv(mode, headless=False) + ["--settings", files["settings.json"], utf8_text(prompt)]
    with open(files["sh"], "w", encoding="utf-8") as f:
        f.write(f"echo $$ > {shlex.quote(files['pid'])}\ncd {shlex.quote(cwd)} || exit 1\nexec {shlex.join(argv)}\n")
    pane = visual_pane(state, cwd, deadline=deadline, save=save)
    herdr("pane", "run", pane, f"bash {shlex.quote(files['sh'])}", deadline=deadline)
    poll = float(os.environ.get("AUTODEV_POLL_VISUAL", "0.2"))
    start_by = time.monotonic() + float(os.environ.get("AUTODEV_VISUAL_START", "60"))
    proc, error, trusted, look_at = None, None, False, 0.0

    def cost_of(status):
        cost = status.get("cost") if status else None
        cost = cost.get("total_cost_usd") if isinstance(cost, dict) else None
        return cost if valid_cost(cost) else None

    def settle(stop):
        """The status line's last cost, waiting for one written after the Stop hook."""
        settle_by = time.monotonic() + float(os.environ.get("AUTODEV_VISUAL_SETTLE", "5"))
        while True:
            status = read_json(files["status.json"])
            if stop is None:
                return cost_of(status), False
            fresh = (status is not None
                     and os.stat(files["status.json"]).st_mtime >= os.stat(files["stop.json"]).st_mtime
                     and status.get("session_id") == stop.get("session_id"))
            if fresh or time.monotonic() >= min(settle_by, deadline or settle_by):
                return cost_of(status), fresh
            time.sleep(0.1)

    def result(stop):
        cost, fresh = settle(stop)
        out = {"cost": cost or 0}
        if cost is None or not fresh:
            out["cost_unknown"] = True
            out["problem"] = f"visual claude's status line {'showed no cost' if cost is None else 'did not catch up'}; accounting may be incomplete"
        if stop is None:
            out["error"] = error
            return out
        problem = mode_problem(stop.get("permission_mode"), mode)
        if problem:
            return {**out, "error": problem, "problem": problem}
        if stop.get("autodev_error"):
            return {**out, "error": stop["autodev_error"], "problem": stop["autodev_error"]}
        text = stop.get("last_assistant_message")
        if not isinstance(text, str):
            return {**out, "error": "visual claude's Stop hook carried no reply"}
        out = {**out, "text": text, "session": stop.get("session_id")}
        if native:
            out["loop"] = stop["autodev_loop"]
        return out

    try:
        while True:
            if os.path.exists(files["stop.json"]):
                break
            if proc is None:
                try:
                    with open(files["pid"], encoding="utf-8") as f:
                        pid = int(f.read())
                    proc = (pid, start_ticks(pid))
                except (OSError, ValueError):
                    pass
            if not trusted and not os.path.exists(files["status.json"]) and time.monotonic() >= look_at:
                look_at = time.monotonic() + 1
                try:
                    screen = herdr("pane", "read", pane, "--source", "recent-unwrapped", deadline=deadline)
                except RuntimeError:
                    screen = ""
                if TRUST_PROMPT in "".join(screen.split()):
                    herdr("pane", "send-keys", pane, "down", "enter", deadline=deadline)
                    trusted = True
            if proc is not None and (proc[1] is None or start_ticks(proc[0]) != proc[1]):
                if os.path.exists(files["stop.json"]):
                    break
                error = f"claude exited in pane {pane} before finishing its turn"
            elif not os.path.exists(files["status.json"]) and time.monotonic() >= start_by:
                error = f"claude did not start in pane {pane}; it may be waiting for input there"
            elif usd_left is not None and (cost_of(read_json(files["status.json"])) or 0) >= usd_left:
                error = f"claude reached the remaining usd budget (${usd_left:.2f})"
            elif deadline is not None and time.monotonic() >= deadline:
                error = "timed out"
            if error:
                break
            time.sleep(poll)
        out = result(None if error else read_json(files["stop.json"]) or {})
    except Stop as e:
        error = f"signal {e}"
        if proc is not None:
            end_visual(*proc, deadline=None)
        e.claude = result(None)
        raise
    finally:
        if proc is not None:
            end_visual(*proc, deadline=deadline)
    return out


def check_pr(url, repo, branch, base, head, *, deadline):
    m = PR_RE.fullmatch(url)
    if not m or m.group(1).lower() != repo.lower():
        return f"PR {url} is not a pull request of {repo}"
    code, out, err = gh("pr", "view", url, "--json",
                        "url,isCrossRepository,headRefName,baseRefName,headRefOid", deadline=deadline)
    if code:
        return f"cannot read PR {url}: {(err or out)[-200:]}"
    try:
        pr = json.loads(out)
    except ValueError:
        return f"cannot read PR {url}: gh printed no JSON"
    if not isinstance(pr, dict):
        return f"cannot read PR {url}: gh printed no JSON object"
    # The branch is pushed to origin, so the PR's head lives in the same repository as its base.
    wrong = [f"{k} is {pr.get(k)!r}, expected {want!r}" for k, want in
             (("url", url), ("isCrossRepository", False), ("headRefName", branch),
              ("baseRefName", base), ("headRefOid", head))
             if type(pr.get(k)) is not type(want) or pr.get(k) != want]
    return f"PR {url} is not this round's: {'; '.join(wrong)}" if wrong else None


def executor_line(r):
    ex, usage = r["executor"], r.get("usage") or {}
    used = (f"{usage['inputTokens']} 输入 / {usage['outputTokens']} 输出 token"
            if {"inputTokens", "outputTokens"} <= usage.keys() else "未报告")
    return f"- 执行器：{ex['name']} {ex['version']}，模型 {ex['model'] or '未确认（Cursor 默认）'}，用量 {used}（不报告美元费用）"


def comment_body(r):
    title = f"## 第 {r['n']} 轮" + ("（经验整理）" if r.get("closing") else "")
    if "error" in r:
        lines = [title, f"- 做了什么：本轮失败（{r['error']}）"]
    else:
        lines = [title]
        if r.get("thinking"):
            lines += ["**思考**", r["thinking"].strip(), ""]
        lines += [
            f"- 做了什么：{r.get('did') or ''}（{r.get('pr') or '无 PR'}，tag `{r.get('tag') or '无'}`）",
            f"- 验证：{r.get('verify') or ''}",
            *([executor_line(r)] if r.get("executor") else []),
            f"- 发现：{r.get('found') or '无'}",
        ]
        lines += [f"- 经验：{x}" for x in r.get("learnings", [])]
        if r.get("loop"):
            lines.append(f"- 原生 /loop：{r['loop']['iterations']} 次迭代，同一会话 `{r['loop']['session']}`，由 Claude 自行结束")
    lines.append(f"- CI：{r['ci']['summary'] if r.get('ci') else '未检查'}")
    if r.get("out_of_scope"):
        lines.append(f"- 越界改动：{', '.join(r['out_of_scope'])}（需人工确认）")
    lines += [f"- 记账问题：{p}" for p in r.get("problems", [])]
    lines.append(f"- 下一轮：{r['next']}")
    return "\n".join(lines)


def post_comment(issue, body, *, deadline):
    repo, num = issue.split("#")
    code, _, err = gh("issue", "comment", num, "-R", repo, "--body", utf8_text(body), deadline=deadline)
    return None if code == 0 else err or f"gh exited {code}"


def do_round(brief, state, n, last, run_dir, *, deadline, lessons=None):
    repo, name = brief["repo"], brief["name"]
    branch = f"auto/{name}-r{n}"
    wt = os.path.join(run_dir, "wt", f"r{n}")
    earlier = list(state["rounds"])
    r = {"n": n, "branch": branch, "worktree": wt, "started": now(), "problems": [], "cost": 0}
    state["rounds"].append(r)
    write_json(os.path.join(run_dir, "state.json"), state)
    git(repo, "fetch", "-q", "origin", brief["base"], deadline=deadline)
    git(repo, "worktree", "add", "-q", "-b", branch, wt, f"origin/{brief['base']}", deadline=deadline)
    base_sha = git(wt, "rev-parse", "HEAD", deadline=deadline)
    if lessons:
        r["closing"] = True
    problem = learnings_path_problem(wt, brief["learnings"])
    if problem:
        r["problems"].append(problem)
        r["error"] = problem
        return r
    model_deadline = deadline
    if deadline is not None:
        reserve = min(RESERVE_MAX, RESERVE_SHARE * brief["budget"]["minutes"] * 60)
        model_deadline -= reserve
    usd = brief["budget"].get("usd")
    if lessons:
        guides = linked_guides(wt, base_sha, brief["scope"], deadline=deadline)
        prompt = learnings_prompt(brief, n, branch, wt, lessons, guides)
    else:
        prompt = round_prompt(brief, n, last, earlier, branch, wt)
    native = brief["loop"] == "native" and not lessons
    if native:
        prompt = "/loop " + prompt + NATIVE_LOOP
    stopped = None
    usd_left = None if usd is None else max(0.0, usd - state["cost"])
    r["cost_complete"] = state["cost_complete"] = False  # a running round may have spent some
    write_json(os.path.join(run_dir, "state.json"), state)  # persist before Claude can spend
    try:
        if "visual" in state:
            out = run_visual(prompt, wt, deadline=model_deadline, mode=brief["permission_mode"],
                             usd_left=usd_left, state=state, base=os.path.join(run_dir, "visual", f"r{n}"),
                             save=lambda: write_json(os.path.join(run_dir, "state.json"), state), native=native)
        elif "executor" in state:
            out = run_cursor(prompt, wt, deadline=model_deadline, model=brief.get("model"))
        else:
            out = run_claude(prompt, wt, deadline=model_deadline, mode=brief["permission_mode"],
                             usd_left=usd_left)
    except Stop as e:
        stopped, out = e, e.claude
    r["cost"] = out.get("cost", 0)
    state["cost"] = round(state["cost"] + r["cost"], 4)
    r["cost_complete"] = not out.get("cost_unknown")
    if "executor" in state:  # tokens instead of a usd cost; the brief could not set budget.usd
        r.update(executor=state["executor"], cost_reported=False, **({"usage": out["usage"]} if "usage" in out else {}))
    state["cost_complete"] = cost_complete(state)
    if "problem" in out:
        r["problems"].append(out["problem"])
    write_json(os.path.join(run_dir, "state.json"), state)
    if stopped is not None:
        raise stopped
    if "loop" in out:
        r["loop"] = out["loop"]
    report, why = parse_report(out["text"]) if "text" in out else (None, out["error"])
    if report is None:
        r["error"] = why
    else:
        r.update({k: report.get(k) for k in REPORT_TEXT})
        r["needs_human"] = report["needs_human"]
        r["learnings"] = [] if lessons else report["learnings"]
    head = git(wt, "rev-parse", "HEAD", deadline=deadline)
    if lessons:
        missed, extra = learnings_problems(wt, base_sha, head, brief["learnings"], guides, deadline=deadline)
        r["problems"] += missed
    else:
        extra = []
    # The closing target and guides remain bound by the brief's normal scope.
    denied = out_of_scope(wt, base_sha, head, brief["scope"], deadline=deadline)
    outside = sorted(set(extra) | set(denied))
    if outside:
        r["out_of_scope"] = outside
    # This post-model audit cannot retract branches or PRs already pushed by the model.
    withheld = "; its tag was withheld" if head != base_sha else ""
    if denied:
        r.setdefault("needs_human", []).append(
            f"round {n} changed files outside the brief's scope: {', '.join(denied)}{withheld}")
    extra = [p for p in extra if p not in denied]
    if extra:
        r.setdefault("needs_human", []).append(
            f"round {n} changed files besides {brief['learnings']}: {', '.join(extra)}{withheld}")
    if head != base_sha and not outside:
        r["tag"] = f"auto-{name}-r{n}"
        git(repo, "tag", r["tag"], head, deadline=deadline)
        pushed = git(repo, "push", "-q", "origin", f"refs/tags/{r['tag']}", deadline=deadline, check=False)
        if pushed.returncode:
            r["problems"].append(f"tag {r['tag']} was not pushed: {pushed.stderr.strip()[-200:]}")
    if r.get("pr"):
        wrong = check_pr(r["pr"], brief["github"], branch, brief["base"], head, deadline=deadline)
        if wrong:
            r["problems"].append(wrong)
    budget = brief["budget"]
    r["ci"] = {"summary": "未检查（无 PR）" if not r.get("pr") else
               "未检查（CI 等待已关闭）" if not budget["ci_minutes"] else
               "未检查（本轮失败或 PR 未核实）", "failed": None}
    if r.get("pr") and budget["ci_minutes"] and not r["problems"] and "error" not in r:
        until = time.monotonic() + budget["ci_minutes"] * 60
        if deadline is not None:
            until = min(until, deadline - min(RESERVE_MAX, RESERVE_SHARE * budget["minutes"] * 60))
        r["ci"] = {"summary": "等待检查结果", "failed": None}
        write_json(os.path.join(run_dir, "state.json"), state)
        r["ci"] = ci_checks(r["pr"], until)
        if r["ci"]["failed"] is None:
            r["problems"].append(f"CI of {r['pr']} is unknown: {r['ci']['summary']}")
        elif r["ci"]["failed"] is False and r["ci"].get("has_pass"):
            wrong = check_pr(r["pr"], brief["github"], branch, brief["base"], head, deadline=deadline)
            if wrong:
                r["problems"].append(f"after CI: {wrong}")
            else:
                r["ci"]["head_verified"] = True
    return r


def stage_tag(brief, start, state, *, deadline):
    """Tag the base the rounds are cut from, to roll back to once their PRs are merged."""
    repo, name = brief["repo"], f"pre-auto-{brief['name']}-r{start}"
    git(repo, "fetch", "-q", "origin", brief["base"], deadline=deadline)
    git(repo, "tag", name, f"origin/{brief['base']}", deadline=deadline)
    pushed = git(repo, "push", "-q", "origin", f"refs/tags/{name}", deadline=deadline, check=False)
    if pushed.returncode:
        state["needs_human"].append(f"stage tag {name} was not pushed: {pushed.stderr.strip()[-200:]}")
    else:
        state["stage_tag"] = name


def closing_round(brief, state, state_path, n, run_dir, deadline):
    """Write the lessons the rounds reported to the learnings file, in a round and PR of their own."""
    if not state["learnings"]:
        return
    budget = brief["budget"]
    if deadline is not None and time.monotonic() >= deadline or "usd" in budget and state["cost"] >= budget["usd"]:
        state["needs_human"].append(f"the budget ran out before the rounds' lessons went into {brief['learnings']}; "
                                    "they are listed under learnings in result.json")
        return
    r = do_round(brief, state, n, n, run_dir, deadline=deadline, lessons=state["learnings"])
    if "error" in r:
        r["problems"].append(f"closing round failed: {r['error']}")
    if r.get("ci", {}).get("failed"):
        r["problems"].append(f"CI of {r['pr']} failed: {r['ci']['summary']}")
    state["needs_human"] += r.get("needs_human", []) + r["problems"]
    r["next"] = "停止：经验已整理" if not r["problems"] and not r.get("needs_human") else "停止：经验整理需人工处理"
    r["comment_error"] = post_comment(brief["issue"], comment_body(r), deadline=deadline)
    if r["comment_error"]:
        state["needs_human"].append(f"round {n}'s issue comment failed: {r['comment_error']}")
    r["ended"] = now()
    write_json(state_path, state)
    return r


def cost_complete(state):
    """Whether state["cost"] counts every round; False means it is only a lower bound."""
    return all(r.get("cost_complete", True) for r in state["rounds"])


def claim(run_dir, state):
    path = os.path.join(run_dir, "state.json")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise BriefError(f"{run_dir} already holds a run; pass a new --run-dir")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(utf8_text(json.dumps(state, ensure_ascii=False, indent=2)))
    return path


def process_identity():
    with open("/proc/self/stat", encoding="utf-8") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as f:
        boot_id = f.read().strip()
    return {"pid": os.getpid(), "boot_id": boot_id, "start_ticks": fields[19]}


ENDED = ("done", "failed", "interrupted")
VERDICTS = {"pass": "passed", "reject": "rejected", "defer": "deferred"}
SOURCES = ("human", "recording")
# A recording pass needs at least one capture of the running product and a scene list.
CAPTURES = (".ansi", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".mp4", ".webm", ".mov", ".mkv", ".cast", ".typescript")
SCENE_LISTS = (".md", ".json")
# Navigation that moves a conversation on without judging the product: never a human pass.
NOT_APPROVAL = {"继续", "接着", "下一步", "下一个", "跳过", "continue", "next", "go on", "proceed", "skip"}


def accept(run_dir, verdict, said, version, scope, evidence, source="human"):
    """Append one acceptance verdict to acceptance.json and return the run's stages.

    The runner never infers acceptance: the verdict is given explicitly, with the person's own
    words, the product version and scope it covers. A pass needs existing evidence and words
    that judge the product, and only an ended run can be accepted. Rejecting or deferring is
    recorded the same way and never counts as passed.

    source "recording" is screenshot/video acceptance standing in for a human's: its pass needs
    non-empty captures of the product and a scene list mapping them to acceptance items, and it
    is recorded as such, never as a human's.
    """
    if source not in SOURCES:
        raise BriefError(f"--source must be one of {', '.join(SOURCES)}")
    result = read_json(os.path.join(run_dir, "result.json"))
    if result is None or result.get("status") not in ENDED:
        raise BriefError(f"{run_dir} has no ended run (result.json); accept it after it ends")
    if verdict not in VERDICTS:
        raise BriefError(f"--verdict must be one of {', '.join(VERDICTS)}")
    said, version, scope = (x.strip() if isinstance(x, str) else "" for x in (said, version, scope))
    for flag, value in (("--said", said), ("--version", version), ("--scope", scope)):
        if not value:
            raise BriefError(f"{flag} is required: the record keeps it")
    evidence = [os.path.abspath(e) for e in evidence]
    if verdict == "pass":
        if unicodedata.normalize("NFKC", said).casefold().strip(" .!。！~") in NOT_APPROVAL:
            raise BriefError(f"{said!r} moves on but does not pass the product; record what the person said "
                             "when they explicitly approved it")
        if not evidence:
            raise BriefError("a pass needs --evidence (screenshots, recordings or logs of the checked product)")
    missing = [e for e in evidence if not os.path.exists(e)]
    if missing:
        raise BriefError(f"evidence not found: {', '.join(missing)}")
    if verdict == "pass" and source == "recording":
        if not any(e.lower().endswith(CAPTURES) for e in evidence):
            raise BriefError("a recording pass needs a screenshot or recording of the product "
                             f"({', '.join(CAPTURES)}); logs or summaries are not one")
        if not any(e.lower().endswith(SCENE_LISTS) for e in evidence):
            raise BriefError("a recording pass needs a scene list (.md or .json) mapping each capture to "
                             "the acceptance item it shows")
        empty = [e for e in evidence if not os.path.isfile(e) or os.path.getsize(e) == 0]
        if empty:
            raise BriefError(f"evidence is empty or not a file: {', '.join(empty)}")
    path = os.path.join(run_dir, "acceptance.json")
    with open(path + ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as f:
                record = json.load(f)
        except FileNotFoundError:
            record = {"run_id": result.get("run_id"), "verdicts": []}
        except (OSError, ValueError, UnicodeError) as e:
            raise BriefError(f"cannot read acceptance history: {e}") from e
        if (not isinstance(record, dict) or record.get("run_id") != result.get("run_id")
                or not isinstance(record.get("verdicts"), list)
                or any(not isinstance(v, dict) or v.get("verdict") not in VERDICTS.values()
                       or v.get("source", "human") not in SOURCES for v in record["verdicts"])):
            raise BriefError("invalid acceptance history or run identity; existing history was not changed")
        record["verdicts"].append({"verdict": VERDICTS[verdict], "source": source, "said": said, "version": version,
                                   "scope": scope, "evidence": evidence, "at": now()})
        write_json(path, record)
        return acceptance_stages(result, record)


def technical_gaps(result):
    """Missing evidence that this ended run's PRs passed checks on their recorded heads."""
    gaps = []
    if result.get("status") != "done":
        gaps.append(f"run status is {result.get('status')!r}, not 'done'")
    questions = result.get("needs_human")
    if questions:
        gaps.append(f"{len(questions)} open question(s) for a human" if isinstance(questions, list)
                    else "invalid human-decision record")
    if result.get("cost_complete") is False:
        gaps.append("cost accounting is incomplete")
    rounds = result.get("rounds")
    if not isinstance(rounds, list):
        rounds = []
    passed = 0
    for i, r in enumerate(rounds, 1):
        if not isinstance(r, dict):
            gaps.append(f"round {i} is invalid")
            continue
        name = f"round {r.get('n', i)}"
        if "error" in r:
            gaps.append(f"{name} failed: {r['error']}")
        if "ended" not in r:
            gaps.append(f"{name} did not end")
        if r.get("problems") or r.get("needs_human") or r.get("out_of_scope"):
            gaps.append(f"{name} left problems or open questions")
        if r.get("pr"):
            ci = r.get("ci")
            summary = ci.get("summary") if isinstance(ci, dict) else None
            if (not isinstance(ci, dict) or ci.get("failed") is not False or ci.get("has_pass") is not True
                    or ci.get("head_verified") is not True or not isinstance(summary, str) or not summary.strip()
                    or summary == NO_CHECKS):
                gaps.append(f"{name} has no passing CI evidence for its recorded head")
            else:
                passed += 1
    if not passed:
        gaps.append("no PR with passing CI checks")
    return gaps


def acceptance_stages(result, record):
    """Loop end, technical verification, human and recording acceptance, each on its own.

    accepted follows the latest verdict of either source, so a later rejection undoes a pass.
    Records without a source predate recordings and are a human's.
    """
    verdicts = (record or {}).get("verdicts") or []
    latest = {src: next((v["verdict"] for v in reversed(verdicts) if v.get("source", "human") == src), "pending")
              for src in SOURCES}
    last = verdicts[-1] if verdicts else None
    accepted = bool(last) and last["verdict"] == "passed"
    gaps = technical_gaps(result)
    return {"loop_ended": result.get("status") in ENDED,
            "technically_verified": not gaps, "technical_gaps": gaps,
            "human": latest["human"], "human_passed": latest["human"] == "passed",
            "recording": latest["recording"], "recording_passed": latest["recording"] == "passed",
            "accepted": accepted, "accepted_by": last.get("source", "human") if accepted else None}


def liveness(run_dir):
    """Whether the run in run_dir is running, ended, stopped without a result, or unverifiable.

    Only the recorded launch identity (pid, boot_id, start_ticks) counts: a reused pid or another
    boot is a different process, so the run is stopped. What cannot be checked is not guessed.
    """
    result = read_json(os.path.join(run_dir, "result.json"))
    if result is not None and result.get("status") in ENDED:
        return {"state": "ended", "reason": f"result.json says {result['status']}"}
    state = read_json(os.path.join(run_dir, "state.json"))
    if state is None:
        return {"state": "unverifiable", "reason": "no readable state.json"}
    ref = state.get("process")
    if not (isinstance(ref, dict) and isinstance(ref.get("pid"), int) and not isinstance(ref["pid"], bool)
            and ref["pid"] > 0 and isinstance(ref.get("boot_id"), str) and ref["boot_id"]
            and isinstance(ref.get("start_ticks"), str) and ref["start_ticks"].isdigit()):
        return {"state": "unverifiable", "reason": "state.json has no launch identity"}
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as f:
            boot_id = f.read().strip()
    except OSError as e:
        return {"state": "unverifiable", "reason": f"cannot read boot id: {e}"}
    stopped = {"state": "stopped", "reason": "the runner exited without writing result.json; "
               "its last round may be cut short"}

    def ended_or(fallback):
        # Read again after checking the process: the runner may have finished in the meantime.
        result = read_json(os.path.join(run_dir, "result.json"))
        return ({"state": "ended", "reason": f"result.json says {result['status']}"}
                if result is not None and result.get("status") in ENDED else fallback)

    if boot_id != ref["boot_id"]:
        return ended_or({**stopped, "reason": f"the machine rebooted since the run started; {stopped['reason']}"})
    try:
        with open(f"/proc/{ref['pid']}/stat", encoding="utf-8") as f:
            fields = f.read().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return ended_or(stopped)
    except (OSError, IndexError) as e:
        return {"state": "unverifiable", "reason": f"cannot read process {ref['pid']}: {e}"}
    if fields[0] in "ZX" or fields[19] != ref["start_ticks"]:
        return ended_or(stopped)
    return ended_or({"state": "running", "reason": f"process {ref['pid']} is the recorded runner"})


def run(brief_path, run_dir=None, *, run_id=None, visual=False, retry_of=None):
    if run_id is None:
        run_id = str(uuid.uuid4())
    try:
        if not isinstance(run_id, str) or str(uuid.UUID(run_id)) != run_id.lower():
            raise ValueError
    except ValueError:
        raise BriefError("'run_id' must be a hyphenated UUID")
    brief = load_brief(brief_path)
    if visual and not (os.environ.get("HERDR_ENV") == "1" and os.environ.get("HERDR_PANE_ID")):
        raise BriefError("--visual needs herdr: HERDR_ENV=1 and HERDR_PANE_ID are not set")
    if visual and brief["executor"] != "claude":
        raise BriefError(f"--visual runs interactive Claude; the {brief['executor']} executor has no visual mode")
    if brief["loop"] == "native" and not visual:
        raise BriefError("'loop': 'native' needs --visual: Claude Code runs /loop only in an interactive session")
    executor = cursor_preflight(brief) if brief["executor"] == "cursor" else None
    display_run = time.strftime("%Y%m%d-%H%M%S") + f"-{brief['name']}"
    home = os.path.expanduser(os.environ.get("AUTODEV_HOME", "~/.cache/autodev"))
    run_dir = os.path.abspath(run_dir or os.path.join(home, "runs", display_run))
    os.makedirs(run_dir, exist_ok=True)
    budget = brief["budget"]
    deadline = time.monotonic() + budget["minutes"] * 60 if "minutes" in budget else None
    state = {"run": display_run, "run_id": run_id, "process": process_identity(),
             "brief": os.path.abspath(brief_path), "issue": brief["issue"],
             "status": "running", "pid": os.getpid(), "started": now(), "rounds": [],
             "budget": budget, "cost": 0.0, "cost_complete": True, "needs_human": [], "learnings": []}
    if visual:
        state["visual"] = {"beside": os.environ["HERDR_PANE_ID"], "pane": None}
    if executor:
        state["executor"] = executor
    if retry_of is not None:
        state["retry_of"] = retry_of
    state_path = claim(run_dir, state)

    stopping = []

    def on_signal(sig, _frame):
        if not stopping:
            stopping.append(sig)
            raise Stop(signal.Signals(sig).name)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, on_signal)

    reason, fails, ci_fails = None, 0, 0
    try:
        with Lock(brief["repo"], display_run, deadline=deadline):
            start = first_round(brief["repo"], brief["name"], deadline=deadline)
            last = start + budget["rounds"] - 1
            state["planned_rounds"] = [start, last]
            stage_tag(brief, start, state, deadline=deadline)
            write_json(state_path, state)
            if state["needs_human"]:
                raise RuntimeError("stage tag could not be published")
            n = start - 1
            for n in range(start, last + 1):
                if deadline is not None and time.monotonic() >= deadline:
                    reason = f"time budget of {budget['minutes']} min used up"
                    break
                if "usd" in budget and state["cost"] >= budget["usd"]:
                    reason = f"cost budget of ${budget['usd']} used up"
                    break
                r = do_round(brief, state, n, last, run_dir, deadline=deadline)
                state["needs_human"] += r.get("needs_human", []) + r["problems"]
                state["learnings"] += [[n, x] for x in r.get("learnings", [])]
                fails = fails + 1 if "error" in r else 0
                ci_fails = ci_fails + 1 if r.get("ci", {}).get("failed") else 0
                if r.get("needs_human") or r["problems"]:
                    reason = "a human decision is needed"
                elif r.get("stop"):
                    reason = f"{brief['executor']}: {r['stop']}"
                elif ci_fails >= CI_FAILS_TO_STOP:
                    reason = f"CI failed {ci_fails} rounds in a row"
                elif fails >= FAILS_TO_STOP:
                    reason = f"{fails} rounds in a row failed"
                elif n == last:
                    reason = f"round budget of {budget['rounds']} used up"
                r["next"] = f"停止：{reason}" if reason else r.get("next") or "（无）"
                r["comment_error"] = post_comment(brief["issue"], comment_body(r), deadline=deadline)
                if r["comment_error"]:
                    state["needs_human"].append(f"round {n}'s issue comment failed: {r['comment_error']}")
                    reason = reason or "the issue comment could not be posted"
                r["ended"] = now()
                write_json(state_path, state)
                if reason:
                    break
            blocked = state["needs_human"] or any(
                "error" in r or r.get("ci", {}).get("failed") is True for r in state["rounds"])
            if blocked:
                closing = None
                if state["learnings"]:
                    state["needs_human"].append("lessons were not consolidated because earlier rounds need attention; "
                                                "they are listed under learnings in result.json")
            else:
                closing = closing_round(brief, state, state_path, n + 1, run_dir, deadline)
        state["status"] = "done"
        if closing and (closing.get("error") or closing["problems"] or closing.get("needs_human")
                        or closing.get("comment_error")):
            state["status"], reason = "failed", "closing round needs human attention"
    except Stop as e:
        state["status"], reason = "interrupted", f"signal {e}"
    except OutOfTime as e:
        state["status"], reason = "done", str(e)
    except (BriefError, RuntimeError, OSError) as e:
        state["status"], reason = "failed", str(e)
    except Exception as e:  # a bug must still leave a result for whoever waits on it
        state["status"], reason = "failed", f"{type(e).__name__}: {e}"
    cut = state["rounds"][-1] if state["rounds"] and "ended" not in state["rounds"][-1] else None
    if cut:
        cut.update({"ended": now(), "error": cut.get("error") or reason})
        state["needs_human"] += cut.get("needs_human", []) + cut["problems"] + [
            f"round {cut['n']} was cut short ({reason}); its tag, PR check or issue comment may be missing"]
    state["learnings"] = [[r["n"], lesson] for r in state["rounds"] for lesson in r.get("learnings", [])]
    state["cost_complete"] = cost_complete(state)
    if not state["cost_complete"]:
        state["needs_human"].append(f"cost ${state['cost']} is a lower bound: rounds "
                                    + ", ".join(str(r["n"]) for r in state["rounds"] if not r.get("cost_complete", True))
                                    + " spent an unknown amount")
    state["needs_human"] = list(dict.fromkeys(state["needs_human"]))
    if state["status"] == "done" and (state["needs_human"] or any(
            "error" in r or r.get("ci", {}).get("failed") is True for r in state["rounds"])):
        state["status"] = "failed"
    state.update({"reason": reason, "ended": now()})
    write_json(state_path, state)
    write_json(os.path.join(run_dir, "result.json"), state)
    print(utf8_text(json.dumps({"run_dir": run_dir, "status": state["status"], "reason": reason},
                               ensure_ascii=False)))
    return 0 if state["status"] == "done" else 1


RETRYABLE = ("failed", "interrupted")


def retry(old_dir, run_dir=None, *, run_id=None, visual=False):
    """Run a failed, interrupted or stopped run's brief again as a new run linked to it.

    Judged by liveness() alone, so a running or unverifiable run is never relaunched. retried.json,
    created exclusively in the old run directory, keeps a second retry of the same run out; it is
    removed again when the new run could not be claimed.
    """
    old_dir = os.path.abspath(old_dir)
    live = liveness(old_dir)
    if live["state"] == "running":
        raise BriefError(f"{old_dir} is still running ({live['reason']}); follow it instead")
    if live["state"] == "unverifiable":
        raise BriefError(f"{old_dir} cannot be verified ({live['reason']}); inspect it by hand")
    old = read_json(os.path.join(old_dir, "result.json" if live["state"] == "ended" else "state.json"))
    status = old.get("status") if live["state"] == "ended" else "stopped"
    if status not in (*RETRYABLE, "stopped"):
        raise BriefError(f"{old_dir} ended {status}: nothing to retry; start a new run for more work")
    brief_path = old.get("brief")
    if not isinstance(brief_path, str):
        raise BriefError(f"{old_dir} records no brief")
    load_brief(brief_path)
    run_id = run_id or str(uuid.uuid4())
    home = os.path.expanduser(os.environ.get("AUTODEV_HOME", "~/.cache/autodev"))
    run_dir = os.path.abspath(run_dir or os.path.join(home, "runs", run_id))
    marker = os.path.join(old_dir, "retried.json")
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise BriefError(f"{old_dir} was already retried: {(read_json(marker) or {}).get('run_dir', 'see retried.json')}")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"run_id": run_id, "run_dir": run_dir, "at": now()}, f)
    retry_of = {"run_dir": old_dir, "run_id": old.get("run_id"), "status": status,
                "rounds": [r["n"] for r in old.get("rounds", []) if isinstance(r, dict) and "n" in r],
                "cost": old.get("cost"), "cost_complete": old.get("cost_complete")}
    try:
        return run(brief_path, run_dir, run_id=run_id, visual=visual or isinstance(old.get("visual"), dict),
                   retry_of=retry_of)
    except BriefError:
        claimed = read_json(os.path.join(run_dir, "state.json"))
        if not (claimed and claimed.get("run_id") == run_id):
            os.remove(marker)
        raise


def main(argv):
    if len(argv) >= 2 and argv[0] == "validate":
        brief = load_brief(argv[1])
        brief.pop("text")
        print(utf8_text(json.dumps(brief, ensure_ascii=False, indent=2)))
        return 0
    if argv and argv[0] == "run":
        if len(argv) < 2 or argv[1].startswith("-"):
            raise BriefError("run: expected a brief path before options")
        opts, rest = {}, argv[2:]
        while rest:
            flag = rest.pop(0)
            if flag == "--visual" and flag not in opts:
                opts[flag] = True
            elif flag in ("--run-dir", "--run-id"):
                if flag in opts or not rest or not rest[0] or rest[0].startswith("-"):
                    if flag == "--run-id":
                        raise BriefError("--run-id requires one UUID")
                    raise BriefError("--run-dir requires one directory")
                opts[flag] = rest.pop(0)
            else:
                raise BriefError(f"run: unexpected {flag!r}")
        return run(argv[1], opts.get("--run-dir"), run_id=opts.get("--run-id"), visual=opts.get("--visual", False))
    if len(argv) >= 2 and argv[0] == "retry":
        opts, rest = {}, argv[2:]
        while rest:
            flag = rest.pop(0)
            if flag == "--visual":
                opts[flag] = True
            elif flag in ("--run-dir", "--run-id") and rest and flag not in opts:
                opts[flag] = rest.pop(0)
            else:
                raise BriefError(f"retry: unexpected {flag!r}")
        return retry(argv[1], opts.get("--run-dir"), run_id=opts.get("--run-id"), visual=opts.get("--visual", False))
    if len(argv) == 2 and argv[0] == "status":
        for name in ("result.json", "state.json"):
            data = read_json(os.path.join(argv[1], name))
            if data is not None:
                data["liveness"] = liveness(argv[1])
                print(utf8_text(json.dumps(data, ensure_ascii=False, indent=2)))
                return 0
        return 1
    if len(argv) >= 2 and argv[0] == "accept":
        opts, evidence, rest = {}, [], argv[2:]
        while rest:
            flag = rest.pop(0)
            if flag not in ("--verdict", "--said", "--version", "--scope", "--evidence", "--source") or not rest:
                raise BriefError(f"accept: unexpected {flag!r}")
            value = rest.pop(0)
            if flag == "--evidence":
                evidence.append(value)
            elif flag in opts:
                raise BriefError(f"accept: {flag} given twice")
            else:
                opts[flag] = value
        stages = accept(argv[1], opts.get("--verdict"), opts.get("--said"), opts.get("--version"),
                        opts.get("--scope"), evidence, source=opts.get("--source", "human"))
        print(utf8_text(json.dumps(stages, ensure_ascii=False)))
        return 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BriefError as e:
        print(f"autodev: {e}", file=sys.stderr)
        sys.exit(2)
