import pytest

from proxy_manager import ProxyLeaseManager
import resource_manager as rm


class FakeProxyManager:
    def __init__(self, proxies):
        self.working_proxies = list(proxies)
        self.provider = type("Provider", (), {"name": "test"})()


def _proxy(proxy_id, url="socks5://proxy.example:1080"):
    return {
        "proxy_id": proxy_id,
        "url": url,
        "host": "proxy.example",
        "addr": "proxy.example",
        "port": 1080,
        "type": "socks5",
    }


async def _manager(proxies):
    manager = ProxyLeaseManager(FakeProxyManager(proxies))
    await manager.start()
    return manager


async def _stop(manager):
    await manager.stop()


@pytest.fixture(autouse=True)
def _fast_isolated_lease_pool(monkeypatch):
    """These tests assert lease identity/ownership, not human cooldown or
    the login-reserve buffer. Keep production pacing; zero them only here."""
    monkeypatch.setattr(rm, "LOGIN_RESERVED_PROXIES", 0)
    monkeypatch.setattr(rm, "humanized_proxy_cooldown", lambda: 0.0)


@pytest.mark.asyncio
async def test_proxy_lease_has_unique_lease_id():
    manager = await _manager([_proxy("node-1")])
    try:
        lease = await manager.acquire_proxy("account-a")
        assert lease is not None
        assert lease["__lease_id"]
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_correct_owner_release_frees_node_and_counter():
    manager = await _manager([_proxy("node-1")])
    try:
        lease = await manager.acquire_proxy("account-a")
        assert lease is not None
        proxy_url = manager.proxy_nodes[lease["__proxy_id"]].url

        await manager.release_proxy(
            proxy_url=proxy_url,
            proxy_id=lease["__proxy_id"],
            lease_id=lease["__lease_id"],
            phone="account-a",
        )

        node = manager.proxy_nodes[lease["__proxy_id"]]
        assert not node.is_leased
        assert node.leased_to is None
        assert manager.stats["current_active_leases"] == 0
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_all_proxies_busy_timeout_returns_none_counter_stable():
    manager = await _manager([_proxy("node-1")])
    try:
        first = await manager.acquire_proxy("account-a", timeout=1.0)
        assert first is not None

        node = manager.proxy_nodes[first["__proxy_id"]]
        # Every available node is leased -> a new acquire must WAIT, then time
        # out and return None without touching counters or the existing lease.
        result = await manager.acquire_proxy("account-b", timeout=0.2)
        assert result is None

        assert manager.stats["current_active_leases"] == 1
        assert node.is_leased
        assert node.leased_to == "account-a"
        assert node.lease_id == first["__lease_id"]
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_proxy_lease_double_release_keeps_active_count_zero():
    manager = await _manager([_proxy("node-1")])
    try:
        lease = await manager.acquire_proxy("account-a")
        assert lease is not None
        proxy_url = manager.proxy_nodes[lease["__proxy_id"]].url

        await manager.release_proxy(
            proxy_url=proxy_url,
            proxy_id=lease["__proxy_id"],
            lease_id=lease["__lease_id"],
            phone="account-a",
        )
        await manager.release_proxy(
            proxy_url=proxy_url,
            proxy_id=lease["__proxy_id"],
            lease_id=lease["__lease_id"],
            phone="account-a",
        )

        assert manager.stats["current_active_leases"] == 0
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_proxy_lease_wrong_account_cannot_release():
    manager = await _manager([_proxy("node-1")])
    try:
        lease = await manager.acquire_proxy("account-a")
        assert lease is not None
        proxy_url = manager.proxy_nodes[lease["__proxy_id"]].url

        await manager.release_proxy(
            proxy_url=proxy_url,
            proxy_id=lease["__proxy_id"],
            lease_id=lease["__lease_id"],
            phone="account-b",
        )

        node = manager.proxy_nodes[lease["__proxy_id"]]
        assert node.is_leased
        assert node.leased_to == "account-a"
        assert manager.stats["current_active_leases"] == 1
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_proxy_lease_stale_epoch_cannot_release_new_lease(monkeypatch):
    monkeypatch.setattr("resource_manager.humanized_proxy_cooldown", lambda: 0.0)
    manager = await _manager([_proxy("node-1")])
    try:
        first = await manager.acquire_proxy("account-a")
        assert first is not None
        proxy_url = manager.proxy_nodes[first["__proxy_id"]].url
        await manager.release_proxy(
            proxy_url=proxy_url,
            proxy_id=first["__proxy_id"],
            lease_id=first["__lease_id"],
            phone="account-a",
        )

        second = await manager.acquire_proxy("account-a")
        assert second is not None
        assert second["__lease_id"] != first["__lease_id"]

        await manager.release_proxy(
            proxy_url=proxy_url,
            proxy_id=second["__proxy_id"],
            lease_id=first["__lease_id"],
            phone="account-a",
        )

        node = manager.proxy_nodes[second["__proxy_id"]]
        assert node.is_leased
        assert node.lease_id == second["__lease_id"]
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_leased_proxy_survives_working_registry_removal():
    proxy = _proxy("node-1")
    manager = await _manager([proxy])
    try:
        lease = await manager.acquire_proxy("account-a")
        assert lease is not None
        proxy_url = manager.proxy_nodes[lease["__proxy_id"]].url

        manager.proxy_manager.working_proxies.clear()
        await manager._sync_proxies()
        assert lease["__proxy_id"] in manager.proxy_nodes

        await manager.release_proxy(
            proxy_url=proxy_url,
            proxy_id=lease["__proxy_id"],
            lease_id=lease["__lease_id"],
            phone="account-a",
        )
        await manager._sync_proxies()
        assert lease["__proxy_id"] not in manager.proxy_nodes
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_sync_uses_loaded_proxies_when_working_list_empty():
    loaded = [_proxy("node-loaded")]

    class LoadedOnly:
        def __init__(self):
            self.working_proxies = []
            self.proxies = list(loaded)
            self.provider = type("Provider", (), {"name": "decodo"})()

    manager = ProxyLeaseManager(LoadedOnly())
    await manager.start()
    try:
        assert "node-loaded" in manager.proxy_nodes
        lease = await manager.acquire_proxy("account-a")
        assert lease is not None
        assert lease["__proxy_id"] == "node-loaded"
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_unleased_proxy_removed_from_registry_when_working_registry_removes_it():
    proxy = _proxy("node-1")
    manager = await _manager([proxy])
    try:
        assert "node-1" in manager.proxy_nodes
        manager.proxy_manager.working_proxies.clear()
        await manager._sync_proxies()
        assert "node-1" not in manager.proxy_nodes
    finally:
        await _stop(manager)


