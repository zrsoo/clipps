import sys
import types

import pytest

from clipbot.ingest import chat, chat_innertube


def test_live_chat_goes_back_to_innertube_after_a_failed_init(monkeypatch):
    """One failed innertube init (a bot-checked watch page) must not leave the reader stuck on
    chat-downloader for the rest of the stream."""
    inits = []

    class FakeInnertube:
        def __init__(self, *a, **k):
            pass

        def init(self):
            inits.append(1)
            if len(inits) == 1:
                raise chat_innertube.ChatUnavailable("no live chat")
            return self

        def live_items(self, stop):
            yield 0, "addChatItemAction", {}

    class FakeCD:
        def __init__(self, **k):
            pass

        def get_chat(self, *a, **k):
            raise RuntimeError("LoginRequired: Sign in to confirm you're not a bot")

    monkeypatch.setattr(chat_innertube, "InnertubeChat", FakeInnertube)
    monkeypatch.setattr(chat_innertube, "to_event", lambda *a: "ev")
    monkeypatch.setitem(sys.modules, "chat_downloader", types.SimpleNamespace(ChatDownloader=FakeCD))
    src = chat.LiveChatSource("vid")
    with pytest.raises(RuntimeError):
        list(src._iter_once())  # innertube init fails, chat-downloader is bot-checked
    assert src.backend == "chat-downloader"
    assert list(src._iter_once()) == ["ev"]  # the retry tries innertube again
    assert src.backend == "innertube" and len(inits) == 2
