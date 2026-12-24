"""Сторож соседа: Bobr Nodes живёт на другом сервере и, если тот упадёт, сам об этом сообщить не сможет.

Bobr Nodes раз в час называет свой адрес (POST /api/svc/watch), здесь раз в минуту открываем его /health.
Пять минут тишины — сообщение администраторам, вернулся — ещё одно. Если интернета нет у нас самих, молчим.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import time
from urllib.parse import urlsplit

import httpx

from . import events
from .selfupdate import get_setting, set_setting

log = logging.getLogger(__name__)

KEY = "watch_peer"
FAILS = 5
FORGET = 30 * 86400      # месяц не отвечает и не напоминает о себе — его больше нет


def clean_url(url: str) -> str:
    """Только https://домен — без путей, портов внутренней сети и IP."""
    u = urlsplit((url or "").strip())
    host = u.hostname or ""
    try:
        ipaddress.ip_address(host)
        host = ""
    except ValueError:
        pass
    if u.scheme != "https" or "." not in host or u.username or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Нужен адрес вида https://домен")
    return f"https://{host}" + (f":{u.port}" if u.port else "")


async def state() -> dict:
    try:
        return json.loads(await get_setting(KEY) or "{}")
    except ValueError:
        return {}


async def register(url: str) -> None:
    url, st = clean_url(url), await state()
    if st.get("url") != url:
        st = {"url": url, "fails": 0}
    await set_setting(KEY, json.dumps({**st, "seen": int(time.time())}))


async def alive(url: str, health: bool = True) -> bool:
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url + ("/health" if health else ""))
        return r.status_code == 200 if health else True
    except httpx.HTTPError:
        return False


def _dur(sec: float) -> str:
    m = max(1, round(sec / 60))
    return f"{m} мин" if m < 60 else f"{m // 60} ч {m % 60} мин"


async def tick(ctx) -> None:
    st = await state()
    url = st.get("url")
    if not url:
        return
    now = time.time()
    if now - st.get("seen", now) > FORGET and st.get("down"):
        await set_setting(KEY, "{}")
        return
    if await alive(url):
        if st.get("down"):
            await events.emit(ctx, "peer", f"🟢 <b>Bobr Nodes снова работает</b>\nНе отвечал {_dur(now - st['since'])}.")
        if st.get("fails") or st.get("down"):
            await set_setting(KEY, json.dumps({"url": url, "fails": 0, "seen": st.get("seen", int(now))}))
        return
    if st.get("down") or not await alive("https://api.telegram.org", health=False):
        return   # уже сообщили — или интернета нет у нас самих
    st["fails"] = st.get("fails", 0) + 1
    st.setdefault("since", int(now))
    if st["fails"] >= FAILS:
        st["down"] = True
    await set_setting(KEY, json.dumps(st))
    if st.get("down"):
        await events.emit(ctx, "peer", f"🔴 <b>Bobr Nodes не отвечает {_dur(now - st['since'])}</b>\n{url.removeprefix('https://')}\n\n"
                          "Пока он лежит, за нодами никто не следит: ни сообщений об авариях, ни починки. Клиенты при этом работают.\n"
                          "Проверьте, включён ли его сервер, и на нём: <code>bnodes status</code>, затем <code>bnodes restart</code>.")
