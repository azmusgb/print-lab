"""The page's data: one read-only projection of a project's records (the same JSON Stage 1B pushes to Local AI)."""
import json

import pytest

from lab import page_index
from loop_fixtures import make_project, minimal_experiment, minimal_question, started


def _verdict(order, strength="clearly"):
    return {"kind": "ranking", "print_runs": [], "order": order, "strength": strength, "about_target": True,
            "marks": [], "witness": None, "witness_override": None, "note": "B is smoother", "by": "owner",
            "lighting": "diagnostic",
            "at": "2026-10-25T10:00:00+00:00", "confirmed": True}


def _project(tmp_path):
    e1 = started(minimal_experiment("E-001", "Q-009"), minutes=40, g=12)
    e1["owner_verdict"] = _verdict([["E-001-B"], ["E-001-A"]])
    e1["status"] = "answered"
    e1["builds"][0]["realization"] = {"feature": "Inner wall", "status": "realized_differently", "same_pairs": [],
                                      "differently": ["E-001-A"],
                                      "variants": {"E-001-A": {"requested": 250.0, "realized": 147.0, "coverage": 0.99},
                                                   "E-001-B": {"requested": 80.0, "realized": 80.0, "coverage": 0.99}}}
    e2 = minimal_experiment("E-002", "Q-009")
    e2.update(status="needs_approval", builds=[{"id": "BLD-002-01", "ok": True, "estimate": {"minutes": 63, "g": 19},
                                                "check": {"status": "needs_approval", "at": "2026-10-25T11:00:00+00:00",
                                                          "guards": [{"code": "per_test_time", "ok": False,
                                                                      "result": "needs_approval",
                                                                      "message": "63 / 45 min per test"}]}}])
    e3 = minimal_experiment("E-003", "Q-009")
    e3.update(status="abandoned", abandoned_reason="replaced by E-002")
    e4 = started(minimal_experiment("E-004", "Q-009"))
    q = minimal_question("Q-009", ("E-001", "E-002", "E-003", "E-004"))
    return make_project(tmp_path, q, [e1, e2, e3, e4])


def test_question_shows_spend_next_estimate_stop_and_evidence(tmp_path):
    ix = page_index.build_index(_project(tmp_path).root)
    q = ix["questions"][0]
    assert q["spent"] == {"minutes": 80, "g": 24} and q["budget"]["minutes"] == 180
    assert q["next"] == {"id": "E-002", "minutes": 63, "g": 19}
    assert q["stop"] == {"kind": None, "text": "continue"}
    assert q["evidence"] == {"informative": 1, "uninformative": 0}


def test_experiment_outcome_validity_and_requested_vs_realized(tmp_path):
    ix = page_index.build_index(_project(tmp_path).root)
    e = {x["id"]: x for x in ix["experiments"]}["E-001"]
    assert e["outcome"] == "supported" and e["validity"]["status"] == "valid"
    assert e["variants"][0] == {"id": "E-001-A", "tab": "1A", "requested": 250.0, "realized": 147.0,
                                "as_asked": False, "unit": "mm/s", "grade": None}
    assert e["usage"] == {"minutes": 40, "g": 12, "minutes_source": "estimate", "g_source": "estimate"}


def test_needs_you_lists_actions_with_commands_most_urgent_first(tmp_path):
    ix = page_index.build_index(_project(tmp_path).root)
    needs = ix["needs"]
    assert [n["id"] for n in needs] == ["E-004", "E-002"]  # a print to judge, then an approval; never the abandoned
    assert needs[0]["action"] == "Judge the print" and 'lab exp verdict E-004 --rank "B>A|A>B|A=B"' in needs[0]["command"]
    assert needs[1]["action"] == "Approve or drop" and needs[1]["why"] == "It would take longer than one test is allowed."
    assert needs[1]["more"] == "63 / 45 min per test"
    assert needs[1]["command"].startswith("uv run lab exp approve E-002 --reason")


