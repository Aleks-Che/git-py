"""Isolated Git editor process. Its input is data, never Python or shell code."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

OWNER = "git-py-owner"
_ACTIONS = {"pick", "reword", "drop", "squash", "fixup"}


def _write(path: Path, data: bytes) -> None:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Unexpected editor target")
    path.write_bytes(data)


def replay_message(steps: list[dict]) -> str:
    """Reconstruct only the current fold, including any previous reword."""
    message = ""
    for step in steps:
        action = step["action"]
        if action in ("pick", "reword"):
            message = step["new_message"] if action == "reword" else step["message"]
        elif action == "squash":
            message = message.rstrip("\n") + "\n\n" + step["message"]
    return message + ("\n" if message and not message.endswith("\n") else "")


def main(mode: str, filename: str) -> None:
    payload = json.loads(Path(__file__).with_suffix(".json").read_bytes())
    admin = Path(payload["git_dir"])
    folder = admin / "rebase-merge"
    steps = payload["steps"]
    todo = []
    for step in steps:
        action, sha = step["action"], step["sha"]
        if action not in _ACTIONS or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha):
            raise ValueError("Invalid interactive rebase step")
        todo.append(f"{action} {sha}".encode("ascii"))

    path = Path(filename).absolute()
    if mode == "sequence" and path == folder / "git-rebase-todo":
        reference = f"refs/heads/{payload['branch']}".encode()
        if (admin / "HEAD").read_bytes().strip() != b"ref: " + reference:
            raise ValueError("The checked-out branch changed before rebase")
        for key, expected in (("head-name", reference), ("orig-head", payload["tip"].encode()),
                              ("onto", payload["base"].encode())):
            if (folder / key).read_bytes().strip() != expected:
                raise ValueError("Git selected a different head or rebase range")
        # A failed or truncated checkout must not replay a different range.
        original = [line.split(maxsplit=2) for line in path.read_bytes().split(b"\n")
                    if line.strip() and not line.startswith(b"#")]
        hashes = {step["sha"].encode("ascii") for step in steps}
        for row in original:
            if len(row) < 2 or row[0] != b"pick":
                raise ValueError("Unexpected Git todo")
            matches = [sha for sha in hashes if sha.startswith(row[1])]
            if len(matches) != 1:
                raise ValueError("Unexpected commit in Git todo")
            hashes.remove(matches[0])
        if hashes:
            raise ValueError("Git omitted a selected commit")
        with (folder / OWNER).open("xb") as stream:
            stream.write(payload["owner"].encode("ascii"))
        _write(path, b"\n".join(todo) + b"\n")
        return
    if mode != "message" or path != admin / "COMMIT_EDITMSG":
        raise ValueError("Unexpected Git editor invocation")
    done = [line.strip() for line in (folder / "done").read_bytes().splitlines() if line.strip()]
    if not done or done != todo[:len(done)]:
        raise ValueError("Git advanced outside the approved todo")
    _write(path, replay_message(steps[:len(done)]).encode("utf-8"))


if __name__ == "__main__":
    main(*sys.argv[1:])
