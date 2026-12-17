"""官方目录核对、持久化周期和通知重试测试，不请求外部网络。"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
import asyncio

import pytest

from app.services import ca_catalog_check as module
from app.schemas.config import CACatalogCheckConfig
from test_certificate_chain import hierarchy



@pytest.fixture(autouse=True)
def isolate_discovery(tmp_path, monkeypatch):
    monkeypatch.setattr(module.chain, "CA_CACHE_DIR", tmp_path / "ca-cache")
    monkeypatch.setattr(module.ca_discovery, "fetch_le_directory", lambda *args: {})
    monkeypatch.setattr(module.ca_discovery, "audit_discovery", lambda *args: {})


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_official_catalog_and_expiry(hierarchy):
    certs, calls, _ = hierarchy
    now = datetime.now(timezone.utc)
    report = module.audit_catalog(CACatalogCheckConfig(warn_days=0), now)
    assert report["issues"] == []
    assert len(calls) == len(certs)
    assert len(report["certificates"]) == len(certs)
    report = module.audit_catalog(CACatalogCheckConfig(warn_days=31), now)
    assert len(report["issues"]) == len(certs)
    assert all("即将过期" in issue for issue in report["issues"])


def test_changed_fingerprint_is_not_accepted(hierarchy):
    module.chain.CA_CATALOG["YE1"]["sha256"] = "0" * 64
    report = module.audit_catalog(CACatalogCheckConfig(warn_days=0), datetime.now(timezone.utc))
    assert len(report["issues"]) == 1
    assert "指纹不匹配" in report["issues"][0]
    assert "YE1" not in report["certificates"]


def test_network_failure_is_not_expiry(hierarchy, monkeypatch):
    def fail(*args):
        raise module.chain.CertificateChainError("下载官方 CA 失败: timeout")
    monkeypatch.setattr(module.chain, "_download_ca", fail)
    report = module.audit_catalog(CACatalogCheckConfig(), datetime.now(timezone.utc))
    assert all("核对失败" in issue and "过期" not in issue for issue in report["issues"])


@pytest.mark.anyio
async def test_persisted_cadence_dedup_retry_and_recovery(tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    store_class = module.CACatalogCheckStore
    monkeypatch.setattr(module, "CACatalogCheckStore", lambda: store_class(path))
    monkeypatch.setattr(module, "load_raw_config", lambda: {})
    notify = AsyncMock(side_effect=RuntimeError("发送失败"))
    monkeypatch.setattr(module, "DingDingNotifier", lambda: type("Notifier", (), {"notify": notify})())
    calls = []
    issues = ["YE1: 核对失败"]
    def audit(options, now):
        calls.append(now)
        return {"checked_at": now.isoformat(), "issues": list(issues)}
    monkeypatch.setattr(module, "audit_catalog", audit)
    with pytest.raises(RuntimeError, match="发送失败"):
        await module.check_ca_catalog_if_due()
    notify.side_effect = None
    await module.check_ca_catalog_if_due()
    await module.check_ca_catalog_if_due()
    assert len(calls) == 1
    assert notify.await_count == 2
    def expire():
        store = store_class(path)
        store.state["report"]["checked_at"] = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
        store.save()
    # 默认 30 天，29 天仍使用缓存。
    store = store_class(path)
    store.state["report"]["checked_at"] = (datetime.now(timezone.utc) - timedelta(days=29)).isoformat()
    store.save()
    await module.check_ca_catalog_if_due()
    assert len(calls) == 1
    expire()
    await module.check_ca_catalog_if_due()
    assert len(calls) == 2
    assert notify.await_count == 2
    issues.clear()
    log_info = Mock()
    monkeypatch.setattr(module.LOGGER, "info", log_info)
    expire()
    await module.check_ca_catalog_if_due()
    await module.check_ca_catalog_if_due()
    assert notify.await_count == 2
    assert store_class(path).state["notified_signature"] == "[]"
    log_info.assert_called_once()
    assert "恢复正常" in log_info.call_args.args[0]
    # 恢复后相同异常再次出现仍需告警。
    issues.append("YE1: 核对失败")
    expire()
    await module.check_ca_catalog_if_due()
    await module.check_ca_catalog_if_due()
    assert notify.await_count == 3
    assert notify.call_args.args[0] == "官方 CA 目录核对异常"


@pytest.mark.anyio
async def test_disabled_does_not_access_state(monkeypatch):
    monkeypatch.setattr(module, "load_raw_config", lambda: {"ca_catalog_check": {"enabled": False}})
    monkeypatch.setattr(module, "CACatalogCheckStore", lambda: pytest.fail("不应读取状态"))
    await module.check_ca_catalog_if_due()
    await module.check_ca_catalog_if_due(force=True)


def test_wrong_parent_signature(hierarchy, monkeypatch):
    monkeypatch.setattr(module.chain, "CA_PATHS", {"YE1": ("YE1", "USERTrust RSA Certification Authority")})
    report = module.audit_catalog(CACatalogCheckConfig(warn_days=0), datetime.now(timezone.utc))
    assert any("YE1 -> USERTrust RSA Certification Authority: 签名关系无效" in x for x in report["issues"])


@pytest.mark.anyio
async def test_scheduler_isolates_audit_failure(monkeypatch):
    from app.services import scheduler

    events = []
    async def collect():
        events.append("collect")
    async def check():
        events.append("check")
        scheduler._stop_event.set()
        raise RuntimeError("官方网络失败")
    monkeypatch.setattr(scheduler, "collect_all", collect)
    monkeypatch.setattr(scheduler, "check_ca_catalog_if_due", check)
    scheduler.start_scheduler(run_immediately=True)
    await asyncio.wait_for(scheduler._scheduler_task, 2)
    await scheduler.stop_scheduler()
    assert events == ["collect", "check"]


def test_retired_ca_skipped_but_chain_still_supported(hierarchy):
    certs, calls, leaf = hierarchy
    module.chain.CA_CATALOG["E5"]["status"] = "retired"
    module.chain.CA_CATALOG["YE3"]["status"] = "backup"
    report = module.audit_catalog(CACatalogCheckConfig(warn_days=31), datetime.now(timezone.utc))
    assert "E5" not in report["certificates"]
    assert module.chain.CA_CATALOG["E5"]["url"] not in calls
    assert not any(issue.startswith("E5:") for issue in report["issues"])
    assert any(issue.startswith("YE3:") for issue in report["issues"])
    assert len(calls) == len(certs) - 1
    result = module.chain.complete_certificate_chain(module.chain._pem(leaf("E5")))
    assert result.chain_names == module.chain.CA_PATHS["E5"]


def test_default_monthly_cadence():
    assert CACatalogCheckConfig().interval_hours == 720


@pytest.mark.anyio
async def test_catalog_change_refreshes_recent_report(tmp_path, monkeypatch, hierarchy):
    path = str(tmp_path / "state.json")
    store_class = module.CACatalogCheckStore
    monkeypatch.setattr(module, "CACatalogCheckStore", lambda: store_class(path))
    monkeypatch.setattr(module, "load_raw_config", lambda: {"ca_catalog_check": {"warn_days": 0}})
    notify = AsyncMock()
    monkeypatch.setattr(module, "DingDingNotifier", lambda: type("Notifier", (), {"notify": notify})())
    store = store_class(path)
    store.state["report"] = {"checked_at": datetime.now(timezone.utc).isoformat(), "issues": ["E5: 即将过期"]}
    store.state["notified_signature"] = '["E5: 即将过期"]'
    store.save()
    await module.check_ca_catalog_if_due()
    assert store_class(path).state["report"]["issues"] == []
    notify.assert_not_awaited()
    assert store_class(path).state["notified_signature"] == "[]"
    revision = store_class(path).state["catalog_revision"]
    module.chain.CA_CATALOG["E5"]["status"] = "retired"
    await module.check_ca_catalog_if_due()
    refreshed = store_class(path).state
    assert refreshed["catalog_revision"] != revision
    assert "E5" not in refreshed["report"]["certificates"]
    notify.assert_not_awaited()


@pytest.mark.anyio
async def test_startup_force_rechecks_even_recent_and_deduplicates_alert(tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    store_class = module.CACatalogCheckStore
    monkeypatch.setattr(module, "CACatalogCheckStore", lambda: store_class(path))
    monkeypatch.setattr(module, "load_raw_config", lambda: {})
    notify = AsyncMock()
    monkeypatch.setattr(module, "DingDingNotifier", lambda: type("Notifier", (), {"notify": notify})())
    calls = []
    def audit(options, now):
        calls.append(now)
        return {"checked_at": now.isoformat(), "issues": ["CA: 核对失败"]}
    monkeypatch.setattr(module, "audit_catalog", audit)
    await module.check_ca_catalog_if_due(force=True)
    await module.check_ca_catalog_if_due()
    await module.check_ca_catalog_if_due(force=True)
    await module.check_ca_catalog_if_due()
    assert len(calls) == 2
    assert notify.await_count == 1


@pytest.mark.anyio
async def test_scheduler_startup_checks_concurrently_and_does_not_repeat(monkeypatch):
    from app.services import scheduler

    events = []
    checked = asyncio.Event()
    monkeypatch.setattr(scheduler, "_stop_event", asyncio.Event())
    async def collect():
        events.append("collect")
        # 启动核对无需等待 collect_all 结束。
        await asyncio.wait_for(checked.wait(), 1)
    async def check(*, force=False):
        events.append(("check", force))
        checked.set()
    async def cleanup():
        events.append("cleanup")
        scheduler._stop_event.set()
    monkeypatch.setattr(scheduler, "collect_all", collect)
    monkeypatch.setattr(scheduler, "check_ca_catalog_if_due", check)
    monkeypatch.setattr(scheduler, "cleanup_if_due", cleanup)
    scheduler.start_scheduler(check_ca_on_startup=True)
    await asyncio.wait_for(scheduler._scheduler_task, 2)
    await scheduler.stop_scheduler()
    assert events == ["collect", ("check", True), "cleanup"]


@pytest.mark.anyio
async def test_startup_check_even_if_collection_delayed(monkeypatch):
    from app.services import scheduler

    checked = asyncio.Event()
    monkeypatch.setattr(scheduler, "_stop_event", asyncio.Event())
    async def check(*, force=False):
        assert force
        checked.set()
    monkeypatch.setattr(scheduler, "check_ca_catalog_if_due", check)
    monkeypatch.setattr(scheduler, "collect_all", AsyncMock(side_effect=AssertionError("采集应延后")))
    scheduler.start_scheduler(run_immediately=False, check_ca_on_startup=True)
    await asyncio.wait_for(checked.wait(), 2)
    await scheduler.stop_scheduler()
    scheduler.collect_all.assert_not_awaited()
