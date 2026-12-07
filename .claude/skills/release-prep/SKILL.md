---
name: release-prep
description: Prepare an authorized CodeGen Studio release PR: bump __version__, date the CHANGELOG section, run release_check and the build. Does not trigger the release workflow. Use only when the owner asked for a release.
disable-model-invocation: true
argument-hint: "<X.Y.Z>"
---

# Prepare a release

`$ARGUMENTS` is the version, `X.Y.Z`. Releases happen only on the owner's explicit request; this skill prepares the version PR and, when the request was to release, dispatches `release.yml` once and verifies the assets. The two-move process is described in `.github/workflows/release.yml` and `docs/architecture.md`; published versions are never overwritten.

## Steps

1. **Preflight.**
   - `git fetch origin`; work from a branch cut from `origin/main` (`dev/release-<version>`), in a temporary worktree if the checkout has unrelated changes.
   - `git rev-parse -q --verify refs/tags/v<version>` and `gh release view v<version>`: if either exists, stop, the version is used. Pick the next one with the owner (semver: breaking change to CLI/report format or exit codes = major; user-visible feature = minor; fix = patch).
   - CI runs on pull requests only, so there is no CI on `main` to wait for or re-run; the merged PRs were already green.

2. **Bump and date.**
   - `compare_tool/__init__.py`: `__version__ = "<version>"` (the only place; `pyproject.toml` reads it dynamically).
   - `CHANGELOG.md`: rename the entries under `## Unreleased` into a new `## [<version>] — <YYYY-MM-DD>` section (today's date) and leave `## Unreleased` empty above it. Keep the bold lead sentences; mark breaking changes with their migration. Do not rewrite older sections.
   - grep for the old version string (`README.md`, `docs/`, `resources/help/`) and update only places that name the *current* version.

3. **Gate.**
   ```bash
   python packaging/release_check.py <version> --notes <scratch>/notes.md
   python -m unittest discover -s tests
   python -m pytest -q tests/arxml_handler
   python -m ruff check . && python -m mypy compare_tool
   ```
   `release_check.py` exit `1` lists what to fix; fix those, never edit the script to pass. Read `notes.md` once: it becomes the public release notes.

4. **Build smoke** (Windows): `.\build.ps1 -PyzOnly`, then
   `python dist/compare_tool.pyz tests/fixtures/demo/old tests/fixtures/demo/new --report <scratch>/out.html` must exit `1` and write a non-empty report. The full exe is built by the workflow; say so rather than claiming it was tested here.

5. **Deliver the version PR** per the global Git rules (`chore(release): <version>`, stage by name, review, merge). Version, changelog and nothing else in this PR.

6. **Release: one dispatch.** After the version PR is merged (confirm on `origin/main`; its PR CI was green), dispatch the workflow **exactly once**. Every gate (`release_check`, suite, build, run of both artifacts) runs before its final Publish step, so one run is enough:
   ```
   gh workflow run release.yml --ref main -f version=<version> -f publish=true
   ```
   Do this only if the owner's request was to release; if it was only to prepare, hand over the command above and stop. A rehearsal run (same command without `-f publish=true`) happens only if the owner asks for one, and then it is that single dispatch: publishing afterwards is a new decision of theirs. Inspect the run with `gh run list` / `gh run view <id>` (summary only); use the `ci-watcher` agent only if it fails. Never re-dispatch a failed run for a version that got a tag.

7. **Verify what shipped.** Download the release assets into a new empty scratch folder: `gh release download v<version> -D <scratch>/dl`. Record `sha256` of `compare-tool.exe` and `compare_tool.pyz` (`Get-FileHash`), then run from that folder, not from the repo:
   - `compare-tool.exe --version` and `python compare_tool.pyz --version` print `<version>`;
   - `--help` exits 0 for both;
   - startup smoke: each runs `<repo>/tests/fixtures/demo/old` vs `new` with `--report <scratch>/out.html`, exits `1`, report non-empty.

Report: version, PR and run links, `release_check` output, the sha256 of both assets, which checks ran locally and which only the workflow covers.
