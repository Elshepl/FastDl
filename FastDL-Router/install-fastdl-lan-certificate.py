#!/usr/bin/env python3
"""Receive and verify a renewed FastDL LAN certificate over a restricted SSH key."""

import fcntl
import os
import signal
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path


DIRECTORY = Path(__file__).resolve().parent / "fastdl-tls" / "lan-domain"
DOMAIN = "fastdl.msamir.site"
SIZE_LIMIT = 65536
OPENSSL = "/usr/bin/openssl"


def expiration(path):
    output = subprocess.check_output([OPENSSL, "x509", "-in", str(path), "-noout", "-enddate"], text=True)
    return ssl.cert_time_to_seconds(output.strip().split("=", 1)[1])


def install(data):
    certificate = DIRECTORY / "server.pem"
    key = DIRECTORY / "server.key"
    with (DIRECTORY / ".renewal.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if data == certificate.read_bytes():
            print("Current FastDL certificate already installed.")
            return
        with tempfile.NamedTemporaryFile(dir=DIRECTORY, prefix=".renewed-", delete=False) as target:
            temporary = Path(target.name)
        try:
            temporary.write_bytes(data)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(temporary, key)
            subprocess.run([OPENSSL, "verify", "-verify_hostname", DOMAIN, "-purpose", "sslserver",
                            "-untrusted", str(temporary), str(temporary)], check=True, stdout=subprocess.DEVNULL)
            if expiration(temporary) <= expiration(certificate):
                raise ValueError("The new certificate does not extend the current expiration date.")
            os.replace(temporary, certificate)
        finally:
            temporary.unlink(missing_ok=True)
    print("Renewed FastDL certificate installed.")


if __name__ == "__main__":
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "fastdl-lan-certificate":
        raise SystemExit("This key accepts FastDL certificate deployments only.")
    signal.alarm(20)
    data = sys.stdin.buffer.read(SIZE_LIMIT + 1)
    signal.alarm(0)
    if not data or len(data) > SIZE_LIMIT or not data.startswith(b"-----BEGIN CERTIFICATE-----"):
        raise SystemExit("Expected a PEM certificate chain of at most 64 KiB.")
    try:
        install(data)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"FastDL certificate rejected: {error}") from None
