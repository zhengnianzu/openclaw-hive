"""Check a downloaded shared skills snapshot using only Python's standard library."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys


def pinned_digest(prefix):
    match = re.search(r"(?:^|/)skill-libraries/([a-f0-9]{64})/?$", prefix or "")
    return match[1] if match else None


def intersects(path, skills):
    return any(path == skill or path.startswith(skill + "/") or skill.startswith(path + "/")
               for skill in skills)


def verify(root, index, expected, skills, *, exact=True):
    if index.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Skill snapshot index exceeds size limit")
    raw = index.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Skill snapshot index does not match its address")
    data = json.loads(raw)
    if data["format"] != 1:
        raise ValueError("Unknown skill snapshot format")
    files = data["files"]
    selected = {}
    for skill in skills:
        if skill + "/SKILL.md" not in files:
            raise ValueError("Declared skill missing from snapshot")
        selected.update((key, value) for key, value in files.items() if key.startswith(skill + "/"))
    actual = {}
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Expected an ordinary skills directory")
    for directory, dirs, names in os.walk(root):
        if not exact:
            base = Path(directory)
            dirs[:] = [
                name for name in dirs
                if intersects((base / name).relative_to(root).as_posix(), skills)
            ]
            names = [name for name in names if (base / name).relative_to(root).as_posix() in selected
                     or any((base / name).relative_to(root).as_posix().startswith(skill + "/") for skill in skills)]
        for name in dirs + names:
            path = Path(directory) / name
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise ValueError("Unexpected entry in the skills directory")
        for name in names:
            path = Path(directory) / name
            with path.open("rb") as stream:
                actual[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != selected:
        raise ValueError("Downloaded skill files differ from the pinned snapshot")


if __name__ == "__main__":
    root, index, expected, scope, *skills = sys.argv[1:]
    verify(Path(root), Path(index), expected, skills, exact=scope == "exact")