def test_index_carries_originals_fingerprints_and_problems(tmp_path):
    p = _project(tmp_path)
    (p.experiments / "E-099.json").write_text('{"record_type": "experiment"}')
    ix = page_index.build_index(p.root)
    assert ix["schema"] == page_index.SCHEMA and ix["project"] == "hex-tile"
    assert ix["records"]["E-001"]["payload"]["id"] == "E-001" and len(ix["records"]["E-001"]["sha256"]) == 64
    assert [x["file"] for x in ix["problems"]] == ["experiments/E-099.json"]
    assert "E-099" not in {x["id"] for x in ix["experiments"]}
    json.dumps(ix)  # plain JSON, nothing else


def test_the_verdict_command_fits_the_test(tmp_path):
    one = started(minimal_experiment("E-010", "Q-009"))
    one["variants"] = one["variants"][:1]
    full = started(minimal_experiment("E-011", "Q-009"))
    full.update(test_kind="full_part", variants=full["variants"][:1])
    p = make_project(tmp_path, minimal_question("Q-009", ("E-010", "E-011")), [one, full])
    cmds = {n["id"]: n["command"] for n in page_index.build_index(p.root)["needs"]}
    assert "--rank A " in cmds["E-010"] and '--accept "yes|no"' in cmds["E-011"]


def test_an_abandoned_experiment_needs_nothing_even_if_its_last_check_blocked(tmp_path):
    e = minimal_experiment("E-012", "Q-009")
    e.update(status="abandoned", builds=[{"id": "BLD-012-01", "ok": True, "estimate": {"minutes": 9, "g": 1},
                                          "check": {"status": "blocked", "at": "2026-10-25T01:00:00+00:00",
                                                    "guards": [{"code": "geometry_blocking", "ok": False,
                                                                "result": "blocked", "message": "3 pieces"}]}}])
    p = make_project(tmp_path, minimal_question("Q-009", ("E-012",)), [e])
    assert page_index.build_index(p.root)["needs"] == []


# The owner's 26 Oct review of the lab page.

def test_a_running_print_says_when_it_is_due_and_reports_no_usage_yet(tmp_path):
    ix = page_index.build_index(_project(tmp_path).root, at="2026-10-25T09:10:00+00:00")
    need = next(n for n in ix["needs"] if n["id"] == "E-004")
    e = {x["id"]: x for x in ix["experiments"]}["E-004"]
    assert need["due_at"] == e["due_at"] == "2026-10-25T09:40:00+00:00"
    assert need["why"].startswith("Printing until about ") and "Then look at: bands" in need["why"]
    assert e["usage"] is None  # the estimate isn't usage until the print ends


def test_a_print_past_its_estimate_is_ready_to_judge(tmp_path):
    ix = page_index.build_index(_project(tmp_path).root, at="2026-10-25T10:00:00+00:00")
    need = next(n for n in ix["needs"] if n["id"] == "E-004")
    assert need["why"].startswith("Look at: bands")


def test_an_acceptance_verdict_carries_its_defects(tmp_path):
    full = started(minimal_experiment("E-011", "Q-009"))
    full.update(test_kind="full_part", variants=full["variants"][:1], status="answered", owner_verdict={
        "kind": "acceptance", "good_enough": True, "blocking_defects": ["hard to separate"], "lighting": "installed",
        "print_runs": ["PR-011-01"], "note": "faces good", "by": "owner", "at": "2026-10-26T13:48:01+00:00"})
    p = make_project(tmp_path, minimal_question("Q-009", ("E-011",)), [full])
    v = page_index.build_index(p.root)["experiments"][0]["verdict"]
    assert v["good_enough"] is True and v["defects"] == ["hard to separate"]


# ---- run-bound figures and labelled usage (blueprint R-11, R-16, R-17; F-07, F-08) -----------------------------

def _rebuilt_while_printing(tmp_path):
    e = started(minimal_experiment("E-009"), minutes=60.0, g=20.0)
    e["builds"][0]["realization"] = {"variants": {"E-009-A": {"requested": 250, "realized": 250}}}
    e["builds"].append({"id": "BLD-009-02", "ok": True, "estimate": {"minutes": 90.0, "g": 30.0},
                        "realization": {"variants": {"E-009-A": {"requested": 250, "realized": 999}}}})
    e["print_runs"][0]["started_at"] = "2026-10-25T09:00:00+00:00"
    return make_project(tmp_path, minimal_question(), [e])


