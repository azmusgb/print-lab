"""`lab pull`: fetch and apply pending phone requests (verdicts, photos) from Local AI."""
import hashlib
import http.client
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

if sys.platform == "win32":
    import msvcrt

    def _flock_nb(f):
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _funlock(f):
        try:
            os.lseek(f.fileno(), 0, os.SEEK_SET)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _flock_nb(f):
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _funlock(f):
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        except OSError:
            pass

from datetime import datetime, timedelta, timezone

from lab.loop.commands import abandon, add_photos, load_experiment, record_verdict
import re

from lab.loop.guards import approve, check_experiment, start

EXP_ID = re.compile(r"E-\d{3,}")  # a request's ids name record files: nothing else gets near the disk
RUN_ID = re.compile(r"PR-\d{3,}-\d{2,}")
from lab.records.project import ProjectPaths
from lab.records.store import now
from lab.sync import RemoteError, Target, _call, _error, _open, localai_base, targets

ROOT = Path(__file__).resolve().parent.parent


def verdict_lighting(payload: dict) -> str | None:
    """The light the owner judged under, as sent; None when the phone didn't say (never assumed diagnostic)."""
    return payload.get("lighting") or None


TAP_WINDOW = timedelta(hours=6)  # a phone's tap time is used only if it is this recent and not in the future


def _tap_time(raw) -> str | None:
    """The page's tap time as the start, when it is plausible; else None (the Mac's clock is used)."""
    try:
        t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        return None
    n = datetime.now(timezone.utc)
    return t.astimezone(timezone.utc).isoformat() if n - TAP_WINDOW <= t <= n + timedelta(minutes=1) else None


def _act(paths: ProjectPaths, kind: str, eid: str, run_seen, payload: dict) -> str:
    """The page's buttons, applied with the CLI's own functions (lab exp start / approve / abandon)."""
    if kind == "start":
        e = load_experiment(paths, eid)
        latest = (e.get("print_runs") or [{}])[-1].get("id")
        if run_seen and run_seen != latest:
            raise ValueError(f"{eid} changed since the page was loaded (its latest run is {latest or 'none'}); reload and try again.")
        e, warn = start(paths, eid, started_at=_tap_time(payload.get("tapped_at")), started_from="page")
        run = e["print_runs"][-1]
        return " ".join([f"{eid} printing as {run['id']}", *warn]) if not warn or "already" not in warn[0] else warn[0]
    reason = str(payload.get("reason") or "").strip()
    if kind == "approve":
        # The approval binds to what the page showed: the same build and the same guards, as the CLI's approval binds
        # to the build the check passed. Anything different means the owner approved something else.
        if not reason:
            raise ValueError(f"Approving {eid} needs a reason.")
        r = check_experiment(paths, eid)
        if r.status != "needs_approval":
            approve(paths, eid, reason)  # raises the CLI's own words: blocked, owner stopped, nothing to approve
        now_reasons = sorted(x.code for x in r.failed("needs_approval"))
        build_now = (r.build or {}).get("id")
        if payload.get("build_seen") != build_now or sorted(payload.get("reasons_seen") or []) != now_reasons:
            raise ValueError(f"{eid} changed since the page was loaded (build {build_now or 'none'}, "
                             f"to approve: {', '.join(now_reasons) or 'nothing'}); reload and look again.")
        e = approve(paths, eid, reason)
        return f"Approved {e['approval']['build_id']} for: {', '.join(e['approval']['approved_reasons'])}."
    if not reason:
        raise ValueError(f"Dropping {eid} needs a reason.")
    abandon(paths, eid, reason)
    return f"{eid} abandoned."


ONE_TAP_WINDOW = timedelta(days=7)  # Pi Hub stamps the tap with its own clock; a week covers a Mac asleep for days
BUILD_ID = re.compile(r"BLD-\d{3,}-\d{2,}")


def _one_tap(paths: ProjectPaths, eid: str, payload: dict, by) -> str:
    """Pi Hub's Start of a staged build (one tap to print, S6): open the run as `lab exp start` would, at the tap time,
    and mark who started it. The print has already begun, so if the print log linked it first (a run is open on the
    same build), that run is marked instead of opening a second."""
    from lab.records.store import record_lock
    from lab.loop.commands import save_experiment
    build, item, lfile = payload.get("build"), payload.get("queue_item"), payload.get("library_file")
    if not (isinstance(build, str) and BUILD_ID.fullmatch(build)):
        raise ValueError("A one-tap start must name its build.")
    if not all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in (item, lfile)):
        raise ValueError("A one-tap start must name its queue item and library file.")
    try:
        t = datetime.fromisoformat(str(payload.get("tapped_at")))
    except ValueError:
        t = None
    n = datetime.now(timezone.utc)
    if t is None or t.tzinfo is None or not n - ONE_TAP_WINDOW <= t <= n + timedelta(minutes=1):
        raise ValueError("A one-tap start must carry Pi Hub's tap time from the last week.")
    tapped = t.astimezone(timezone.utc).isoformat(timespec="seconds")
    e = load_experiment(paths, eid)
    warn = []
    if e["status"] != "printing":
        e, warn = start(paths, eid, started_at=tapped, started_from="one-tap")
    with record_lock(paths.locks, eid, f"lab pull: one-tap {eid}"):
        e = load_experiment(paths, eid)
        run = (e.get("print_runs") or [{}])[-1]
        if run.get("build_id") != build:
            raise ValueError(f"{eid}'s latest run is on {run.get('build_id') or 'no build'}, not {build}; "
                             "link the print by hand with `lab exp link`.")
        if run.get("started_by"):
            return f"{eid} {run['id']} was already marked as started from Pi Hub."
        run["started_by"] = "pi-hub one-tap"
        run.setdefault("started_from", "one-tap")
        run["one_tap"] = {"device": str(by or "")[:80] or None, "queue_item": item, "library_file": lfile,
                          "tapped_at": tapped}
        save_experiment(paths, e)
    return " ".join([f"{eid} printing as {run['id']}, started from Pi Hub" + (f" ({by})" if by else "") + ".", *warn])


