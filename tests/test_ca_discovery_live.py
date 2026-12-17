"""公开 CA 目录的真实网络接口回归。"""
import httpx
import pytest
from app.services import ca_discovery as discovery
from app.utils import certificate_chain as chain

@pytest.mark.integration
def test_live_le_directory():
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        links = discovery.fetch_le_directory(client, 30)
    assert "active" in links.values()
    assert links["https://letsencrypt.org/certs/gen-y/int-ye1.pem"] in {"active", "backup", "retired", "expired"}


@pytest.mark.integration
def test_live_ccadb_report_contains_zero_ca3():
    with httpx.Client(timeout=60, follow_redirects=False) as client:
        certificates = list(discovery.fetch_ccadb_year(client, 2026, 60))
    assert "3052f396441cfb0f3892b33021760bc9c821ba1f90d36309179369cdc1d04c75" in {
        chain._fingerprint(cert) for cert in certificates
    }
