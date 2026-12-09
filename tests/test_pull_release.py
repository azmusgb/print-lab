"""`lab pull` reports release:print-lab (amendment A3): the checkout it runs from, queued through mac-watch's outbox."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from lab import pull


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/opt/homebrew/bin"})


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "print-lab"
    (r / "lab").mkdir(parents=True)
    (r / "projects").mkdir()
    (r / "lab" / "cli.py").write_text("x = 1\n")
    (r / "projects" / "E-001.json").write_text("{}\n")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "init")
    return r


@pytest.fixture
def watch(tmp_path):
    """A stand-in mac-watch that appends its arguments to calls.jsonl, or fails when fail.txt exists."""
    w = tmp_path / "mac-watch.py"
    w.write_text(
        "import json, sys, pathlib\n"
        "d = pathlib.Path(__file__).parent\n"
        "if (d / 'fail.txt').exists():\n"
        "    print('mac-watch: not a Mac agent: print-lab; no release report', file=sys.stderr); sys.exit(1)\n"
        "with open(d / 'calls.jsonl', 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n")
    return w


def calls(watch):
    f = watch.parent / "calls.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


def report(repo, watch, last, monkeypatch):
    monkeypatch.delenv("LAB_MAC_WATCH", raising=False)
    return pull.report_release(last, watch=watch, repo=repo)


def test_a_new_commit_is_queued_once(repo, watch, monkeypatch, capsys):
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    got = report(repo, watch, None, monkeypatch)
    assert {k: got[k] for k in ("commit", "dirty")} == {"commit": head, "dirty": False}
    assert set(got) == {"commit", "dirty", "main", "fetch"}  # main: where GitHub main stands; fetch: when it was read
    assert [c[:4] for c in calls(watch)] == [["--queue-release", "print-lab", head, "0"]]
    assert calls(watch)[0][4:] == ["--main", json.dumps(got["main"], separators=(",", ":"), sort_keys=True)]
    assert "Release report queued: print-lab " + head[:7] in capsys.readouterr().out
    assert report(repo, watch, got, monkeypatch) == got  # unchanged checkout: nothing queued
    assert len(calls(watch)) == 1


def test_only_code_changes_make_it_dirty(repo, watch, monkeypatch):
    (repo / "projects" / "E-001.json").write_text('{"verdict": "clean"}\n')
    (repo / "projects" / "runs").mkdir()
    (repo / "projects" / "runs" / "PR-001-01.json").write_text("{}\n")
    assert report(repo, watch, None, monkeypatch)["dirty"] is False
    (repo / "lab" / "cli.py").write_text("x = 2\n")
    got = report(repo, watch, {"commit": "0" * 40, "dirty": False}, monkeypatch)
    assert got["dirty"] is True and calls(watch)[-1][3] == "1"


def test_a_refused_queue_is_retried_but_printed_once(repo, watch, monkeypatch, capsys):
    (watch.parent / "fail.txt").write_text("")
    first = report(repo, watch, None, monkeypatch)
    assert "not a Mac agent" in first["failed"] and "commit" not in first
    assert "didn't queue the release report" in capsys.readouterr().err
    again = report(repo, watch, first, monkeypatch)
    assert again == first and capsys.readouterr().err == ""
    (watch.parent / "fail.txt").unlink()
    done = report(repo, watch, again, monkeypatch)
    assert set(done) == {"commit", "dirty", "main", "fetch"} and len(calls(watch)) == 1


def test_no_mac_watch_or_no_checkout_does_nothing(repo, tmp_path, monkeypatch):
    assert report(repo, tmp_path / "missing.py", None, monkeypatch) is None
    plain = tmp_path / "not-git"
    plain.mkdir()
    assert pull.checkout_release(plain) is None


def test_the_default_mac_watch_is_found_under_home(repo, tmp_path, monkeypatch):
    monkeypatch.delenv("LAB_MAC_WATCH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert pull.report_release(None, repo=repo) is None  # the test HOME has no mac-watch: nothing queued


# ---- Where the checkout stands against GitHub main ---------------------------------------------------------------
# The release record said "live" while the Mac checkout sat 4 commits behind origin/main. Each report now carries
# `main`: GitHub main's commit (fetched at most every FETCH_EVERY), the running commit, what main has that the checkout
# doesn't, and a state of current | behind | unknown. A failed fetch, a missing ref or a value that isn't a commit is
# unknown with a reason, never current.

def _commit(repo, subject):
    (repo / "lab" / "cli.py").write_text(f"x = {subject!r}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", subject)


def _sha(repo, ref="HEAD"):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", ref], capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    """A bare GitHub stand-in with one commit on main, and a clone of it as the checkout `lab pull` runs from."""
    bare, seed, clone = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "print-lab"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "clone", "-q", str(bare), str(seed))
    (seed / "lab").mkdir()
    _commit(seed, "init")
    _git(seed, "push", "-q", "origin", "HEAD:main")
    _git(tmp_path, "clone", "-q", str(bare), str(clone))
    return {"bare": bare, "seed": seed, "clone": clone}


def _merge_on_main(seed, *subjects):
    for s in subjects:
        _commit(seed, s)
    _git(seed, "push", "-q", "origin", "HEAD:main")


def test_a_checkout_behind_github_main_says_so(origin, watch, monkeypatch, capsys):
    clone, seed = origin["clone"], origin["seed"]
    live = _sha(clone)
    _merge_on_main(seed, "Merge pull request #121 from azmusgb/a", "Fix the cache (#122)", "Tidy a comment",
                   "Merge pull request #124 from azmusgb/b")
    got = report(clone, watch, None, monkeypatch)
    main = got["main"]
    assert main["state"] == "behind" and main["reason"] is None
    assert main["live"] == live and main["github_main"] == _sha(seed)
    assert main["behind"] == {"commits": 4, "prs": [121, 122, 124], "prs_more": 0}
    assert isinstance(main["fetched_at"], (int, float))
    sent = calls(watch)[-1]
    assert sent[:4] == ["--queue-release", "print-lab", live, "0"] and sent[4] == "--main"
    assert json.loads(sent[5]) == main
    assert "4 commits behind GitHub main " + _sha(seed)[:7] in capsys.readouterr().out


def test_a_checkout_at_github_main_is_current(origin, watch, monkeypatch):
    got = report(origin["clone"], watch, None, monkeypatch)
    assert got["main"] == {"state": "current", "reason": None, "github_main": _sha(origin["clone"]),
                           "live": _sha(origin["clone"]), "fetched_at": got["main"]["fetched_at"],
                           "behind": {"commits": 0, "prs": [], "prs_more": 0}}


def test_a_local_commit_ahead_of_main_is_current(origin, watch, monkeypatch):
    _commit(origin["clone"], "local work")
    assert report(origin["clone"], watch, None, monkeypatch)["main"]["state"] == "current"


def test_a_failed_fetch_is_unknown_never_current(origin, watch, monkeypatch, capsys):
    clone = origin["clone"]
    _merge_on_main(origin["seed"], "Merge pull request #130 from azmusgb/c")  # GitHub moved on; the clone never saw it
    _git(clone, "remote", "set-url", "origin", str(origin["bare"].parent / "gone.git"))
    got = report(clone, watch, None, monkeypatch)
    main = got["main"]
    # origin/main still names the checkout's own commit, so a report that ignored the failure would say current
    assert _sha(clone, "refs/remotes/origin/main") == _sha(clone)
    assert main["state"] == "unknown" and main["reason"] == "fetch_failed" and main["error"]
    assert main["github_main"] == _sha(clone)  # the last-fetched commit, kept with its fetch time
    assert got["fetch"]["ok"] is False
    assert json.loads(calls(watch)[-1][5])["state"] == "unknown"
    assert "GitHub main unknown (fetch_failed)" in capsys.readouterr().out


def test_a_failed_fetch_stays_unknown_until_one_succeeds(origin, watch, monkeypatch):
    clone, bare = origin["clone"], origin["bare"]
    _git(clone, "remote", "set-url", "origin", str(bare.parent / "gone.git"))
    first = report(clone, watch, None, monkeypatch)
    _git(clone, "remote", "set-url", "origin", str(bare))
    again = report(clone, watch, first, monkeypatch)  # inside FETCH_EVERY: no new fetch, still unknown
    assert again["main"]["state"] == "unknown" and len(calls(watch)) == 1
    stale = {**again, "fetch": {**again["fetch"], "at": again["fetch"]["at"] - pull.FETCH_EVERY - 1}}
    done = report(clone, watch, stale, monkeypatch)
    assert done["main"]["state"] == "current" and done["fetch"]["ok"] is True and len(calls(watch)) == 2


def test_github_main_moving_requeues_the_unchanged_checkout(origin, watch, monkeypatch):
    clone = origin["clone"]
    first = report(clone, watch, None, monkeypatch)
    assert first["main"]["state"] == "current"
    _merge_on_main(origin["seed"], "Merge pull request #140 from azmusgb/d")
    due = {**first, "fetch": {**first["fetch"], "at": first["fetch"]["at"] - pull.FETCH_EVERY - 1}}
    got = report(clone, watch, due, monkeypatch)
    assert got["commit"] == first["commit"] and got["main"]["state"] == "behind"
    assert got["main"]["behind"]["prs"] == [140] and len(calls(watch)) == 2


def test_a_missing_github_main_ref_is_unknown(repo, watch, monkeypatch):
    bare = repo.parent / "empty.git"
    _git(repo.parent, "init", "-q", "--bare", "-b", "main", str(bare))  # reachable, but it has no main
    _git(repo, "remote", "add", "origin", str(bare))
    main = report(repo, watch, None, monkeypatch)["main"]
    assert main["state"] == "unknown" and main["reason"] in ("fetch_failed", "no_github_main")
    assert main["github_main"] is None and main["behind"] is None


def test_the_pr_list_is_capped(origin, watch, monkeypatch):
    n = pull.BEHIND_PRS_MAX + 5
    _merge_on_main(origin["seed"], *[f"Merge pull request #{200 + i} from azmusgb/x" for i in range(n)])
    main = report(origin["clone"], watch, None, monkeypatch)["main"]
    assert main["behind"]["commits"] == n
    assert main["behind"]["prs"] == list(range(205, 200 + n)) and main["behind"]["prs_more"] == 5


class _FakeGit:
    """Answers git like a checkout whose values are chosen by the test, and records every command."""

    def __init__(self, head, github_main):
        self.head, self.github_main, self.seen = head, github_main, []

    def __call__(self, argv, **kw):
        self.seen.append(list(argv))
        sub = argv[3]
        out = ""
        if sub == "rev-parse":
            out = self.github_main if "refs/remotes/origin/main^{commit}" in argv else self.head
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")


@pytest.mark.parametrize("bad", ["--output=/tmp/pwned", "HEAD~1", "3153EF4", "abc", "g" * 40, "a" * 41, ""])
def test_a_github_main_that_isnt_a_commit_is_refused(bad, watch, monkeypatch, tmp_path):
    fake = _FakeGit("a" * 40, bad)
    monkeypatch.delenv("LAB_MAC_WATCH", raising=False)
    got = pull.main_status(tmp_path, "a" * 40, fake, {"ok": True, "ok_at": 1.0})
    assert got["state"] == "unknown" and got["reason"] in ("not_a_commit", "no_github_main")
    assert got["github_main"] is None and got["behind"] is None
    assert not any(bad and any(bad in a for a in argv[4:]) for argv in fake.seen if argv[3] != "rev-parse")
    assert all(argv[3] in ("rev-parse", "log") for argv in fake.seen)


def test_a_running_commit_that_isnt_a_commit_is_refused(tmp_path):
    fake = _FakeGit("--output=/tmp/pwned", "b" * 40)
    got = pull.main_status(tmp_path, "--output=/tmp/pwned", fake, {"ok": True, "ok_at": 1.0})
    assert got == {"state": "unknown", "reason": "not_a_commit", "github_main": None, "live": None,
                   "fetched_at": None, "behind": None}
    assert fake.seen == []


def test_every_git_range_sits_after_end_of_options(tmp_path):
    fake = _FakeGit("a" * 40, "b" * 40)
    pull.main_status(tmp_path, "a" * 40, fake, {"ok": True, "ok_at": 1.0})
    ranged = [argv for argv in fake.seen if any(".." in a for a in argv)]
    assert ranged and all(argv.index("--end-of-options") < argv.index("a" * 40 + ".." + "b" * 40) for argv in ranged)


SECRETS = ("ghs_abcdefghijklmnopqrstuvwxyz0123456789", "hunter2pass", "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
           "glpat-abcdefghijklmnopqrst", "s3cr3tT0kenValueThatIsLong0123456789abcdef")


@pytest.mark.parametrize("stderr", [
    "fatal: unable to access 'https://x-access-token:ghs_abcdefghijklmnopqrstuvwxyz0123456789@github.com/a/b.git/': 403",
    "fatal: repository 'https://bill:hunter2pass@github.com/a/b.git/' not found",
    "remote: Invalid username or password. x-access-token:ghs_abcdefghijklmnopqrstuvwxyz0123456789@github.com",
    "fatal: Authentication failed for token github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
    "error: glpat-abcdefghijklmnopqrst rejected",
    "fatal: bad credential s3cr3tT0kenValueThatIsLong0123456789abcdef",
])
def test_a_fetch_error_never_carries_credentials(stderr, tmp_path):
    def runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", stderr)
    got = pull.fetch_main(tmp_path, None, 1000.0, runner)
    assert got["ok"] is False and got["error"]
    assert not any(s in got["error"] for s in SECRETS), got["error"]
    assert "hunter2" not in got["error"] and "ghs_" not in got["error"]
    main = pull.main_status(tmp_path, "a" * 40, _FakeGit("a" * 40, ""), got)
    assert main["reason"] == "fetch_failed" and main["error"] == got["error"]  # the redacted text is what is sent
    assert not any(s in json.dumps(main) for s in SECRETS)


def test_a_redacted_fetch_error_keeps_what_helps(tmp_path):
    def runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", "fatal: unable to access 'https://bill:hunter2pass@github.com/"
                                                          "azmusgb/print-lab.git/': Could not resolve host: github.com")
    error = pull.fetch_main(tmp_path, None, 1000.0, runner)["error"]
    assert error == ("fatal: unable to access 'https://***@github.com/azmusgb/print-lab.git/': "
                     "Could not resolve host: github.com")


@pytest.mark.parametrize("text", [
    "error: 3153EF42CB3C5556CAF3E8ECFF531B78EFD69B4D not our ref",
    "fatal: '/Users/bill/dev/.worktrees/print-lab/feat-release-behind-main-and-more-words/x.git' does not appear",
    "fatal: unable to read projects/hex-tile/production/C02-accepted-2026-10-28-with-evidence-folder/manifest.json",
    "error: cannot lock ref 'refs/remotes/origin/release-2026-12-02-kit-2-41-0-rollout-plan'",
])
def test_plain_words_and_commits_survive_redaction(text):
    assert pull._redact(text) == text


def _gone(pid, wait=5.0):
    """True once `pid` no longer exists (a killed orphan is reaped by launchd/init a moment later)."""
    import os
    import time
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:  # a zombie still answers kill(0); ps says whether it is one
            st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        except OSError:
            st = ""
        if st.startswith("Z") or not st:
            return True
        time.sleep(0.1)
    return False


def test_a_fetch_that_times_out_leaves_no_helper_running(origin, monkeypatch, tmp_path):
    """The fetch's transport (git-remote-https, ssh) outlived the kill of git itself; the whole group goes now."""
    import os
    import signal
    clone = origin["clone"]
    _git(clone, "remote", "set-url", "origin", "ssh://127.0.0.1/never.git")
    pidfile = tmp_path / "helper.pid"
    monkeypatch.setenv("GIT_SSH_COMMAND", f"sh -c 'echo $$ > {pidfile}; exec sleep 120' #")
    monkeypatch.setattr(pull, "FETCH_TIMEOUT", 2)
    try:
        got = pull.fetch_main(clone, None, 1000.0)
        assert got["ok"] is False and got["error"]
        assert pidfile.exists(), "the stand-in ssh never started"
        pid = int(pidfile.read_text().strip())
        assert _gone(pid), f"the fetch's helper (pid {pid}) is still running after the timeout"
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text().strip()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass


# QA's comparison inputs (c66edf2 against 532e302): each secret goes whole, with no piece of it left behind
B64 = "Zq8pL2mN4vX7cB1k/R9tY3wE6uI0oP5aS+dF8gH2jK4lM6nB=="
SECRET_CASES = {
    "base64 with / (long both halves)": ("error: auth " + B64, B64),
    "base64 with / (short halves)": ("error: auth Zq8pL2mN4vX7cB1k/R9tY3wE6uI0oP5aS", "Zq8pL2mN4vX7cB1k/R9tY3wE6uI0oP5aS"),
    "base64 with many /": ("secret a1B2/c3D4/e5F6/g7H8/i9J0/k1L2/m3N4/o5P6/q7R8", "a1B2/c3D4/e5F6/g7H8/i9J0/k1L2/m3N4/o5P6/q7R8"),
    "AWS secret key": ("aws_secret wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
    "AWS access key id": ("id AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    "AWS session key id": ("id ASIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE"),
    "JWT": ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"),
    "underscore-split token": ("tok abcd1234efgh_5678ijkl9012_mnop3456qrst", "abcd1234efgh_5678ijkl9012_mnop3456qrst"),
    "dash-split 16-char pieces": ("tok Ab3dEf9hJk2LmN4p-Qr5StUv7WxY8z1A-bC2dE3fG4hI5jK6l",
                                  "Ab3dEf9hJk2LmN4p-Qr5StUv7WxY8z1A-bC2dE3fG4hI5jK6l"),
    # A made-up token, built at run time so GitHub push protection doesn't read the fixture as a real one.
    "slack": ("xox" + "b-123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx",
              "xox" + "b-123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx"),
    "openai-style sk-": ("key sk-proj-abcdefghijklmnopqrstuvwxyz", "sk-proj-abcdefghijklmnopqrstuvwxyz"),
    "google AIza": ("key AIzaSyDdI0hCZtE6vySjMm-WEfRq3CPzqKqqsHI", "AIzaSyDdI0hCZtE6vySjMm-WEfRq3CPzqKqqsHI"),
}


@pytest.mark.parametrize("name", SECRET_CASES)
def test_credential_shapes_are_redacted_whole(name):
    text, secret = SECRET_CASES[name]
    got = pull._redact(text)
    assert "***" in got and secret not in got
    leftovers = [p for p in re.split(r"[/_.+=-]", secret) if len(p) >= 8 and p in got]
    assert not leftovers, f"{name}: part of the secret is still there: {leftovers} in {got!r}"


@pytest.mark.parametrize("text", [
    "is at 3153EF4A1B2C3D4E5F60718293A4B5C6D7E8F901",
    "fatal: '/private/tmp/claude-501/-Users-billrahe-dev-appliance-ui/5890ef4f-a3ea-4da9-a8a2-bcb05ecee5d5/x' missing",
    "project C02-accepted-2026-10-28-final-print-run-variant",
    "fatal: could not read tools/fusion/ParamsPanel/ParamsPanelManifest.json from x86_64-apple-darwin",
    # A 40-hex API key is indistinguishable from a commit SHA, so hex stays (documented in lab/pull.py)
    "key 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b",
])
def test_commits_paths_and_plain_names_stay(text):
    assert pull._redact(text) == text


def _head(repo, *paths):
    return subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%H", "--", *paths],
                          capture_output=True, text=True, check=True).stdout.strip()


def test_pull_reports_folder_commit_and_dirty_state(tmp_path):
    """Nested in a larger repo (apps/print-lab), the report describes that folder, not the git root."""
    big = tmp_path / "home"
    proj, other = big / "apps" / "print-lab", big / "apps" / "other"
    (proj / "lab").mkdir(parents=True)
    other.mkdir(parents=True)
    (proj / "lab" / "cli.py").write_text("x = 1\n")
    (other / "a.txt").write_text("a\n")
    _git(big, "init", "-q")
    _git(big, "add", "-A")
    _git(big, "commit", "-qm", "init")
    own = _head(proj)
    assert pull.checkout_release(proj) == {"commit": own, "dirty": False}
    # (1) a change outside the folder: not dirty, same commit
    (other / "a.txt").write_text("b\n")
    assert pull.checkout_release(proj) == {"commit": own, "dirty": False}
    # (3) a later commit that touches only the other folder leaves the reported commit alone
    _git(big, "add", "-A")
    _git(big, "commit", "-qm", "other only")
    assert _head(big) != own
    assert pull.checkout_release(proj) == {"commit": own, "dirty": False}
    # (2) a change inside the folder is dirty
    (proj / "lab" / "cli.py").write_text("x = 2\n")
    assert pull.checkout_release(proj) == {"commit": own, "dirty": True}
    _git(big, "add", "-A")
    _git(big, "commit", "-qm", "own change")
    assert _head(proj) != own
    assert pull.checkout_release(proj) == {"commit": _head(proj), "dirty": False}


def test_a_standalone_checkout_reports_its_head(repo):
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert pull.checkout_release(repo) == {"commit": head, "dirty": False}
    (repo / "projects" / "E-001.json").write_text('{"verdict": "x"}\n')  # a non-code file changed, then committed
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "data")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert pull.checkout_release(repo) == {"commit": head, "dirty": False}


