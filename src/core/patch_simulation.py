"""Apply a reviewed diff only to an isolated, minimal, throwaway Git index."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from src.core.exceptions import GitError
from src.core.patch_paths import isolated_git
from src.core.patches import MAX_PATCH_BYTES

REGULAR = (0o100644, 0o100755)
LIMIT = "Patch contents exceed the 32 MiB backup limit."


@dataclass(frozen=True)
class PatchFile:
    mode: int
    data: bytes


Files = tuple[PatchFile | None, ...]


def decode_blobs(metadata: bytes, raw: bytes) -> list[bytes]:
    """Parse cat-file's binary-safe, length-delimited batch output."""
    data = []
    offset = 0
    for header in metadata.splitlines():
        length = int(header.split()[2])
        if not raw.startswith(header + b"\n", offset):
            raise GitError("Patch source objects changed during inspection.")
        offset += len(header) + 1
        blob = raw[offset:offset + length]
        offset += length
        if raw[offset:offset + 1] != b"\n" or b"\0" in blob:
            raise GitError("Binary or unreadable patch contents are not supported.")
        offset += 1
        data.append(blob)
    if offset != len(raw):
        raise GitError("Unexpected patch source data.")
    return data


def read_blobs(ids: list[bytes], run) -> list[bytes]:
    if not ids:
        return []
    data = b"\n".join(ids) + b"\n"
    metadata = run("--batch-check", data)
    size = 0
    for oid, row in zip(ids, metadata.splitlines(), strict=True):
        fields = row.split()
        if len(fields) != 3 or fields[:2] != [oid, b"blob"]:
            raise GitError("A local patch source blob is unavailable.")
        size += int(fields[2])
        if size > MAX_PATCH_BYTES:
            raise GitError(LIMIT)
    return decode_blobs(metadata, run("--batch", data))


def _seed(folder: Path, paths: tuple[str, ...], files: Files) -> None:
    names = []
    for i, file in enumerate(files):
        if file:
            name = f"input-{i}"
            (folder / name).write_bytes(file.data)
            names.append(name.encode("ascii"))
    if not names:
        return
    ids = iter(isolated_git(folder, "hash-object", "-w", "--no-filters", "--stdin-paths",
                            data=b"\n".join(names) + b"\n").splitlines())
    records = bytearray()
    for path, file in zip(paths, files, strict=True):
        if file:
            row = f"{file.mode:o} ".encode() + next(ids) + b"\t" + os.fsencode(path)
            records.extend(row + b"\0")
    isolated_git(folder, "update-index", "-z", "--index-info", data=bytes(records))


def simulate(format_name: str, data: bytes, paths: tuple[str, ...], source: Files) -> Files:
    """Never expose user paths, refs, configuration or filters to git apply."""
    with TemporaryDirectory(prefix="git-py-pa-") as directory:
        folder = Path(directory)
        isolated_git(folder, "init", "-q", "--template=", f"--object-format={format_name}", ".")
        _seed(folder, paths, source)
        options = ("--cached", "-p1", "--whitespace=nowarn")
        isolated_git(folder, "apply", "--check", *options, "-", data=data)
        isolated_git(folder, "apply", *options, "-", data=data)
        entries = {}
        for raw in isolated_git(folder, "ls-files", "--stage", "-z").split(b"\0"):
            if not raw:
                continue
            meta, path = raw.split(b"\t", 1)
            mode, oid, stage = meta.split()
            name = os.fsdecode(path)
            if stage != b"0" or int(mode, 8) not in REGULAR or name not in paths:
                raise GitError("Unexpected type, conflict or destination in the applied patch.")
            entries[name] = int(mode, 8), oid
        ids = [entries[p][1] for p in paths if p in entries]
        blobs = iter(read_blobs(ids, lambda arg, body: isolated_git(
            folder, "cat-file", arg, data=body,
        )))
        result = tuple(PatchFile(entries[p][0], next(blobs)) if p in entries else None
                       for p in paths)
        if any(old == new for old, new in zip(source, result, strict=True)):
            raise GitError("The patch has an unchanged or skipped file. No changes were applied.")
        return result
