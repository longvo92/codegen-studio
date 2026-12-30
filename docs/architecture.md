# Architecture

[AGENTS.md](../AGENTS.md) · [Contributing](../CONTRIBUTING.md)

The CLI, HTML report and Qt viewer share one scan result. The core and zipapp support Python 3.8+ using only the standard library; Qt is optional and loaded lazily.

## Components

Paths are relative to `compare_tool/`.

| Module | Responsibility |
|---|---|
| `main.py` | Arguments, front-end selection (one function per mode: current-tree check, viewer, terminal compare) and exit codes |
| `textreport.py` | Terminal text rendering of a scan: summary, per-model Overview, current-tree consistency block and `--no-report` diagnostics; no scanning, writing or exit codes |
| `scanner.py` | File discovery/comparison (pairs are compared in worker processes from 50 pairs up when the caller passes `workers`; results and order unchanged), move pairing and semantic rollups |
| `diff_engine.py`, `linediff.py` | Two-pass diff, patience matching, hunk classification and verdicts |
| `c_rules.py`, `arxml_rules.py`, `a2l_rules.py` | Language noise rules and semantic extraction |
| `c_syntax.py` | Position-preserving C comment masking, function discovery and shared direct-call inventory |
| `langspec.py` | Comment/string grammar and safe whitespace shadows |
| `userrules.py` | Custom noise rules: file formats, three rule types, layers, guards and the truth-shadow engine |
| `filepair.py` | Conservative Added/Deleted file pairing |
| `consistency.py` | Old/new advisories and opt-in CURRENT RTE/ARXML checks |
| `view_model.py`, `funcname.py` | Shared labels, aligned rows, muting and object captions |
| `report.py`, `serialize.py` | Offline HTML (`write_report` is the single export path for CLI and viewer), shared model Overview, JSON and SARIF |
| `fileio.py` | Atomic output writes (temp file + replace, LF line endings) |
| `gitsource.py`, `gitgraph.py`, `zipsource.py` | Git history, graph lanes, read-only snapshots and safe temporary ZIP extraction |
| `sources.py` | What a compare source is: `SourceSpec` (folder, ZIP or Git revision), `resolve` to a folder, `classify_pair` for the Open dialog's two texts; shared by CLI and viewer |
| `theme.py`, `resources.py` | Shared color roles and optional packaged assets |
| `qtviewer/` | Qt UI, worker, models and rendering; the only Qt-dependent package. |

## ARXML patch engine and Auto Fix

The optional lxml-backed engine lives in `compare_tool/arxml_handler/` (ported
from arxml_handler at `4e27ad9`). It uses the complete AUTOSAR identity and
namespace-aware XML instead of Compare's noise rules: planning, pre-write
validation, Master locking, rollback and in-session undo. It has no user
interface of its own; CLI and GUI reach it only through Auto Fix (below). In Qt,
`CodeCheckPage` is the one writer: `plan_auto_fix` runs on a `TaskWorker` after
every check, **Auto Fix (N)** runs `apply_auto_fix` and **Undo** runs
`undo_auto_fix` on a worker, each followed by a recheck.
`MainWindow._may_write_arxml` allows a write only while no compare scan, Git
checkout or check runs; while it writes, Compare and its docks are disabled and
closing waits. A record left in `recovery_required` keeps the window open on Code
Check until Undo restores it; a completed write needs no prompt.

`fix_suggestions.py` provides standard-library finding guidance. With lxml and
explicit repair inputs, it stages checker files and the exact prepared patch in a
temporary tree. Rechecking with the original policy and scope must remove the
specific failure without new failures. The new access must match the checker
call's owner, full references and expected mode, with a matching planned operation.
Auto Fix revalidates that result before writing. Code Check reruns after Auto Fix or Undo;
a Compare result overlapping the written folder is marked stale.

