"""Тесты точечных исправлений (P0-1 …)."""
import pytest

from app import tg_channels


class TestCurlCffiTransport:
    """P0-1: curl_cffi импортируется из curl_cffi.requests и реально поднимается."""

    def test_import_path_fixed(self):
        pytest.importorskip("curl_cffi")
        assert tg_channels.HAS_CURL_CFFI is True
        assert tg_channels.CurlAsyncSession is not None

    async def test_open_chooses_curl_transport(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        try:
            assert client._curl is not None
            assert client._httpx is None
        finally:
            await client.close()

    async def test_open_is_idempotent(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        first = client._curl
        await client.open()  # второй вызов не пересоздаёт транспорт
        try:
            assert client._curl is first
        finally:
            await client.close()

    async def test_close_resets_transport(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        await client.close()
        assert client._curl is None and client._httpx is None
