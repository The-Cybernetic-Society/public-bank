"""
Seal and open a predictions file.

    python -m sealed.seal seal <predictions.json> <out folder>     # writes sealed.enc, KEY (hand to the key-holder, then delete), SEAL.json
    python -m sealed.seal open <sealed.enc> <key file> <SEAL.json> <out predictions.json>

The fingerprint in SEAL.json is the SHA-256 of the encrypted file. It is the only thing made public before the vote.
A random salt is added to the predictions before encryption. Encryption is AES-256 through the system's `openssl`.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import secrets
import subprocess
import sys


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def seal(pred_path: str, out: str) -> dict:
    os.makedirs(out, exist_ok=True)
    body = json.load(open(pred_path))
    salted = os.path.join(out, "salted.tmp")
    with open(salted, "w") as f:
        json.dump({"salt": secrets.token_hex(32), "predictions": body}, f)
    key_path, enc = os.path.join(out, "KEY"), os.path.join(out, "sealed.enc")
    with open(key_path, "w") as f:
        f.write(secrets.token_hex(32))
    os.chmod(key_path, 0o600)
    subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt", "-in", salted, "-out", enc,
                    "-pass", "file:" + key_path], check=True)
    os.remove(salted)
    rec = {"fingerprint_sha256": sha256(enc), "sealed_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
           "bytes": os.path.getsize(enc), "cipher": "aes-256-cbc, pbkdf2, 200000 iterations (openssl enc)"}
    with open(os.path.join(out, "SEAL.json"), "w") as f:
        json.dump(rec, f, indent=1)
    return rec


def open_seal(enc: str, key_path: str, seal_json: str, out_path: str) -> None:
    rec = json.load(open(seal_json))
    if sha256(enc) != rec["fingerprint_sha256"]:
        sys.exit("The sealed file does not match the published fingerprint. Stop: do not score it.")
    tmp = out_path + ".tmp"
    subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-in", enc, "-out", tmp, "-pass", "file:" + key_path], check=True)
    body = json.load(open(tmp))
    os.remove(tmp)
    with open(out_path, "w") as f:
        json.dump(body["predictions"], f)
    print("fingerprint matches; sealed at", rec["sealed_at_utc"])


if __name__ == "__main__":
    if sys.argv[1] == "seal":
        print(json.dumps(seal(sys.argv[2], sys.argv[3]), indent=1))
    else:
        open_seal(*sys.argv[2:6])