def test_a_running_print_shows_its_own_builds_figures_after_a_rebuild(tmp_path):
    p = _rebuilt_while_printing(tmp_path)
    x = page_index.build_index(p.root)["experiments"][0]
    assert x["due_at"] == "2026-10-25T10:00:00+00:00"  # 60 min from BLD-009-01, not 90 from BLD-009-02
    assert x["estimate"] == {"minutes": 60.0, "g": 20.0}
    assert x["variants"][0]["realized"] == 250
    assert x["shown_build"] == "BLD-009-01"


def test_a_running_print_is_reserved_not_used(tmp_path):
    p = _rebuilt_while_printing(tmp_path)
    x = page_index.build_index(p.root)["experiments"][0]
    assert x["usage"] is None
    assert x["reserved"] == {"minutes": 60.0, "g": 20.0}


def test_usage_says_which_figures_were_observed_and_which_are_estimates(tmp_path):
    e = started(minimal_experiment("E-009"), minutes=60.0, g=20.0)
    e["print_runs"][0]["usage"] = {"actual_minutes": 51.0, "actual_g": None, "usage_source": "printer_log",
                                   "completion_fraction": None}
    p = make_project(tmp_path, minimal_question(), [e])
    u = page_index.build_index(p.root)["experiments"][0]["usage"]
    assert u == {"minutes": 51.0, "g": 20.0, "minutes_source": "observed", "g_source": "estimate"}


def test_after_a_failed_run_and_a_rebuild_the_card_shows_the_build_awaiting_approval(tmp_path):
    e = started(minimal_experiment("E-009"), minutes=60.0, g=20.0)
    e["print_runs"][0]["failed"] = {"at_fraction": 0.2, "note": None}
    e["status"] = "needs_approval"
    e["builds"].append({"id": "BLD-009-02", "ok": True, "estimate": {"minutes": 90.0, "g": 30.0},
                        "check": {"status": "needs_approval", "at": "t", "guards": []}})
    p = make_project(tmp_path, minimal_question(), [e])
    x = page_index.build_index(p.root)["experiments"][0]
    assert x["shown_build"] == "BLD-009-02" and x["estimate"] == {"minutes": 90.0, "g": 30.0}


def test_a_run_whose_build_is_gone_shows_no_build_rather_than_another(tmp_path):
    e = started(minimal_experiment("E-009"))
    e["print_runs"][0]["build_id"] = "BLD-009-77"
    p = make_project(tmp_path, minimal_question(), [e])
    x = page_index.build_index(p.root)["experiments"][0]
    assert x["shown_build"] is None and x["estimate"] is None


def test_usage_labels_scaled_estimates_and_runs_without_a_build(tmp_path):
    e = started(minimal_experiment("E-009"), minutes=60.0, g=20.0)
    e["print_runs"][0]["failed"] = {"at_fraction": 0.5, "note": None}
    e["status"] = "built"
    p = make_project(tmp_path, minimal_question(), [e])
    u = page_index.build_index(p.root)["experiments"][0]["usage"]
    assert u["minutes_source"] == "scaled_estimate" and u["minutes"] == 30.0


def test_the_question_says_how_much_of_spent_is_reserved(tmp_path):
    p = _rebuilt_while_printing(tmp_path)
    q = page_index.build_index(p.root)["questions"][0]
    assert q["reserved"] == {"minutes": 60.0, "g": 20.0}  # already inside q["spent"]


def test_question_status_estimates_from_the_last_good_build(tmp_path):
    from lab.loop.commands import question_status
    e = minimal_experiment("E-009")
    e.update(status="built", builds=[{"id": "BLD-009-01", "ok": True, "estimate": {"minutes": 40.0, "g": 12.0}},
                                     {"id": "BLD-009-02", "ok": False, "error": "slicer failed", "estimate": None}])
    p = make_project(tmp_path, minimal_question(), [e])
    assert "40" in question_status(p, "Q-009")


