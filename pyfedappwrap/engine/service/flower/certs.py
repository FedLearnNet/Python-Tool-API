"""The TLS material Flower needs, written to the files Flower's processes read.

Two independent credentials:
- A CA plus a SuperLink leaf cert/key signed by it. The SuperNode-SuperLink connection is
  server-authenticated TLS only, without client certificates.
- A SuperNode's own EC auth keypair (`--auth-supernode-private-key`), Flower's separate
  signature-based authentication, with no CA involved.

Learning APIs generates the CA and the leaf for each run (Global Learning API's
FlowerRunCertificates) and sends them in the run's config: the clinics get the CA certificate, the
platform's aggregator the CA certificate, the leaf and the leaf's key.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

_CURVE = ec.SECP384R1()


@dataclass(frozen=True)
class SuperlinkTlsFiles:
    ca_cert_path: Path
    leaf_cert_path: Path
    leaf_key_path: Path


@dataclass(frozen=True)
class RunTls:
    """One run's TLS material as PEM text, as Learning APIs sends it."""
    ca_certificate: str
    superlink_certificate: str
    superlink_private_key: str = field(repr=False)


@dataclass(frozen=True)
class SupernodeKeyPair:
    public_key: str  # OpenSSH format, e.g. "ecdsa-sha2-nistp384 AAAA..."
    private_key_path: Path


def write_superlink_tls(directory: Path, tls: RunTls) -> SuperlinkTlsFiles:
    """Writes the platform's SuperLink files (`ca.crt`, `server.pem`, `server.key`) from the
    run's TLS material. Checks first that the key belongs to the leaf and the leaf was signed by
    the CA, so a mismatch fails the run with a clear error instead of every SuperNode failing
    its handshake. Raises ValueError when the material is unusable."""
    try:
        ca_cert = x509.load_pem_x509_certificate(tls.ca_certificate.encode("ascii"))
        leaf_cert = x509.load_pem_x509_certificate(tls.superlink_certificate.encode("ascii"))
        leaf_key = serialization.load_pem_private_key(
            tls.superlink_private_key.encode("ascii"), password=None)
    except ValueError as exc:
        raise ValueError(f"the Flower certificates could not be read: {exc}") from exc
    if not isinstance(leaf_key, ec.EllipticCurvePrivateKey) \
            or leaf_key.public_key() != leaf_cert.public_key():
        raise ValueError("the SuperLink key does not belong to the SuperLink certificate")
    try:
        leaf_cert.verify_directly_issued_by(ca_cert)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise ValueError("the SuperLink certificate was not signed by the run's CA") from exc

    directory.mkdir(parents=True, exist_ok=True)
    ca_path = directory / "ca.crt"
    leaf_cert_path = directory / "server.pem"
    leaf_key_path = directory / "server.key"
    ca_path.write_text(tls.ca_certificate, encoding="utf-8")
    leaf_cert_path.write_text(tls.superlink_certificate, encoding="utf-8")
    leaf_key_path.write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    leaf_key_path.chmod(0o600)
    return SuperlinkTlsFiles(ca_cert_path=ca_path, leaf_cert_path=leaf_cert_path,
                             leaf_key_path=leaf_key_path)


def write_ca_certificate(directory: Path, ca_cert_pem: str) -> Path:
    """Writes CA cert content received from Learning APIs to a local file for a clinic's
    SuperNode (`--root-certificates`) to use."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "ca.crt"
    path.write_text(ca_cert_pem, encoding="utf-8")
    return path


def generate_supernode_keypair(directory: Path) -> SupernodeKeyPair:
    """A SuperNode's own EC auth keypair, in OpenSSH format on a NIST curve: the format
    `flower-supernode --auth-supernode-private-key` and `flwr supernode register` load. The
    private key is written to `directory` (mode 0600); only the public key, which the platform's
    aggregator registers, is returned as content."""
    directory.mkdir(parents=True, exist_ok=True)
    private_key_path = directory / "supernode_private_key"
    key = ec.generate_private_key(_CURVE)
    private_key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ))
    private_key_path.chmod(0o600)
    public_key_ssh = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH,
        serialization.PublicFormat.OpenSSH,
    ).decode("ascii")
    return SupernodeKeyPair(public_key=public_key_ssh, private_key_path=private_key_path)
