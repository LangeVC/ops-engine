"""What gets scanned, and the throwaway copy a scanner is allowed to see.

A scanner never reads the original. It reads a copy in which

* every file a tool would treat as its configuration or ignore list is renamed,
  so its content is still scanned but not obeyed;
* a symbolic link is a plain file holding the link target;
* a ``.git`` is renamed too, so no tool sees repository metadata and no hook,
  filter or textconv helper of the subject can run.

Originals are opened without following links, copies are created exclusively,
and two entries that would land on one name are an error.

The identity in the report is computed or verified here, never just taken from
the caller. Anything that cannot be copied raises, so it cannot be skipped.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

RENAME_SUFFIX = ".as-content"
_FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class ScanError(Exception):
    """The scan cannot give a verdict. The message is safe to publish."""


@dataclass(frozen=True)
class Subject:
    kind: Literal["commit", "file", "tree"]
    path: Path
    expected: str | None = None

    @classmethod
    def commit(cls, repository: str | os.PathLike, sha: str) -> Subject:
        """Exactly the files of one commit, whatever the working tree holds."""
        return cls("commit", Path(repository), sha)

    @classmethod
    def file(cls, path: str | os.PathLike, digest: str | None = None) -> Subject:
        """One file, such as a release asset, optionally pinned to a digest."""
        return cls("file", Path(path), digest)

    @classmethod
    def tree(cls, path: str | os.PathLike) -> Subject:
        """Everything in a directory, a ``.git`` included, as plain content.

        For a checkout use ``commit``: its ``.git`` holds local state.
        """
        return cls("tree", Path(path))


@dataclass(frozen=True)
class ScanCopy:
    root: Path
    identity: str
    # copied relative path -> original relative path, for renamed entries only
    renamed: dict[str, str]

    def original(self, reported: str) -> str:
        """Turn a path a tool reported into a path within the subject."""
        path = Path(reported)
        if path.is_absolute():
            try:
                path = path.relative_to(self.root)
            except ValueError as exc:
                raise ScanError("tool reported a path outside the subject") from exc
        relative = path.as_posix()
        # "!" separates an archive from the member inside it.
        head, separator, tail = relative.partition("!")
        return self.renamed.get(head, head) + separator + tail


class _Writer:
    def __init__(self, root: Path, control_files: frozenset[str]):
        self.root = root
        self.reserved = frozenset(n.casefold() for n in control_files) | {".git"}
        self.renamed: dict[str, str] = {}
        # copied name -> original name, for every entry and parent directory
        self.claimed: dict[str, str] = {}
        self.count = 0

    def target(self, relative: str) -> Path:
        parts = relative.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ScanError("subject holds an unsafe path")
        copied = [
            part + RENAME_SUFFIX if part.casefold() in self.reserved else part
            for part in parts
        ]
        if copied != parts:
            self.renamed["/".join(copied)] = relative
        for depth in range(1, len(parts) + 1):
            original = "/".join(parts[:depth])
            name = "/".join(copied[:depth])
            if self.claimed.setdefault(name, original) != original:
                raise ScanError("two entries of the subject collide in the copy")
        return self.root.joinpath(*copied)

    def create(self, relative: str) -> tuple[Path, BinaryIO]:
        target = self.target(relative)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # "x" also catches what the table above cannot: names that differ
            # only in case on a case-insensitive file system.
            handle = open(target, "xb")  # noqa: SIM115 - closed by the caller
        except (FileExistsError, NotADirectoryError) as exc:
            raise ScanError("two entries of the subject collide in the copy") from exc
        self.count += 1
        return target, handle

    def write(self, relative: str, data: bytes) -> None:
        with self.create(relative)[1] as handle:
            handle.write(data)

    def copy(self, relative: str, source: BinaryIO) -> Path:
        target, handle = self.create(relative)
        with handle:
            shutil.copyfileobj(source, handle)
        return target


def materialise(
    subject: Subject, destination: Path, control_files: frozenset[str]
) -> ScanCopy:
    destination.mkdir()
    writer = _Writer(destination, control_files)
    if subject.kind == "commit":
        identity = _copy_commit(subject, writer, destination.parent)
    elif subject.kind == "file":
        identity = _copy_file(subject, writer)
    elif subject.kind == "tree":
        identity = _copy_tree(subject, writer)
    else:
        raise ScanError("unknown subject kind")
    if not writer.count:
        raise ScanError("subject holds no files, nothing was scanned")
    return ScanCopy(destination, identity, writer.renamed)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _open_regular(path: str | Path, dir_fd: int | None = None) -> BinaryIO:
    """Open for reading what is there now: no link followed, no FIFO waited on."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(path, flags, dir_fd=dir_fd)
    except OSError as exc:
        raise ScanError("a file of the subject cannot be opened") from exc
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ScanError("subject is not a regular file")
    return os.fdopen(descriptor, "rb")