def _linked(tmp_path, usage=None, bambuddy=None):
    e = started(minimal_experiment("E-009"), minutes=60.0, g=20.0)
    r = e["print_runs"][0]
    if usage is not None:
        r["usage"] = usage
    if bambuddy is not None:
        r["bambuddy"] = bambuddy
    p = make_project(tmp_path, minimal_question(), [e])
    return page_index.build_index(p.root)["experiments"][0]["runs"][0]


def test_a_linked_run_carries_its_print_and_an_unlinked_one_none(tmp_path):
    b = {"print": 25, "archive": 19, "linked": "auto", "at": "2026-10-26T12:00:00+00:00", "status": "failed",
         "started": None, "ended": None, "minutes": 20.0, "grams": 8.4, "failure_reason": "Spaghetti",
         "failed_at_estimate": 0.4, "snapshot_at": "2026-10-26T12:00:00+00:00"}
    r = _linked(tmp_path, bambuddy=b)
    assert r["print"] == {"id": 25, "status_word": "Failed", "minutes": 20.0, "grams": 8.4,
                          "failed_at_estimate": 0.4, "failure_reason": "Spaghetti", "linked": "auto"}
    (tmp_path / "x").mkdir()
    assert _linked(tmp_path / "x")["print"] is None


def test_a_linked_print_still_running_says_printing(tmp_path):
    b = {"print": 26, "archive": 26, "linked": "hand", "at": "2026-10-26T12:00:00+00:00", "snapshot_at": None}
    assert _linked(tmp_path, bambuddy=b)["print"]["status_word"] == "Printing"


def test_entered_on_mac_when_the_usage_source_is_manual(tmp_path):
    u = {"actual_minutes": 5.0, "actual_g": 1.0, "usage_source": "manual", "completion_fraction": None}
    assert _linked(tmp_path, usage=u)["entered_on_mac"] is True
    (tmp_path / "b").mkdir()
    assert _linked(tmp_path / "b", usage={**u, "usage_source": "bambuddy"})["entered_on_mac"] is False


def test_each_usage_figure_is_judged_by_its_own_source(tmp_path):
    e = started(minimal_experiment("E-009"), minutes=60.0, g=20.0)
    e["print_runs"][0]["usage"] = {"actual_minutes": 51.0, "actual_g": 9.0, "usage_source": "bambuddy",
                                   "g_source": "slicer_estimate", "completion_fraction": None}
    p = make_project(tmp_path, minimal_question(), [e])
    u = page_index.build_index(p.root)["experiments"][0]["usage"]
    assert u["minutes_source"] == "observed" and u["g_source"] == "estimate"
    e["print_runs"][0]["usage"] = {"actual_minutes": 51.0, "actual_g": 9.0, "usage_source": "bambuddy",
                                   "minutes_source": "slicer_estimate", "completion_fraction": None}
    (tmp_path / "two").mkdir()
    p2 = make_project(tmp_path / "two", minimal_question(), [e])
    u = page_index.build_index(p2.root)["experiments"][0]["usage"]
    assert u["minutes_source"] == "estimate" and u["g_source"] == "observed"


def test_needs_asks_to_restore_missing_or_changed_build_files(tmp_path):
    """E-026 (5 Nov): built in another checkout, its sliced file wasn't here, so 'Approve or drop' led to a refusal.
    The need names the missing file instead."""
    import hashlib
    art, sliced = tmp_path / "prints" / "a.3mf", tmp_path / "prints" / "sliced" / "a.gcode.3mf"
    sliced.parent.mkdir(parents=True)
    art.write_bytes(b"plate")
    sliced.write_bytes(b"gcode")
    build = {"id": "BLD-099-01", "ok": True, "artifact": "prints/a.3mf", "sliced": "prints/sliced/a.gcode.3mf",
             "artifact_sha256": hashlib.sha256(b"plate").hexdigest(),
             "sliced_sha256": hashlib.sha256(b"gcode").hexdigest(), "check": {"status": "needs_approval", "guards": []}}
    e = {"id": "E-099", "status": "needs_approval", "builds": [build]}
    at = "2026-11-05T12:00:00+00:00"
    assert page_index._needs(e, at, tmp_path)["action"] == "Approve or drop"
    sliced.unlink()
    n = page_index._needs(e, at, tmp_path)
    assert n["action"] == "Restore the build files" and "sliced: file missing" in n["why"]
    assert n["command"] == "uv run lab exp build E-099 --replace"
    sliced.write_bytes(b"other")
    assert "bytes changed" in page_index._needs({**e, "status": "approved"}, at, tmp_path)["why"]
    assert page_index._needs(e, at)["action"] == "Approve or drop"  # without a root nothing is read


