#!/usr/bin/env python3
"""PreToolUse guard for this repository (Claude Code project hook).

Two rules from AGENTS.md / the owner's workflow that nothing else enforces:

1. Editing the vendored ARXML engine (``compare_tool/arxml_handler/``, except
   its package ``__init__.py``) asks for confirmation. The standalone
   ``arxml_handler`` repository is the source of truth; a fix made only here
   is lost on the next sync and fails ``packaging/check_vendored.py``.
2. Broad staging is denied: ``git add -A / --all / . / -u / *``, a bare
   ``docs`` directory, and ``git commit -a``. They sweep in unrelated edits
   and deletions (for example an uncommitted ``docs/todo.md`` removal); stage
   the task's files by name.

Fails open: any parse problem or non-match exits 0 with no output, so the
original tool call runs untouched. Python 3.8 compatible.
"""
from __future__ import annotations

import json
import os
import shlex
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
VENDORED = os.path.join(ROOT, "compare_tool", "arxml_handler")
VENDORED_FREE = {"__init__.py"}  # package-specific, not part of the engine

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
SEPARATORS = {"&&", "||", ";", ";;", "|", "&", "(", ")"}

ADD_BROAD = {".", "*", "./", ":/", "docs", "docs/", "docs\\"}
ADD_BROAD_FLAGS = {"-A", "--all", "-u", "--update"}
GIT_OPTS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def _same_or_inside(path, folder):
    path = os.path.normcase(os.path.abspath(path))
    folder = os.path.normcase(os.path.abspath(folder))
    try:
        return os.path.commonpath([path, folder]) == folder
    except ValueError:  # different drives
        return False


def check_edit(tool_input):
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not path or not _same_or_inside(path, VENDORED):
        return None
    if os.path.basename(path) in VENDORED_FREE:
        return None
    return (
        "ask",
        "compare_tool/arxml_handler/ is vendored from the standalone arxml_handler "
        "repository (AGENTS.md). Land the change upstream first, then sync it here and "
        "run packaging/check_vendored.py; a fix made only here is lost on the next "
        "sync. Continue only for an allowed adaptation or the sync itself.",
    )


def _tokens(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _segments(tokens):
    segment = []
    for tok in tokens:
        if tok in SEPARATORS or set(tok) <= set("&|;()"):
            if segment:
                yield segment
            segment = []
        else:
            segment.append(tok)
    if segment:
        yield segment


def _git_subcommand(segment):
    """(subcommand, args) of a segment that runs git, else (None, [])."""
    i = 0
    while i < len(segment) and "=" in segment[i] and not segment[i].startswith("-"):
        i += 1  # leading VAR=value
    if i < len(segment) and segment[i] == "&":
        i += 1
    if i >= len(segment) or os.path.basename(segment[i]).lower() not in ("git", "git.exe"):
        return None, []
    i += 1
    while i < len(segment) and segment[i].startswith("-"):
        i += 2 if segment[i] in GIT_OPTS_WITH_VALUE else 1
    if i >= len(segment):
        return None, []
    return segment[i], segment[i + 1:]


def _broad_add(args):
    for arg in args:
        if arg == "--":
            continue
        if arg in ADD_BROAD_FLAGS or arg in ADD_BROAD:
            return arg
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            if set(arg[1:]) & {"A", "u"}:  # -Av, -uf, ...
                return arg
    return None


def _broad_commit(args):
    for arg in args:
        if arg == "--":
            break
        if arg in ("-a", "--all"):
            return arg
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            for letter in arg[1:]:  # -am "msg": letters after a value flag are its value
                if letter == "a":
                    return arg
                if letter in "mFCcStu":
                    break
    return None


def check_shell(tool_input):
    command = tool_input.get("command") or ""
    if "git" not in command:
        return None
    try:
        segments = list(_segments(_tokens(command)))
    except ValueError:  # unbalanced quote or similar: let the shell report it
        return None
    for segment in segments:
        sub, args = _git_subcommand(segment)
        if sub == "add":
            hit = _broad_add(args)
            what = "git add {}".format(hit) if hit else None
        elif sub == "commit":
            hit = _broad_commit(args)
            what = "git commit {}".format(hit) if hit else None
        else:
            continue
        if what:
            return (
                "deny",
                "`{}` stages more than the task's files (unrelated edits, deletions such "
                "as an uncommitted docs/todo.md removal). Stage each file by name with "
                "`git add <file>...` after checking `git status`.".format(what),
            )
    return None


def decide(data):
    tool = data.get("tool_name")
    tool_input = data.get("tool_input") or {}
    if tool in EDIT_TOOLS:
        return check_edit(tool_input)
    if tool in SHELL_TOOLS:
        return check_shell(tool_input)
    return None


def main():
    try:
        verdict = decide(json.load(sys.stdin))
    except Exception:  # fail open
        return 0
    if verdict:
        decision, reason = verdict
        json.dump({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
