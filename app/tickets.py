"""Обращения в поддержку: переписка клиента с администратором и передача технических проблем провайдеру."""
from __future__ import annotations

import asyncio
import html
import time
from urllib.parse import quote

from sqlalchemy import func, select

from .config import env
from .db import Server, Ticket, TicketMessage, User, session, utcnow
from .services import Ctx, UserError, flag, os_label
from .settings import fmt_rub, load_settings

STATUS = {"open": "Ждёт ответа", "answered": "Ответили", "provider": "У провайдера", "closed": "Решено"}
MAX_TEXT = 4000


def _clean(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise UserError("Напишите сообщение.")
    if len(text) > MAX_TEXT:
        raise UserError(f"Сообщение длиннее {MAX_TEXT} символов. Разбейте его на несколько.")
    return text


def _ticket_dict(t: Ticket, last: TicketMessage | None = None, for_admin: bool = False) -> dict:
    d = {"id": t.id, "subject": t.subject, "status": t.status, "status_text": STATUS.get(t.status, t.status),
         "server_id": t.server_id, "created": t.created_at.isoformat(), "updated": t.updated_at.isoformat(),
         "unread": t.unread_admin if for_admin else t.unread_client}
    if last is not None:
        d["last"] = {"author": last.author, "text": last.text[:140], "created": last.created_at.isoformat()}
    if for_admin:
        d["tg_id"] = t.tg_id
    return d


def channel_link(ctx: Ctx, tid: int) -> str:
    """Кнопка в канале. С главным мини-приложением — открывает обращение сразу; без него — через бота (он пришлёт кнопку)."""
    if getattr(ctx, "bot_main_app", False):
        return f"https://t.me/{ctx.bot_username}?startapp=ticket_{tid}"
    return f"https://t.me/{ctx.bot_username}?start=ticket_{tid}"


def _srv_brief(srv: Server | None) -> dict | None:
    if srv is None:
        return None
    return {"id": srv.id, "name": srv.name, "flag": flag(srv.location), "ip": srv.ip, "astra_id": srv.astra_id}


def _srv_line(srv: Server | None) -> str:
    """Строка «по какому серверу» для уведомления администратору."""
    if srv is None:
        return "🖥 Сервер не указан"
    return f"🖥 {flag(srv.location)} <b>{html.escape(srv.name)}</b> · <code>{html.escape(srv.ip or '—')}</code> · ID {srv.astra_id}"


def _msg_dict(m: TicketMessage) -> dict:
    return {"id": m.id, "author": m.author, "text": m.text, "source": m.source, "created": m.created_at.isoformat()}


async def _last_messages(s, ids: list[int], include_notes: bool) -> dict[int, TicketMessage]:
    if not ids:
        return {}
    q = select(TicketMessage).where(TicketMessage.ticket_id.in_(ids))
    if not include_notes:
        q = q.where(TicketMessage.author.in_(["client", "admin", "system"]))
    out: dict[int, TicketMessage] = {}
    for m in (await s.execute(q.order_by(TicketMessage.id))).scalars():
        out[m.ticket_id] = m
    return out


def _admin_link(tid: int) -> str:
    return f"{env().public_url.rstrip('/')}/admin?ticket={tid}"


def _client_link(tid: int) -> str:
    return f"{env().public_url.rstrip('/')}/app?ticket={tid}"


async def _ping_admins(ctx: Ctx, text: str, tid: int) -> None:
    from . import events
    # в канале — ссылка на бота: он пришлёт кнопку, открывающую обращение в админке
    btn = (f"💬 Открыть обращение #{tid}", channel_link(ctx, tid)) if ctx.bot_username else None
    await events.emit(ctx, "tickets", text, admin_url=_admin_link(tid), channel_button=btn)


# ───────────────────────── клиент ─────────────────────────


async def create(ctx: Ctx, tg_id: int, subject: str, text: str, server_id: int | None = None, source: str = "app") -> Ticket:
    text = _clean(text)
    subject = " ".join((subject or "").split())[:120] or (text.split("\n")[0][:60] + ("…" if len(text) > 60 else ""))
    async with session() as s:
        if server_id is not None:
            srv = await s.get(Server, server_id)
            if srv is None or srv.tg_id != tg_id:
                raise UserError("Сервер не найден.")
        # защита от спама: не больше 5 открытых обращений
        n_open = (await s.execute(select(func.count()).select_from(Ticket).where(Ticket.tg_id == tg_id, Ticket.status != "closed"))).scalar_one()
        if n_open >= 5:
            raise UserError("У вас уже 5 открытых обращений. Дождитесь ответа или закройте решённые.")
        srv = await s.get(Server, server_id) if server_id is not None else None
        t = Ticket(tg_id=tg_id, subject=subject, server_id=server_id, status="open", unread_admin=True)
        s.add(t)
        await s.flush()
        s.add(TicketMessage(ticket_id=t.id, author="client", text=text, source=source))
        u = await s.get(User, tg_id)
        await s.commit()
    who = html.escape(u.first_name or (("@" + u.username) if u and u.username else str(tg_id))) if u else str(tg_id)
    await _ping_admins(ctx, f"🆕 Обращение #{t.id} от {who}\n<b>{html.escape(t.subject)}</b>\n{_srv_line(srv)}\n\n{html.escape(text[:600])}", t.id)
    return t


async def list_client(tg_id: int) -> list[dict]:
    async with session() as s:
        rows = (await s.execute(select(Ticket).where(Ticket.tg_id == tg_id).order_by(Ticket.updated_at.desc()).limit(50))).scalars().all()
        last = await _last_messages(s, [t.id for t in rows], include_notes=False)
    return [_ticket_dict(t, last.get(t.id)) for t in rows]


async def get_client(tg_id: int, tid: int) -> dict:
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None or t.tg_id != tg_id:
            raise UserError("Обращение не найдено.")
        msgs = (await s.execute(select(TicketMessage).where(TicketMessage.ticket_id == tid, TicketMessage.author != "note").order_by(TicketMessage.id))).scalars().all()
        if t.unread_client:
            t.unread_client = False
            await s.commit()
        srv = await s.get(Server, t.server_id) if t.server_id else None
    d = _ticket_dict(t)
    d["messages"] = [_msg_dict(m) for m in msgs]
    d["server"] = {"id": srv.id, "name": srv.name, "flag": flag(srv.location)} if srv else None
    d["last_id"] = msgs[-1].id if msgs else 0
    return d


async def client_reply(ctx: Ctx, tg_id: int, tid: int, text: str, source: str = "app") -> None:
    text = _clean(text)
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None or t.tg_id != tg_id:
            raise UserError("Обращение не найдено.")
        reopened = t.status == "closed"
        s.add(TicketMessage(ticket_id=tid, author="client", text=text, source=source))
        if t.status != "provider":
            t.status = "open"
        t.unread_admin, t.updated_at = True, utcnow()
        await s.commit()
        subject = t.subject
        srv = await s.get(Server, t.server_id) if t.server_id else None
    head = "🔁 Клиент снова открыл" if reopened else "💬 Новое сообщение в"
    await _ping_admins(ctx, f"{head} обращении #{tid} «{html.escape(subject)}»\n{_srv_line(srv)}\n\n{html.escape(text[:600])}", tid)


async def client_close(tg_id: int, tid: int) -> None:
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None or t.tg_id != tg_id:
            raise UserError("Обращение не найдено.")
        t.status, t.updated_at = "closed", utcnow()
        s.add(TicketMessage(ticket_id=tid, author="system", text="Клиент закрыл обращение"))
        await s.commit()


async def latest_open(tg_id: int) -> Ticket | None:
    """Последнее незакрытое обращение — туда попадают сообщения, написанные боту в чат."""
    async with session() as s:
        return (await s.execute(select(Ticket).where(Ticket.tg_id == tg_id, Ticket.status != "closed").order_by(Ticket.updated_at.desc()))).scalars().first()


async def unread_for_client(tg_id: int) -> int:
    async with session() as s:
        return (await s.execute(select(func.count()).select_from(Ticket).where(Ticket.tg_id == tg_id, Ticket.unread_client.is_(True)))).scalar_one()


# ───────────────────────── администратор ─────────────────────────


async def list_admin(status: str = "") -> dict:
    async with session() as s:
        q = select(Ticket)
        if status == "active":
            q = q.where(Ticket.status.in_(["open", "provider"]))
        elif status:
            q = q.where(Ticket.status == status)
        rows = (await s.execute(q.order_by(Ticket.unread_admin.desc(), Ticket.updated_at.desc()).limit(100))).scalars().all()
        last = await _last_messages(s, [t.id for t in rows], include_notes=True)
        users = {u.tg_id: u for u in (await s.execute(select(User).where(User.tg_id.in_({t.tg_id for t in rows})))).scalars()} if rows else {}
        sids = {t.server_id for t in rows if t.server_id}
        srvs = {x.id: x for x in (await s.execute(select(Server).where(Server.id.in_(sids)))).scalars()} if sids else {}
        counts = dict((await s.execute(select(Ticket.status, func.count()).group_by(Ticket.status))).all())
        unread = (await s.execute(select(func.count()).select_from(Ticket).where(Ticket.unread_admin.is_(True)))).scalar_one()
    items = []
    for t in rows:
        d = _ticket_dict(t, last.get(t.id), for_admin=True)
        u = users.get(t.tg_id)
        d["client"] = {"tg_id": t.tg_id, "username": u.username if u else None, "first_name": u.first_name if u else None}
        d["server"] = _srv_brief(srvs.get(t.server_id))
        items.append(d)
    return {"items": items, "counts": counts, "unread": unread}


async def get_admin(tid: int) -> dict:
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None:
            raise UserError("Обращение не найдено.")
        msgs = (await s.execute(select(TicketMessage).where(TicketMessage.ticket_id == tid).order_by(TicketMessage.id))).scalars().all()
        u = await s.get(User, t.tg_id)
        servers = (await s.execute(select(Server).where(Server.tg_id == t.tg_id, Server.status != "deleted").order_by(Server.id))).scalars().all()
        n_tickets = (await s.execute(select(func.count()).select_from(Ticket).where(Ticket.tg_id == t.tg_id))).scalar_one()
        if t.unread_admin:
            t.unread_admin = False
            await s.commit()
        cfg = await load_settings(s)
    d = _ticket_dict(t, for_admin=True)
    d["messages"] = [_msg_dict(m) for m in msgs]
    d["last_id"] = msgs[-1].id if msgs else 0
    d["provider_support"] = cfg["provider_support"]
    d["client"] = {
        "tg_id": t.tg_id, "username": u.username if u else None, "first_name": u.first_name if u else None,
        "balance_rub": (u.balance_kop / 100) if u else 0, "banned": bool(u and u.banned), "tickets": n_tickets,
        "since": u.created_at.isoformat() if u else None,
    }
    d["servers"] = [{"id": x.id, "astra_id": x.astra_id, "name": x.name, "status": x.status, "location": x.location, "flag": flag(x.location),
                     "ip": x.ip, "cpu": x.cpu, "ram": x.ram, "disk": x.disk, "os": os_label(x.os),
                     "expires_at": x.expires_at.isoformat() if x.expires_at else None,
                     "fup_mbit": x.fup_mbit if x.fup_until and x.fup_until > utcnow() else 0,
                     "down_since": x.mon_down_at.isoformat() if x.mon_down_at else None} for x in servers]
    return d


async def set_server(tid: int, server_id: int | None) -> None:
    """Администратор указывает, по какому серверу обращение (клиент мог написать в чат, не выбрав сервер)."""
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None:
            raise UserError("Обращение не найдено.")
        if server_id is not None:
            srv = await s.get(Server, server_id)
            if srv is None or srv.tg_id != t.tg_id:
                raise UserError("Это не сервер клиента.")
        t.server_id = server_id
        await s.commit()


# ───────────────────────── проверка сервера ─────────────────────────

PROBE_PORTS = (22, 80, 443)
OFF_STATES = ("stopped", "off", "shutoff", "poweroff")
POWER_STATES = {"running", "paused", "suspended", *OFF_STATES}
PROBE_ROUNDS = 5
PROBE_TIMEOUT = 3.0


async def _connect_ms(ip: str, port: int) -> tuple[str, float | None]:
    """open — порт принял соединение, refused — отказ (хост в сети), silent — тишина до таймаута."""
    t0 = time.perf_counter()
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), PROBE_TIMEOUT)
        ms = (time.perf_counter() - t0) * 1000
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return "open", ms
    except ConnectionRefusedError:
        return "refused", (time.perf_counter() - t0) * 1000
    except (asyncio.TimeoutError, OSError):
        return "silent", None


