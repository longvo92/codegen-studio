---
name: sync-arxml-vendor
description: Sync the vendored ARXML engine (compare_tool/arxml_handler/) with the upstream arxml_handler repository and re-run the drift check. Use when upstream changed, check_vendored.py reports drift, or SYNCED_FROM needs updating.
disable-model-invocation: true
argument-hint: "[path to arxml_handler checkout]"
---

# Sync the vendored ARXML engine

Upstream (`github.com/longvo92/arxml_handler`) is the source of truth; this repo holds an adapted copy. The allowed adaptations and the sync contract are in `AGENTS.md` → "Vendored ARXML engine". Read that section first; do not restate it here.

`$ARGUMENTS` is the arxml_handler checkout; default `../arxml_handler` (sibling folder). **Never switch branches, reset or clean that checkout** (it may hold uncommitted work); read it only through `git -C <checkout> ...`.

## Steps

1. **Fetch and pick the upstream state.**
   ```bash
   A=<arxml_handler checkout>
   git -C "$A" fetch origin
   git -C "$A" merge-base --is-ancestor origin/dev/sr-architecture-additions origin/main && echo merged || echo not-merged
   ```
   - `not-merged`: `TREE=$(git -C "$A" merge-tree --write-tree origin/dev/sr-architecture-additions origin/main) || exit 1` (non-zero means a conflict upstream: stop and report it), then `REF="$TREE"`.
   - `merged`: `REF=origin/main`, and the `AGENTS.md` instructions drop the merge-tree step: say so in the report.

2. **Check.** `python packaging/check_vendored.py "$A" --ref "$REF"`
   - Exit `0`: no drift. If upstream moved (new SHAs), only update `SYNCED_FROM` (step 5) and stop.
   - Exit `2`: input unreadable (bad ref, not a repository). Stop and report the message; do not guess.
   - Exit `1`: drift. Continue.

3. **Decide the direction per drifted module** (read the printed diff, do not assume):
   - Upstream is newer: bring it in (step 4).
   - The vendored copy has a fix upstream lacks: **stop**. The fix must land upstream first (separate repo and PR); tell the user, do not edit the engine here to make the check pass.

4. **Bring upstream in.** For each drifted module, take `git -C "$A" show "$REF:./<module>.py"` (modules are flat in the upstream root) and re-apply exactly the allowed adaptations: relative imports; `APP_NAME` / `__version__` in `Plan.report`; "Undo" wording in `file_transaction.py`; no `save_report` helpers in `patch_engine.py`; the `proof_nodes` local annotation. `compare_tool/arxml_handler/__init__.py` stays package-specific. Edits to those files prompt for confirmation through the project hook; that is expected during a sync.
   Re-run step 2 until exit `0`. Any remaining difference is not an allowed adaptation: fix the cause, never extend `check_vendored.py` to tolerate it.

5. **Record the sync.** Update `SYNCED_FROM` in `packaging/check_vendored.py` and the "Synced from:" line in `AGENTS.md` (branch, SHAs, and whether `dev/sr-architecture-additions` is now merged; if so also switch the command block to `--ref origin/main`).

6. **Verify.**
   ```bash
   ARXML_HANDLER_DIR="$A" ARXML_HANDLER_REF="$REF" python -m unittest tests.test_check_vendored tests.test_arxml_vendor_boundary -v
   python -m pytest -q tests/arxml_handler
   python -m unittest discover -s tests
   python -m ruff check .
   python -m mypy compare_tool
   ```
   `tests/arxml_handler` needs `lxml`; if it is missing, say that part was not run. Upstream behaviour changes that alter Auto Fix output also need `CHANGELOG.md` and, only if a user sees it, the guides.

7. **Deliver** per the global Git rules (`dev/sync-arxml-vendor`, `build: sync vendored ARXML engine to <sha>`, PR, review, merge). Stage files by name.

Report: upstream SHAs, modules that changed, anything that had to wait for an upstream PR, and the checks that did or did not run.