# A need's `why` is one plain sentence (Pi Hub's Home shows it, A37 R5); the checker's own lines go in `more`.

E028_GUARDS = [
    {"code": "undeclared_difference", "ok": False, "result": "blocked",
     "message": "geometry mesh differs (E-026-A vs E-028-ANCHOR) — declare it as a dependent adjustment or fix the plan"},
    {"code": "geometry_warning", "ok": False, "result": "info", "message": "E-028-A: thin wall"},
    {"code": "per_test_time", "ok": False, "result": "needs_approval", "message": "95.5 / 45 min per test"},
    {"code": "per_test_material", "ok": False, "result": "needs_approval", "message": "44.1 / 25 g per test"},
    {"code": "question_time", "ok": False, "result": "needs_approval", "message": "115.9 + 95.5 / 180 min for Q-007"},
    {"code": "question_material", "ok": True, "result": "needs_approval", "message": "30 + 44.1 / 200 g for Q-007"}]


def _checked(status, guards, exp_status="built"):
    e = minimal_experiment("E-028", "Q-009")
    e.update(status=exp_status, builds=[{"id": "BLD-028-01", "ok": True, "estimate": {"minutes": 95.5, "g": 44.1},
                                         "check": {"status": status, "at": "2026-11-29T01:00:00+00:00",
                                                   "guards": guards}}])
    return e


def _plain(why):
    """One line, one sentence, and none of the checker's figures or record ids."""
    return ("\n" not in why and why.endswith(".") and why.count(".") == 1 and not any(c.isdigit() for c in why)
            and "E-" not in why and "Q-" not in why and len(why) <= 100)


def test_a_blocked_plan_says_why_in_one_plain_sentence_and_keeps_the_checkers_lines_in_more(tmp_path):
    p = make_project(tmp_path, minimal_question("Q-009", ("E-028",)), [_checked("blocked", E028_GUARDS)])
    [n] = page_index.build_index(p.root)["needs"]
    assert n["action"] == "Fix the plan" and n["command"] == "uv run lab exp check E-028"
    assert n["why"] == "Its versions differ in more than the one thing being tested, among other problems."
    assert _plain(n["why"])
    assert n["more"] == ("geometry mesh differs (E-026-A vs E-028-ANCHOR) — declare it as a dependent adjustment or "
                         "fix the plan; 95.5 / 45 min per test; 44.1 / 25 g per test; 115.9 + 95.5 / 180 min for Q-007")


def test_a_plan_blocked_for_one_reason_names_only_that(tmp_path):
    n = page_index._needs(_checked("blocked", E028_GUARDS[:1]), "2026-11-29T02:00:00+00:00")
    assert n["why"] == "Its versions differ in more than the one thing being tested."


def test_an_approval_says_why_in_one_plain_sentence_and_keeps_the_figures_in_more(tmp_path):
    n = page_index._needs(_checked("needs_approval", E028_GUARDS[3:5], "needs_approval"), "2026-11-29T02:00:00+00:00")
    assert n["action"] == "Approve or drop"
    assert n["why"] == "It would use more filament than one test is allowed, among other reasons." and _plain(n["why"])
    assert n["more"] == "44.1 / 25 g per test; 115.9 + 95.5 / 180 min for Q-007"


# `lab exp check` leaves the status at needs_approval when a re-check comes back rebuild or blocked, and `approve`
# then refuses: the need says the check's reason and offers what it calls for, never "Approve".
STALE = {"code": "stale_build", "ok": False, "result": "rebuild",
         "message": "changed since BLD-028-01: build_spec; `lab exp build E-028 --replace`"}
