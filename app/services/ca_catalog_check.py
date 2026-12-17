"""周期核对官方 CA，保留本地信任目录并持久化检查和通知状态。"""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import hashlib

from cryptography.exceptions import InvalidSignature

from app.config import load_raw_config
from app.schemas.config import CACatalogCheckConfig
from app.services import ca_discovery
from app.utils import certificate_chain as chain
from app.utils.logger import get_logger
from app.utils.notifier import DingDingNotifier
from app.utils.store import StoreBase

LOGGER = get_logger("app.ca_catalog_check")
_check_lock = asyncio.Lock()


class CACatalogCheckStore(StoreBase):
    """检查时间与已发送通知一起持久化，避免周期内重复下载和重复通知。"""

    def __init__(self, path="data/ca_catalog_check.json"):
        self.state = {}
        super().__init__(path)

    def _load_from_raw(self, raw):
        if not isinstance(raw, dict):
            raise ValueError("CA 检查状态必须是对象")
        self.state = raw

    def _dump_to_raw(self):
        return self.state

    def save(self):
        self._persist()


def audit_catalog(options: CACatalogCheckConfig, now: datetime) -> dict:
    """核对已有条目；下载复用固定官方地址、大小限制、CA 身份及指纹校验。"""
    certificates, details, issues, statuses = {}, {}, [], {}
    directory = {}
    # 检查本项目管理的缓存，不扫描业务证书或系统 CA 目录。
    for kind in ("pinned", "discovered"):
        for path in sorted((chain.CA_CACHE_DIR / kind).glob("*.pem")):
            try:
                chain._read_cached_ca(path)
            except (OSError, chain.CertificateChainError) as exc:
                issues.append(f"本地 CA 缓存损坏: {path.name}: {exc}")
    with chain.httpx.Client() as client:
        if options.discovery_enabled:
            try:
                directory = ca_discovery.fetch_le_directory(client, options.timeout_seconds)
            except (ValueError, OSError, chain.httpx.HTTPError) as exc:
                issues.append(f"Let's Encrypt 官方目录发现失败: {exc}")
        for name, entry in chain.CA_CATALOG.items():
            official_status = directory.get(entry["url"])
            status = official_status if official_status in {"active", "backup", "retired", "expired"} else entry.get("status", "published")
            statuses[name] = status
            if status in {"retired", "expired"}:
                continue
            try:
                cert = chain._download_ca(client, name, options.timeout_seconds)
            except chain.CertificateChainError as exc:
                issues.append(f"{name}: 核对失败: {exc}")
                continue
            certificates[name] = cert
            details[name] = {
                "url": entry["url"], "sha256": chain._fingerprint(cert), "status": status,
                "not_before": cert.not_valid_before_utc.isoformat(),
                "not_after": cert.not_valid_after_utc.isoformat(),
            }
            # 固定指纹验证通过的文件可以修复损坏缓存；远端失败时保留本地。
            if cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
                try:
                    chain._write_cached_ca(cert)
                except (ValueError, OSError) as exc:
                    issues.append(f"{name}: CA 缓存写入失败: {exc}")
            if now < cert.not_valid_before_utc:
                issues.append(f"{name}: 尚未生效: {cert.not_valid_before_utc.isoformat()}")
            elif now >= cert.not_valid_after_utc:
                issues.append(f"{name}: 已过期: {cert.not_valid_after_utc.isoformat()}")
            elif cert.not_valid_after_utc <= now + timedelta(days=options.warn_days):
                issues.append(f"{name}: 即将过期: {cert.not_valid_after_utc.isoformat()}")
    edges = set()
    for path in chain.CA_PATHS.values():
        edges.update(zip(path, path[1:]))
        edges.add((path[-1], path[-1]))
    for child, parent in sorted(edges):
        if child not in certificates or parent not in certificates:
            continue
        try:
            certificates[child].verify_directly_issued_by(certificates[parent])
        except (ValueError, TypeError, InvalidSignature) as exc:
            issues.append(f"{child} -> {parent}: 签名关系无效: {type(exc).__name__}")
    discovered = {}
    if options.discovery_enabled:
        with chain.httpx.Client() as client:
            discovered = ca_discovery.audit_discovery(client, directory, certificates, now,
                                                      options.timeout_seconds, issues)
    # 检查已发现的缓存证书签名；过期历史证书不作为在用证书发告警。
    for cert in chain._cached_intermediates():
        if not ca_discovery._valid_ca(cert, now):
            continue
        organization = ca_discovery._organization(cert)
        if (organization not in chain.SUPPORTED_ISSUER_ORGANIZATIONS
                or not ca_discovery._trusted_suffix(cert, organization, certificates, now)):
            issues.append(f"本地新中间 CA 未连到已核对的上级链: {chain._fingerprint(cert)}")
    issues = sorted(set(issues))
    LOGGER.info("官方 CA 核对结束: total=%s retired=%s verified=%s issues=%s",
                len(chain.CA_CATALOG),
                sum(status in {"retired", "expired"} for status in statuses.values()),
                len(details), len(issues))
    for issue in issues:
        LOGGER.warning("官方 CA 核对: %s", issue)
    return {"checked_at": now.isoformat(), "certificates": details, "statuses": statuses,
            "discovered": discovered, "issues": issues}


async def check_ca_catalog_if_due(*, force: bool = False):
    """启动时强制核对，其余按周期；网络检查在线程池执行，通知失败下一轮重试。"""
    async with _check_lock:
        options = CACatalogCheckConfig.model_validate(load_raw_config().get("ca_catalog_check", {}))
        if not options.enabled:
            return
        store = CACatalogCheckStore()
        now = datetime.now(timezone.utc)
        report = store.state.get("report")
        last = datetime.fromisoformat(report["checked_at"]) if report else None
        # 目录或告警阈值变化时立即刷新，旧版本缓存不能延迟新策略生效。
        revision = hashlib.sha256(json.dumps({
            "catalog": chain.CA_CATALOG, "paths": chain.CA_PATHS,
            "warn_days": options.warn_days, "discovery_enabled": options.discovery_enabled,
        }, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        if (force or last is None or store.state.get("catalog_revision") != revision
                or now - last >= timedelta(hours=options.interval_hours)):
            report = await asyncio.to_thread(audit_catalog, options, now)
            store.state["report"] = report
            store.state["catalog_revision"] = revision
            store.save()
        signature = json.dumps(report["issues"], ensure_ascii=False)
        previous = store.state.get("notified_signature", "[]")
        if signature == previous:
            return
        if report["issues"]:
            await DingDingNotifier().notify("官方 CA 目录核对异常", "\n".join(report["issues"]))
        else:
            # 恢复仅记录日志，同时清除去重状态，确保同一异常再次出现时仍告警。
            LOGGER.info("官方 CA 目录核对恢复正常：受监控 CA 的官方指纹、有效期和链签名检查通过。")
        store.state["notified_signature"] = signature
        store.save()
