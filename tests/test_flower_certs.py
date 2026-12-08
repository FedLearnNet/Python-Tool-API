import dataclasses

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from pyfedappwrap.engine.service.flower import certs


def _load_cert(path):
    return x509.load_pem_x509_certificate(path.read_bytes())


def test_write_superlink_tls_writes_the_received_material(tmp_path):
    tls = certs.generate_run_tls(["platform.example", "127.0.0.1"])

    files = certs.write_superlink_tls(tmp_path, tls)

    assert files.ca_cert_path.read_text() == tls.ca_certificate
    assert files.leaf_cert_path.read_text() == tls.superlink_certificate
    leaf_cert = _load_cert(files.leaf_cert_path)
    # A clinic given the run's CA verifies the SuperLink's leaf.
    leaf_cert.verify_directly_issued_by(_load_cert(files.ca_cert_path))
    key = serialization.load_pem_private_key(files.leaf_key_path.read_bytes(), password=None)
    assert key.public_key() == leaf_cert.public_key()
    assert b"BEGIN EC PRIVATE KEY" in files.leaf_key_path.read_bytes()
    assert oct(files.leaf_key_path.stat().st_mode & 0o777) == "0o600"


def test_generate_run_tls_covers_the_given_hostnames():
    tls = certs.generate_run_tls(["platform.example", "127.0.0.1"])

    leaf = x509.load_pem_x509_certificate(tls.superlink_certificate.encode())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["platform.example"]
    assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]


def test_every_run_gets_its_own_ca():
    first = certs.generate_run_tls(["127.0.0.1"])
    second = certs.generate_run_tls(["127.0.0.1"])

    assert first.ca_certificate != second.ca_certificate


def test_the_private_key_stays_out_of_the_repr():
    tls = certs.generate_run_tls(["127.0.0.1"])

    assert tls.superlink_private_key not in repr(tls)


def test_a_key_that_does_not_belong_to_the_leaf_is_rejected(tmp_path):
    tls = certs.generate_run_tls(["127.0.0.1"])
    other = certs.generate_run_tls(["127.0.0.1"])

    with pytest.raises(ValueError, match="does not belong"):
        certs.write_superlink_tls(tmp_path, dataclasses.replace(
            tls, superlink_private_key=other.superlink_private_key))


def test_a_leaf_signed_by_another_ca_is_rejected(tmp_path):
    tls = certs.generate_run_tls(["127.0.0.1"])
    other = certs.generate_run_tls(["127.0.0.1"])

    with pytest.raises(ValueError, match="not signed by the run's CA"):
        certs.write_superlink_tls(tmp_path, dataclasses.replace(
            tls, ca_certificate=other.ca_certificate))


def test_unreadable_material_is_rejected(tmp_path):
    tls = certs.generate_run_tls(["127.0.0.1"])

    with pytest.raises(ValueError, match="could not be read"):
        certs.write_superlink_tls(tmp_path, dataclasses.replace(tls, ca_certificate="nope"))


def test_write_ca_certificate_writes_the_given_content_verbatim(tmp_path):
    pem = "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n"

    path = certs.write_ca_certificate(tmp_path, pem)

    assert path.name == "ca.crt"
    assert path.read_text() == pem


def test_generate_supernode_keypair_writes_openssh_keys_flower_can_load(tmp_path):
    result = certs.generate_supernode_keypair(tmp_path)

    assert result.public_key.startswith("ecdsa-sha2-nistp384 ")
    private_bytes = result.private_key_path.read_bytes()
    assert b"BEGIN OPENSSH PRIVATE KEY" in private_bytes
    assert oct(result.private_key_path.stat().st_mode & 0o777) == "0o600"
    # The same loaders flower-supernode and `flwr supernode register` use.
    private_key = serialization.load_ssh_private_key(private_bytes, password=None)
    public_key = serialization.load_ssh_public_key(result.public_key.encode())
    assert private_key.public_key() == public_key