FAULT = {"code": "geometry_blocking", "ok": False, "result": "blocked",
         "message": "E-028-A: non-manifold: open edges"}


def test_an_approval_whose_recheck_wants_a_rebuild_says_so_and_offers_the_build(tmp_path):
    e = _checked("rebuild", [STALE, E028_GUARDS[2]], "needs_approval")
    p = make_project(tmp_path, minimal_question("Q-009", ("E-028",)), [e])
    [n] = page_index.build_index(p.root)["needs"]  # still shown: it was waiting on the owner
    assert n["action"] == "Run the build" and n["command"] == "uv run lab exp build E-028 --replace"
    assert n["why"] == "Its plan changed after it was built, among other problems." and _plain(n["why"])
    assert n["more"] == "changed since BLD-028-01: build_spec; `lab exp build E-028 --replace`; 95.5 / 45 min per test"
    alone = page_index._needs(_checked("rebuild", [STALE], "needs_approval"), "2026-11-29T02:00:00+00:00")
    assert alone["action"] == "Run the build" and alone["why"] == "Its plan changed after it was built."
    bare = page_index._needs(_checked("rebuild", [], "needs_approval"), "2026-11-29T02:00:00+00:00")
    assert bare["why"] == "It has to be built again before it can print." and _plain(bare["why"]) and "more" not in bare


def test_an_approval_whose_recheck_is_blocked_says_so_and_offers_the_fix(tmp_path):
    n = page_index._needs(_checked("blocked", [FAULT], "needs_approval"), "2026-11-29T02:00:00+00:00")
    assert n["action"] == "Fix the plan" and n["command"] == "uv run lab exp check E-028"
    assert n["why"] == "Its model has a fault that would spoil the print." and _plain(n["why"])
    assert n["more"] == "E-028-A: non-manifold: open edges"


def test_an_approval_blocked_and_over_budget_names_the_blocker_first(tmp_path):
    e = _checked("blocked", [E028_GUARDS[2], FAULT], "needs_approval")
    p = make_project(tmp_path, minimal_question("Q-009", ("E-028",)), [e])
    [n] = page_index.build_index(p.root)["needs"]
    assert n["action"] == "Fix the plan" and n["command"] == "uv run lab exp check E-028"
    assert n["why"] == "Its model has a fault that would spoil the print, among other problems." and _plain(n["why"])
    assert n["more"] == "95.5 / 45 min per test; E-028-A: non-manifold: open edges"


# The same disagreement after approval or a clean check: the status stays approved / ready while the re-check wants a
# rebuild or is blocked, and `lab exp start` refuses anything but ready or approved. The need never offers the start.
STAGED = {"at": "2026-11-29T00:30:00+00:00", "file": "E-028.gcode.3mf"}


@pytest.mark.parametrize("status", ["approved", "ready"])
def test_a_startable_test_whose_recheck_wants_a_rebuild_offers_the_build_not_the_start(tmp_path, status):
    e = _checked("rebuild", [STALE, E028_GUARDS[2]], status)
    e["builds"][-1]["staged"] = STAGED
    p = make_project(tmp_path, minimal_question("Q-009", ("E-028",)), [e])
    index = page_index.build_index(p.root)
    [n] = index["needs"]
    assert n["action"] == "Run the build" and n["command"] == "uv run lab exp build E-028 --replace"
    assert n["urgency"] == 2
    assert n["why"] == "Its plan changed after it was built, among other problems." and _plain(n["why"])
    assert n["more"] == "changed since BLD-028-01: build_spec; `lab exp build E-028 --replace`; 95.5 / 45 min per test"
    assert index["experiments"][0]["staged"] == STAGED  # the record's own field is passed through, not edited
    bare = page_index._needs(_checked("rebuild", [], status), "2026-11-29T02:00:00+00:00")
    assert bare["action"] == "Run the build" and "more" not in bare
    assert bare["why"] == "It has to be built again before it can print." and _plain(bare["why"])