def test_behind_counts_only_the_folders_own_commits(tmp_path):
    """GitHub main moving in a sibling folder is not print-lab being behind."""
    big = tmp_path / "home"
    proj, other = big / "apps" / "print-lab", big / "apps" / "other"
    (proj / "lab").mkdir(parents=True)
    other.mkdir(parents=True)
    (proj / "lab" / "cli.py").write_text("x = 1\n")
    (other / "a.txt").write_text("a\n")
    _git(big, "init", "-q")
    _git(big, "add", "-A")
    _git(big, "commit", "-qm", "init")
    own = _head(proj)
    (other / "a.txt").write_text("b\n")
    _git(big, "commit", "-qam", "other only (#5)")
    _git(big, "update-ref", "refs/remotes/origin/main", "HEAD")
    got = pull.main_status(proj, own, subprocess.run, {"ok": True, "ok_at": 1.0}, True)
    assert got["state"] == "current" and got["github_main"] == own and got["behind"] == {"commits": 0, "prs": [], "prs_more": 0}
    (proj / "lab" / "cli.py").write_text("x = 2\n")
    _git(big, "commit", "-qam", "own (#6)")
    _git(big, "update-ref", "refs/remotes/origin/main", "HEAD")
    got = pull.main_status(proj, own, subprocess.run, {"ok": True, "ok_at": 1.0}, True)
    assert got["state"] == "behind" and got["behind"]["commits"] == 1 and got["behind"]["prs"] == [6]


