#!/usr/bin/python3 -IS
"""
The "git" of the runner image (/usr/local/bin/git): checks the options, then starts the real one (/usr/bin/git).

The agent may run git log, show, diff and status. Claude Code allows a command by how it begins, so everything after
that beginning is open, and Git has options that turn a command that reads into one that writes or reads elsewhere:

    git log --format=... --output=<any file>     writes a text of one's choice anywhere, also into Git's own settings,
                                                 which can name a program that Git then starts
    git diff /dev/null /run/secrets/...          compares two files outside any repository, so it shows them

This program sees the options as Git does, after the shell has taken quotes and variables away, so there is nothing to
work around. Everything else passes unchanged, including every Git command of the runner itself.
"""
import os
import sys

REAL_GIT = "/usr/bin/git"
# Git options before the command that take the next word as their value
VALUE_OPTIONS = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env", "--super-prefix",
                 "--attr-source")
REFUSED = ("--output", "--no-index", "--stdin", "--pathspec-from-file", "--contents", "--ext-diff", "--textconv",
           "--output-directory")
CHECKED = ("log", "show", "diff", "status", "blame", "annotate", "grep", "shortlog", "whatchanged", "diff-files",
           "diff-index", "diff-tree", "range-diff", "format-patch", "archive")


def refused(option):
    """Git also takes some options shortened, as long as they are clear: --outp counts as --output."""
    name = option.split("=", 1)[0]
    return name in REFUSED or (len(name) > 5 and name != "--text" and any(r.startswith(name) for r in REFUSED))


def outside(value, folder):
    """A file outside the repository (folder: where Git runs, which is its top for the agent)."""
    if ".." in value.split("/"):
        return True
    return value.startswith("/") and not (os.path.realpath(value) + "/").startswith(os.path.realpath(folder) + "/")


def problem(argv):
    """Why these arguments are refused, or ''."""
    folder, i = os.getcwd(), 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in VALUE_OPTIONS and i + 1 < len(argv):
            if argv[i] == "-C":
                folder = os.path.join(folder, argv[i + 1])
            i += 1
        i += 1
    if i >= len(argv) or argv[i] not in CHECKED:
        return ""
    options = True
    for arg in argv[i + 1:]:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-") and arg != "-":
            if refused(arg):
                return f"the option {arg.split('=', 1)[0]} is not allowed here"
        elif argv[i] == "diff" and outside(arg, folder):
            return f"{arg} is outside the repository"
    return ""


if __name__ == "__main__":
    why = problem(sys.argv[1:])
    if why:
        sys.exit(f"git: refused by the code-automation runner: {why}.")
    os.execv(REAL_GIT, ["git", *sys.argv[1:]])
