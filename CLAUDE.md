# print-lab

- **Read the Home Platform design contract before any UI work**: appliance-ui `DESIGN.md`
  (https://github.com/azmusgb/appliance-ui/blob/main/DESIGN.md). Read it at the start of the task, not from memory or
  from this summary. Pi Hub's baseline and its approved amendments win where they differ. If you can't open it (no
  network, no access), say so and stop before changing a screen. This covers anything here with a screen, such as the Fusion parameters panel (`tools/fusion/ParamsPanel/`) and the
  blueprint report (`docs/blueprint/`). Print lab's pages in Pi Hub are Pi Hub's, and follow the same contract there.

## Checks
- `uv sync && uv run pytest` before every PR; paste the counts. It needs nothing running: tests refuse the network and
  writes into the checkout (`tests/conftest.py`), and the tests marked `slow` need OpenSCAD or Bambu Studio.
- `uvx ruff@0.8.4 check lab tools` must stay clean (undefined names, unused imports and variables; settings in
  `pyproject.toml`). GitHub Actions runs it and `uv run pytest -m "not slow"` on every PR
  (`.github/workflows/checks.yml`).
- The kit's literals check (`node tools/ui/literals.mjs tools/camera_fit tools/fusion`, held by
  `tests/test_kit_literals.py`) compares the pages with `.kit-literals-baseline.json`: a colour, size, spacing, radius,
  shadow, duration, layer or private name written by hand may not be added; one that is removed lowers the baseline in
  the same PR (run it with `--write-baseline`). Adding to `.kit-literals-allow.json` needs a sentence in the PR saying
  why.
- If a change makes an existing test wrong, change that test in its own commit and say why. Never loosen or delete an
  assertion to get a pass.
- Branch off `main` and open a PR. Never push to `main`.

## Print and CAD work
- Run Python from the repo root (checkout or worktree) with `uv run python` (needs `lab.design.families`).
- Never queue or start a print job unless asked. Bambuddy queue items use `manual_start: true`; keys are never printed (see `.claude/skills/rift-tile-print/references/bambuddy-queue.md`).
- The same holds for every step that hands a file to the printer's side or records what the owner did. Run one only
  when the owner asks for that step by name: `lab exp send` (opens the checked build in Bambu Connect), `lab exp stage`
  (uploads it to Bambuddy for Pi Hub to start), `lab exp start`, `approve` and `verdict` (the owner's own records), a
  Bambuddy queue request, and `lab pull --install` (a launchd agent). Building, slicing, checking and reading are
  yours: `lab exp build`, `lab exp check`, `lab slice`, `lab gcode`, `lab status --no-printer`.
- Single RIFT tile (faceted_hex seed 3): use the `rift-tile-print` skill. Back-to-back pair: use `hex-tile`.
- Check a model in its real standing orientation before slicing (see the skill's G-code checks).
