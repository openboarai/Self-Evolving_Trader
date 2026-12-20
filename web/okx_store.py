"""NAS service storage. Only this server reads the wrapping key."""
import json
import os
from pathlib import Path
from tempfile import mkstemp

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "okx-private"
MASTER = Path(os.getenv("TRADER_MASTER_FILE") or ROOT / ".trader-private" / "master.key")


def atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def master():
    if not MASTER.exists():
        if os.getenv("TRADER_MASTER_FILE") or any(DATA.glob("*.sealed")):
            raise ValueError("missing master")
        MASTER.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            MASTER.parent.chmod(0o700)
        atomic(MASTER, os.urandom(32))
    if MASTER.is_symlink() or (os.name == "posix" and MASTER.stat().st_mode & 0o077):
        raise ValueError("unsafe master permissions")
    key = MASTER.read_bytes()
    if len(key) != 32:
        raise ValueError("invalid master")
    return key


def _cipher(name, nonce):
    from Cryptodome.Cipher import AES
    cipher = AES.new(master(), AES.MODE_GCM, nonce=nonce)
    cipher.update(("trader:v1:" + name).encode())
    return cipher


def write(name, record):
    nonce = os.urandom(12)
    cipher = _cipher(name, nonce)
    body, tag = cipher.encrypt_and_digest(json.dumps(record, allow_nan=False).encode())
    atomic(DATA / (name + ".sealed"), nonce + tag + body)


def load(name):
    path = DATA / (name + ".sealed")
    if not path.exists():
        return None
    raw = path.read_bytes()
    return json.loads(_cipher(name, raw[:12]).decrypt_and_verify(raw[28:], raw[12:28]))


def remove(name):
    (DATA / (name + ".sealed")).unlink(missing_ok=True)


def verify_storage():
    """A known, non-sensitive record confirms the same host key survived restart."""
    probe = {"version": 1}
    if load("check") is None:
        write("check", probe)
    if load("check") != probe:
        raise ValueError("NAS store verification failed")
