<div align="center">

# CodeGen Studio

**Check AUTOSAR generated code, fix ARXML with one button, and compare generations.**

[![CI](https://github.com/longvo92/codegen-compare-tool/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/longvo92/codegen-compare-tool/actions/workflows/test.yml)
[![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-22A699.svg)](LICENSE)

[Download](https://github.com/longvo92/codegen-compare-tool/releases/latest) · [Quick start](#quick-start) · [User Guide](resources/help/user_guide.md) · [Command line](docs/cli.md) · [Changelog](CHANGELOG.md)

</div>

A Windows desktop app and command-line tool for AUTOSAR MATLAB/Simulink generated code. Open one
folder or ZIP and **Code Check** lists where the C code and the ARXML disagree; **Auto Fix** adds the
missing ARXML declarations. Open two generations and **Compare** shows the C/C++, ARXML, RTE and A2L
changes, filtering only proven generator noise: anything unexplained stays a real change.

## Features

| Area | Use it to |
|---|---|
| Code Check | Check one folder or ZIP: codegen errors and rule violations with type, problem, `file:line` and source |
| Auto Fix | Add the validated Sender/Receiver declarations from the generated ARXML, all or nothing, with Undo |
| Compare | Review two folders, ZIPs or Git commits side by side, with a Quick changes list for AUTOSAR and A2L |
| Noise filtering | Hide comments, verified generated renames and ARXML metadata; custom rules are guarded |
| Reports | Export an offline HTML report; JSON and SARIF for pipelines |
| Everywhere | Light and dark theme, English or Tiếng Việt, drag & drop, portable YAML settings |

## Quick start

1. Download `compare-tool.exe` from [Releases](https://github.com/longvo92/codegen-compare-tool/releases/latest) and open it. No Python is needed.
2. **File → Open folder…** (or drop a folder or ZIP): Code Check runs at once. Press **Auto Fix** to repair codegen errors.
3. **File → Open folders…** sets BASELINE and CURRENT to compare; **Export report…** saves the HTML report.

Sample inputs are in [tests/fixtures/demo](tests/fixtures/demo).

## Command line

```bash
python -m compare_tool --check-current current
python -m compare_tool baseline current --report report.html
```

Download `compare_tool.pyz` for a standard-library-only CLI (Python 3.8+), or run from source. Exit code `0` is clean,
`1` real changes or failed rules, `2` an incomplete scan or an error. Flags, JSON/SARIF output and policy files are in
[docs/cli.md](docs/cli.md), or run `python -m compare_tool --help`.

## Run from source

```bash
git clone https://github.com/longvo92/codegen-compare-tool.git
cd codegen-compare-tool
python -m pip install -e ".[viewer,arxml]"
python -m compare_tool
```

The comparison and Code Check CLI use only the Python standard library. `viewer` adds PySide6; `arxml` adds `lxml` for Auto Fix; `config` adds YAML for the CLI.

## Outputs

| Job | Output |
|---|---|
| Compare | `compare_report.html`, or the path given to `--report` / **Export report…** |
| `--json` / `--sarif` | Versioned result and SARIF 2.1.0 findings, with the CURRENT check when it ran |
| Auto Fix | Edited ARXML in CURRENT; `--auto-fix` in the terminal |

## Limitations

- Code Check reads generated `.c` files: Sender/Receiver RTE calls, NVM/DEM packages and forbidden calls. It does not expand macros or check BSW integration.
- Auto Fix covers Sender/Receiver additions only, never ZIPs or Git revisions, and Undo lasts for the session.
- Statement reorders are reported as real changes.

## Documentation

- [User Guide](resources/help/user_guide.md) · [Hướng dẫn tiếng Việt](resources/help/user_guide_vi.md)
- [Command line](docs/cli.md) · [Architecture](docs/architecture.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)

## License

[MIT](LICENSE) · Long Vo Thien