def _post_result(target: Target, project: str, req_id: str, status: str, message: str, timeout: float) -> None:
    """Tell the target what happened. A failure is printed and left: the request is on disk as handled, so the next
    run answers it `duplicate` and the target stops showing it as pending."""
    try:
        st, body = _call(target, "POST", f"/api/lab/{project}/requests/{req_id}/result", timeout,
                         json.dumps({"status": status, "message": message}).encode())
        if st != 200:
            print(f"lab pull: {target.name} wouldn't take the result for {req_id}: {_error(body, st)}", file=sys.stderr)
    except Exception as e:  # one result post never stops the loop
        print(f"lab pull: couldn't tell {target.name} the result for {req_id} ({getattr(e, 'reason', None) or e})",
              file=sys.stderr)


SHA_RE = re.compile(r"[0-9a-f]{64}")  # a photo's name is the SHA-256 of its bytes; nothing else reaches a URL or path
MAX_PHOTOS = 50  # Pi Hub's caps
MAX_TAB = 16
MAX_PHOTO_BYTES = 8 * 1024 * 1024
LOCAL_FAIL = "Couldn't add the photos on the Mac: "


def _apply_photos(paths: ProjectPaths, project: str, run_id, payload: dict, target: Target,
                  timeout: float) -> tuple[str, str]:
    """Check the request's shape, download each photo (size-capped, hash-checked), add them to the run.
    Returns (status, message); a download failure raises OSError/HTTPError for the caller to turn into `error`."""
    photos = payload.get("photos")
    if not isinstance(photos, list) or not 1 <= len(photos) <= MAX_PHOTOS:
        return "refused", f"A photos request needs 1 to {MAX_PHOTOS} photos."
    for p in photos:
        if not (isinstance(p, dict) and isinstance(p.get("sha256"), str) and SHA_RE.fullmatch(p["sha256"])
                and (p.get("tab") is None or (isinstance(p["tab"], str) and len(p["tab"]) <= MAX_TAB))):
            return "refused", f"A photo in the request isn't a SHA-256 name with an optional tab of up to {MAX_TAB} characters."
    try:
        with tempfile.TemporaryDirectory() as td:
            files, tabs = [], []
            for p in photos:
                sha = p["sha256"]
                req_obj = urllib.request.Request(f"{target.base}/api/lab/{project}/incoming/{sha}.jpg", method="GET",
                                                 headers={target.header: target.key})
                with _open(req_obj, timeout, target.context) as resp:
                    data = resp.read(MAX_PHOTO_BYTES + 1)
                if len(data) <= MAX_PHOTO_BYTES and getattr(resp, "length", None):
                    # a body shorter than its Content-Length is a dropped connection, not a bad photo: retry, don't refuse
                    raise http.client.IncompleteRead(data, resp.length)
                if len(data) > MAX_PHOTO_BYTES:
                    return "refused", f"A photo is over {MAX_PHOTO_BYTES // (1024 * 1024)} MB."
                if hashlib.sha256(data).hexdigest() != sha:
                    return "refused", f"A photo didn't match its name ({sha[:12]}), so none were added."
                tmp_path = Path(td) / f"{sha}.jpg"
                try:
                    tmp_path.write_bytes(data)
                except OSError as e:
                    return "error", f"{LOCAL_FAIL}{e}"[:200]
                files.append(tmp_path)
                tabs.append(p.get("tab"))
            try:
                add_photos(paths, run_id, files, tabs=tabs)
            except OSError as e:  # sips missing, disk full: local, kept as `error` so it is retried and not lost
                return "error", f"{LOCAL_FAIL}{e}"[:200]
            return "applied", f"{len(files)} photos added"
    except ValueError as e:
        return "refused", str(e)


