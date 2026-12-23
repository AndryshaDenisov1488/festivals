import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from aiogram import Bot
from aiogram.utils.exceptions import NetworkError, RetryAfter, TelegramAPIError
from aiohttp import ClientConnectorError

from services import telegram_bot as service


@pytest.mark.parametrize("error,delay", [
    (NetworkError("disconnected"), 1), (RetryAfter(7), 7),
    (TelegramAPIError("Bad Gateway"), 1), (asyncio.TimeoutError(), 1),
])
def test_poll_retries_same_offset(tmp_path, monkeypatch, error, delay):
    beat = tmp_path / "poll"
    monkeypatch.setattr(service, "HEARTBEAT", beat)
    bot = service.FestivalBot("123456:test")
    with patch.object(Bot, "get_updates", side_effect=[error, []]) as poll, patch("asyncio.sleep") as wait:
        assert asyncio.run(bot.get_updates(offset=123, timeout=20)) == []
        assert beat.exists()
        assert poll.await_count == 2 and poll.await_args_list[0] == poll.await_args_list[1]
        wait.assert_awaited_once_with(delay)


def test_no_ambiguous_resend():
    bot = service.FestivalBot("123456:test")
    with patch.object(Bot, "send_message", side_effect=NetworkError("disconnected")) as send:
        with pytest.raises(NetworkError):
            asyncio.run(bot.send_message(123, "test"))
        send.assert_awaited_once()
    error = NetworkError("connection failed")
    error.__context__ = ClientConnectorError(None, OSError())
    with patch.object(Bot, "send_message", side_effect=[error, True]) as send, patch("asyncio.sleep"):
        assert asyncio.run(bot.send_message(123, "test"))
        assert send.await_count == 2


def test_session_closed_on_failure():
    session = AsyncMock()

    async def request():
        async with service.telegram_bot("123456:test"):
            raise RuntimeError("test")

    with patch.object(Bot, "get_session", return_value=session), pytest.raises(RuntimeError):
        asyncio.run(request())
    session.close.assert_awaited_once()