async def probe_network(ip: str) -> dict:
    """Несколько TCP-подключений с сервера бота: задержка, потери, какие порты отвечают."""
    ports: dict[int, str] = {}
    times: list[float] = []
    sent = lost = 0
    for _ in range(PROBE_ROUNDS):
        res = await asyncio.gather(*(_connect_ms(ip, p) for p in PROBE_PORTS))
        answered = [ms for st, ms in res if st != "silent" and ms is not None]
        rank = {"silent": 0, "refused": 1, "open": 2}
        for p, (st, _ms) in zip(PROBE_PORTS, res):
            if rank[st] >= rank.get(ports.get(p, "silent"), 0):
                ports[p] = st  # за все попытки запоминаем лучший ответ порта
        sent += 1
        if answered:
            times.append(min(answered))
        else:
            lost += 1
        await asyncio.sleep(0.3)
    return {"ports": ports, "times": times, "sent": sent, "lost": lost}


async def diagnose(ctx: Ctx, tid: int, server_id: int | None = None) -> dict:
    """Проверка сервера обращения без доступа к нему: сеть с нашей стороны, состояние у провайдера, история обрывов."""
    from . import outages
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None:
            raise UserError("Обращение не найдено.")
        srv = await s.get(Server, server_id or t.server_id) if (server_id or t.server_id) else None
        if srv is None or srv.tg_id != t.tg_id:
            raise UserError("Сначала укажите, по какому серверу обращение.")
    checks: list[dict] = []
    provider_fault = False

    async def remote():
        try:
            return await asyncio.wait_for(ctx.astra.server(srv.astra_id), 15)
        except Exception as ex:  # noqa: BLE001
            return ex

    net, r = await asyncio.gather(probe_network(srv.ip) if srv.ip else asyncio.sleep(0, None), remote())

    # сеть
    if not srv.ip:
        checks.append({"title": "Сеть", "ok": None, "detail": "У сервера нет IP — проверять нечего."})
    else:
        ok_n = net["sent"] - net["lost"]
        loss = round(net["lost"] * 100 / net["sent"])
        if not ok_n:
            checks.append({"title": "Сеть", "ok": False, "detail": f"Сервер не ответил ни на одну из {net['sent']} попыток (порты {', '.join(map(str, PROBE_PORTS))}). С нашей стороны он недоступен."})
        else:
            ts = net["times"]
            avg = sum(ts) / len(ts)
            jitter = max(ts) - min(ts)
            bad = loss >= 20 or avg > 300 or jitter > 150
            checks.append({"title": "Сеть", "ok": not bad,
                           "detail": f"Отвечает: задержка {avg:.0f} мс (от {min(ts):.0f} до {max(ts):.0f}), потери {loss}%."
                                     + (" Связь нестабильна." if bad else "")})
        names = {"open": "открыт", "refused": "закрыт", "silent": "молчит"}
        checks.append({"title": "Порты", "ok": None, "detail": ", ".join(f"{p} — {names.get(st, st)}" for p, st in net["ports"].items())})

    # провайдер
    if isinstance(r, Exception) or not isinstance(r, dict):
        checks.append({"title": "У провайдера", "ok": None, "detail": "Astra сейчас не ответила — состояние неизвестно."})
    else:
        power = str(r.get("power_status") or "").lower()
        status = str(r.get("status") or "")
        off = power in OFF_STATES
        # running/stopped — нормальные ответы; всё прочее (libvirt_disconnect и т. п.) или «состояние не прочитать» — сбой узла у Astra
        odd = [x for x in (power,) if x and x not in POWER_STATES]
        if status.lower() in ("error", "failed") or "libvirt" in status.lower() or "disconnect" in status.lower():
            odd.append(status)
        unreadable = r.get("power_status_available") is False
        node_issue = bool(odd) or unreadable
        detail = "Статус: " + (status or "—") + (f", питание: {power}" if power else "")
        if off:
            detail += ". Сервер выключен."
        if odd:
            detail += f". Необычное состояние «{odd[0]}» — похоже на сбой узла у провайдера."
        elif unreadable:
            detail += ". Astra не может прочитать состояние машины — возможен сбой узла."
        checks.append({"title": "У провайдера", "ok": (status in ("", "active") and not off and not node_issue), "detail": detail})
        if node_issue:
            provider_fault = True
        fup = r.get("fup")
        if isinstance(fup, dict):
            if fup.get("limited"):
                from datetime import timedelta, timezone
                from .astra import parse_dt
                dt = parse_dt(fup.get("until"))
                until = (dt.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m %H:%M") + " МСК") if dt else ""
                checks.append({"title": "Скорость (Fair Use)", "ok": False,
                               "detail": f"Провайдер урезал канал до {fup.get('limit_mbit') or '—'} Мбит/с" + (f" до {until}" if until else "")
                                         + ": средняя загрузка за несколько часов была выше нормы. Скорее всего, это и есть причина."})
            else:
                checks.append({"title": "Скорость (Fair Use)", "ok": True, "detail": "Ограничения скорости от провайдера нет."})
        else:
            checks.append({"title": "Скорость (Fair Use)", "ok": None, "detail": "Провайдер не сообщил, ограничена ли скорость."})
    try:
        sni = await asyncio.wait_for(ctx.astra.sni_incidents(srv.astra_id), 10)
        sni = [x for x in sni if x.get("binding_current") is not False and not x.get("is_closed")]
        checks.append({"title": "Ограничения за SNI", "ok": not sni,
                       "detail": f"Открытых ограничений: {len(sni)} — провайдер ограничил трафик за чужой SNI." if sni else "Нет."})
    except Exception:  # noqa: BLE001
        pass

    unreachable = bool(srv.ip) and net["sent"] == net["lost"]
    running = isinstance(r, dict) and str(r.get("power_status") or "").lower() == "running"
    if unreachable and running:
        provider_fault = True  # машина «работает», но по сети недоступна — сеть или узел провайдера

    # история
    items = await outages.recent(srv.id)
    checks.append({"title": "Обрывы", "ok": not srv.mon_down_at and len(items) < 3,
                   "detail": ("Сейчас мониторинг считает сервер недоступным. " if srv.mon_down_at else "") + outages.stats_line(items)})

    if provider_fault:
        verdict = "Похоже на проблему на стороне провайдера — передайте обращение в Astra."
    elif any(c["title"] == "Скорость (Fair Use)" and c["ok"] is False for c in checks):
        verdict = "Скорость урезана провайдером по Fair Use — это ограничение, а не сбой."
    elif unreachable:
        verdict = "Сервер недоступен по сети. Если он не выключен — передайте обращение в Astra."
    elif any(c["ok"] is False for c in checks):
        verdict = "Есть отклонения — смотрите пункты с отметкой «проблема»."
    else:
        verdict = "С нашей стороны всё в норме. Возможно, дело в настройках на самом сервере."
    head = f"Проверка {srv.name} ({srv.ip or '—'})"
    mark = {True: "✅", False: "⚠️", None: "•"}
    text = head + ":\n" + verdict + "\n" + "\n".join(f"{mark[c['ok']]} {c['title']}: {c['detail']}" for c in checks)
    async with session() as s:
        s.add(TicketMessage(ticket_id=tid, author="note", text=text))
        await s.commit()
    return {"server": _srv_brief(srv), "checks": checks, "text": text, "verdict": verdict, "provider_fault": provider_fault,
            "note": "Пропускную способность изнутри сервера бот измерить не может — для этого нужен доступ к самой машине."}


async def admin_reply(ctx: Ctx, tid: int, text: str, internal: bool = False) -> None:
    text = _clean(text)
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None:
            raise UserError("Обращение не найдено.")
        s.add(TicketMessage(ticket_id=tid, author="note" if internal else "admin", text=text))
        if not internal:
            t.status, t.unread_client = "answered", True
        t.updated_at = utcnow()
        await s.commit()
        tg_id, subject = t.tg_id, t.subject
        cfg = await load_settings(s)
    if internal:
        return
    msg = f"💬 <b>Ответ поддержки</b> · обращение #{tid}\n\n{html.escape(text)}\n\n<i>Ответить можно прямо здесь — просто напишите сообщение.</i>"
    if ctx.notify_btn:
        await ctx.notify_btn(tg_id, msg, "Открыть обращение", _client_link(tid))
    else:
        await ctx.notify(tg_id, msg)


async def set_status(ctx: Ctx, tid: int, status: str) -> None:
    if status not in STATUS:
        raise UserError("Неизвестный статус.")
    async with session() as s:
        t = await s.get(Ticket, tid)
        if t is None:
            raise UserError("Обращение не найдено.")
        t.status, t.updated_at = status, utcnow()
        if status == "closed":
            s.add(TicketMessage(ticket_id=tid, author="system", text="Обращение отмечено как решённое"))
            t.unread_client = True
        await s.commit()
        tg_id = t.tg_id
    if status == "closed":
        await ctx.notify(tg_id, f"✅ <b>Обращение #{tid} решено</b>\n\nЕсли вопрос остался — просто напишите сюда, продолжим.")


def escalation_text(ticket: dict, server: dict | None, client_msgs: list[str]) -> str:
    """Технический запрос провайдеру: только данные сервера и суть проблемы, без данных клиента."""
    lines = ["Здравствуйте! Пишу как реселлер, нужна помощь по серверу."]
    if server:
        lines += [
            "",
            f"ID сервера: {server['astra_id']}",
            f"IP: {server['ip'] or '—'}",
            f"Локация: {server['location'].upper()}",
            f"Конфигурация: {server['cpu']} vCPU, {server['ram']} ГБ RAM, {server['disk']} ГБ, {server['os']}",
            f"Статус у нас: {server['status']}",
        ]
    problem = "\n".join(m.strip() for m in client_msgs if m.strip())[-1500:]
    lines += ["", "Проблема:", problem or ticket["subject"]]
    return "\n".join(lines)


async def escalate(tid: int, server_id: int | None = None) -> dict:
    d = await get_admin(tid)
    servers = d["servers"]
    sid = server_id or d.get("server_id")
    server = next((x for x in servers if x["id"] == sid), None)
    if server is None and len(servers) == 1:
        server = servers[0]
    if server is None and servers:
        raise UserError("Выберите сервер, по которому вопрос.")
    client_msgs = [m["text"] for m in d["messages"] if m["author"] == "client"][-3:]
    text = escalation_text(d, server, client_msgs)
    # последняя наша проверка этого сервера — провайдеру меньше переспрашивать
    check = next((m["text"] for m in reversed(d["messages"]) if m["author"] == "note" and server
                  and m["text"].startswith(f"Проверка {server['name']} ")), None)
    if check:
        text += "\n\nНаша проверка:\n" + check.split("\n", 1)[1]
    support = (d["provider_support"] or "").lstrip("@")
    async with session() as s:
        t = await s.get(Ticket, tid)
        t.status, t.escalated_at, t.updated_at = "provider", utcnow(), utcnow()
        if server and not t.server_id:
            t.server_id = server["id"]
        s.add(TicketMessage(ticket_id=tid, author="note", text="Передано провайдеру (@" + support + "):\n\n" + text))
        await s.commit()
    return {"text": text, "support": support, "url": f"https://t.me/{support}?text={quote(text)}" if support else None}
