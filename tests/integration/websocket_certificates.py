"""Generate private PKI fixtures for the upstream WebSocket TLS probe."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ORIGIN_NAME = "ws-origin.test"


def certificate(
    name: str,
    key: ec.EllipticCurvePrivateKey,
    issuer: tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None = None,
    *,
    ca: bool = False,
) -> x509.Certificate:
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_name, issuer_key = (
        (issuer[0].subject, issuer[1]) if issuer else (subject, key)
    )
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=not ca,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=ca,
                crl_sign=ca,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
    )
    if not ca:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False
        ).add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
    return builder.sign(issuer_key, hashes.SHA256())


def generate(origin: Path, trust: Path) -> None:
    origin.mkdir()
    trust.mkdir()
    root_key = ec.generate_private_key(ec.SECP256R1())
    root = certificate("BlitzeCDN integration root", root_key, ca=True)
    intermediate_key = ec.generate_private_key(ec.SECP256R1())
    intermediate = certificate(
        "BlitzeCDN integration intermediate",
        intermediate_key,
        (root, root_key),
        ca=True,
    )
    pem = serialization.Encoding.PEM
    (trust / "origin-root.crt").write_bytes(root.public_bytes(pem))
    for label, name, trusted in (
        ("verified", ORIGIN_NAME, True),
        ("wrong-name", "wrong-origin.test", True),
        ("untrusted", ORIGIN_NAME, False),
    ):
        key = ec.generate_private_key(ec.SECP256R1())
        issuer = (intermediate, intermediate_key) if trusted else None
        leaf = certificate(name, key, issuer).public_bytes(pem)
        chain = intermediate.public_bytes(pem) if trusted else b""
        (origin / f"{label}.pem").write_bytes(leaf + chain)
        (origin / f"{label}.key").write_bytes(
            key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        if label == "verified":
            (origin / "missing-intermediate.pem").write_bytes(leaf)


if __name__ == "__main__":
    generate(Path(sys.argv[1]), Path(sys.argv[2]))
