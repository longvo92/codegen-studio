# CodeGen Studio

Compare AUTOSAR MATLAB/Simulink generated-code folders or ZIPs, check RTE/ARXML consistency and patch ARXML, filtering only proven generator noise. Package `compare_tool` (`codegen-studio`).

## Layout
- `compare_tool/`: comparison core (`diff_engine.py`, `scanner.py`, `*_rules.py`), reports (`report.py`), consistency checks (`consistency.py`), `arxml_handler/`, PySide6 viewer `qtviewer/`.
- `docs/architecture.md` owns module ownership, contracts and verification entry points; `docs/cli.md` is the command-line, policy-file and CI reference.
- `resources/help/` holds the in-app user guide (`user_guide.md`, `user_guide_vi.md`) shown by Help → User guide.
- `packaging/` holds the release spec and `release_check.py`; `tests/`, `examples/`.

## Runtime
- Python >=3.8. The comparison core and zipapp are standard-library-only; PySide6 is optional.

## Commands
- Test: `python -m unittest discover -s tests -v`. Lint: `python -m ruff check .`
- CLI smoke: `python -m compare_tool <old_gen> <new_gen> --report <temporary-output.html>`
- Build: `.\build.ps1` (`-Pyz` or `-PyzOnly`). Release gate: `packaging/release_check.py`.

## Invariants
- Treat every unproven difference as a real change. Never turn scan, read, parse or comparison failures into empty, identical or clean results; fail explicitly.
- Verdicts are `identical`, `comment-only`, `ignorable-only`, `real-change`, `added`, `deleted` and `error`. Noise filtering hides only proven generator noise and never alters verdicts, counts or raw report data (the raw-result invariant); every noise rule is tested against nearby real changes.
- CLI, viewer, HTML and other reports interpret results the same way (shared comparison and view-model decisions).
- Exit codes: `0` clean, `1` real changes or configured consistency failures, `2` incomplete or error, in every mode; nothing suppresses them.
- The comparison core runs without a GUI; viewer dependencies stay optional and lazily loaded. HTML reports are self-contained and work offline.
- Never overwrite a published version or artifact; `compare_tool.__version__` and `CHANGELOG.md` move together on an authorized release.

## Vendored ARXML engine
`compare_tool/arxml_handler/` is vendored from the standalone `arxml_handler` repository (github.com/longvo92/arxml_handler), which is the source of truth: S/R features and engine fixes land there first and are copied here. Do not fix the engine here without porting the fix upstream. The package must stay Python 3.8 compatible and imports nothing from `compare_tool` except `from .. import APP_NAME, __version__` (`tests/test_arxml_vendor_boundary.py`).
Allowed adaptations (everything else must match upstream; `packaging/check_vendored.py` undoes exactly these and reports every other difference):
- relative imports instead of flat module imports;
- `APP_NAME` and `__version__` from the package in the plan header of `diff_engine.py`, instead of upstream's literal tool name and version;
- the user-facing word "Undo" instead of "Revert Last Apply";
- `patch_engine.apply_patch` split into `prepare_patch` (validated output, no write; used by `fix_suggestions`) and a thin `apply_patch`; the report-export functions of `patch_engine` (`save_report` and helpers) are not vendored;
- local-variable annotations that keep mypy quiet (never evaluated);
- the package `__init__.py`.
Check after every sync: `python packaging/check_vendored.py <path-to-arxml_handler-checkout>` (exit 1 lists the drift; the checkout must contain every engine module, so it must include the architecture additions the copy was derived from). Set `ARXML_HANDLER_DIR` to run the same check inside the unit tests.

## User documentation
`resources/help/user_guide.md` (shown by Help → User guide) and its translation `user_guide_vi.md` are a **user manual** of the desktop viewer, not a change log or a design note. `README.md` is a short landing page; `docs/cli.md` is the CLI reference; `CHANGELOG.md` and `docs/architecture.md` hold history and maintainer detail.
- Write for someone using the app, in task order (Code Check, Auto Fix, Compare, settings). Name menus and buttons exactly as the GUI shows them (check `qtviewer/app.py` and the Vietnamese labels in `qtviewer/vi.py`). Give the steps and the result; skip how it works inside.
- A feature or fix updates the guide only when it changes what a user does or sees, and then in the section where a user would look for it, as a rewritten sentence or bullet. Never append a "new in version X" paragraph, and never document cosmetic or incidental behaviour (tooltips, colours, default widths, menu order). If a user would not look it up or would notice it unaided, leave it out; a changelog bullet is the place for it.
- Keep out of the guide: module and class names, algorithms, thresholds a user cannot set, test or CI facts. Those belong in `docs/architecture.md`. CLI flags and exit codes belong in `docs/cli.md`; the guide only points to it.
- Keep it short: one fact once, no repeated warnings. When adding a feature, look for text to merge or delete, so the guide does not only grow.
- Change the Vietnamese guide in the same PR, with the labels from `qtviewer/vi.py`. The only translated docs are the two guides; `README.md` and `docs/` are English and follow `~/.claude/rules/docs.md`.
- Write Markdown files with the Write or Edit tool, not shell heredocs: backslashes get mangled.

Working rules live in the owner's global instructions.
