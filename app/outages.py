"""Статистика обрывов серверов и готовое обращение в поддержку Astra.

Поддержка Astra просит при обрыве прислать время с часовым поясом и провайдера, откуда проверяли, —
чтобы сопоставить с журналом узла. Мониторинг записывает каждый обрыв (с первой неудачной проверки
до первой удачной), а админ одной кнопкой получает текст обращения со всеми данными.
"""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from .db import Outage, Server, session, utcnow

log = logging.getLogger(__name__)

MSK = timezone(timedelta(hours=3))
ASTRA_SUPPORT = "https://t.me/astravpsbot"
_origin: tuple[float, str] | None = None
ORIGIN_TTL = 6 * 3600


async def origin() -> str:
    """Откуда идут проверки: внешний IP сервера бота и его провайдер (ipinfo.io, запасной — ip-api.com)."""
    global _origin
    if _origin and time.time() - _origin[0] < ORIGIN_TTL:
        return _origin[1]
    text = ""
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            try:
                j = (await c.get("https://ipinfo.io/json")).json()
                parts = [j.get("org"), ", ".join(x for x in (j.get("city"), j.get("country")) if x)]
                text = f"IP {j['ip']}, " + ", ".join(p for p in parts if p) if j.get("ip") else ""
            except Exception:
                j = (await c.get("http://ip-api.com/json/?fields=query,isp,org,as,city,country")).json()
                if j.get("query"):
                    prov = j.get("isp") or j.get("org") or ""
                    asn = (j.get("as") or "").split(" ")[0]
                    text = f"IP {j['query']}, {prov}" + (f" ({asn})" if asn else "") + (f", {j.get('city')}, {j.get('country')}" if j.get("city") else "")
    except Exception:
        log.debug("monitor origin lookup failed", exc_info=True)
    if text:
        _origin = (time.time(), text[:200])
    return text or (_origin[1] if _origin else "")


async def start(srv: Server, started: datetime, power: str) -> None:
    """Обрыв подтверждён (несколько проверок подряд без ответа)."""
    async with session() as s:
        s.add(Outage(server_id=srv.id, astra_id=srv.astra_id or 0, ip=srv.ip or "", started_at=started,
                     power=(power or "")[:24], origin=await origin()))
        await s.commit()


async def finish(server_id: int, ended: datetime) -> Outage | None:
    async with session() as s:
        row = (await s.execute(select(Outage).where(Outage.server_id == server_id, Outage.ended_at.is_(None))
                               .order_by(Outage.id.desc()).limit(1))).scalar_one_or_none()
        if row:
            row.ended_at = ended
            await s.commit()
        return row


async def recent(server_id: int, days: int = 30) -> list[Outage]:
    async with session() as s:
        return list((await s.execute(select(Outage).where(Outage.server_id == server_id,
                                                          Outage.started_at > utcnow() - timedelta(days=days))
                                     .order_by(Outage.started_at.desc()))).scalars().all())


def _mins(o: Outage, now: datetime) -> int:
    return max(1, round(((o.ended_at or now) - o.started_at).total_seconds() / 60))


def _dur(m: int) -> str:
    if m < 60:
        return f"{m} мин"
    h, mm = divmod(m, 60)
    return f"{h} ч {mm} мин" if mm else f"{h} ч"


def _span(o: Outage, tz: timezone) -> str:
    a = o.started_at.astimezone(tz)
    if o.ended_at is None:
        return f"{a:%d.%m.%Y %H:%M} – продолжается"
    b = o.ended_at.astimezone(tz)
    return f"{a:%d.%m.%Y %H:%M}–{b:%H:%M}" if a.date() == b.date() else f"{a:%d.%m.%Y %H:%M} – {b:%d.%m.%Y %H:%M}"


def stats_line(items: list[Outage]) -> str:
    if not items:
        return "Обрывов за 30 дней нет."
    now = utcnow()
    total = sum(_mins(o, now) for o in items)
    return f"За 30 дней: {len(items)} обр., суммарно {_dur(total)}."


async def ticket_text(server_id: int, limit: int = 10) -> str:
    """Текст обращения в поддержку Astra (простой текст — его копируют и пересылают)."""
    async with session() as s:
        srv = await s.get(Server, server_id)
    if srv is None:
        return ""
    items = await recent(server_id)
    now = utcnow()
    org = (items[0].origin if items and items[0].origin else "") or await origin()
    lines = [
        f"Здравствуйте! Обрывы связи с VPS №{srv.astra_id} (IP {srv.ip or '—'}, локация {(srv.location or '').upper()}).",
        "",
        "Как проверяем: раз в минуту TCP-подключение к портам 22, 80, 443 с таймаутом 4 с. "
        "Обрыв — когда ни один порт не ответил (ни соединения, ни отказа) несколько проверок подряд.",
        f"Откуда проверяем: {org or 'сервер нашего бота (провайдер не определился)'}.",
        "",
    ]
    if not items:
        lines.append("За последние 30 дней наш мониторинг обрывов не зафиксировал.")
    else:
        lines.append("Обрывы (время по Москве, UTC+3; в скобках — UTC):")
        for o in items[:limit]:
            pw = f", ВМ по API: {o.power}" if o.power else ""
            lines.append(f"• {_span(o, MSK)} (UTC {_span(o, timezone.utc)}) — {_dur(_mins(o, now))}{pw}")
        if len(items) > limit:
            lines.append(f"…и ещё {len(items) - limit} раньше.")
        lines += ["", stats_line(items)]
    lines += ["", "Просим сопоставить с журналом узла и подсказать причину."]
    return "\n".join(lines)


def ticket_html(text: str) -> str:
    return "📝 <b>Обращение в поддержку Astra</b>\n<i>Скопируйте текст и отправьте в @astravpsbot</i>\n\n<pre>" + html.escape(text) + "</pre>"