Auto Fix is the one entry point for writing a repair from the CLI (and, from Phase 4,
the GUI): `plan_auto_fix(root, check, ...) -> AutoFix` targets every FAIL finding with
`category == 'codegen'` (`codegen_failures`) and is all-or-nothing. It is available
only when every target is a `candidate`, `assess_auto_fix` produced a valid plan
whose copy-check adds no FAIL, and every target is in `assessment.related`;
otherwise `blockers` holds one message per cause. Rule violations and WARN
findings never block it. `writable=False` (ZIP or Git revision) blocks it.
`apply_auto_fix` refuses when the SHA-256 fingerprint of CURRENT's `.c`/`.arxml`
changed since planning, then writes the whole validated plan through
`apply_patch` (`file_transaction`: one transaction, rollback on failure) and
returns the `PatchResult`. `undo_auto_fix` restores bytes and timestamps. A plan
is used once. `main._run_current` prints `AutoFix.summary()` and the blockers for
every `--check-current`; `--auto-fix` applies it, reruns the check, and passes the
`auto_fix` block to `serialize.build_current`.

`fix_sources.py` (standard library) finds those inputs for `assess_auto_fix`, the
viewer and Auto Fix. The model and Model version come from the header of the
failing call's C file; Master is the one CURRENT folder defining the failing runnables;
Source is `<Model>_autosar_rtw` ARXML with the same Model version (newest stamp wins)
plus the shared dictionary ARXML beside it, found in `repair.codegen_root` or by a
bounded search around CURRENT, never an architecture export. Every miss is a message,
never a guess. The chosen files are copied to a private staged folder, because the
patch engine reads Source again before writing; the viewer keeps it while a plan or
write uses it and keeps the last Master for Undo. `naming.py` holds the model-ownership
rule shared with `report.py`. The `repair` config section (`codegen_root`, `xsd`) never
invalidates a check.

## Data flow

1. Source adapters materialize folders, ZIPs or Git snapshots as directories. The CLI reads `--baseline-rev` / `--current-rev` through the same read-only Git source.
2. `scanner.scan` compares file pairs through `diff_engine.compare_pair` and attaches semantic data.
3. Move pairing and semantic rollups enrich the raw result.
4. CLI, HTML, JSON/SARIF and viewer consume that result.

Git uses `git archive` without changing HEAD, index or working files. ZIP extraction rejects unreadable/empty archives, path traversal, archives above 4 GiB uncompressed and members over 1 MiB with a compression ratio above 1000, then cleans temporary directories. HTML, JSON and SARIF files go through `fileio`, so a failed write never leaves a partial file.

## Comparison contracts

- Unexplained differences remain real; scan/read/compare failures produce errors.
- Verdicts: `identical`, `comment-only`, `ignorable-only`, `real-change`, `added`, `deleted`, `error`.
- `diff_engine._status_of` owns verdict decisions; `scanner.FOLDABLE` permits only comment/noise folding. Filters never change raw verdicts, counts or exports.
- `scanner.scan` returns a dict keyed by relative path. Records contain `status`, `hunks`, `renames`, `notes` and `binary`; applicable records add `ifaces`, `swc`, `rte` or `a2l`.
- Hunk `old_range` / `new_range` coordinates are zero-based, end-exclusive indexes into raw file lines, never shadow or rendered rows.
- File moves add `moved_from` / `moved_to`, `move_status` and `move_similarity`. Original Added/Deleted verdicts remain.

## Diff and noise safety

Both passes use `linediff.hunks`, with patience anchors and exact gap matching:

1. **Truth:** compare normalized shadows while preserving literals and significant Python/YAML indentation. Remaining differences are real.
2. **Display:** diff raw lines. In C files with real changes, preserve line pairs matched by the shadow and diff raw text within the gaps. Classify raw differences on matched pairs independently of nearby code changes. Non-real hunks receive a single-rule kind, or `mixed` when several rules are needed.

Hunk kinds are `real`, `moved`, `comment`, `rename`, `uuid`, `timestamp`, `sw-version`, `description`, `whitespace`, `custom` and `mixed`. A `custom` hunk also carries `rule`, the name of the one custom rule that explains it; adjacent hunks of different rules are not merged, a built-in kind wins the label when both explain a hunk, and a hunk needing several rules stays `mixed`. Custom noise only ever gives `ignorable-only`, never `comment-only`.

Generated renames require a verified one-to-one mapping between names each file declares itself (`c_rules._own_names`; types, members, extern objects, macros and includes belong to other files). In a block or a `for` initializer, `T *p` can be multiplication. An unqualified unknown type therefore cannot prove that the file declares `p`. Function callees need matching generated checksum roots. Reorders remain real changes: textual scalar dependencies cannot prove the absence of volatile effects, pointer aliases or macro aliases. Moved-block labels remain available.