def apply_pending(pdir: Path, target: Target, timeout: float = 10) -> list[dict]:
    pdir = Path(pdir)
    lock_file = pdir / ".pull.lock"
    lock_fd = open(lock_file, "a")
    try:
        _flock_nb(lock_fd)
    except (BlockingIOError, OSError):
        lock_fd.close()
        return []

    try:
        paths = ProjectPaths(pdir)
        project = pdir.name
        handled = set()
        requests_file = pdir / "requests.jsonl"
        if requests_file.exists():
            for line in requests_file.read_text().splitlines():
                if line.strip():
                    try:
                        handled.add(json.loads(line)["id"])
                    except (ValueError, KeyError, TypeError) as e:
                        print(f"lab pull: skipped an unreadable line in requests.jsonl ({e})", file=sys.stderr)

        try:
            st, body = _call(target, "GET", f"/api/lab/{project}/requests?status=pending", timeout)
        except (OSError, ValueError) as e:
            raise RemoteError(f"{target.name} didn't answer ({getattr(e, 'reason', None) or e})"[:200]) from e
        if st != 200:
            raise RemoteError(_error(body, st))

        items = body.get("items", body) if isinstance(body, dict) else body
        if not isinstance(items, list):
            raise RemoteError(f"{target.name} sent a pending list this Mac can't read")

        items = sorted(items, key=lambda r: r.get("at", ""))
        results = []

        for req in items:
            req_id = req.get("id")
            if not req_id:
                continue

            if req_id in handled:
                status = "duplicate"
                message = "already handled"
                _post_result(target, project, req_id, status, message, timeout)
                results.append({"id": req_id, "status": status, "message": message})
                continue

            kind = req.get("kind")
            eid = req.get("experiment")
            run_id = req.get("run")
            payload = req.get("payload") or {}
            try:

                bad = (kind in ("verdict", "start", "approve", "abandon", "qualification", "one_tap") and not (isinstance(eid, str) and EXP_ID.fullmatch(eid))) \
                    or (run_id is not None and not (isinstance(run_id, str) and RUN_ID.fullmatch(run_id)))
                if bad:
                    status, message = "refused", f"Not an experiment id or run id: {str(eid)[:40]!r}, {str(run_id)[:40]!r}."
                elif kind == "verdict":
                    try:
                        record_verdict(
                            paths,
                            eid,
                            rank=payload.get("rank"),
                            strength=payload.get("strength"),
                            inconclusive=payload.get("inconclusive"),
                            accept=None,
                            defects=[],
                            marks=[],
                            witness=None,
                            witness_override=None,
                            anchors=[],
                            not_about_target=False,
                            note=payload.get("note"),
                            replace=bool(payload.get("replace", False)),
                            runs=[run_id] if run_id else None,
                            lighting=verdict_lighting(payload),
                            grades=payload.get("grades"),
                        )
                        status = "applied"
                        message = f"{eid} answered"
                    except ValueError as e:
                        status = "refused"
                        message = str(e)
                elif kind == "photos":
                    try:
                        status, message = _apply_photos(paths, project, run_id, payload, target, timeout)
                    except urllib.error.HTTPError as e:
                        status, message = "error", f"HTTP {e.code}"
                    except (OSError, http.client.HTTPException) as e:  # URLError, timeout, closed or short connection
                        status, message = "error", str(getattr(e, "reason", None) or e)[:200] or type(e).__name__
                    if status == "error":  # not recorded and no result posted: the request is retried on the next run
                        what = message if message.startswith(LOCAL_FAIL) else f"not fetched ({message})"
                        print(f"lab pull: {target.name}: photos for {req_id} {what}", file=sys.stderr)
                        results.append({"id": req_id, "status": status, "message": message})
                        continue
                elif kind == "observation":
                    from lab.observe_cli import _check_experiment
                    from lab.records import observations as obs
                    try:
                        snapshots = payload.get("snapshots") or []
                        _check_experiment(paths, snapshots, eid)
                        r = obs.record_session(paths, snapshots,
                                               submitted={"actor": "owner", "channel": "phone", "request_id": req_id})
                        status, message = "applied", f"Recorded {', '.join(r['ids'])}"
                    except ValueError as e:
                        status, message = "refused", str(e)
                elif kind == "observation_correction":
                    from lab.observe_cli import _check_experiment
                    from lab.records import observations as obs
                    try:
                        _check_experiment(paths, [payload.get("snapshot") or {}], eid)
                        rec = obs.correct(paths, payload.get("observation"), expected_rev=payload.get("expected_rev"),
                                          snapshot=payload.get("snapshot") or {}, reason=payload.get("reason") or "",
                                          submitted={"actor": "owner", "channel": "phone", "request_id": req_id})
                        status, message = "applied", f"{rec['id']} is now at revision {obs.latest(rec)['rev']}"
                    except obs.Conflict as e:
                        status, message = "refused", f"conflict: {e}"
                    except ValueError as e:
                        status, message = "refused", str(e)
                elif kind == "qualification":
                    from lab.qualification import apply_request as apply_qualification, message as qualification_message
                    try:
                        rec = apply_qualification(paths, eid, payload, request_id=req_id)
                        status, message = "applied", qualification_message(rec)
                    except ValueError as e:
                        status, message = "refused", str(e)
                elif kind == "one_tap":
                    try:
                        status, message = "applied", _one_tap(paths, eid, payload, req.get("by"))
                    except ValueError as e:
                        status, message = "refused", str(e)
                elif kind in ("start", "approve", "abandon"):
                    try:
                        status, message = "applied", _act(paths, kind, eid, req.get("run_seen"), payload)
                    except ValueError as e:
                        status, message = "refused", str(e)
                else:
                    status = "refused"
                    message = f"unknown request kind {kind}"
            except ValueError as e:  # a refusal the handler didn't word itself
                status, message = "refused", str(e)
            except (FileNotFoundError, NotADirectoryError) as e:  # a missing input won't appear by retrying: recorded below
                status, message = "error", f"couldn't be applied: {type(e).__name__}: {e}"[:300]
                print(f"lab pull: {target.name}: request {req_id} failed: {message}", file=sys.stderr)
            except OSError as e:  # disk full, I/O: not recorded and no result posted, so the next run retries it
                message = f"{type(e).__name__}: {e}"[:300]
                print(f"lab pull: {target.name}: request {req_id} will be retried ({message})", file=sys.stderr)
                results.append({"id": req_id, "status": "error", "message": message})
                continue
            except Exception as e:  # unexpected: recorded as an error (not a refusal) so it neither repeats nor blocks the rest
                status, message = "error", f"couldn't be applied: {type(e).__name__}: {e}"[:300]
                print(f"lab pull: {target.name}: request {req_id} failed: {message}", file=sys.stderr)

            record_entry = {"id": req_id, "status": status, "message": message, "at": now()}
            with open(requests_file, "a") as f:
                f.write(json.dumps(record_entry) + "\n")
            handled.add(req_id)

            # Local AI takes only applied / refused / duplicate; an error is posted as a refusal whose text says so.
            _post_result(target, project, req_id, "refused" if status == "error" else status, message, timeout)

            results.append({"id": req_id, "status": status, "message": message})

        return results
    finally:
        _funlock(lock_fd)
        lock_fd.close()


