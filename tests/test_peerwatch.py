"""Сторож Bobr Nodes: пять минут тишины — сообщение, вернулся — второе; без интернета у себя — молчим."""
import asyncio

import pytest

from tests.test_system import env_setup


def test_clean_url():
    from app import peerwatch as pw
    assert pw.clean_url("https://nodes.example.com/app?x=1") == "https://nodes.example.com"
    for bad in ("http://nodes.example.com", "https://127.0.0.1", "https://bot", "https://a:b@x.com", "https://[::1]", ""):
        with pytest.raises(ValueError):
            pw.clean_url(bad)


def test_watch(tmp_path, monkeypatch):
    env_setup(tmp_path, monkeypatch)
    from app import db as D, peerwatch as pw
    D._engine = D._sessionmaker = None
    up, sent = {"peer": True, "net": True}, []

    async def alive(url, health=True):
        return up["peer"] if health else up["net"]

    async def emit(ctx, ev, text, *a, **k):
        sent.append((ev, text))
    monkeypatch.setattr(pw, "alive", alive)
    monkeypatch.setattr(pw.events, "emit", emit)

    async def go():
        await D.init_db()
        await pw.tick(None)                       # никого не сторожим
        await pw.register("https://nodes.example.com")
        await pw.tick(None)
        up["peer"] = up["net"] = False            # пропал интернет у нас
        for _ in range(9):
            await pw.tick(None)
        assert not sent
        up["net"] = True
        for i in range(8):
            await pw.tick(None)
            await pw.register("https://nodes.example.com") if i == 2 else None   # повторная отметка счёт не сбрасывает
            assert len(sent) == (1 if i >= 4 else 0)
        up["peer"] = True
        await pw.tick(None)
        await pw.tick(None)
        assert [e for e, _ in sent] == ["peer", "peer"] and "не отвечает" in sent[0][1] and "снова работает" in sent[1][1]
    asyncio.run(go())