Custom rules (`userrules.py`) are grouped by file format (masks match the file's base name). A `RuleLayer` is one source (`settings` or `project`); `compile_layers` returns the enabled rules in layer order and warns on a reused name with a different definition, while `merge_layers` serves `--export-config`. The truth shadow is built by `diff_engine._shadow` (the ruleset's comment, noise and whitespace chain) wrapped in `userrules.truth_shadow`: `replace` rules rewrite the text first, then the shadow is read, then `line` and `block` rules blank the shadow lines they matched on the raw text by index (the shadow keeps the raw line count). Hunk labels (`_build_variants`) and the Settings Test button use the same engine. Guards skip a rule for one file and record `(rule, reason)`: a replacement that changes the line count, a rule that rewrites or ignores more than half of a file with at least three non-blank lines (`MAX_SHARE`, `MIN_GUARDED_LINES`), a replacement that changes how an untouched line is read as comment or string (the containment guard; `shadow` is passed as a callable so `userrules` never imports `diff_engine`), and block markers that do not pair up. `compare_pair` stores them as `rule_skips` (`rule`, `side`, `reason`, BASELINE first) plus a string note; a skip never changes a verdict, count or exit code, and a skipped file is judged without that rule.


## Consistency

`consistency.py` derives advisory regeneration findings from the raw comparison. CURRENT checking runs when requested by CLI or the viewer's independent Code Check workspace. HTML does not include CURRENT findings. JSON and SARIF do: `serialize.current_check_block` builds the block for `--check-current` and for comparisons with `--check-consistency`, and `consistency.finding_location` / `finding_detail` give the terminal, JSON and SARIF the same location and message for each finding.

`c_syntax.scan_calls` supplies both CURRENT checking and comparison RTE summaries. It excludes declarations, definitions, literals and member-pointer calls, but retains calls with unknown ownership for explicit coverage reporting. It does not expand macros or resolve conditional compilation. Implicit S/R API names must match the resolved runnable's declared name or generated symbol; a port/data suffix alone is insufficient.

CURRENT policy also checks configured NVM/DEM interface packages through runnable server-call-point and required-port references, plus forbidden direct function calls in C bodies. All nine finding rules share `rules` severities in YAML/JSON. Scan and input errors stay fatal. Package policy checks interface package placement. `CurrentTreeCheck` supplies both CLI and Code Check with separate records for coverage limits, regex exclusions, skipped findings, scoped exceptions and unchecked items. Verdicts and exit codes use the findings and existing coverage rules; statuses are `PASS`, `FAIL`, `INCOMPLETE` and `NOT CHECKED`, and coverage records never create a status of their own. `consistency.RULE_CATEGORY` is the single source of checker rules: each is `codegen` (C/ARXML disagreement) or `rule` (configured policy), `_CHECKER_RULES` derives from it, and `_classify` stamps `category` on every finding (`input` for scan/input findings) for the terminal, JSON and SARIF.

`qtviewer/codecheck.py` owns Code Check's one source (`set_source`: File > Open, Git compare, Recent sources, drops and launch arguments all reach it through `MainWindow.open_sources`; a source opened during a check or a write is queued and checked right after it, never interleaved; scope comes from Settings `code_check.exclude` / `ignore_regex`), result filtering, the four-column findings table (`_columns`; IGNORED/EXCEPTION/SKIPPED behind **Show ignored**, the Auto Fix mark from `AutoFix.fixes`) and source inspection; coverage totals stay in terminal/JSON. `CodeCheckWorker` in `qtviewer/worker.py` loads the same config and calls `current_tree_check` on a background thread. `CodeCheckWorker` only reads a folder: `open_sources` unpacks ZIPs and Git snapshots once into the window's session scratch, which lives until the window closes. Compare and Code Check retain independent state; switching views does not rescan or change results. `MainWindow` has one workspace: a `QStackedWidget` (Compare page: banner and `DiffPane`; Code Check page: verdict, findings) switched by `view_tabs` and **View**, with three `QDockWidget` panels (`files_dock`, `changes_dock`; `evidence_dock` over `CodeCheckPage.panels()`). Each view saves its own `saveState(LAYOUT_VERSION)`, restored on switch and kept in `window-state.json` `layouts`; an Auto Fix write disables the compare page and its docks. Closing waits for active workers before cleaning their sources. Source inspection reuses Compare's `DiffEditor`, `CodeHighlighter` and syntax/theme roles; full-file highlighting preserves multiline lexical state and the gutter marks the finding line.