def _applescript_text(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def notify_desktop(message: str, title: str = "Print Lab", subtitle: str = "") -> None:
    """A native macOS notification via AppleScript. Only for Pi Hub not answering: every other notice goes to the phone
    through Pi Hub (verdict_notice), which can't carry news of itself (platform step 5, D2)."""
    try:
        sub_clause = f" subtitle {_applescript_text(subtitle)}" if subtitle else ""
        script = f"display notification {_applescript_text(message)} with title {_applescript_text(title)}{sub_clause}"
        subprocess.run(["osascript", "-e", script], timeout=2.0, capture_output=True)
    except Exception:
        pass


NOTICE_MAX_AGE = 3600  # seconds a phone notice Pi Hub hasn't taken is still worth sending


def verdict_notice(event: dict, now_ts: float | None = None) -> dict:
    """The phone notice for a finished print (check_active_print's event): sent through Pi Hub, which keeps quiet hours.
    A tap opens the lab at that experiment's verdict sheet."""
    from lab.sync import HUB_URL
    exp, run = event["experiment"], event["run"]
    body = (f"Print {run} finished." if event.get("elapsed_minutes") is not None else
            f"Print {run} finished. Give its minutes from the printer's history.")
    return {"kind": "verdict", "title": f"{exp} is ready for a verdict", "body": body,
            "click": f"{HUB_URL}/lab?e={exp}&do=judge", "dedupe": f"verdict-{run}", "at": int(now_ts or time.time())}


def flush_notices(notices: list, timeout: float = 10, now_ts: float | None = None) -> list:
    """Posts queued phone notices to Pi Hub's /api/notify/print-lab with the lab key, oldest first. Returns those still
    to send: the first one Pi Hub didn't take and the rest. One refused as invalid (400), or older than an hour, is
    dropped. With no hub key this Mac isn't set up for Pi Hub, so they're dropped too."""
    from lab.sync import _call, hub_target
    now_ts = now_ts or time.time()
    fresh = [n for n in notices if isinstance(n, dict) and now_ts - (n.get("at") or 0) <= NOTICE_MAX_AGE]
    if not fresh:
        return []
    try:
        hub = hub_target()
    except (OSError, ValueError) as e:
        print(f"lab pull: phone notice waiting ({e})", file=sys.stderr)
        return fresh
    if hub is None:
        return []
    for i, n in enumerate(fresh):
        body = json.dumps({k: n[k] for k in ("kind", "title", "body", "click", "dedupe") if n.get(k)}).encode()
        try:
            st, said = _call(hub, "POST", "/api/notify/print-lab", timeout, body)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
            return fresh[i:]
        if st == 400:
            print(f"lab pull: Pi Hub refused a phone notice as invalid: {_error(said, st)}", file=sys.stderr)
        elif not 200 <= st < 300:
            return fresh[i:]
    return []


def check_active_print(paths: ProjectPaths, base: str | None = None, timeout: float = 5.0) -> dict | None:
    """Check if an active in-flight print has finished, and auto-record telemetry usage."""
    from lab.loop.commands import all_experiments
    from lab.loop.telemetry import apply_telemetry, get_run_telemetry, mark_finished_unknown, usable_minutes

    exps = all_experiments(paths)
    printing = next((e for e in exps.values() if e.get("status") == "printing"), None)
    if not printing:
        return None

    runs = printing.get("print_runs") or []
    if not runs:
        return None

    last_run = runs[-1]
    usage = last_run.get("usage")
    if usage and usage.get("usage_source") in ("telemetry", "manual", "printer_log", "finished_unknown", "bambuddy"):
        return None

    try:
        t = get_run_telemetry(paths, printing["id"], run_id=last_run["id"], base=base)
    except ValueError:
        return None
    if t["is_finished"] and usable_minutes(t["elapsed_minutes"]) is None:
        if t["elapsed_minutes"] is not None:
            print(f"lab pull: ignored an unusable elapsed time ({t['elapsed_minutes']!r}) for {t['run_id']}; its "
                  "usage is unknown", file=sys.stderr)
        mark_finished_unknown(paths, printing["id"], last_run["id"])
        return {"action": "finished_time_unknown", "experiment": printing["id"], "run": t["run_id"],
                "elapsed_minutes": None, "grams": None}
    try:
        e, t = apply_telemetry(paths, printing["id"], run_id=last_run["id"], base=base)
        return {
            "action": "telemetry_applied",
            "experiment": printing["id"],
            "run": t["run_id"],
            "elapsed_minutes": t["elapsed_minutes"],
            "grams": t["estimate_g"],
        }
    except ValueError:
        return None


def link_new_prints(paths: ProjectPaths, seen: dict | None = None) -> list[dict]:
    """Link Bambuddy prints newer than the last one seen (plus linked ones still awaiting their end), saving the
    newest id only once linking is done. Bambuddy off or failing: nothing happens and the saved id stays; a failure's
    reason goes in seen["error"] for the caller to report. The print log is paged back to the last id seen (and to
    any linked print still awaiting its end), and always at least 100 deep for the page's outside list; the first run
    (no state file) reads the whole log. A reset or deleted state file can re-link a print the owner had unlinked (it
    is new again by id). Skipped prints are not reported.
    TODO: the spec's "no longer in Bambuddy" state for a linked print deleted from Bambuddy isn't implemented yet."""
    from lab import bambuddy
    from lab.loop.commands import all_experiments
    from lab.loop.linking import link_entries
    from lab.records.store import atomic_write_json
    state = paths.root / "bambuddy-seen.json"
    try:
        last_id = int(json.loads(state.read_text())["last_id"])
    except (OSError, ValueError, KeyError, TypeError):
        last_id = 0
    waiting = {r["bambuddy"]["print"] for e in all_experiments(paths).values() for r in e.get("print_runs") or []
               if (r.get("bambuddy") or {}).get("print") is not None and not r["bambuddy"].get("snapshot_at")}
    try:
        entries = bambuddy.print_log(since_id=min([last_id, *waiting]))
    except Exception as e:
        entries = None
        reason = str(e) or type(e).__name__
    else:
        reason = bambuddy.last_error()
    if entries is None:
        if seen is not None and bambuddy.base_url() not in ("", "off"):
            seen["error"] = reason or "Bambuddy's print log couldn't be read."
        return []
    if seen is not None:
        seen["entries"] = entries  # the caller rebuilds the outside list from this, without a second request
    due = sorted((x for x in entries if x.get("id") is not None and (x["id"] > last_id or x["id"] in waiting)),
                 key=lambda x: x["id"])
    plans: dict = {}

    def planned(archive_id):
        if archive_id not in plans:
            a = bambuddy.archive(archive_id) if archive_id is not None else None
            plans[archive_id] = (a or {}).get("print_time_seconds")
        return plans[archive_id]
    events = link_entries(paths, due, planned)
    newest = max([last_id, *(x["id"] for x in entries if x.get("id") is not None)])
    if newest != last_id or not state.exists():
        atomic_write_json(state, {"last_id": newest})
    say = {"linked": "linked to", "created": "opened a run on", "snapshot": "ended; evidence saved on",
           "skipped": "not linked:"}
    return [{"id": f"link-{ev['print']}", "status": "applied",
             "message": ev["message"] or f"Bambuddy print #{ev['print']} {say[ev['action']]} "
                                         f"{ev['experiment']} {ev['run'] or ''}".strip()}
            for ev in events if ev["action"] != "skipped"]


STATE_FILE = ".pull-state.json"  # per project, outside git: each target's last outcome, so a standing failure prints once


def _load_state(pdir: Path) -> dict:
    try:
        st = json.loads((Path(pdir) / STATE_FILE).read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(pdir: Path, state: dict) -> None:
    from lab.records.store import atomic_write_json
    try:
        if _load_state(pdir) != state:
            atomic_write_json(Path(pdir) / STATE_FILE, state)
    except OSError as e:  # a log nicety never stops a pull
        print(f"lab pull: couldn't save {STATE_FILE} ({e})", file=sys.stderr)


# The launchd agent runs straight from this checkout, so a new commit here is print-lab's deploy (amendment A3). Only the
# code that runs counts as uncommitted changes: projects/ and history/ change with every print.
CODE_PATHS = ("lab", "pyproject.toml", "uv.lock")
MAC_WATCH = (".claude", "localai-chat", "mac-watch.py")  # under the home folder, found when a pull runs


def _subfolder(repo: Path, runner=subprocess.run) -> bool | None:
    """True when `repo` is a folder inside a larger git repo, False at a repo root, None when git can't say."""
    try:
        out = runner(["git", "-C", str(repo), "rev-parse", "--show-prefix"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if out.returncode != 0 else bool(out.stdout.strip())


def checkout_release(repo: Path | None = None, runner=subprocess.run) -> dict | None:
    """{"commit", "dirty"} for the checkout `lab` runs from, or None when it isn't a readable git checkout. At a repo
    root the commit is HEAD. Nested in a larger repo (apps/print-lab) it is the commit that last touched this folder
    (CODE_PATHS are read inside it too), so its siblings don't move it."""
    repo = repo or ROOT
    nested = _subfolder(repo, runner)
    if nested is None:
        return None
    try:
        head = runner(["git", "-C", str(repo), "log", "-1", "--format=%H", "--end-of-options", "HEAD", "--", "."]
                      if nested else ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                      timeout=10)
        status = runner(["git", "-C", str(repo), "status", "--porcelain", "--", *CODE_PATHS],
                        capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    commit = head.stdout.strip().lower()
    if head.returncode != 0 or status.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    return {"commit": commit, "dirty": bool(status.stdout.strip())}


# Where the checkout stands against GitHub main, so a checkout that is behind isn't reported as plainly live. Only a
# value shaped like a commit reaches a git range, and every range sits after --end-of-options.
SHA = re.compile(r"[0-9a-f]{7,40}")
# A PR number in a merge commit's subject ("Merge pull request #N from ...") or a squash merge's ("... (#N)")
PR_SUBJECT = re.compile(r"^Merge pull request #(\d+)\b|\(#(\d+)\)\s*$")
GITHUB_MAIN = "refs/remotes/origin/main"
FETCH_EVERY = 15 * 60  # seconds between fetches of GitHub main; lab pull runs every minute
FETCH_TIMEOUT = 30  # seconds a fetch may take before it and its transport helpers are killed
BEHIND_PRS_MAX = 20  # PR numbers a report lists (the newest); the rest are counted in prs_more
BEHIND_LOG_MAX = 500  # commit subjects read for PR numbers


# A fetch error is stored and sent to Pi Hub, so credentials in it are replaced first: the user:secret@ part of any URL
# (or of a bare user:secret@host), known token prefixes, and any run of 20+ token characters (slashes included, so a
# base64 secret with "/" goes whole) unless every piece of it reads as plain text: a word (lower, UPPER, Capitalised or
# camelCase with real humps), a word followed by digits ("C02", "x86"), digits, digits then letters ("2nd"), or hex.
# Hex stays on purpose: a commit SHA and a 40-hex API key can't be told apart, and SHAs are what these errors name.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@'\"]+@")
_BARE_USERINFO = re.compile(r"(?<![\w*])[^\s/@:'\"]+:[^\s/@'\"]+@")
_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_\w{16,}|glpat-[\w-]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}"
                    r"|xox[abprs]-[A-Za-z0-9-]{10,}|sk-[\w-]{16,}|AIza[\w-]{30,})")
_LONG_RUN = re.compile(r"[A-Za-z0-9+/=_.-]{20,}")
_PLAIN_PIECE = re.compile(r"[0-9a-f]+|[0-9A-F]+|\d+[a-z]*|[A-Z]*[a-z]*(?:[A-Z][a-z]{2,})*\d*")


def _token_like(run: str) -> bool:
    return not all(_PLAIN_PIECE.fullmatch(piece) for piece in re.split(r"[/_.-]", run))


def _redact(text: str) -> str:
    text = _URL_USERINFO.sub(r"\1***@", text)
    text = _BARE_USERINFO.sub("***@", text)
    text = _TOKEN.sub("***", text)
    return _LONG_RUN.sub(lambda m: "***" if _token_like(m.group(0)) else m.group(0), text)


def run_group(args, *, timeout: float, env: dict | None = None, **_):
    """subprocess.run(capture_output=True, text=True) for a command that starts helpers (git fetch starts
    git-remote-https or ssh): it runs in its own process group, and on timeout the whole group is killed, not only
    the command, so no helper outlives it. Raises TimeoutExpired like subprocess.run."""
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                          start_new_session=True) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            proc.communicate()
            raise
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def _kill_group(proc) -> None:
    if sys.platform == "win32":
        proc.kill()
        return
    import signal
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # start_new_session made the command its group's leader
    except (ProcessLookupError, PermissionError):
        proc.kill()


def _git(repo: Path, runner, *args, timeout: int = 10, env: dict | None = None):
    """The finished git command, or None when git couldn't run or timed out."""
    try:
        return runner(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout,
                      **({"env": env} if env else {}))
    except (OSError, subprocess.TimeoutExpired):
        return None


def fetch_main(repo: Path, last: dict | None, now: float, runner=None) -> dict:
    """Fetches GitHub main into origin/main at most every FETCH_EVERY seconds. Returns what to remember:
    {"at": the last attempt, "ok", "error", "ok_at": the last success (None if none)}. Never prompts for credentials;
    by default (run_group) a fetch that runs past FETCH_TIMEOUT is killed with its transport helpers."""
    last = last if isinstance(last, dict) else {}
    at = last.get("at")
    if isinstance(at, (int, float)) and 0 <= now - at < FETCH_EVERY:
        return last
    out = _git(repo, runner or run_group, "fetch", "--quiet", "--no-tags", "--end-of-options", "origin",
               f"+refs/heads/main:{GITHUB_MAIN}", timeout=FETCH_TIMEOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if out is None:
        error = "git fetch didn't finish"
    else:
        error = None if out.returncode == 0 else _redact((out.stderr or "").strip())[:200] or f"exit {out.returncode}"
    ok_at = last.get("ok_at") if isinstance(last.get("ok_at"), (int, float)) else None
    return {"at": now, "ok": error is None, "error": error, "ok_at": now if error is None else ok_at}


def _reflog_time(repo: Path, runner) -> float | None:
    """When origin/main last changed, from its reflog (any fetch, not only lab pull's), or None."""
    out = _git(repo, runner, "log", "-g", "-1", "--date=unix", "--format=%gd", "--end-of-options", GITHUB_MAIN)
    m = re.search(r"@\{(\d+)\}$", out.stdout.strip()) if out is not None and out.returncode == 0 else None
    return float(m.group(1)) if m else None


def main_status(repo: Path, live: str | None, runner, fetch: dict, nested: bool = False) -> dict:
    """Where the running commit `live` stands against GitHub main: {"state": current | behind | unknown, "reason",
    "github_main", "live", "fetched_at", "behind": {"commits", "prs", "prs_more"} or None}. A failed fetch, a missing
    origin/main or a value that isn't a commit is unknown with a reason, never current; after a failed fetch the
    last-fetched GitHub main and the comparison with it are kept for reference. `nested`: the checkout is a folder in a
    larger repo, so GitHub main is the folder's latest commit there and the comparison counts the folder's commits."""
    out = {"state": "unknown", "reason": None, "github_main": None, "live": None, "fetched_at": None, "behind": None}
    if not isinstance(live, str) or not SHA.fullmatch(live):
        return {**out, "reason": "not_a_commit"}
    out["live"] = live
    fetched = bool(fetch.get("ok"))
    failed = {} if fetched else {"reason": "fetch_failed", "error": fetch.get("error") or "not fetched"}
    r = (_git(repo, runner, "log", "-1", "--format=%H", "--end-of-options", GITHUB_MAIN, "--", ".") if nested else
         _git(repo, runner, "rev-parse", "--verify", "--quiet", "--end-of-options", GITHUB_MAIN + "^{commit}"))
    github_main = r.stdout.strip() if r is not None and r.returncode == 0 else ""
    if not github_main:
        return {**out, "reason": "no_github_main", **failed}
    if not SHA.fullmatch(github_main):
        return {**out, "reason": "not_a_commit"}
    out["github_main"] = github_main
    out["fetched_at"] = fetch.get("ok_at") if fetched else _reflog_time(repo, runner)
    if github_main == live:
        behind = {"commits": 0, "prs": [], "prs_more": 0}
    else:
        span = f"{live}..{github_main}"
        only = ("--", ".") if nested else ()  # nested: this folder's commits only
        count = _git(repo, runner, "rev-list", "--count", "--end-of-options", span, *only)
        log = _git(repo, runner, "log", "--format=%s", f"--max-count={BEHIND_LOG_MAX}", "--end-of-options", span, *only)
        if count is None or log is None or count.returncode or log.returncode or not count.stdout.strip().isdigit():
            return {**out, "reason": "log_failed", **failed}
        prs = sorted({int(m.group(1) or m.group(2))
                      for m in map(PR_SUBJECT.search, log.stdout.splitlines()) if m})
        behind = {"commits": int(count.stdout.strip()), "prs": prs[-BEHIND_PRS_MAX:],
                  "prs_more": max(0, len(prs) - BEHIND_PRS_MAX)}
    out["behind"] = behind
    if failed:
        return {**out, **failed}
    return {**out, "state": "behind" if behind["commits"] else "current"}


def _release_key(release: dict) -> tuple:
    """What makes a release worth reporting again: the checkout, or where it stands against GitHub main."""
    main = release.get("main") if isinstance(release.get("main"), dict) else {}
    return (release.get("commit"), release.get("dirty"),
            *(main.get(k) for k in ("state", "reason", "github_main")))


def _main_words(main: dict) -> str:
    if main["state"] == "behind":
        b = main["behind"]
        prs = ", ".join([f"#{n}" for n in b["prs"]] + (["more"] if b["prs_more"] else []))
        return (f"; {b['commits']} commit{'s' if b['commits'] != 1 else ''} behind GitHub main "
                f"{main['github_main'][:7]}" + (f" ({prs})" if prs else ""))
    if main["state"] == "unknown":
        return f"; GitHub main unknown ({main['reason']})"
    return "; at GitHub main"


def report_release(last: dict | None, runner=None, watch: Path | None = None,
                   repo: Path | None = None, now: float | None = None) -> dict | None:
    """Queues release:print-lab through mac-watch's outbox (it sends it to Pi Hub with the mac deploy key) when the
    checkout, or where it stands against GitHub main, differs from `last`, the release last queued. Returns what to
    remember: the new release once queued; else `last` plus the failure, so the release is tried again next run but a
    standing failure prints once; either way with the latest fetch of GitHub main. No mac-watch installed: nothing to
    do, and nothing fetched.

    mac-watch's arguments stay `--queue-release print-lab <commit> <0|1>`; `--main <json>` follows them (an older
    mac-watch reads only the first three)."""
    last = last if isinstance(last, dict) else {}
    watch = Path(os.environ.get("LAB_MAC_WATCH") or watch or Path.home().joinpath(*MAC_WATCH))
    if not watch.is_file():
        return last or None
    repo = repo or ROOT
    fetcher, runner = runner, runner or subprocess.run  # the fetch runs in its own process group unless injected
    checkout = checkout_release(repo, runner)
    nested = _subfolder(repo, runner)
    if checkout is None or nested is None:
        return last or None
    fetch = fetch_main(repo, last.get("fetch"), time.time() if now is None else now, fetcher)
    release = {**checkout, "main": main_status(repo, checkout["commit"], runner, fetch, nested)}
    if _release_key(release) == _release_key(last):
        return {**last, "fetch": fetch}
    try:
        out = runner([sys.executable, str(watch), "--queue-release", "print-lab", release["commit"],
                      "1" if release["dirty"] else "0",
                      "--main", json.dumps(release["main"], separators=(",", ":"), sort_keys=True)],
                     capture_output=True, text=True, timeout=30)
        failure = None if out.returncode == 0 else (out.stderr or "").strip()[:200] or f"exit {out.returncode}"
    except (OSError, subprocess.TimeoutExpired) as e:
        failure = str(e) or type(e).__name__
    if failure:
        if last.get("failed") != failure:
            print(f"lab pull: mac-watch didn't queue the release report: {failure}", file=sys.stderr)
        return {**last, "failed": failure, "fetch": fetch}
    print(f"Release report queued: print-lab {release['commit'][:7]}"
          f"{' + local changes' if release['dirty'] else ''}{_main_words(release['main'])}")
    return {**release, "fetch": fetch}


OUTAGE_ALERT_AFTER = 15 * 60  # seconds a target must keep failing before the Mac says so


def track_outages(down: dict, now_state: dict, now: float, notify=None) -> dict:
    """Each failing target's first failure time; one desktop alert once it has failed for OUTAGE_ALERT_AFTER,
    and one when it answers again. A brief blip (a Pi restart) stays in the log only."""
    notify = notify or notify_desktop
    down = down if isinstance(down, dict) else {}
    out = {}
    for name, outcome in now_state.items():
        was = down.get(name) if isinstance(down.get(name), dict) else None
        if outcome == "ok":
            if was and was.get("alerted"):
                notify(f"{name} is answering again; lab requests and syncs are flowing.", "Print Lab")
            continue
        since = was.get("since") if was and isinstance(was.get("since"), (int, float)) else now
        alerted = bool(was and was.get("alerted"))
        if not alerted and now - since >= OUTAGE_ALERT_AFTER:
            minutes = int((now - since) // 60)
            notify(f"{name} hasn't answered for {minutes} minutes, so phone requests aren't reaching the Mac. "
                   f"Last error: {outcome}"[:240], "Print Lab")
            alerted = True
        out[name] = {"since": since, "alerted": alerted}
    return out


def _bambuddy_outcome(pdir: Path, error: str | None) -> dict | None:
    """Remember Bambuddy's read failure (None: it answered) and print it when it is new, as pull does for each
    target; the error entry for the results, or None when it answered."""
    state = _load_state(pdir)
    if state.get("bambuddy_error") != error:
        if error:
            print(f"lab pull: Bambuddy: {error}", file=sys.stderr)
        _save_state(pdir, {**state, "bambuddy_error": error})
        repeat = False
    else:
        repeat = True
    if not error:
        return None
    return {"id": "bambuddy", "status": "error", "message": error} | ({"repeat": True} if repeat else {})


def pull(pdir: Path, base: str | None = None, timeout: float = 10) -> list[dict]:
    pdir = Path(pdir)
    applied = []
    state = _load_state(pdir)
    last = state.get("targets") if isinstance(state.get("targets"), dict) else {}
    now_state: dict = {}
    for t in targets(base):
        name = t[0] if isinstance(t, tuple) else t.name
        now_state[name] = "ok"
        try:
            if isinstance(t, tuple):
                raise RemoteError(t[1])
            applied += apply_pending(pdir, t, timeout)
        except Exception as e:  # one target's trouble never stops the others
            message = str(e) or type(e).__name__
            now_state[name] = message
            entry = {"id": name, "status": "error", "message": message}
            if last.get(name) == message:  # the same failure as last run: still returned, but not printed again
                entry["repeat"] = True
            else:
                print(f"lab pull: {name}: {message}", file=sys.stderr)
            applied.append(entry)
    _save_state(pdir, {**state, "targets": now_state, "down": track_outages(state.get("down"), now_state, time.time())})
    seen: dict = {}
    lock_fd = open(pdir / ".pull.lock", "a")
    try:
        _flock_nb(lock_fd)  # one pull links at a time; a busy lock skips linking
        try:
            applied += link_new_prints(ProjectPaths(pdir), seen)
        except Exception as e:  # linking must never stop the rest of the pull
            print(f"lab pull: linking Bambuddy prints failed: {e}", file=sys.stderr)
    except (BlockingIOError, OSError):
        pass
    finally:
        _funlock(lock_fd)
        lock_fd.close()  # releases the lock
    if seen.get("error") or _load_state(pdir).get("bambuddy_error"):  # say why, once per standing failure
        entry = _bambuddy_outcome(pdir, seen.get("error"))
        if entry:
            applied.append(entry)
    if seen.get("entries") is not None:  # staging needs the print log this pull read: idle for 10 minutes
        from lab.loop.stage import stage_waiting
        failed = dict(_load_state(pdir).get("stage_failed") or {})
        try:
            staged = stage_waiting(ProjectPaths(pdir), seen["entries"], failed)
        except Exception as e:  # staging must never stop the rest of the pull
            staged = [{"id": "stage", "status": "error", "message": f"staging failed: {e}"}]
        for ev in staged:
            if ev["status"] == "error":
                print(f"lab pull: {ev['message']}", file=sys.stderr)
        applied += staged
        _save_state(pdir, {**_load_state(pdir), "stage_failed": failed})
    event = check_active_print(ProjectPaths(pdir), localai_base(base), timeout)  # telemetry is Local AI's
    entries = seen.get("entries")
    outside_changed = False
    if entries is not None and (pdir / "page.json").exists():
        from lab.page import outside_prints
        from lab.page_index import build_index
        try:  # refresh only when the list differs from the saved one: an unchanged pull leaves page.json alone
            saved = json.loads((pdir / "page.json").read_text()).get("outside") or []
            linked = {r["print"]["id"] for e in build_index(pdir)["experiments"] for r in e["runs"] if r.get("print")}
            outside_changed = outside_prints(entries, linked) != saved
        except (OSError, ValueError):
            pass
    if any(r.get("status") == "applied" for r in applied) or event or outside_changed:
        from lab.page import refresh
        refresh(pdir, entries)
        from lab.sync import sync
        if base is None:
            sync(pdir, timeout=timeout)
        else:
            sync(pdir, base, timeout)
    state = _load_state(pdir)
    notices = (state.get("notices") or []) + ([verdict_notice(event)] if event else [])
    if notices:
        _save_state(pdir, {**state, "notices": notices})  # kept before sending, so a crash can't lose it
        _save_state(pdir, {**state, "notices": flush_notices(notices, timeout)})
    if event:
        applied.append({
            "id": f"event-{event['run']}",
            "status": "applied",
            "message": (f"Print {event['run']} finished; telemetry usage auto-recorded ({event['elapsed_minutes']} min)"
                        if event["elapsed_minutes"] is not None else
                        f"Print {event['run']} finished; its end time is unknown, so record the printer's minutes"),
        })
    return applied


LOG_MAX_BYTES = 1_048_576  # 1 MiB


def _log_path() -> Path:
    return Path.home() / "Library" / "Logs" / "print-lab-pull.log"


def rotate_log(path: Path | None = None, max_bytes: int = LOG_MAX_BYTES) -> bool:
    """Keep the pull log under max_bytes by moving it to .log.1 when it grows past the cap."""
    p = _log_path() if path is None else Path(path)
    try:
        if p.stat().st_size > max_bytes:
            p.replace(p.with_suffix(".log.1"))
            return True
    except OSError:
        pass
    return False


def plist_text(repo: Path, uv: str) -> str:
    log_path = str(_log_path())
    data = {
        "Label": "com.printlab.pull",
        "ProgramArguments": [uv, "run", "--project", str(repo), "lab", "pull"],
        "StartInterval": 60,
        "RunAtLoad": True,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }
    return plistlib.dumps(data).decode()


def install(repo: Path | None = None, uv: str | None = None, agent_dir: Path | None = None, runner=None) -> Path:
    if uv is None:
        uv = shutil.which("uv")
    if not uv:
        raise ValueError("uv isn't on PATH.")
    if repo is None:
        repo = ROOT
    if agent_dir is None:
        agent_dir = Path.home() / "Library" / "LaunchAgents"
    if runner is None:
        runner = subprocess.run

    agent_dir = Path(agent_dir)
    agent_dir.mkdir(parents=True, exist_ok=True)
    plist_path = agent_dir / "com.printlab.pull.plist"
    text = plist_text(repo, uv)
    plist_path.write_text(text)
    runner(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist_path)],
           check=True, capture_output=True, text=True)
    return plist_path


def uninstall(agent_dir: Path | None = None, runner=None) -> None:
    if agent_dir is None:
        agent_dir = Path.home() / "Library" / "LaunchAgents"
    if runner is None:
        runner = subprocess.run

    plist_path = Path(agent_dir) / "com.printlab.pull.plist"
    if plist_path.exists():
        runner(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path)],
               capture_output=True, text=True)
        plist_path.unlink(missing_ok=True)


