"""Instance-bound sealed input. Only ciphertext is retained on the controller."""
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .student_cms import decrypt, recipient


def directory(config_file):
    return Path(config_file).resolve(strict=True).parent / ".student-inputs"


def checked_digest(digest):
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid Student input digest")
    return digest


def unseal(config_file, digest, ciphertext):
    _, key = recipient(directory(config_file))
    clear = decrypt(ciphertext, key)
    if hashlib.sha256(clear).hexdigest() != checked_digest(digest):
        raise ValueError("Student input digest mismatch")
    if not isinstance(json.loads(clear), dict):
        raise ValueError("Student assistance must be a JSON object")
    return clear


def put(config_file, digest, ciphertext):
    unseal(config_file, digest, ciphertext)
    parent = directory(config_file)
    with TemporaryDirectory(dir=parent) as tmp:
        candidate = Path(tmp) / "envelope"
        with candidate.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(ciphertext)
            out.flush()
            os.fsync(out.fileno())
        # All writers have already verified the same digest. A retry also repairs a damaged copy.
        os.replace(candidate, parent / (digest + ".cms"))


def read(config_file, digest):
    path = directory(config_file) / (checked_digest(digest) + ".cms")
    if not path.is_file():
        raise ValueError("Sealed Student input is missing for this instance and digest")
    return unseal(config_file, digest, path.read_bytes())
