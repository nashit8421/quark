import hashlib
import os
import secrets
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath


READ_LIMIT = 16_384
FILE_LIMIT = 1_048_576

PATH_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}

READ_TOOL = {
    "type": "function",
    "function": {
        "name": "read",
        "description": "Read a UTF-8 file or inclusive line range. Returns a version for guarded edits.",
        "parameters": {
            **PATH_SCHEMA,
            "properties": {
                **PATH_SCHEMA["properties"],
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
        },
    },
}

LIST_TOOL = {
    "type": "function",
    "function": {
        "name": "list",
        "description": "List the entries in a workspace directory. Use . for the root.",
        "parameters": PATH_SCHEMA,
    },
}

EDIT_TOOL = {
    "type": "function",
    "function": {
        "name": "edit",
        "description": (
            "Replace one exact nonempty occurrence in a UTF-8 workspace file. Use old=null to "
            "create a new file in an existing directory. Read existing files before editing."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old": {"type": ["string", "null"]},
                "new": {"type": "string"},
                "expected_version": {"type": "string", "description": "The version returned by read."},
            },
            "required": ["path", "old", "new"],
            "additionalProperties": False,
        },
    },
}

PRIVATE_NAMES = {".git", ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc", ".quark"}
PRIVATE_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def private_name(name: str) -> bool:
    name = name.casefold()
    return (
        name in PRIVATE_NAMES or name.startswith((".env", "id_"))
        or PurePosixPath(name).suffix in PRIVATE_SUFFIXES
    )


def validated_parts(path: str) -> tuple[str, ...]:
    relative = PurePosixPath(path)
    if not path or relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Expected a path relative to the workspace.")
    if any(private_name(part) for part in relative.parts):
        raise ValueError("That path is protected.")
    return relative.parts


@contextmanager
def open_directory(root: Path, parts: tuple[str, ...]):
    with ExitStack() as stack:
        directory = os.open(root, DIRECTORY_FLAGS)
        stack.callback(os.close, directory)
        for component in parts:
            directory = os.open(component, DIRECTORY_FLAGS, dir_fd=directory)
            stack.callback(os.close, directory)
        yield directory


def list_directory(root: Path, path: str) -> dict:
    with open_directory(root, validated_parts(path)) as directory, os.scandir(directory) as entries:
        result = []
        for entry in entries:
            if not private_name(entry.name) and not entry.is_symlink():
                result.append(entry.name + ("/" if entry.is_dir(follow_symlinks=False) else ""))
                if len(result) > 200:
                    break
    return {"entries": sorted(result[:200]), "truncated": len(result) > 200}


def read_entry(directory: int, name: str, limit: int) -> tuple[str, os.stat_result]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Only regular files with a single link can be read.")
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"File exceeds the {limit}-byte read limit.")
    try:
        return data.decode("utf-8"), info
    except UnicodeDecodeError as exc:
        raise ValueError("File is not UTF-8 text.") from exc


def read_file(root: Path, path: str) -> str:
    parts = validated_parts(path)
    if not parts:
        raise ValueError("Expected a file path.")
    with open_directory(root, parts[:-1]) as directory:
        text, _ = read_entry(directory, parts[-1], READ_LIMIT)
    return text


def read_snapshot(root: Path, path: str, start_line: int = 1, end_line: int | None = None) -> dict:
    if type(start_line) is not int or start_line < 1 or (
        end_line is not None and (type(end_line) is not int or end_line < start_line)
    ):
        raise ValueError("Expected an inclusive line range starting at line 1 or later.")
    parts = validated_parts(path)
    if not parts:
        raise ValueError("Expected a file path.")
    with open_directory(root, parts[:-1]) as directory:
        text, _ = read_entry(directory, parts[-1], FILE_LIMIT)
    lines = text.splitlines(keepends=True)
    if start_line > max(1, len(lines)):
        raise ValueError("The starting line is beyond the end of the file.")
    selected = "".join(lines[start_line - 1:end_line]).encode("utf-8")
    return {
        "text": selected[:READ_LIMIT].decode("utf-8", errors="ignore"),
        "line_count": len(lines),
        "truncated": len(selected) > READ_LIMIT,
        "version": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def edit_file(root: Path, path: str, old: str | None, new: str, expected_version: str | None = None) -> str:
    parts = validated_parts(path)
    if not parts:
        raise ValueError("Expected a file path.")
    name = parts[-1]
    with open_directory(root, parts[:-1]) as directory:
        if old is None:
            if expected_version is not None:
                raise ValueError("A new file cannot have an existing version.")
            text, original = new, None
        else:
            text, original = read_entry(directory, name, FILE_LIMIT)
            if expected_version is not None and expected_version != hashlib.sha256(text.encode("utf-8")).hexdigest():
                raise ValueError("The file version changed. Read the file again before editing.")
            if not old or text.count(old) != 1:
                raise ValueError("Expected the old text to occur exactly once.")
            text = text.replace(old, new, 1)
        data = text.encode("utf-8")
        if len(data) > FILE_LIMIT:
            raise ValueError(f"Edited file exceeds the {FILE_LIMIT}-byte limit.")

        temporary = f".quark-write-{secrets.token_hex(12)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(temporary, flags, 0o600, dir_fd=directory)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(data)
                if original is not None:
                    os.fchmod(output.fileno(), original.st_mode & 0o777)
            if original is None:
                os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            else:
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if (original.st_dev, original.st_ino, original.st_ctime_ns) != (
                    current.st_dev, current.st_ino, current.st_ctime_ns,
                ):
                    raise ValueError("The file changed before the edit could be applied. Read it again.")
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                temporary = None
        finally:
            if temporary is not None:
                os.unlink(temporary, dir_fd=directory)
    return hashlib.sha256(data).hexdigest()
