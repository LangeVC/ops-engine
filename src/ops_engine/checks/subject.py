"""What gets scanned, and the throwaway copy a scanner is allowed to see.

A scanner never reads the original. It reads a copy in which

* every file a tool would treat as its configuration or ignore list is renamed,
  so its content is still scanned but not obeyed;
* a symbolic link is a plain file holding the link target;
* there is no repository metadata, so no hook, filter or textconv helper of the
  subject can run.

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
from typing import Literal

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
        """A directory as it is on disk. Its root ``.git`` is not part of it."""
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
        target = self.root.joinpath(*copied)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.count += 1
        return target

    def write(self, relative: str, data: bytes) -> None:
        # "x": two entries landing on one file (a case-insensitive file system)
        # must fail instead of hiding one of them.
        with open(self.target(relative), "xb") as handle:
            handle.write(data)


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


def _copy_file(subject: Subject, writer: _Writer) -> str:
    if subject.path.is_symlink() or not subject.path.is_file():
        raise ScanError("subject is not a regular file")
    target = writer.target(subject.path.name)
    shutil.copyfile(subject.path, target)
    identity = "sha256:" + _sha256(target)
    if subject.expected is not None and subject.expected != identity:
        raise ScanError("file does not have the expected digest")
    return identity


def _copy_tree(subject: Subject, writer: _Writer) -> str:
    if not subject.path.is_dir():
        raise ScanError("subject is not a directory")
    entries: list[tuple[str, str, str]] = []

    def walk(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as scanned:
            children = sorted(scanned, key=lambda child: child.name)
        for child in children:
            relative = prefix + child.name
            mode = child.stat(follow_symlinks=False).st_mode
            if not prefix and child.name == ".git":
                continue
            if stat.S_ISLNK(mode):
                data = os.fsencode(os.readlink(child.path))
                writer.write(relative, data)
                entries.append((relative, "l", hashlib.sha256(data).hexdigest()))
            elif stat.S_ISDIR(mode):
                walk(Path(child.path), relative + "/")
            elif stat.S_ISREG(mode):
                target = writer.target(relative)
                shutil.copyfile(child.path, target)
                entries.append((relative, "f", _sha256(target)))
            else:
                raise ScanError("subject holds a special file")

    walk(subject.path, "")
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