def cmd_pull(args) -> int:
    from lab.cli import ROOT, project_dir
    pdir = project_dir(args.project)
    if getattr(args, "install", False):
        try:
            p = install(repo=ROOT)
            print(f"Installed com.printlab.pull to {p}")
            return 0
        except Exception as e:
            print(f"Failed to install launchd agent: {e}", file=sys.stderr)
            return 1
    if getattr(args, "uninstall", False):
        try:
            uninstall()
            print("Uninstalled com.printlab.pull")
            return 0
        except Exception as e:
            print(f"Failed to uninstall launchd agent: {e}", file=sys.stderr)
            return 1
    applied = pull(pdir)
    shown = [r for r in applied if not r.get("repeat")]  # a failure already printed last run stays out of the log
    state = _load_state(pdir)
    idle = not applied
    if idle and not state.get("idle"):
        print("No pending requests.")
    for r in shown:
        print(f"{r['id']}: {r['status']} ({r['message']})")
    _save_state(pdir, {**state, "idle": idle, "release": report_release(state.get("release"))})
    rotate_log()
    return 1 if any(r["status"] == "error" for r in applied) else 0


def register(sub) -> None:
    s = sub.add_parser("pull", help="fetch and apply pending phone requests (verdicts, photos) from Pi Hub")
    s.add_argument("--install", action="store_true", help="install launchd agent for 60s pickup")
    s.add_argument("--uninstall", action="store_true", help="uninstall launchd agent")
    s.set_defaults(fn=cmd_pull)
