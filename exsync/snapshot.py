"""Snapshot verschlüsseln, schreiben und lesen.

Format: MAGIC | 12 Byte Nonce | AES-256-GCM(gzip(JSON)). Der Standortname geht in
die Prüfsumme ein, damit niemand die Snapshots beider Seiten vertauschen kann.
"""

import base64
import gzip
import json
import os
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import ExsyncError

MAGIC = b"EXSYNC1\n"
FORMAT = 1


def new_key():
    return base64.urlsafe_b64encode(AESGCM.generate_key(256)).decode()


def parse_key(text):
    try:
        key = base64.b64decode(text.strip(), altchars=b"-_", validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise ExsyncError("Schlüsseldatei ungültig, bitte mit 'keygen' erzeugen")
    return key


def encrypt(data, key, site):
    plain = gzip.compress(json.dumps(data, ensure_ascii=False).encode())
    nonce = os.urandom(12)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, plain, MAGIC + site.encode())


def decrypt(blob, key, site):
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 28:
        raise ExsyncError("Keine gültige Snapshot-Datei")
    body = blob[len(MAGIC):]
    try:
        plain = AESGCM(key).decrypt(body[:12], body[12:], MAGIC + site.encode())
    except InvalidTag:
        raise ExsyncError("Snapshot nicht lesbar: falscher Schlüssel, falscher "
                          "Standort oder veränderte Datei") from None
    data = json.loads(gzip.decompress(plain))
    if data.get("format") != FORMAT or data.get("site") != site:
        raise ExsyncError("Snapshot hat ein unbekanntes Format")
    return data


def write_private(path, blob, *, overwrite=True):
    """Atomar und nur für den eigenen Benutzer lesbar schreiben."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(blob)
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name)  # Modus 600
    try:
        with open(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
