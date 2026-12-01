"""The pages print-lab draws take their colours, sizes and spacing from the kit: the kit's literals check
(tools/ui/literals.mjs, Pi Hub amendment A22 1.5) counts what was written by hand, and .kit-literals-baseline.json holds
today's count so it can only fall. Skipped where node isn't installed."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "tools" / "ui" / "literals.mjs"
BASELINE = ".kit-literals-baseline.json"
FOLDERS = ["tools/camera_fit", "tools/fusion"]  # the command in CLAUDE.md names the same two
PAGES = ["tools/camera_fit/index.html", "tools/fusion/ParamsPanel/palette.html"]


def check(cwd):
    if not shutil.which("node"):
        pytest.skip("node isn't installed")
    return subprocess.run(["node", str(CHECK), *FOLDERS], cwd=cwd, capture_output=True, text=True, timeout=60)


def test_the_pages_match_the_baseline():
    r = check(ROOT)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "match the baseline" in r.stdout, r.stdout + r.stderr


@pytest.mark.parametrize("page", PAGES)
def test_a_colour_written_by_hand_fails(tmp_path, page):
    # palette.html has no finding today, so it isn't in the baseline: a file the baseline doesn't know starts at zero.
    for folder in FOLDERS:
        shutil.copytree(ROOT / folder, tmp_path / folder)
    shutil.copy(ROOT / BASELINE, tmp_path / BASELINE)
    assert check(tmp_path).returncode == 0  # the copy itself matches, so the failure below is the edit's
    with open(tmp_path / page, "a") as f:
        f.write("<style>.by-hand { color: #1a2b3c; }</style>\n")
    r = check(tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"{page}: colour 1, the baseline says 0" in r.stderr, r.stdout + r.stderr