def _copy_file(subject: Subject, writer: _Writer) -> str:
    with _open_regular(subject.path) as source:
        target = writer.copy(subject.path.name, source)
    identity = "sha256:" + _sha256(target)
    if subject.expected is not None and subject.expected != identity:
        raise ScanError("file does not have the expected digest")
    return identity


def _copy_tree(subject: Subject, writer: _Writer) -> str:
    """Walk by directory descriptor, so no part of a path can be swapped."""
    entries: list[tuple[str, str, str]] = []

    def walk(directory: int, prefix: str) -> None:
        with os.scandir(directory) as scanned:
            names = sorted(child.name for child in scanned)
        for name in names:
            relative = prefix + name
            mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                data = os.fsencode(os.readlink(name, dir_fd=directory))
                writer.write(relative, data)
                entries.append((relative, "l", hashlib.sha256(data).hexdigest()))
            elif stat.S_ISDIR(mode):
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                child = os.open(name, flags, dir_fd=directory)
                try:
                    walk(child, relative + "/")
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):
                with _open_regular(name, dir_fd=directory) as source:
                    target = writer.copy(relative, source)
                entries.append((relative, "f", _sha256(target)))
            else:
                raise ScanError("subject holds a special file")

    try:
        root = os.open(subject.path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise ScanError("subject is not a directory") from exc
    try:
        walk(root, "")
    finally:
        os.close(root)
    digest = hashlib.sha256()
    for entry in entries:
        digest.update(os.fsencode("\0".join(entry)) + b"\n")
    return "tree-sha256:" + digest.hexdigest()


def _copy_commit(subject: Subject, writer: _Writer, home: Path) -> str:
    """Write the blobs of a commit.

    ``git archive`` and a checkout are not used: both obey ``.gitattributes``
    of the content, which can leave files out or rewrite them.
    """
    sha = subject.expected or ""
    if not _FULL_SHA.fullmatch(sha):
        raise ScanError("a commit subject needs a full SHA, not a ref")
    git = shutil.which("git")
    if git is None:
        raise ScanError("git is not available")
    command = [
        git,
        "--no-replace-objects",
        "-c",
        "core.fsmonitor=false",
        "-C",
        str(subject.path),
    ]
    env = {
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_LAZY_FETCH": "1",
    }

    def output(*arguments: str) -> bytes:
        done = subprocess.run(
            [*command, *arguments], env=env, capture_output=True, check=False
        )
        if done.returncode != 0:
            raise ScanError("git cannot read the commit")
        return done.stdout

    if output("cat-file", "-t", sha).strip() != b"commit":
        raise ScanError("the SHA does not name a commit")
    listing = output("ls-tree", "-r", "-z", "--full-tree", sha)

    with subprocess.Popen(
        [*command, "cat-file", "--batch"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as reader:
        for record in filter(None, listing.split(b"\0")):
            meta, _, name = record.partition(b"\t")
            _mode, kind, oid = meta.split()
            relative = os.fsdecode(name)
            if kind != b"blob":
                raise ScanError("commit holds a submodule, its content is not here")
            if ".git" in (part.casefold() for part in relative.split("/")):
                raise ScanError("subject holds an unsafe path")
            reader.stdin.write(oid + b"\n")
            reader.stdin.flush()
            header = reader.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise ScanError("git cannot read a file of the commit")
            size = int(header[2])
            data = reader.stdout.read(size + 1)
            if len(data) != size + 1:
                raise ScanError("git cannot read a file of the commit")
            # A symlink (mode 120000) is a blob holding its target already.
            writer.write(relative, data[:size])
        reader.stdin.close()
    return sha
