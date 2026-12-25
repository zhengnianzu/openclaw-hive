"""OpenSSL CMS recipients for a trusted service uid. Private keys never leave this directory."""
import fcntl
import os
from pathlib import Path
import ssl
import stat
import subprocess
from tempfile import TemporaryDirectory


def recipient(directory):
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Student recipient directory must be private to its owner")
    identity = directory / "identity"
    with (directory / "lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not identity.exists():
            with TemporaryDirectory(dir=directory) as tmp:
                candidate = Path(tmp) / "identity"
                candidate.mkdir(mode=0o700)
                subprocess.run(
                    ["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes",
                     "-days", "3650", "-subj", "/CN=Hive Student recipient",
                     "-keyout", str(candidate / "key.pem"), "-out", str(candidate / "cert.pem")],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45,
                )
                (candidate / "key.pem").chmod(0o600)
                candidate.rename(identity)
    return identity / "cert.pem", identity / "key.pem"


def decrypt(ciphertext, key):
    result = subprocess.run(
        ["/usr/bin/openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-inkey", str(key)],
        input=ciphertext, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
    )
    if result.returncode:
        raise ValueError("Invalid sealed Student input")
    return result.stdout


def bind_signer(directory, pem):
    """First Hive provisioning command binds this fresh sandbox to one instance."""
    if len(pem) > 8192:
        raise ValueError("Invalid controller certificate length")
    ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))
    with TemporaryDirectory(dir=directory) as tmp:
        candidate = Path(tmp) / "signer.pem"
        candidate.write_bytes(pem)
        pinned = Path(directory) / "signer.pem"
        try:
            os.link(candidate, pinned)
        except FileExistsError:
            if pinned.read_bytes() != pem:
                raise PermissionError("Sandbox is already bound to another controller")


def verified_ticket(signed, directory):
    signer = Path(directory) / "signer.pem"
    result = subprocess.run(
        ["/usr/bin/openssl", "cms", "-verify", "-binary", "-inform", "DER",
         "-nointern", "-noverify", "-certfile", str(signer)],
        input=signed, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
    )
    if result.returncode:
        raise ValueError("Student ticket signature mismatch")
    return result.stdout