`--check-current` bypasses diff/HTML and checks one source. `CurrentTreeCheck` owns consistency status/exit codes; `main._exit_code` combines them with comparison results:

| Result | Exit |
|---|---|
| Clean | 0 |
| Real changes or enabled consistency failures | 1 |
| Input/scan/parse/output error or missing required input | 2 |
| Unchecked coverage | Reports `INCOMPLETE` without changing the exit code |

Checks preserve full runnable/SWC identity, SYMBOL/prefix and access references; orphan matching is per runnable. YAML supports the existing settings; JSON adds scoped mappings/exceptions. See the [command-line reference](cli.md#consistency-check) for policy and coverage boundaries.

The shared `c_source.py` lexical view handles C line splicing before comments/literals and maps findings back to physical source lines. Direct-call inspection excludes declarations and recognizes parenthesized function names. Scanner file contents and move counters are reused within a run; interface/SWC summaries share parsed XML trees.

## Shared presentation

| Decision | Owner |
|---|---|
| Hunk display mode and character spans | `view_model.mode_of`, `char_span` |
| Alignment and muting | `view_model.aligned_rows`, `mute_rows` |
| Muting categories, F7/F8 stops, file navigation | `hunk_category` (`real`, `moved`, `comment`, `minor`, `rule:<name>`), `FOLDABLE_CATEGORIES`, `stop_indexes`, `has_visible_change`; `real` and `moved` can never be muted |
| Custom-rule labels and usage | `hunk_label`, `rule_tally` (first sight over sorted paths) |
| AUTOSAR labels | `view_model.SWC_DISPLAY` |
| Model grouping and counts | `report.model_overview` |
| Function/object captions | `funcname.enclosing` |
| Filter language (Files tree, Code Check, report) | `search_query.parse`; the report runs its ES5 port `report_assets.SEARCH_QUERY_JS`, and both must pass `tests/data/search_query_vectors.json` (`test_search_query.py`, `test_search_query_js.py` with `node`). Filtering only hides rows |
| Color roles | `theme.py` |

`scan(workers=1)` is in-process by default: a caller opts in with `scanner.configured_workers()` (CPUs the process may use, at most 8, capped by `COMPARE_TOOL_SCAN_WORKERS`), as the CLI and the viewer do. Library scripts that opt in need an `if __name__ == "__main__":` guard, because workers are started with the `spawn` method on every platform and each one re-imports the script. `_PairCompare` hands pairs to the pool lazily, in sorted order, as results are consumed: the raw bytes (old plus new file, read when a pair is about to be submitted) of the pairs in flight stay under `_POOL_INFLIGHT_BYTES` (64 MiB; a larger pair starts only when nothing else is in flight), and a pair over `_POOL_MAX_PAIR_BYTES` (32 MiB) is compared in the calling process as a barrier: nothing after it is submitted until it is done, so it never overlaps worker memory. A scan that does not finish (Ctrl+C, a progress callback that raises) cancels the pending futures and terminates the workers (`terminate_workers` on Python 3.14+, the executor's process table before that) instead of waiting for the pairs they run (a worker killed part-way through sending a large result can leave shutdown waiting on Python 3.8 to 3.13; see `_terminate_workers`). A pair a worker could not finish for lack of memory is redone in the calling process only after the other in-flight pairs have finished. `_PairCompare` separates a dead pool (`BrokenProcessPool`, or a failure while starting or feeding it: every pooled pair not yet returned is redone in the calling process) from one failed future (only that pair is redone, the pool stays). `scan(diagnostics=[])` appends one `PoolOutcome(workers, redone, failure)`; the CLI prints `warning: worker processes failed (...)` and `--no-report` prints `Workers: N, redone in-process: K`, the viewer shows a status-bar note, and the release workflow asserts `redone in-process: 0` on `packaging/pool_smoke.py` trees (240 pairs, two workers) for both artifacts. Results, verdicts and exit codes never depend on the pool.

Keep these decisions outside renderers. Viewer scans run in `qtviewer/worker.py` on a `QThread`; Qt-free models remain importable without PySide6. Creating any worker hands cyclic garbage collection to a GUI-thread timer (`worker.gui_thread_gc`): a cycle holding Qt objects must never be freed on a worker thread. Avoid closures over windows in signal connections. Exports use the raw scan.

`compare_tool/config.py` owns the versioned YAML settings shared by viewer and opt-in CLI `--config`. `config.SettingsStore` is the one headless settings store (the personal file, the settings in use, and `save_section` for single-key saves that never write launch overrides); `qtviewer/settings.py` holds `Preferences` and the Settings dialog, which edits a draft of it; `qtviewer/policy_editor.py` edits the embedded checker policy as structured fields; `qtviewer/formats_editor.py` edits `compare.file_formats` (file formats, rules, Test via `userrules.preview`, import/export) and lists the launch's `--rules` layer read-only. Schema 2 settings add `compare.file_formats` and `display.muted_rules` and drop `compare.custom_rules`; `config.validate` upgrades a schema 1 file silently. `MainWindow` compiles the settings layer plus the launch's project layer (never written into the settings) and keeps one toggle per rule in `display.muted_rules`. `qtviewer/shell.py` owns the application shell (`AppShell`: menu bar helpers, Recent sources, geometry) and `WindowState`, the machine-local `window-state.json` beside `settings.yaml`; it never enters the portable config, and an unreadable state file only resets the window. Menu-bar quick switches save one key through `SettingsStore.save_section`, so launch overrides stay in memory. PyYAML is optional for the comparison core and bundled for packaged config use. `qtviewer/i18n.py` binds GUI text to a Vietnamese catalog. Structured messages keep their English string value for CLI and reports and expose templates and values for translation in the viewer. Language and display changes render existing results without running either worker again.

Help shows the guide from `resources/help/user_guide.md` (Vietnamese: `user_guide_vi.md`, chosen by the GUI language) through `resources.guide_text`, and About from `qtviewer/dialogs.py`. `resources.doc_text` reads the changelog from the checkout, frozen executable assets, or package data inside the zipapp. The packaging spec bundles `resources/help`, so Help and Release notes work offline.

`main.viewer_requested` selects the front end. `main.main` wraps every non-viewer run: `KeyboardInterrupt` prints `!! interrupted: compare incomplete` and an unexpected `Exception` prints its traceback, both returning exit 2 (exit 1 is reserved for real changes); `SystemExit` passes through and the viewer keeps its own crash handling. `packaging/entry.py` returns that code as the process exit code. `run_compare` removes stale target HTML before scanning; write failures preserve terminal results and exit 2. Full report rendering returns HTML plus diagnostics internally; the string-returning builder remains available. Source rendering failures retain partial HTML with a global incomplete banner and force CLI exit 2, including JSON exit metadata; GUI export reports the incomplete output. Raw scan verdicts/counts remain unchanged. `--no-report` skips HTML and leaves existing reports untouched. `summary_lines` and `diagnostic_lines` consume the raw scan without changing results.

The Qt Git picker pages topological history from resolved tips. For a subfolder,
the worker builds a literal path-scoped DAG once per set of tips. Merges are
checked against their original first parent. Lanes use projected edges across
hidden rows, and commit metadata retains the original parent SHAs. `open_sources` resolves
both sources through `sources.resolve` on one worker (synchronously when both are plain folders), then
passes their directories to the ordinary scan; `self._request` is the only record of what was opened. Completed Git snapshots are cached by repository, commit and
folder and kept until the window closes.

## Verification

For code changes:

```powershell
python -m unittest discover -s tests -v
python -m ruff check .
python -m mypy compare_tool
python -m compare_tool tests/fixtures/demo/old tests/fixtures/demo/new --report "$env:TEMP\codegen-smoke.html"
```

The demo contains real changes, so its comparison exits 1. Verify affected viewer behavior with a rendered check; skipped Qt tests do not prove execution. Noise-rule tests must prove noise-only classification and preservation of a nearby real change. Semantic changes need added/removed/modified cases; schema changes need compatibility/error coverage.

## Build and release

```powershell
.\build.ps1 -Pyz
.\build.ps1 -PyzOnly
```

The first builds the Windows executable and CLI zipapp; the second builds only the zipapp. See [GUI resources](../resources/README.md) for packaged assets.

For an authorized release, bump `compare_tool.__version__`, date the changelog section and empty `[Unreleased]`. Run `python packaging/release_check.py X.Y.Z`, merge the version change, then run `release.yml` from `main`. The workflow verifies tests/builds and refuses existing tags; publishing requires `publish=true`.
