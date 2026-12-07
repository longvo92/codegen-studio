#!/usr/bin/env python3
"""PreToolUse guard for this repository (Claude Code project hook).

Two rules from AGENTS.md / the owner's workflow that nothing else enforces:

1. Editing the vendored ARXML engine (``compare_tool/arxml_handler/``, except
   its package ``__init__.py``, in any checkout or worktree of this repository)
   asks for confirmation. The standalone ``arxml_handler`` repository is the
   source of truth; a fix made only here is lost on the next sync and fails
   ``packaging/check_vendored.py``.
2. Broad staging is denied: ``git add -A / --all / . / -u / *``, a bare
   ``docs`` directory, ``git commit -a`` and ``git commit`` with a broad
   pathspec. They sweep in unrelated edits and deletions (for example an
   uncommitted ``docs/todo.md`` removal); stage the task's files by name.

Fails open: any parse problem or non-match exits 0 with no output, so the
original tool call runs untouched. Python 3.8 compatible.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys

# the engine in any checkout or worktree of this repository
VENDORED_RE = re.compile(r"(?:^|/)compare_tool/arxml_handler/(.+)$")
VENDORED_FREE = {"__init__.py"}  # package-specific, not part of the engine

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
SEPARATORS = {"&&", "||", ";", ";;", "|", "&", "(", ")"}

ADD_BROAD = {".", "*", "./", ":/", "docs", "docs/", "docs\\"}
ADD_BROAD_FLAGS = {"-A", "--all", "-u", "--update"}
GIT_OPTS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}

COMMIT_VALUE_FLAGS = {"-m", "-F", "-C", "-c", "-t", "--message", "--file", "--author",
                      "--date", "--template", "--reuse-message", "--reedit-message",
                      "--fixup", "--squash", "--cleanup", "--trailer"}
COMMIT_VALUE_LETTERS = "mFCctSu"

HEREDOC_RE = re.compile(r"<<(?!<)-?\s*['\"]?(\w+)['\"]?")


def check_edit(tool_input):
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not path:
        return None
    match = VENDORED_RE.search(os.path.abspath(path).replace("\\", "/").lower())
    if not match or match.group(1) in VENDORED_FREE:
        return None
    return (
        "ask",
        "compare_tool/arxml_handler/ is vendored from the standalone arxml_handler "
        "repository (AGENTS.md). Land the change upstream first, then sync it here and "
        "run packaging/check_vendored.py; a fix made only here is lost on the next "
        "sync. Continue only for an allowed adaptation or the sync itself.",
    )


def _drop_heredocs(command):
    """Remove here-document and PowerShell here-string bodies: they are text,
    not commands. A body without its terminator is left alone."""
    lines = command.split("\n")
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        terminators = None
        match = HEREDOC_RE.search(line)
        if match:
            terminators = [match.group(1)]
        elif line.rstrip().endswith(("@'", '@"')):
            terminators = ["'@", '"@']
        if terminators:
            for j in range(i, len(lines)):
                if lines[j].strip() in terminators:
                    i = j + 1  # skip the body and its terminator line
                    break
    return "\n".join(out)


def _newlines_to_separators(command):
    """Turn newlines outside quotes into `;` (a backslash-newline joins lines)."""
    out = []
    quote = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "\\" and command[i + 1:i + 2] == "\n":
            out.append(" ")
            i += 2
            continue
        elif ch == "\n":
            out.append(" ; ")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _tokens(command):
    command = _newlines_to_separators(_drop_heredocs(command.replace("\r\n", "\n")))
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
    """-a/--all, or a broad pathspec (`git commit -m x .` commits every tracked
    change under it, like -a). Values of -m/-F/... are skipped."""
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg in COMMIT_VALUE_FLAGS:
            skip = True
        elif arg in ("-a", "--all") or arg in ADD_BROAD:
            return arg
        elif arg.startswith("--"):
            continue  # --message=x, --amend, ...
        elif arg.startswith("-") and len(arg) > 1:
            letters = arg[1:]
            for pos, letter in enumerate(letters):
                if letter == "a":
                    return arg
                if letter in COMMIT_VALUE_LETTERS:
                    skip = pos == len(letters) - 1  # otherwise the value is attached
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
