"""The project's Claude Code guard hook (.claude/hooks/project_guard.py)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / ".claude" / "hooks" / "project_guard.py"
SETTINGS = ROOT / ".claude" / "settings.json"


def _load():
    spec = importlib.util.spec_from_file_location("project_guard", GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load()


def edit(path, tool="Edit"):
    return guard.decide({"tool_name": tool, "tool_input": {"file_path": str(path)}})


def shell(command, tool="Bash"):
    return guard.decide({"tool_name": tool, "tool_input": {"command": command}})


def decision(verdict):
    return verdict[0] if verdict else None


class VendoredEditTests(unittest.TestCase):
    def test_engine_modules_ask(self):
        for name in ("patch_engine.py", "diff_engine.py", "validator.py"):
            path = ROOT / "compare_tool" / "arxml_handler" / name
            for tool in ("Edit", "Write", "MultiEdit"):
                self.assertEqual(decision(edit(path, tool)), "ask", (name, tool))

    def test_other_checkouts_and_worktrees_ask_too(self):
        # delivery from a temporary worktree is common; the rule is about the
        # path, not about which checkout hosts the hook
        for base in (Path(os.environ.get("TEMP", "/tmp")) / "wt",
                     ROOT / ".claude" / "worktrees" / "x",
                     Path("C:/Users/someone/CODEGEN-STUDIO")):
            path = base / "compare_tool" / "arxml_handler" / "patch_engine.py"
            self.assertEqual(decision(edit(path)), "ask", str(path))
            self.assertIsNone(edit(base / "compare_tool" / "arxml_handler" / "__init__.py"))
            self.assertIsNone(edit(base / "tests" / "arxml_handler" / "test_repair.py"))

    def test_package_init_is_free(self):
        self.assertIsNone(edit(ROOT / "compare_tool" / "arxml_handler" / "__init__.py"))

    def test_neighbours_are_free(self):
        for rel in ("compare_tool/diff_engine.py", "compare_tool/arxml_handler_notes.py",
                    "tests/arxml_handler/test_repair.py", "docs/architecture.md"):
            self.assertIsNone(edit(ROOT / rel), rel)

    def test_other_tools_and_missing_path_pass(self):
        self.assertIsNone(guard.decide({"tool_name": "Read", "tool_input": {
            "file_path": str(ROOT / "compare_tool" / "arxml_handler" / "patch_engine.py")}}))
        self.assertIsNone(guard.decide({"tool_name": "Edit", "tool_input": {}}))


class StagingTests(unittest.TestCase):
    def test_broad_add_denied(self):
        for cmd in ("git add -A", "git add --all", "git add .", "git add -u", "git add *",
                    "git add docs", "git add docs/", "git add -Av", "git -C x add .",
                    "cd x && git add -A", "git status; git add .", "git add -- .",
                    "GIT_X=1 git add --update",
                    # one command per line, CRLF, backslash continuation
                    "git status\ngit add .", "cd x\ngit add -A", "git status\r\ngit add -u",
                    "git status && \\\ngit add .",
                    # a heredoc body ends before the next command starts
                    "git commit -F - <<'EOF'\nmsg\nEOF\ngit add -A"):
            for tool in ("Bash", "PowerShell"):
                self.assertEqual(decision(shell(cmd, tool)), "deny", cmd)

    def test_broad_commit_denied(self):
        for cmd in ("git commit -a -m x", "git commit -am x", "git commit --all -m x",
                    "git add f.py && git commit -a",
                    # a broad pathspec commits every tracked change under it, like -a
                    "git commit -m x .", "git commit -m x -- docs", "git commit -m x docs/",
                    "git commit -qam x", "git commit -m x *"):
            self.assertEqual(decision(shell(cmd)), "deny", cmd)

    def test_named_files_pass(self):
        for cmd in ("git add compare_tool/report.py tests/test_report.py",
                    "git add docs/cli.md", "git add -f .claude/settings.json",
                    "git add -p compare_tool/report.py", "git add ./compare_tool/report.py",
                    "git commit -m 'fix: x'", "git commit -F msg.txt", "git commit --amend",
                    "git commit -m \"git add . is blocked\"",
                    "git commit -m x -- compare_tool/report.py", "git commit -m x docs/cli.md",
                    "git commit -m x --all-in-name.txt", "git commit --message=--all",
                    "git commit -m -a", "git commit -F msg.txt --amend",
                    "git status", "git diff --stat docs", "git log -a",
                    "echo git add . > note.txt", "python -m unittest discover -s tests"):
            self.assertIsNone(shell(cmd), cmd)

    def test_commit_message_text_is_not_a_command(self):
        # the global rules send multi-line messages through `git commit -F` with a
        # heredoc, so a message about this very rule has to pass
        for cmd in ("git commit -F - <<'EOF'\nfeat: deny git add -A/--all\nEOF",
                    "git commit -F - <<'EOF'\nfix: handle --all flag\n\ngit add .\nEOF",
                    "git commit -F - <<-EOF\n\tgit add -A\n\tEOF",
                    "git commit -m 'line one\ngit add .\nline three'",
                    "git commit -m @'\ngit add .\n'@\n",
                    "git commit -m @'\nfeat: x\n'@ --amend"):
            self.assertIsNone(shell(cmd), cmd)

    def test_unparsable_or_unrelated_fails_open(self):
        self.assertIsNone(shell("git commit -m 'unterminated"))
        self.assertIsNone(shell("ls"))
        self.assertIsNone(guard.decide({"tool_name": "Bash", "tool_input": {}}))
        self.assertIsNone(guard.decide({}))


class ProcessTests(unittest.TestCase):
    """The script as Claude Code runs it: JSON on stdin, JSON on stdout."""

    def run_guard(self, payload, raw=None):
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=raw if raw is not None else json.dumps(payload),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_deny_output_shape(self):
        out = json.loads(self.run_guard({"tool_name": "Bash",
                                         "tool_input": {"command": "git add -A"}}))
        hook = out["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "PreToolUse")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("git add <file>", hook["permissionDecisionReason"])

    def test_ask_output_shape(self):
        path = ROOT / "compare_tool" / "arxml_handler" / "validator.py"
        out = json.loads(self.run_guard({"tool_name": "Write",
                                         "tool_input": {"file_path": str(path)}}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_silent_when_nothing_matches_or_input_is_garbage(self):
        self.assertEqual(self.run_guard({"tool_name": "Bash",
                                         "tool_input": {"command": "git status"}}), "")
        self.assertEqual(self.run_guard(None, raw="not json"), "")


class SettingsTests(unittest.TestCase):
    def test_settings_wire_the_guard(self):
        settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
        entries = settings["hooks"]["PreToolUse"]
        commands = [h["command"] for e in entries for h in e["hooks"]]
        self.assertTrue(any("project_guard.py" in c for c in commands), commands)
        matcher = "|".join(e["matcher"] for e in entries)
        for tool in ("Edit", "Write", "MultiEdit", "Bash", "PowerShell"):
            self.assertIn(tool, matcher)
        for command in commands:
            script = command.split("/.claude/hooks/")[-1].strip('"')
            self.assertTrue((ROOT / ".claude" / "hooks" / script).is_file(), script)


if __name__ == "__main__":
    unittest.main()
