# User Guide

CodeGen Studio opens on **Code Check**: open one folder or ZIP of AUTOSAR generated code and it lists
every place where the C code and the ARXML disagree. **Auto Fix** repairs the missing ARXML
declarations. **Compare** shows what changed between two generations. Switch views under the menu
bar, with **View** or with **Ctrl+1** (Code Check) and **Ctrl+2** (Compare).

## Quick start

1. **File → Open…** (**Ctrl+O**), enter or browse to CURRENT (a folder or ZIP) and press **Check**, or drop
   a folder or ZIP on the window. Code Check runs at once.
2. Read the findings. Select a row to see the code in **Source**; hover it for the reason.
3. If **Auto Fix (N)** is enabled, press it to repair all codegen errors in one step.
4. To compare two generations, fill **Compare with** in the same dialog. **Export report…** (**Ctrl+E**) saves an offline HTML report;
   its filter can also **Search in changed lines**.

## Code Check

Code Check validates one CURRENT snapshot; no BASELINE is needed. Opening two folders, or a Git
compare, checks CURRENT too and shows the findings first. **Run** (**F5**) checks again.

Select a finding to read the full **Problem** below the table and inspect its **Location** in **Source**.

| Type | Meaning | What to do |
|---|---|---|
| Codegen error | C and ARXML disagree | Run **Auto Fix**, or fix the ARXML or regenerate the code |
| Rule violation | The code breaks your policy | Change the model or the policy |

| Result | Meaning |
|---|---|
| PASS | No failed finding. Ignored items, exceptions and skipped rules are listed, not a separate result |
| FAIL | At least one failed finding |
| INCOMPLETE | Missing input, a scan error, or calls that could not be checked |
| NOT CHECKED | Parts were skipped and no RTE call was checked |

A check mark on a row means Auto Fix repairs it. **IGNORED**, **EXCEPTION** and **SKIPPED** rows (coverage
limits, matched exceptions, rules set to `skip`) are hidden until **Show ignored**; the summary says how
many there are, and its tooltip lists the coverage and the settings applied.

The filter box above the results narrows the rows; **Files** in Compare and the exported report use the
same syntax. A typed `result:IGNORED` (or `EXCEPTION`, `SKIPPED`) lists those rows even without
**Show ignored**. A part the box cannot use is named in red under it and skipped.

| Type | Shows |
|---|---|
| `rte speed` | Rows containing both words |
| `"Rte_Read Speed"` | The exact phrase |
| `*.c`, `rte_*.h` | Files whose name matches the pattern |
| `-word`, `-status:identical` | Rows without it |
| `a OR b` | Rows with either |
| `status:modified,added` | Compare: files with that verdict (`modified`, `comment`, `unimportant`, `added`, `deleted`, `identical`, `error`, `moved`) |
| `ext:c`, `path:src`, `model:Ctrl` | Compare: extension, path, model |
| `result:FAIL`, `type:codegen`, `file:Rte` | Code Check: result, type, file |

The check reads generated `.c` files: Sender/Receiver RTE calls against the ARXML, NVM and DEM interface
packages, and forbidden function calls. It does not expand macros or check BSW integration.

