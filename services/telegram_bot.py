"""Use successful getUpdates responses as the VPN health signal."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram import Bot
from aiogram.utils.exceptions import NetworkError, RetryAfter, TelegramAPIError
from aiohttp import ClientConnectorError

log = logging.getLogger(__name__)
HEARTBEAT = Path(__file__).resolve().parents[1] / ".cache" / "telegram-poll.ok"


class FestivalBot(Bot):
    _next_touch = 0.0

    def _mark_poll(self):
        now = time.monotonic()
        if now < self._next_touch:
            return
        self._next_touch = now + 5
        try:
            HEARTBEAT.parent.mkdir(exist_ok=True)
            HEARTBEAT.touch(mode=0o600)
        except OSError:
            log.warning("Не удалось обновить отметку связи с Telegram", exc_info=True)

    async def get_updates(self, *args, **kwargs):
        # A retry keeps the original offset. Let the dispatcher handle persistent failures.
        try:
            updates = await super().get_updates(*args, **kwargs)
        except (TelegramAPIError, asyncio.TimeoutError) as exc:
            if isinstance(exc, RetryAfter):
                delay = exc.timeout
            elif isinstance(exc, (NetworkError, asyncio.TimeoutError)) or str(exc).lower() == "bad gateway":
                delay = 1
            else:
                raise
            log.warning("getUpdates: %s, повтор через %s с", type(exc).__name__, delay)
            await asyncio.sleep(delay)
            updates = await super().get_updates(*args, **kwargs)
        self._mark_poll()
        return updates

    async def send_message(self, *args, **kwargs):
        try:
            return await super().send_message(*args, **kwargs)
        except NetworkError as exc:
            # Only retry a failed connection, never an ambiguous delivery timeout.
            if not isinstance(exc.__context__, ClientConnectorError):
                raise
            log.warning("Не удалось подключиться для sendMessage, повтор через 2 с")
            await asyncio.sleep(2)
            return await super().send_message(*args, **kwargs)


@asynccontextmanager
async def telegram_bot(token: str):
    from config import TELEGRAM_PROXY

    bot = FestivalBot(token=token, proxy=TELEGRAM_PROXY, timeout=30)
    try:
        yield bot
    finally:
        await (await bot.get_session()).close()
