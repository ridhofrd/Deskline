"""Which terminal commands are read-only, so the agent may run them without asking.

A command is read-only when it is a pipeline (`a | b | c`) of programs from a short list,
with no shell features at all: no `;`, `&&`, redirections, `$`, backquotes, subshells or
variable assignments, and none of the options that make those programs write or run
something else (`find -exec`, `sort -o`). Globs (`*.pdf`) and `~` are fine.

Both sides use this: the brain to decide the risk, and the hands to decide how to run it.
Read-only commands are run directly, without a shell, so nothing that was set up in the
shared terminal (an alias, a function, a changed PATH) can change what they do. Everything
else goes to the shared terminal only after the owner approved it word for word.

git is not on the list on purpose: a repository's own config can make `git status` run
programs (core.fsmonitor), so git commands need approval.
"""

from __future__ import annotations

import shlex

MAX_COMMAND = 1000

# Programs that only read, and the options that would make them do more.
_FIND_BAD = {
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-delete",
    "-fprint",
    "-fprint0",
    "-fprintf",
    "-fls",
}
_SIMPLE = {
    "ls",
    "pwd",
    "cat",
    "head",
    "tail",
    "wc",
    "grep",
    "stat",
    "du",
    "df",
    "date",
    "whoami",
    "id",
    "uname",
    "uptime",
    "free",
    "ps",
    "echo",
    "cut",
    "tr",
    "nl",
    "diff",
    "cmp",
    "basename",
    "dirname",
    "realpath",
    "which",
    "md5sum",
    "sha1sum",
    "sha256sum",
}
PROGRAMS = frozenset(_SIMPLE | {"find", "sort"})

_FORBIDDEN_CHARS = set(";&<>`$(){}\\\n\r\t!")


def _safe_args(program: str, args: list[str]) -> bool:
    if program == "find":
        return not any(a in _FIND_BAD for a in args)
    if program == "sort":
        for arg in args:
            if arg.startswith("--") and (
                arg.startswith("--output") or arg.startswith("--compress")
            ):
                return False
            if arg.startswith("-") and not arg.startswith("--") and "o" in arg:
                return False
        return True
    if program == "tail":
        # follow mode never ends
        return not any(a in {"-f", "-F", "--follow"} or a.startswith("--follow") for a in args)
    return program in _SIMPLE


def readonly_pipeline(command: str) -> list[list[str]] | None:
    """The pipeline's commands as argument lists if it is read-only, else None."""
    text = command.strip()
    if not text or len(text) > MAX_COMMAND or any(c in _FORBIDDEN_CHARS for c in text):
        return None
    if any(not c.isprintable() for c in text):
        return None
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars="|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes
        return None
    stages: list[list[str]] = [[]]
    for token in tokens:
        if token == "|":  # noqa: S105  # a pipe, not a password
            stages.append([])
        elif set(token) <= {"|"}:  # "||" or worse
            return None
        else:
            stages[-1].append(token)
    for stage in stages:
        if not stage:
            return None
        program, *args = stage
        if program not in PROGRAMS or "=" in program or "/" in program:
            return None
        if not _safe_args(program, args):
            return None
    return stages
