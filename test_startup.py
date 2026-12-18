import asyncio

import bot


def test_start_keeps_messages_and_stops_cleanly(monkeypatch):
    """Telegram заменён заглушками: проверяется только логика main()."""
    calls = []

    class Session:
        async def close(self):
            pass

    class FakeBot:
        def __init__(self, token):
            self.session = Session()
            self.attempts = 0

        async def delete_webhook(self, drop_pending_updates):
            calls.append(("webhook", drop_pending_updates))
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("нет сети")

    class FakeDispatcher:
        def __init__(self, **kwargs):
            assert isinstance(kwargs["storage"], bot.SQLiteStorage)
            assert kwargs["events_isolation"] is not None

        def include_router(self, router):
            pass

        async def start_polling(self, client):
            calls.append(("polling",))

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(bot, "Bot", FakeBot)
    monkeypatch.setattr(bot, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(bot, "load_token", lambda: "test")
    monkeypatch.setattr(bot.asyncio, "sleep", no_sleep)

    asyncio.run(bot.main())

    assert calls == [("webhook", False), ("webhook", False), ("polling",)]
