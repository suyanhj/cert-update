"""主动发现公开 CA；所有网络内容只作为候选，绝不扩展固定信任根。"""

import csv
from datetime import datetime
from html.parser import HTMLParser
import io
import logging
import re
from urllib.parse import urljoin

import httpx
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import serialization

from app.utils import certificate_chain as chain

LOGGER = logging.getLogger("app.ca_discovery")
LE_DIRECTORY = "https://letsencrypt.org/certificates/"
CCADB_PEMS = "https://ccadb.my.salesforce-sites.com/ccadb/AllCertificatePEMsCSVFormat"
LE_PEM = re.compile(r"https://letsencrypt\.org/certs/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.pem")
MAX_DIRECTORY_BYTES = 512 * 1024
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_LE_LINKS = 128


def _read_public(client, url, timeout, limit):
    with client.stream("GET", url, timeout=timeout, follow_redirects=False) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > limit:
                raise ValueError("公开目录响应过大")
    return bytes(body).decode("utf-8-sig")


class _LEDirectory(HTMLParser):
    """读取官方页面根/中间 CA 区域及 details 生命周期标签。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.section = None
        self.capture = None
        self.parts = []
        self.detail = None
        self.links = {}

    def handle_starttag(self, tag, attrs):
        if tag in {"h1", "h2", "h3", "summary"}:
            self.capture = tag
            self.parts = []
        if tag == "details":
            self.detail = "unknown"
        if tag == "a" and self.section:
            href = dict(attrs).get("href", "")
            url = urljoin(LE_DIRECTORY, href or "")
            if LE_PEM.fullmatch(url):
                status = "root" if self.section == "root" else (self.detail or "active")
                if status in {"root", "active", "backup", "retired", "expired"}:
                    self.links[url] = status
                    if len(self.links) > MAX_LE_LINKS:
                        raise ValueError("Let's Encrypt 目录条目过多")

    def handle_data(self, data):
        if self.capture:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == self.capture:
            title = " ".join("".join(self.parts).split()).lower()
            if tag == "summary":
                self.detail = title
            elif title == "root cas":
                self.section = "root"
            elif "intermediate" in title and "cas" in title:
                self.section = "intermediate"
            else:
                self.section = None
            self.capture = None
        if tag == "details":
            self.detail = None


def fetch_le_directory(client, timeout):
    parser = _LEDirectory()
    parser.feed(_read_public(client, LE_DIRECTORY, timeout, MAX_DIRECTORY_BYTES))
    if not {"root", "active"} <= set(parser.links.values()):
        raise ValueError("Let's Encrypt 目录结构无法识别")
    return parser.links


def fetch_ccadb_year(client, year, timeout):
    """公开 PEM 年报；核对每个候选证书与报告的 SHA-256 一致。"""
    url = f"{CCADB_PEMS}?NotBeforeYear={year}"
    data = _read_public(client, url, timeout, MAX_REPORT_BYTES)
    reader = csv.DictReader(io.StringIO(data))
    required = {"SHA-256 Fingerprint", "X.509 Certificate (PEM)"}
    if not required <= set(reader.fieldnames or []):
        raise ValueError("CCADB PEM 报告列无法识别")
    parsed = skipped = 0
    for row in reader:
        pem = row.get("X.509 Certificate (PEM)") or ""
        if not pem.strip():
            continue
        fingerprint = (row.get("SHA-256 Fingerprint") or "").replace(":", "").strip().lower()
        # 报告包含全部机构，按证书实际身份筛选，而非信任 CSV 名称。
        # 全量公共报告可能包含无法由当前 cryptography 解析的其他机构
        # 试验性算法证书。跳过该记录（绝不缓存），不要阻断后续 ZeroSSL 记录。
        try:
            certificates = chain._parse_pem(pem)
            if len(certificates) != 1:
                raise ValueError("非单证书记录")
        except ValueError:
            skipped += 1
            continue
        parsed += 1
        cert = certificates[0]
        if not _is_zerossl_related(cert):
            continue
        if chain._fingerprint(cert) != fingerprint:
            raise ValueError("CCADB CA 指纹不一致")
        yield cert
    if skipped:
        LOGGER.info("CCADB %s 跳过无法解析的未信任记录: %s", year, skipped)
    if skipped and not parsed:
        raise ValueError("CCADB PEM 报告没有可解析的证书")


def _organization(cert):
    attributes = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
    return attributes[0].value if len(attributes) == 1 else ""


def _is_zerossl_related(cert):
    name = chain._common_name(cert.subject)
    return (_organization(cert) in {"ZeroSSL", "ZeroSSL GmbH"}
            or (name.startswith("Sectigo Public Server Authentication Root ")
                and "Sectigo" in _organization(cert))
            or (name.startswith("USERTrust ") and name.endswith("Certification Authority")))


def _valid_ca(cert, now):
    try:
        return (chain._is_ca(cert)
                and cert.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
                and cert.not_valid_before_utc <= now < cert.not_valid_after_utc)
    except (x509.ExtensionNotFound, ValueError):
        return False


def _trusted_suffix(cert, organization, pinned, now):
    """候选只能由同一机构已有的固定上级链签发。"""
    for path in sorted({path[1:] for name, path in chain.CA_PATHS.items()
                        if (chain.CA_ORGANIZATIONS[name] == "Let's Encrypt") ==
                        (organization == "Let's Encrypt")}):
        if path[0] != chain._common_name(cert.issuer):
            continue
        parents = [pinned.get(name) for name in path]
        if any(parent is None or not _valid_ca(parent, now)
               or chain._fingerprint(parent) != chain.CA_CATALOG[name]["sha256"]
               for name, parent in zip(path, parents)):
            continue
        if (chain._issued_by(cert, parents[0])
                and all(chain._issued_by(child, parent) for child, parent in zip(parents, parents[1:]))
                and chain._issued_by(parents[-1], parents[-1])):
            return path
    return None


def _check_candidate(cert, status, source, pinned, now, discovered, issues):
    fingerprint = chain._fingerprint(cert)
    name = chain._common_name(cert.subject)
    organization = _organization(cert)
    if not name or not chain._is_ca(cert):
        return
    if not _valid_ca(cert, now):
        if status in {"active", "backup"}:
            issues.append(f"{name}: 官方在用/备用 CA 当前不可用: {fingerprint}")
        elif now < cert.not_valid_before_utc:
            LOGGER.info("发现尚未生效 CA: name=%s sha256=%s", name, fingerprint)
        return
    if fingerprint in {entry["sha256"] for entry in chain.CA_CATALOG.values()}:
        return
    if status == "root" or organization not in chain.SUPPORTED_ISSUER_ORGANIZATIONS or cert.subject == cert.issuer:
        # 已知根的自签版本和交叉签名版本可能指纹不同，但同名同公钥不是新根。
        known = pinned.get(name)
        if known is not None and known.subject == cert.subject and known.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo) == cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo):
            return
        if name in chain.CA_CATALOG and known is None:
            return  # 固定条目核对异常已经报告，不能冒称新根。
        issues.append(f"{name}: 发现未收录根/上级 CA，需人工审核: {fingerprint}")
        return
    if name in chain.CA_CATALOG:
        # 已固定指纹的同名签发 CA 不自动替换。
        issues.append(f"{name}: 发现同名不同指纹 CA，需人工审核: {fingerprint}")
        return
    path = _trusted_suffix(cert, organization, pinned, now)
    if path is None:
        issues.append(f"{name}: 新中间 CA 无法连接到已知上级链: {fingerprint}")
        return
    if fingerprint not in discovered:
        try:
            cache = chain._cache_path(fingerprint, discovered=True)
            if not cache.exists() and len(list(cache.parent.glob("*.pem"))) >= chain.MAX_CACHED_INTERMEDIATES:
                raise ValueError("动态 CA 缓存数量达到上限")
            chain._write_cached_ca(cert, discovered=True)
        except (ValueError, OSError) as exc:
            issues.append(f"{name}: 新中间 CA 缓存失败: {exc}")
            return
        LOGGER.info("已核对并缓存新中间 CA: name=%s sha256=%s source=%s", name, fingerprint, source)
    discovered[fingerprint] = {
        "name": name, "status": status, "source": source, "path": [name, *path],
        "not_after": cert.not_valid_after_utc.isoformat(),
    }


def audit_discovery(client, directory, pinned, now, timeout, issues):
    discovered = {}
    # 自签根仅发现并提示；不会加入信任。只下载活跃/备用的新中间 CA。
    known_urls = {entry["url"] for entry in chain.CA_CATALOG.values()}
    for url, status in sorted(directory.items()):
        if url in known_urls or status in {"retired", "expired"}:
            continue
        try:
            cert = chain._fetch_ca(client, url, "Let's Encrypt", timeout, "pem")
            _check_candidate(cert, status, url, pinned, now, discovered, issues)
        except (ValueError, OSError) as exc:
            issues.append(f"Let's Encrypt 目录证书核对失败: {url}: {exc}")
    # 按签发年份查当前/上一年，避免跨年漏掉近期发布的 CA。
    for year in (now.year - 1, now.year):
        try:
            for cert in fetch_ccadb_year(client, year, timeout):
                _check_candidate(cert, "published", "CCADB", pinned, now, discovered, issues)
        except (ValueError, httpx.HTTPError, OSError, csv.Error) as exc:
            issues.append(f"CCADB {year} 发现失败: {exc}")
    return discovered