@pytest.mark.parametrize("status", ["approved", "ready"])
def test_a_startable_test_whose_recheck_is_blocked_offers_the_fix_not_the_start(tmp_path, status):
    e = _checked("blocked", [E028_GUARDS[2], FAULT], status)
    e["builds"][-1]["staged"] = STAGED
    p = make_project(tmp_path, minimal_question("Q-009", ("E-028",)), [e])
    index = page_index.build_index(p.root)
    [n] = index["needs"]
    assert n["action"] == "Fix the plan" and n["command"] == "uv run lab exp check E-028"
    assert n["why"] == "Its model has a fault that would spoil the print, among other problems." and _plain(n["why"])
    assert n["more"] == "95.5 / 45 min per test; E-028-A: non-manifold: open edges"
    assert index["experiments"][0]["staged"] == STAGED
    bare = page_index._needs(_checked("blocked", [], status), "2026-11-29T02:00:00+00:00")
    assert bare["action"] == "Fix the plan" and "more" not in bare
    assert bare["why"] == "The check found a problem with this test." and _plain(bare["why"])


@pytest.mark.parametrize("status,check,why", [("approved", "approved", "Approved; then record that it started."),
                                              ("ready", "ready", "Ready to print.")])
def test_a_startable_test_whose_check_is_fine_still_offers_the_start(tmp_path, status, check, why):
    passed = [{**g, "ok": True} for g in E028_GUARDS[2:]]
    n = page_index._needs(_checked(check, passed, status), "2026-11-29T02:00:00+00:00")
    assert n == {"id": "E-028", "urgency": 1, "action": "Send it to the printer", "why": why,
                 "command": "uv run lab exp start E-028"}
    unchecked = minimal_experiment("E-028", "Q-009")
    unchecked.update(status=status, builds=[{"id": "BLD-028-01", "ok": True}])  # a build no check has been stored for
    assert page_index._needs(unchecked, "2026-11-29T02:00:00+00:00") == n


def test_a_guard_without_plain_words_still_gets_a_plain_sentence(tmp_path):
    new = [{"code": "some_new_guard", "ok": False, "result": "blocked", "message": "7 of 9 frobs"}]
    n = page_index._needs(_checked("blocked", new), "2026-11-29T02:00:00+00:00")
    assert n["why"] == "The check found a problem with this test." and n["more"] == "7 of 9 frobs"
    none = page_index._needs(_checked("blocked", []), "2026-11-29T02:00:00+00:00")
    assert none["why"] == "The check found a problem with this test." and "more" not in none


def test_every_guard_that_can_fail_has_plain_words():
    import re
    from pathlib import Path

    from lab.loop import guards
    src = Path(guards.__file__).read_text()
    codes = set(re.findall(r'add\("(\w+)"', src)) - {"geometry_warning"}  # a warning never fails a check
    assert len(codes) >= 18 and codes == set(guards.PLAIN), sorted(codes ^ set(guards.PLAIN))
    assert all(_plain(s[0].upper() + s[1:] + ".") for s in guards.PLAIN.values())


def test_the_fingerprint_changes_when_only_the_derived_words_change(tmp_path, monkeypatch):
    # Pi Hub keeps the index it has when the fingerprint matches (hub/lab.py), so a code change that rewords a need
    # must change the fingerprint or the new words never arrive.
    from lab.loop import guards
    p = _project(tmp_path)
    before = page_index.build_index(p.root, at="2026-10-26T12:00:00+00:00")
    monkeypatch.setitem(guards.PLAIN, "per_test_time", "it would run past the time one test may take")
    after = page_index.build_index(p.root, at="2026-10-26T12:00:00+00:00")
    assert {k: r["sha256"] for k, r in after["records"].items()} == {k: r["sha256"] for k, r in before["records"].items()}
    assert after["needs"] != before["needs"]
    assert after["fingerprint"] != before["fingerprint"]


def test_the_fingerprint_is_the_same_when_only_the_time_it_was_built_differs(tmp_path):
    p = _project(tmp_path)
    one = page_index.build_index(p.root, at="2026-10-26T12:00:00+00:00")
    two = page_index.build_index(p.root, at="2026-10-27T08:30:00+00:00")
    assert one["generated_at"] != two["generated_at"]
    assert one["fingerprint"] == two["fingerprint"] and len(one["fingerprint"]) == 64
