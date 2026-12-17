"""公开目录发现、缓存验签和本地完整性；默认不访问网络。"""
import csv
from datetime import datetime, timezone
import io
from types import SimpleNamespace

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.services import ca_discovery as discovery
from app.services import ca_catalog_check as audit
from app.schemas.config import CACatalogCheckConfig
from app.utils import certificate_chain as chain
from test_certificate_chain import hierarchy, issue


def test_le_official_sections():
    parser = discovery._LEDirectory()
    parser.feed("""
    <h1 id="root-cas">Root CAs</h1><a href="/certs/root.pem">pem</a>
    <h1>Subordinate (Intermediate) CAs</h1>
    <a href="/certs/active.pem">pem</a><a href="https://evil.example/certs/bad.pem">bad</a>
    <details><summary>Backup</summary><a href="/certs/backup.pem">pem</a></details>
    <details><summary>Retired</summary><a href="/certs/retired.pem">pem</a></details>
    <details><summary>Expired</summary><a href="/certs/old.pem">pem</a></details>
    <h1>Chains</h1><a href="/certs/irrelevant.pem">pem</a>
    """)
    assert parser.links == {f"https://letsencrypt.org/certs/{name}.pem": status
                            for name, status in [("root", "root"), ("active", "active"),
                                                 ("backup", "backup"), ("retired", "retired"),
                                                 ("old", "expired")]}


def test_unknown_directory_layout_is_error():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<html>error</html>"))) as client:
        with pytest.raises(ValueError, match="无法识别"):
            discovery.fetch_le_directory(client, 1)


@pytest.fixture
def rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(chain, "CA_CACHE_DIR", tmp_path / "ca")
    now = datetime.now(timezone.utc)
    names = ["USERTrust ECC Certification Authority", "Sectigo Public Server Authentication Root E46"]
    root_key, parent_key, new_key = [ec.generate_private_key(ec.SECP256R1()) for _ in range(3)]
    root = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    parent = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[1])])
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ZeroSSL ECC DV SSL CA 99"),
                        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ZeroSSL GmbH")])
    roots = {names[0]: issue(root, root_key, root, root_key),
             names[1]: issue(parent, parent_key, root, root_key)}
    candidate = issue(issuer, new_key, parent, parent_key)
    fake = issue(issuer, new_key, parent, new_key)
    leaf = issue(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "example.com")]),
                 ec.generate_private_key(ec.SECP256R1()), issuer, new_key, ca=False)
    catalog = {name: {"sha256": chain._fingerprint(cert), "url": "https://letsencrypt.org/certs/" + str(i) + ".pem"}
               for i, (name, cert) in enumerate(roots.items())}
    monkeypatch.setattr(chain, "CA_CATALOG", catalog)
    return SimpleNamespace(roots=roots, candidate=candidate, fake=fake, leaf=leaf, now=now,
                           issuer=issuer, catalog=catalog, new_key=new_key)


def _csv(cert, fingerprint=None):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["SHA-256 Fingerprint", "X.509 Certificate (PEM)"])
    writer.writerow([fingerprint or chain._fingerprint(cert), chain._pem(cert)])
    return output.getvalue()


def test_ccadb_year_filters_by_cert_and_fingerprint(rotation):
    r = rotation
    def handler(request):
        assert str(request.url) == discovery.CCADB_PEMS + "?NotBeforeYear=2026"
        return httpx.Response(200, text=_csv(r.candidate))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert list(discovery.fetch_ccadb_year(client, 2026, 1)) == [r.candidate]
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=_csv(r.candidate, "0"*64)))) as client:
        with pytest.raises(ValueError, match="指纹"):
            list(discovery.fetch_ccadb_year(client, 2026, 1))


def test_ccadb_unsupported_record_does_not_hide_later_ca(rotation):
    r = rotation
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["SHA-256 Fingerprint", "X.509 Certificate (PEM)"])
    writer.writerow(["0" * 64, "-----BEGIN CERTIFICATE-----\nbad\n-----END CERTIFICATE-----"])
    writer.writerow([chain._fingerprint(r.candidate), chain._pem(r.candidate)])
    with httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, text=output.getvalue())
    )) as client:
        assert list(discovery.fetch_ccadb_year(client, 2026, 1)) == [r.candidate]


