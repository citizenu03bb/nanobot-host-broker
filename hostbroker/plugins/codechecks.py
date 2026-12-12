"""Owner-approved file expectations against immutable Git blobs, never the live checkout."""
from __future__ import annotations

import json
import subprocess
from pathlib import PurePosixPath

from hostbroker.core import utf16_len


def describe(checks):
    if not isinstance(checks, list) or len(checks) > 10:
        raise ValueError("use at most ten acceptance checks")
    for item in checks:
        if not isinstance(item, dict) or not all(isinstance(s, str) for s in item.values()):
            raise ValueError("each acceptance check must contain only strings")
        path = item.get("path", "")
        op = item.get("op")
        if (not path or path == "." or PurePosixPath(path).is_absolute()
                or ".." in PurePosixPath(path).parts or str(PurePosixPath(path)) != path
                or ".git" in PurePosixPath(path).parts or any(ord(c) < 32 for c in path)):
            raise ValueError("acceptance checks require literal relative file paths")
        keys = {"path", "op"}
        if op in ("equals", "contains"):
            keys.add("value")
            if op == "contains" and not item.get("value"):
                raise ValueError("contains needs nonempty text")
        elif op not in ("exists", "absent"):
            raise ValueError("use exists, absent, equals or contains")
        if set(item) != keys:
            raise ValueError("use path and op, plus value for equals or contains")
    return "\n".join(json.dumps(item, ensure_ascii=False, sort_keys=True) for item in checks)


def preview(what, checks, label):
    description = describe(checks)
    if description:
        what += "\n\n" + label + "\n" + description
    if utf16_len(what) > 3650:
        raise ValueError("shorten the brief or checks to fit one complete Telegram approval")
    return what


def evaluate(repo, head, checks, git):
    """Match only regular tracked files, excluding symlinks, submodules and directories."""
    describe(checks)
    results = []
    for item in checks:
        path, op = item["path"], item["op"]
        entry = git(repo, "--literal-pathspecs", "ls-tree", "-z", head, "--", path)
        passed = not entry and op == "absent"
        if entry and op != "absent":
            metadata, name = entry.rstrip("\0").split("\t", 1)
            mode, kind, oid = metadata.split()
            if mode in ("100644", "100755") and kind == "blob" and name == path:
                passed = op == "exists"
                if op != "exists" and int(git(repo, "cat-file", "-s", oid)) <= 1048576:
                    # _git is text-mode. Use bytes here to preserve CRLF and exact UTF-8 bytes.
                    blob = subprocess.check_output(
                        ["git", "--no-replace-objects", "-C", str(repo), "cat-file", "blob", oid],
                        timeout=15, stdin=subprocess.DEVNULL)
                    expected = item["value"].encode("utf-8")
                    passed = blob == expected if op == "equals" else expected in blob
        results.append({"path": path, "op": op, "passed": passed})
    return results
