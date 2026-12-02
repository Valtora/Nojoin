"""The api writes the bundled nginx's self-signed certificate when there is none.

nginx runs as uid 10001 and has no openssl, so it cannot make its own; the api's
entrypoint runs backend.utils.self_signed_tls into data/tls before it starts.
"""

from __future__ import annotations

from pathlib import Path

from cryptography import x509
from cryptography.x509.oid import NameOID

from backend.utils.self_signed_tls import ensure_certificate, main


def test_it_writes_a_key_only_its_owner_reads_and_a_certificate(tmp_path: Path) -> None:
    directory = tmp_path / "tls"

    assert ensure_certificate(directory) is True

    key, cert = directory / "cert.key", directory / "cert.crt"
    assert key.stat().st_mode & 0o777 == 0o600
    assert cert.stat().st_mode & 0o777 == 0o644
    certificate = x509.load_pem_x509_certificate(cert.read_bytes())
    common_name = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    assert common_name[0].value == "localhost"
    names = certificate.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value
    assert names.get_values_for_type(x509.DNSName) == ["localhost"]
    assert b"PRIVATE KEY" in key.read_bytes()
    assert sorted(path.name for path in directory.iterdir()) == ["cert.crt", "cert.key"]


def test_a_certificate_already_there_is_left_alone(tmp_path: Path, capsys) -> None:
    (tmp_path / "cert.crt").write_text("the operator's certificate")
    (tmp_path / "cert.key").write_text("the operator's key")

    assert main([str(tmp_path)]) == 0

    assert (tmp_path / "cert.crt").read_text() == "the operator's certificate"
    assert capsys.readouterr().out == ""