**Settings → Code Check policy…** holds the policy: forbidden prefixes and functions, NVM/DEM packages,
the severity of each rule (`fail`, `warn`, `skip`, `off`), function mappings and scoped exceptions.
Under **Scope**, enter excluded file globs (one per line) and an ignored-port regex. **Save** reruns
the check. **Import policy file…** loads a YAML or JSON policy into the editor; see [checker-policy.yaml](https://github.com/longvo92/codegen-studio/blob/main/examples/checker-policy.yaml).

## Auto Fix

**Auto Fix (N)** adds the declarations the generated ARXML has, for all N codegen errors at once, then
runs Code Check again. **Undo** next to it reverts the last Auto Fix of this session. There is no preview
and no confirmation.

- It is all or nothing. If one codegen error cannot be fixed (an access-mode mismatch, a Model version
  mismatch, a conflict with an existing definition), nothing is written, and the button's tooltip and the
  line beside it say why.
- Rule violations and warnings never block it and are never changed.
- It finds the generated ARXML itself: the `<Model>_autosar_rtw` folder with the same Model version as the
  code. Set the codegen folder in **Settings → Code Check → ARXML repair** if the search does not find it.
  An optional AUTOSAR XSD there validates the result.
- A ZIP or a Git revision is never changed: open the folder instead.
- Supported additions are Sender/Receiver datatypes, interfaces, ports, connectors, data elements and
  access points. Client/Server, NV data and creating components or runnables are out of scope.
- Undo lasts for the session. Keep CURRENT under version control.

## Compare

1. **File → Open…**: CURRENT is what you review, **Compare with** is BASELINE. Each is a folder, a ZIP
   or a Git revision (a branch, tag, commit or `HEAD~1`) of the folder in the other field. When CURRENT is
   a folder in a Git repository, **Previous generation** offers `HEAD~1` as BASELINE. You can also drop
   both on the window, BASELINE first. **File → Recent sources** reopens a recent pair or Git comparison.
2. **File → Git compare…** compares two commits of a folder in a Git repository: pick the folder, Ctrl-click
   two commits, right-click and choose **Compare selected**. The older commit is BASELINE; **Swap
   baseline/current** reverses it. **Compare with working tree** includes uncommitted changes. Only local
   commits are used; nothing is fetched or checked out.
3. Select a file in **Files** to read its diff. **F7** / **F8** jump to the previous / next change across
   files, **Ctrl+F** searches the open file. Select a **Quick changes** entry to jump to an AUTOSAR or A2L
   change.
4. Filter files in the box above **Files** (syntax under Code Check), or use **View → Hide identical**. **Comment** and **Unimportant** below the file tree
   are compare rules: switching one off mutes those differences, and F7/F8 skip them. **Custom rules**
   (shown once you have added some) lists each custom rule the same way, so you can mute one rule alone.

| Verdict | Meaning |
|---|---|
| Modified | Real changes; review them |
| Added / Deleted | Only in CURRENT / only in BASELINE |
| Comment / Unimportant | Only comments / only proven generator noise |
| Identical | No difference |
| Not compared | The file could not be read or compared |

Only proven generator noise is filtered: comments, verified one-to-one generated renames, UUID, date and
description metadata in ARXML, and layout. Anything else stays a real change, including reordered
statements. Custom noise rules are added in **Settings → Compare rules…** under **Custom rules**: add a
file format (masks such as `*.c;*.h`), then rules for it that ignore text, lines or a block between two
markers, and check each one with **Test**. A rule that would hide too much of a file is not applied there
and the file says so in its header.

## Settings and layout

- **Settings → Settings…** holds language (English or Tiếng Việt), theme and portable YAML import/export.
  Report options are set in the YAML file or on the command line (see the CLI reference). Import edits a draft; **Save** applies and remembers it, **Cancel** discards it.
  **Settings → Language** and **Theme** also switch at once.
- Every panel can be closed, moved or shown from **View**. Each view keeps its own layout;
  **View → Reset layout** restores the current view's default.

| Shortcut | Action |
|---|---|
| **Ctrl+O** / **Ctrl+G** | Open / Git compare |
| **Ctrl+L** | Focus the filter for Code Check or Files |
| **F5** | Run: check again, and compare again when two sources are open |
| **Ctrl+1** / **Ctrl+2** | Code Check / Compare view |
| **F7** / **F8** | Previous / next change across files |
| **Ctrl+Home** / **Ctrl+End** | First / last change in the file |
| **Ctrl+F**, **F3** / **Shift+F3** | Find, next / previous match |
| **Ctrl+E** | Export report |
| **Ctrl+,** | Settings |
| **F1** | This guide |

## Command line and CI

Everything above also runs in a terminal, for scripts and pipelines:

```powershell
compare-tool --check-current Current
compare-tool Baseline Current --report report.html
```

Exit code `0` is clean, `1` real changes or failed rules, `2` an incomplete scan or an error. The full
option list, exit codes, JSON/SARIF output and policy files are in the
[command-line reference](https://github.com/longvo92/codegen-studio/blob/main/docs/cli.md), or run `compare-tool --help`.
