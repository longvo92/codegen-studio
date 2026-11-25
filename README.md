<div align="center">

# CodeGen Studio

**Check AUTOSAR generated code, fix ARXML with one button, and compare generations.**

[![CI](https://github.com/longvo92/codegen-compare-tool/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/longvo92/codegen-compare-tool/actions/workflows/test.yml)
[![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-22A699.svg)](LICENSE)

[Download](https://github.com/longvo92/codegen-compare-tool/releases/latest) · [Quick start](#quick-start) · [Features](#features-and-outputs) · [User Guide](docs/usage.md) · [Tiếng Việt](docs/vi/README.md)

</div>

Compare AUTOSAR MATLAB/Simulink codegen folders or ZIPs and review C/C++, ARXML, RTE and A2L changes. Only proven generator noise is filtered; unexplained differences remain real changes.

## Quick start

1. Download `compare-tool.exe` from [Releases](https://github.com/longvo92/codegen-compare-tool/releases/latest) and open it. No Python installation is needed.
2. Open a folder or ZIP (**File → Open folder…**, or drop it): Code Check runs at once and lists each codegen error or rule violation with its location. **Auto Fix** repairs the codegen errors when it can.
3. To compare two generations, open BASELINE and CURRENT (**File → Open folders…**); review the diff in the viewer or export an offline HTML report.

For CLI use, download `compare_tool.pyz` and run it with Python 3.8+, or use the source commands below. Replace `python -m compare_tool` with `compare-tool.exe` or `python compare_tool.pyz` for downloaded builds.

## Run from source

```bash
git clone https://github.com/longvo92/codegen-compare-tool.git
cd codegen-compare-tool
python -m compare_tool baseline current --report report.html
```

Compare and Code Check CLI use only the Python standard library. To install the viewer and Auto Fix (`lxml`):

```bash
python -m pip install -e ".[viewer,arxml]"
python -m compare_tool
```

The viewer can import/export portable YAML settings with Code Check policy and custom noise rules. CLI reads YAML only with `--config settings.yaml`; see the [User Guide](docs/usage.md#portable-settings). A Python CLI installation needs `pip install "codegen-compare-tool[config]"` for YAML.

Sample inputs: [tests/fixtures/demo](tests/fixtures/demo).

## Usage

```bash
python -m compare_tool baseline current --no-report
python -m compare_tool --check-current current
```

## Features and outputs

| Feature / output | Use it to |
|---|---|
| Folder or ZIP comparison | Compare C/C++, ARXML, RTE and A2L baselines |
| Noise filtering | Filter proven generator noise while retaining unexplained changes |
| Desktop viewer | Review changes side by side |
| Code Check (default view) | Check one CURRENT folder/ZIP: codegen errors and rule violations with type, problem, `file:line` and source |
| Auto Fix | Add the validated S/R declarations from generated ARXML to CURRENT when C and ARXML disagree, all or nothing; `--check-current --auto-fix` in the terminal. |
| HTML report | Share results offline or as a CI artifact |
| `--no-report` | Review summaries and diagnostics in the terminal |
| `--check-current PATH` | Check CURRENT RTE/ARXML consistency before delivery |
| `--json` / `--sarif` | Export comparison results and CURRENT findings for pipelines |
| `--baseline-rev` / `--current-rev` | Compare Git revisions from the CLI |

CURRENT consistency findings appear in Code Check and the terminal. With `--check-current` or `--check-consistency`, JSON/SARIF also carry them; see [Pipeline migration](docs/usage.md#pipeline-migration) when upgrading a script.

## Review the results

- **Modified**, **Added** and **Deleted** need review. **Comment** and **Unimportant** contain only comments or proven noise. **Not compared** indicates an error.
- Overview groups changes by model/SWC, including ports, runnables, events, RTE access and A2L objects.
- Old/new regeneration warnings are advisory; unchanged output does not prove regeneration history.
- `--check-current` exits `1` for failed rules and `2` for missing input or scan errors. Unchecked items are listed as UNCHECKED. See the [User Guide](docs/usage.md#consistency-check) for scope and exceptions.
- Comparisons exit `0` when clean, `1` for real changes or enabled consistency failures, and `2` for errors/incomplete scans.

## Documentation

- [User Guide](docs/usage.md) — viewer, CLI, noise rules and CI
- [Architecture](docs/architecture.md) — components, contracts, verification and builds
- [Contributing](CONTRIBUTING.md) — setup and change requirements
- [Changelog](CHANGELOG.md) — release notes

See [CLI flags](docs/usage.md#cli-flags) for defaults and supported combinations, or run `python -m compare_tool --help`. HTML reports work offline without a server or external assets.

## License

[MIT](LICENSE) · Long Vo Thien
