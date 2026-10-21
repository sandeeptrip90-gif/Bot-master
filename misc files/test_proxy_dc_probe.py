from unittest.mock import MagicMock, patch

from resource_manager import TELEGRAM_DC_PROBE, probe_telegram_dc


def test_probe_connects_to_telegram_dc_not_a_website():
    sock = MagicMock()
    proxy = MagicMock()
    proxy.connect.return_value = sock

    with patch("python_socks.sync.Proxy.from_url", return_value=proxy) as from_url:
        latency = probe_telegram_dc("http://user:pass@dc.example:10001", timeout=2.0)

    from_url.assert_called_once_with("http://user:pass@dc.example:10001")
    proxy.connect.assert_called_once_with(
        dest_host=TELEGRAM_DC_PROBE[0],
        dest_port=TELEGRAM_DC_PROBE[1],
        timeout=2.0,
    )
    sock.close.assert_called_once()
    assert TELEGRAM_DC_PROBE == ("149.154.167.51", 443)
    assert latency is not None and latency >= 0


def test_probe_returns_none_when_connect_fails():
    proxy = MagicMock()
    proxy.connect.side_effect = TimeoutError("proxy timeout")

    with patch("python_socks.sync.Proxy.from_url", return_value=proxy):
        assert probe_telegram_dc("socks5://proxy.example:1080") is None


def test_probe_skips_empty_url():
    assert probe_telegram_dc("") is None
    assert probe_telegram_dc(None) is None  # type: ignore[arg-type]


def test_decodo_sticky_count_follows_config(monkeypatch):
    from resource_manager import CONFIG, DecodoProxyProvider

    monkeypatch.setitem(CONFIG, "DECODO_PROXY_COUNT", 100)
    monkeypatch.setitem(CONFIG, "DECODO_PROXY_LIST_URL", "")
    monkeypatch.delenv("DECODO_PROXY_LIST_URL", raising=False)
    monkeypatch.delenv("DECODO_API_URL", raising=False)
    monkeypatch.setenv("DECODO_USERNAME", "acct")
    monkeypatch.setenv("DECODO_PASSWORD", "secret")
    nodes = DecodoProxyProvider().load()
    assert len(nodes) == 100
    assert len({n.username for n in nodes}) == 100