@pytest.mark.asyncio
async def test_same_url_keeps_ten_logical_proxy_ids():
    manager = await _manager([_proxy(f"node-{index}") for index in range(10)])
    try:
        leases = [
            await manager.acquire_proxy(f"account-{index}", allow_reserved=True)
            for index in range(10)
        ]

        assert all(leases)
        assert len({lease["__proxy_id"] for lease in leases if lease}) == 10
        assert len(manager.proxy_nodes) == 10
    finally:
        await _stop(manager)


# ---------------------------------------------------------------------------
# Module-based proxy provider routing
# ---------------------------------------------------------------------------

class RoutingFakeProxyManager:
    def __init__(self, name, proxies):
        self.working_proxies = list(proxies)
        self.provider = type("Provider", (), {"name": name})()


def _routing_proxy(provider, proxy_id):
    return {
        "proxy_id": proxy_id,
        "url": f"socks5://{proxy_id}:1080",
        "host": proxy_id,
        "addr": proxy_id,
        "port": 1080,
        "type": "socks5",
        "provider": provider,
    }


@pytest.mark.asyncio
async def test_module_routing_uses_free_provider_for_free_modules():
    decodo = RoutingFakeProxyManager("decodo", [_routing_proxy("decodo", "d1")])
    free = RoutingFakeProxyManager("free", [_routing_proxy("free", "f1")])
    manager = ProxyLeaseManager(
        {"decodo": decodo, "free": free},
        default_provider="decodo",
        free_modules={"auditor", "adder", "dmsender"},
    )
    await manager.start()
    try:
        lease = await manager.acquire_proxy("account-a", module="adder")
        assert lease is not None
        assert manager.proxy_nodes[lease["__proxy_id"]].provider == "free"
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_module_routing_uses_decodo_for_non_free_modules():
    decodo = RoutingFakeProxyManager("decodo", [_routing_proxy("decodo", "d1")])
    free = RoutingFakeProxyManager("free", [_routing_proxy("free", "f1")])
    manager = ProxyLeaseManager(
        {"decodo": decodo, "free": free},
        default_provider="decodo",
        free_modules={"auditor", "adder", "dmsender"},
    )
    await manager.start()
    try:
        lease = await manager.acquire_proxy("account-a", module="scraper_standard")
        assert lease is not None
        assert manager.proxy_nodes[lease["__proxy_id"]].provider == "decodo"
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_module_override_changes_routing():
    decodo = RoutingFakeProxyManager("decodo", [_routing_proxy("decodo", "d1")])
    free = RoutingFakeProxyManager("free", [_routing_proxy("free", "f1")])
    manager = ProxyLeaseManager(
        {"decodo": decodo, "free": free},
        default_provider="decodo",
        free_modules={"auditor", "adder", "dmsender"},
    )
    await manager.start()
    try:
        manager.set_module_provider("videochat", "free")
        lease = await manager.acquire_proxy("account-a", module="videochat")
        assert lease is not None
        assert manager.proxy_nodes[lease["__proxy_id"]].provider == "free"

        manager.set_module_provider("adder", "decodo")
        lease = await manager.acquire_proxy("account-b", module="adder")
        assert lease is not None
        assert manager.proxy_nodes[lease["__proxy_id"]].provider == "decodo"
    finally:
        await manager.stop()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))