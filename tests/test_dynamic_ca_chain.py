"""未知中间 CA 补链：使用真实签名、受限 AIA 与已固定的上级指纹。"""
from types import SimpleNamespace

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.utils import certificate_chain as module
from test_certificate_chain import issue


@pytest.fixture(params=["ZeroSSL GmbH", "Let's Encrypt"])
def rotation(request, monkeypatch):
    org = request.param
    if org == "ZeroSSL GmbH":
        path = ("Sectigo Public Server Authentication Root E46", "USERTrust ECC Certification Authority")
        url = "http://crt.sectigo.com/ZeroSSLFuture.crt"
    else:
        path = ("Root YE", "ISRG Root X2", "ISRG Root X1")
        url = "http://future.i.lencr.org/"
    keys, certs, catalog, by_url = {}, {}, {}, {}
    for name in reversed(path):
        key = keys[name] = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        parent = name if name == path[-1] else path[path.index(name) + 1]
        cert = certs[name] = issue(subject, key, subject if name == parent else certs[parent].subject,
                                   keys[parent])
        address = "https://letsencrypt.org/certs/" + name.replace(" ", "-") + ".pem"
        catalog[name] = {"url": address, "sha256": module._fingerprint(cert), "format": "pem"}
        by_url[address] = module._pem(cert).encode("ascii")
    issuer_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Future Issuer"),
                             x509.NameAttribute(NameOID.ORGANIZATION_NAME, org)])
    issuer_key = ec.generate_private_key(ec.SECP256R1())
    parent = certs[path[0]]
    intermediate = issue(issuer_name, issuer_key, parent.subject, keys[path[0]])
    by_url[url] = intermediate.public_bytes(serialization.Encoding.DER)
    leaf_key = ec.generate_private_key(ec.SECP256R1())

    def leaf(*, aia=None, wrong_signature=False):
        return issue(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "example.com")]),
                     leaf_key, issuer_name, leaf_key if wrong_signature else issuer_key, ca=False,
                     aia_urls=[url] if aia is None else aia)

    calls = []
    def handler(request):
        address = str(request.url)
        calls.append(address)
        data = by_url.get(address)
        if isinstance(data, httpx.Response):
            return data
        return httpx.Response(200, content=data) if data else httpx.Response(404)

    client_class = httpx.Client
    monkeypatch.setattr(module, "CA_CATALOG", catalog)
    monkeypatch.setattr(module, "httpx", SimpleNamespace(
        HTTPError=httpx.HTTPError,
        Client=lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs),
    ))
    return SimpleNamespace(path=path, url=url, calls=calls, by_url=by_url, leaf=leaf,
                           intermediate=intermediate, issuer_key=issuer_key,
                           certs=certs, parent=parent, catalog=catalog)


def test_complete_from_existing_new_intermediate(rotation):
    r = rotation
    source = module._pem(r.leaf()) + module._pem(r.intermediate)
    result = module.complete_certificate_chain(source, hostname="example.com")
    assert result.chain_names == ("Future Issuer", *r.path)
    assert result.missing_ca == r.path
    assert r.url not in r.calls
    assert "OK" in result.verify_output
    r.calls.clear()
    assert module.complete_certificate_chain(result.fullchain_pem).missing_ca == ()
    assert not r.calls


def test_complete_new_intermediate_from_official_aia(rotation):
    r = rotation
    result = module.complete_certificate_chain(module._pem(r.leaf()))
    assert result.missing_ca == ("Future Issuer", *r.path)
    assert r.calls[0] == r.url
    assert module._fingerprint(
        x509.load_pem_x509_certificates(result.ca_pem.encode())[0]
    ) == module._fingerprint(r.intermediate)


def test_unknown_intermediate_cannot_expand_root_trust(rotation):
    r = rotation
    fake_key = ec.generate_private_key(ec.SECP256R1())
    fake_parent = issue(r.parent.subject, fake_key, r.parent.subject, fake_key)
    fake_issuer = issue(r.intermediate.subject, r.issuer_key, fake_parent.subject, fake_key)
    r.by_url[r.url] = fake_issuer.public_bytes(serialization.Encoding.DER)
    source = module._pem(r.leaf()) + module._pem(fake_issuer) + module._pem(fake_parent)
    before = dict(r.catalog)
    with pytest.raises(module.CertificateChainError, match="无法连接到已信任"):
        module.complete_certificate_chain(source)
    assert r.catalog == before


def test_bad_leaf_or_hostname_rejected(rotation):
    r = rotation
    with pytest.raises(module.CertificateChainError):
        module.complete_certificate_chain(module._pem(r.leaf(wrong_signature=True)))
    with pytest.raises(module.CertificateChainError):
        module.complete_certificate_chain(module._pem(r.leaf()), hostname="wrong.example.com")


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/ca.crt", "http://169.254.169.254/latest/meta-data/",
    "http://crt.sectigo.com.evil.example/New.crt", "http://crt.sectigo.com@evil.example/New.crt",
    "http://crt.sectigo.com:8080/New.crt", "http://crt.sectigo.com/../New.crt",
    "http://crt.sectigo.com/New.crt?redirect=1", "http://foo.i.lencr.org.evil.example/",
    "http://foo.i.lencr.org@evil.example/", "file:///etc/passwd",
])
def test_untrusted_aia_never_requested(rotation, url):
    r = rotation
    with pytest.raises(module.CertificateChainError, match="无法连接到已信任"):
        module.complete_certificate_chain(module._pem(r.leaf(aia=[url])))
    assert not r.calls


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"}),
    httpx.Response(200, content=b"a" * (module.MAX_CA_BYTES + 1)),
    httpx.Response(200, content=b"not a certificate"),
])
def test_dynamic_download_rejects_bad_response(rotation, response):
    r = rotation
    r.by_url[r.url] = response
    with pytest.raises(module.CertificateChainError, match="无法连接到已信任"):
        module.complete_certificate_chain(module._pem(r.leaf()))
    assert r.calls == [r.url]
