"""Make the bundled nginx's self-signed certificate when there is none.

    python -m backend.utils.self_signed_tls <directory>

The api's entrypoint runs this before the api starts, with data/tls. nginx
mounts that directory read-only and runs as the same uid, so it can read the
key without any process running as root, and docker/init-ssl.sh stops nginx
with a clear message when the files are missing. A certificate already there,
generated earlier or put there by the operator, is left alone.

Like the openssl command it replaces: RSA 2048, CN=localhost, a year's
validity. It also names localhost and 127.0.0.1 as subject alternative names,
which browsers require.
"""

from __future__ import annotations

import ipaddress
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

CERT_NAME = "cert.crt"
KEY_NAME = "cert.key"
VALID_DAYS = 365


def ensure_certificate(directory: Path) -> bool:
    """Write a key and certificate unless both exist. True if it wrote them."""
    cert_path = directory / CERT_NAME
    key_path = directory / KEY_NAME
    if cert_path.is_file() and key_path.is_file():
        return False

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=VALID_DAYS))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )

    directory.mkdir(parents=True, exist_ok=True)
    key_bytes = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    _write(key_path, key_bytes, 0o600)
    _write(cert_path, certificate.public_bytes(serialization.Encoding.PEM), 0o644)
    return True


def _write(path: Path, data: bytes, mode: int) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: python -m backend.utils.self_signed_tls <directory>\n")
        return 2
    directory = Path(argv[0])
    if ensure_certificate(directory):
        print(f"Generated a self-signed TLS certificate in {directory}.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
