"""The TLS material Flower needs, written to the files Flower's processes read.

Two independent credentials, confirmed via `flower-federated-learning` to be unrelated
mechanisms:
- A CA plus a SuperLink leaf cert/key signed by it. Flower's SuperNode<->SuperLink connection is
  one-way, server-authenticated TLS (confirmed: "This is not mTLS" in Flower's own docs) - the
  leaf cert only needs to authenticate the SuperLink to connecting SuperNodes, there is no client
  certificate at the TLS layer at all.
- A SuperNode's own EC auth keypair (`--auth-supernode-private-key`), a separate,
  application-layer signature-challenge mechanism with no CA involved.

In a training, Learning APIs generates the CA and the leaf for each run when the step starts
(Global Learning API's FlowerRunCertificates) and sends them in the run's config: the clinics get
the CA certificate, the platform's aggregator the CA certificate, the leaf and the leaf's key. This
package only writes them to files (`write_superlink_tls`, `write_ca_certificate`), so every run is
TLS from the start and no CA outlives its run. `generate_run_tls` makes the same material for
local runs and tests without Learning APIs.
"""
from __future__ import annotations

import datetime
import ipaddress
from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

_CERT_VALIDITY = datetime.timedelta(days=30)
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


def _san(host: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


def generate_run_tls(hostnames: list[str]) -> RunTls:
    """A new CA and a SuperLink leaf signed by it whose SANs cover `hostnames` - for local runs
    and tests. In a training Learning APIs generates this (FlowerRunCertificates)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(_CURVE)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "flower-run-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + _CERT_VALIDITY)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(_CURVE)
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0])]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + _CERT_VALIDITY)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([_san(h) for h in hostnames]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return RunTls(
        ca_certificate=ca_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        superlink_certificate=leaf_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        superlink_private_key=leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
    )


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
    # The same key format the SuperLink was started with before Learning APIs generated it.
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
    """A SuperNode's own EC auth keypair, independent of the CA/leaf-cert TLS material above.
    Both halves are in OpenSSH format - confirmed against Flower 1.43's own code:
    `flower-supernode --auth-supernode-private-key` loads it with `load_ssh_private_key`, and
    `flwr supernode register` with `load_ssh_public_key` (a PEM key fails with "Unsupported key
    type"), on a NIST curve. The private key is written to `directory` (mode 0600) and never
    returned as content - only the public key, which the platform's aggregator registers, is."""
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