def test_a_standalone_merge_that_adds_nothing_still_reports_head(repo):
    _git(repo, "checkout", "-qb", "side")
    (repo / "lab" / "cli.py").write_text("x = 9\n")
    _git(repo, "commit", "-qam", "side")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "merge", "-q", "-s", "ours", "--no-ff", "-m", "merge", "side")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert pull.checkout_release(repo) == {"commit": head, "dirty": False}


def test_a_nested_report_compares_folder_to_folder(tmp_path, monkeypatch):
    big = tmp_path / "home"
    proj, other = big / "apps" / "print-lab", big / "apps" / "other"
    (proj / "lab").mkdir(parents=True)
    other.mkdir(parents=True)
    (proj / "lab" / "cli.py").write_text("x = 1\n")
    (other / "a.txt").write_text("a\n")
    _git(big, "init", "-q")
    _git(big, "add", "-A")
    _git(big, "commit", "-qm", "init")
    own = _head(proj)
    (other / "a.txt").write_text("b\n")
    _git(big, "commit", "-qam", "sibling ahead")
    _git(big, "update-ref", "refs/remotes/origin/main", "HEAD")
    got = pull.main_status(proj, own, subprocess.run, {"ok": True, "ok_at": 1.0}, True)
    assert got["state"] == "current" and got["github_main"] == own == got["live"]


def test_a_folder_with_no_history_is_unreadable_not_clean(tmp_path):
    big = tmp_path / "home"
    (big / "apps" / "new" / "lab").mkdir(parents=True)
    (big / "x.txt").write_text("x\n")
    _git(big, "init", "-q")
    _git(big, "add", "x.txt")
    _git(big, "commit", "-qm", "init")
    assert pull.checkout_release(big / "apps" / "new") is None