def test_new_intermediate_cached_and_used_without_network(rotation, monkeypatch):
    r = rotation
    issues, discovered = [], {}
    pinned_before = dict(chain.CA_CATALOG)
    discovery._check_candidate(r.candidate, "published", "CCADB", r.roots, r.now, discovered, issues)
    assert not issues and chain._fingerprint(r.candidate) in discovered
    assert chain.CA_CATALOG == pinned_before
    for cert in r.roots.values():
        chain._write_cached_ca(cert)
    def no_network(*args, **kwargs):
        pytest.fail("完整缓存不应请求网络")
    monkeypatch.setattr(chain, "_download_ca", no_network)
    monkeypatch.setattr(chain, "_fetch_ca", no_network)
    client_class = httpx.Client
    monkeypatch.setattr(chain, "httpx", SimpleNamespace(
        Client=lambda **kwargs: client_class(transport=httpx.MockTransport(no_network), **kwargs),
        HTTPError=httpx.HTTPError,
    ))
    result = chain.complete_certificate_chain(chain._pem(r.leaf), hostname="example.com")
    assert "OK" in result.verify_output
    assert result.chain_names[0] == "ZeroSSL ECC DV SSL CA 99"


def test_untrusted_new_ca_and_root_never_cached(rotation):
    r = rotation
    discovered, issues = {}, []
    for cert, status in [(r.fake, "published"),
                         (issue(r.issuer, r.new_key, r.issuer, r.new_key), "root")]:
        discovery._check_candidate(cert, status, "CCADB", r.roots, r.now, discovered, issues)
    assert not discovered
    assert len(issues) == 2
    assert not list(chain.CA_CACHE_DIR.rglob("*.pem"))


def test_fixed_same_name_rotation_only_alerts(rotation):
    r = rotation
    name = chain._common_name(r.candidate.subject)
    chain.CA_CATALOG[name] = {"sha256": "0"*64, "url": "https://letsencrypt.org/certs/old.pem"}
    discovered, issues = {}, []
    discovery._check_candidate(r.candidate, "published", "CCADB", r.roots, r.now, discovered, issues)
    assert not discovered
    assert "同名不同指纹" in issues[0]


def test_pinned_cache_corruption_repaired(hierarchy, tmp_path, monkeypatch):
    certs, calls, _ = hierarchy
    monkeypatch.setattr(chain, "CA_CACHE_DIR", tmp_path / "ca")
    now = datetime.now(timezone.utc)
    path = chain._cache_path(chain.CA_CATALOG["YE1"]["sha256"])
    path.parent.mkdir(parents=True)
    path.write_text(chain._pem(certs["YE2"]))
    report = audit.audit_catalog(CACatalogCheckConfig(discovery_enabled=False, warn_days=0), now)
    assert any("本地 CA 缓存损坏" in issue for issue in report["issues"])
    assert chain._read_cached_ca(path) == certs["YE1"]
    assert len(calls) == len(certs)
    assert not audit.audit_catalog(CACatalogCheckConfig(discovery_enabled=False, warn_days=0), now)["issues"]


def test_official_retired_status_overrides_static_catalog(hierarchy, tmp_path, monkeypatch):
    _, calls, _ = hierarchy
    monkeypatch.setattr(chain, "CA_CACHE_DIR", tmp_path / "ca")
    url = chain.CA_CATALOG["YE1"]["url"]
    monkeypatch.setattr(discovery, "fetch_le_directory", lambda *args: {url: "retired"})
    monkeypatch.setattr(discovery, "audit_discovery", lambda *args: {})
    report = audit.audit_catalog(CACatalogCheckConfig(warn_days=0), datetime.now(timezone.utc))
    assert report["statuses"]["YE1"] == "retired"
    assert url not in calls
    assert chain.CA_CATALOG["YE1"].get("status") != "retired"

