"""Служебный API для своих ботов (например, бота развёртывания VPN-нод).

Доступ — по токену SERVICE_TOKEN из .env (заголовок `Authorization: Bearer <токен>`).
Покупать можно от имени любого клиента и с его баланса — так владелец настраивает серверы за клиентов.
Токен равен доступу к балансам всех клиентов: храните его как пароль от админки. Если SERVICE_TOKEN пуст, API выключен (404).
"""
from __future__ import annotations

import asyncio
import hmac

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select

from .. import purse
from .. import services as svc
from ..config import env
from ..db import Server, User, change_balance, session
from ..services import UserError
from ..settings import load_settings


class SvcBuyIn(BaseModel):
    tg_id: int
    location: str
    os: str
    idx: int | None = None
    cpu: int | None = None
    ram: int | None = None
    disk: int | None = None
    period: str = "1m"
    password: str | None = None
    ref: str | None = None  # ключ покупки: повтор с тем же ref вернёт уже купленный сервер, а не купит второй


class SvcChargeIn(BaseModel):
    tg_id: int
    amount_kop: int
    ref: str            # ключ операции от вызывающего бота: повтор с тем же ref не спишет второй раз
    comment: str = ""


class SvcRenameIn(BaseModel):
    tg_id: int
    name: str


class SvcBridgeIn(BaseModel):
    tg_id: int
    role: str = ""      # entry | exit | "" — снять отметку
    peer: str = ""      # с чем связан: для входа — нода-выход, для выхода — входы
    link: list[int] = []  # id связанных серверов этого же аккаунта: в кабинете они стоят рядом


class SvcOwnerIn(BaseModel):
    tg_id: int


class SvcReinstallIn(BaseModel):
    tg_id: int
    os: str = ""


class SvcAutoIn(BaseModel):
    tg_id: int
    value: bool


class SvcTopupIn(BaseModel):
    tg_id: int
    amount_rub: int
    provider: str | None = None
    method_id: int | None = None


class SvcWatchIn(BaseModel):
    url: str


# shortcut: замок внутри процесса — bcloud работает одной копией (SQLite); для нескольких копий нужен уникальный индекс в базе
_charge_lock = asyncio.Lock()
# shortcut: замок на каждую покупку с ref живёт до перезапуска (байты на покупку); чистить, если покупок станут миллионы
_buy_locks: dict[str, asyncio.Lock] = {}

# версия служебного API: 2 — покупка с ключом ref
API_VERSION = 2


def build_service_router(ctx: svc.Ctx) -> APIRouter:
    r = APIRouter(prefix="/api/svc")

    async def auth(authorization: str = Header(default="")) -> None:
        token = env().service_token
        if not token:
            raise HTTPException(404)
        got = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(got.encode(), token.encode()):
            raise HTTPException(401, "Неверный токен")

    async def client(tg_id: int) -> User:
        async with session() as s:
            u = await s.get(User, tg_id)
        if u is None:
            raise HTTPException(404, "Клиент не найден — он должен хотя бы раз открыть бота bcloud")
        if u.banned:
            raise HTTPException(403, "Клиент заблокирован в bcloud")
        return u

    async def seen(u: User) -> int:
        """Баланс клиента; у главного администратора — его счёт у Astra."""
        if purse.own(u.tg_id) and await purse.balance() is None:
            raise HTTPException(502, "Astra не ответила — баланс узнать не вышло, попробуйте позже")
        return await purse.shown(u)

    def bad(ex: UserError) -> HTTPException:
        return HTTPException(400, str(ex))

    @r.get("/ping")
    async def ping(_: None = Depends(auth)):
        return {"ok": True, "api": API_VERSION}

    @r.post("/watch")
    async def watch(p: SvcWatchIn, _: None = Depends(auth)):
        """Bobr Nodes называет свой адрес: если он замолчит, сообщим администраторам мы."""
        from .. import peerwatch
        try:
            await peerwatch.register(p.url)
        except ValueError as ex:
            raise HTTPException(400, str(ex))
        return {"ok": True}

    @r.get("/catalog")
    async def catalog(tg_id: int, _: None = Depends(auth)):
        await client(tg_id)
        cat = await ctx.catalog()
        async with session() as s:
            cfg = await load_settings(s)
        locs = await svc.locations(ctx)
        out = []
        for loc in locs:
            out.append({"code": loc["code"], "name": loc.get("name", ""), "flag": loc.get("flag", ""),
                        "offers": await svc.offers(ctx, loc["code"], tg_id)})
        conf = svc.configurator(cat) if cfg.get("custom_enabled", True) else None
        return {"locations": out,
                "os": [{"code": o, "label": svc.os_label(o)} for o in cat.get("os", [])],
                "periods": svc.period_options(cfg, cat),
                "configurator": conf,
                "maintenance": bool(cfg.get("maintenance"))}

    @r.get("/quote")
    async def quote(tg_id: int, location: str, cpu: int, ram: int, disk: int, _: None = Depends(auth)):
        """Цена своей конфигурации (конструктор) для клиента за месяц."""
        await client(tg_id)
        try:
            o = await svc.custom_offer(ctx, location, cpu, ram, disk, tg_id)
        except UserError as ex:
            raise bad(ex)
        return {k: v for k, v in o.items() if k != "cost_rub"}

    @r.get("/balance")
    async def balance(tg_id: int, _: None = Depends(auth)):
        u = await client(tg_id)
        return {"balance_kop": await seen(u), "astra": purse.own(tg_id)}

    @r.post("/charge")
    async def charge(p: SvcChargeIn, _: None = Depends(auth)):
        """Списать с баланса клиента оплату услуги своего бота (например, подписки BobrNet).
        Идемпотентно по ref: повтор вернёт прежний результат. Не хватает денег — 402 и баланс, ничего не списано."""
        from ..db import Tx
        if not 0 < p.amount_kop <= 10_000_000:
            raise HTTPException(400, "Сумма списания: от 1 коп. до 100 000 ₽")
        ref = (p.ref or "").strip()[:64]
        if not ref:
            raise HTTPException(400, "Нужен ref — ключ операции")
        await client(p.tg_id)
        # проверка ref и списание — под замком: повтор запроса по таймауту, пришедший параллельно, не спишет второй раз
        async with _charge_lock, session() as s:
            done = (await s.execute(select(Tx).where(Tx.tg_id == p.tg_id, Tx.kind == "svc_charge", Tx.ref == ref))).scalars().first()
            if done is not None:
                bal = (await s.get(User, p.tg_id)).balance_kop
                return {"ok": True, "repeat": True, "tx_id": done.id, "balance_kop": bal}
            if not await change_balance(s, p.tg_id, -p.amount_kop, "svc_charge", ref):
                bal = (await s.get(User, p.tg_id)).balance_kop
                raise HTTPException(402, {"detail": "Недостаточно средств на балансе", "balance_kop": bal, "need_kop": p.amount_kop})
            tx = (await s.execute(select(Tx).where(Tx.tg_id == p.tg_id, Tx.kind == "svc_charge", Tx.ref == ref))).scalars().first()
            bal = (await s.get(User, p.tg_id)).balance_kop
        return {"ok": True, "repeat": False, "tx_id": tx.id if tx else None, "balance_kop": bal}

    @r.get("/topup")
    async def topup_options(tg_id: int, _: None = Depends(auth)):
        """Чем можно пополнить баланс клиента: способы, пределы суммы, привязанные карты и счета СБП."""
        from .. import account as acc
        u = await client(tg_id)
        async with session() as s:
            cfg = await load_settings(s)
        if purse.own(tg_id):  # счёт у Astra пополняется в её боте
            return {"balance_kop": await seen(u), "min_rub": 0, "max_rub": 0, "providers": [], "methods": [], "astra": True, "url": purse.TOPUP_URL}
        provs = svc.payment_providers(ctx, cfg)
        saved = []
        if any(p["code"] == "yookassa" for p in provs):
            saved = [{"id": m["id"], "title": m["title"], "type": m["type"], "last4": m["last4"],
                      "bank": (m.get("bank") or {}).get("name") if isinstance(m.get("bank"), dict) else None}
                     for m in await acc.methods(tg_id)]
        return {"balance_kop": u.balance_kop, "min_rub": cfg["min_topup_rub"], "max_rub": cfg["max_topup_rub"],
                "providers": [{"code": p["code"], "label": p["label"]} for p in provs], "methods": saved}

    @r.post("/topup")
    async def topup(p: SvcTopupIn, _: None = Depends(auth)):
        """Пополнить баланс клиента: ссылка на оплату (url) или списание привязанным способом (status)."""
        await client(p.tg_id)
        try:
            if p.method_id:
                return await svc.topup_saved(ctx, p.tg_id, p.amount_rub, p.method_id)
            _, url = await svc.create_topup(ctx, p.tg_id, p.amount_rub, False, p.provider, source="svc")
        except UserError as ex:
            raise bad(ex)
        except Exception as ex:  # noqa: BLE001 — платёжка не ответила
            raise HTTPException(502, "Не удалось создать платёж — попробуйте позже") from ex
        return {"url": url}

    @r.get("/users/resolve")
    async def resolve(q: str, _: None = Depends(auth)):
        """Клиент по Telegram ID или @username."""
        q = q.strip()
        async with session() as s:
            if q.lstrip("-").isdigit():
                u = await s.get(User, int(q))
            else:
                name = q.removeprefix("@").lower()
                u = (await s.execute(select(User).where(func.lower(User.username) == name))).scalars().first() if name else None
        if u is None:
            raise HTTPException(404, "Клиент не найден: он должен хотя бы раз открыть бота bcloud. По @username ищем только тех, у кого он указан в Telegram")
        return {"tg_id": u.tg_id, "username": u.username, "first_name": u.first_name, "balance_kop": await purse.shown(u),
                "banned": bool(u.banned), "admin": u.tg_id in env().admins}

    @r.post("/servers")
    async def buy(p: SvcBuyIn, _: None = Depends(auth)):
        await client(p.tg_id)
        ref = (p.ref or "").strip()[:64] or None
        if ref is None:
            return await _buy(p, None)
        # повтор по таймауту может прийти, пока первая покупка ещё ждёт провайдера, — ждём её, а не покупаем вторую
        async with _buy_locks.setdefault(f"{p.tg_id}:{ref}", asyncio.Lock()):
            async with session() as s:
                done = (await s.execute(select(Server).where(Server.tg_id == p.tg_id, Server.svc_ref == ref))).scalars().first()
            if done is not None:
                return {**_view(done), "repeat": True}
            return await _buy(p, ref)

    async def _buy(p: SvcBuyIn, ref: str | None) -> dict:
        try:
            if p.idx is None and not (p.cpu and p.ram and p.disk):
                raise UserError("Не указана конфигурация.")
            spec = None if p.idx is not None else {"cpu": p.cpu, "ram": p.ram, "disk": p.disk}
            srv = await svc.buy_server(ctx, p.tg_id, p.idx, p.location, p.os, p.password, p.period, spec=spec, svc_ref=ref)
        except UserError as ex:
            raise bad(ex)
        return {**_view(srv), "repeat": False}

    @r.get("/servers")
    async def servers(tg_id: int, _: None = Depends(auth)):
        """Все серверы клиента в bcloud (кроме удалённых) — с IP и root-паролем, где бы они ни были куплены."""
        await client(tg_id)
        async with session() as s:
            rows = (await s.execute(select(Server).where(Server.tg_id == tg_id, Server.status != "deleted")
                                    .order_by(Server.id))).scalars().all()
        locs = {loc["code"]: loc for loc in await svc.locations(ctx)}
        return {"servers": [{**_view(x), "loc_name": (locs.get(x.location) or {}).get("name", x.location),
                             "flag": (locs.get(x.location) or {}).get("flag") or svc.flag(x.location)} for x in rows]}

    async def owned(server_id: int, tg_id: int) -> Server:
        async with session() as s:
            srv = await s.get(Server, server_id)
        if srv is None or srv.tg_id != tg_id:
            raise HTTPException(404, "Сервер не найден")
        return srv

    async def view(srv: Server) -> dict:
        async with session() as s:
            cfg = await load_settings(s)
            u = await s.get(User, srv.tg_id)
        return {**_view(srv), "change_ip_price_kop": svc.change_ip_price_kop(cfg, u)}

    @r.get("/servers/{server_id}")
    async def server(server_id: int, tg_id: int, fresh: int = 1, sync: int = 0, _: None = Depends(auth)):
        """sync=1 — сначала обновить данные у провайдера (например, после смены IP в кабинете)."""
        srv = await owned(server_id, tg_id)
        if sync or (fresh and srv.status == "provisioning"):
            await svc.refresh_server(ctx, srv.astra_id)
            srv = await owned(server_id, tg_id)
        return await view(srv)

    @r.post("/servers/{server_id}/change-ip")
    async def change_ip(server_id: int, p: SvcOwnerIn, _: None = Depends(auth)):
        """Смена IP у провайдера с баланса владельца сервера (как кнопка в bcloud).
        pending=true — провайдер ответил с задержкой: bcloud сам проверит результат и вернёт деньги при отказе."""
        await client(p.tg_id)
        await owned(server_id, p.tg_id)
        try:
            await svc.server_action(ctx, p.tg_id, server_id, "change-ip")
        except UserError as ex:
            if "задержкой" in str(ex):
                return {**await view(await owned(server_id, p.tg_id)), "pending": True, "message": str(ex)}
            raise bad(ex)
        return {**await view(await owned(server_id, p.tg_id)), "pending": False}

    @r.post("/servers/{server_id}/reinstall")
    async def reinstall(server_id: int, p: SvcReinstallIn, _: None = Depends(auth)):
        """Переустановить систему (как кнопка в bcloud): все данные на сервере стираются. Идёт 3–10 минут —
        пока идёт, reinstalling=true; новый root-пароль — в GET /servers/{id} после окончания."""
        await client(p.tg_id)
        srv = await owned(server_id, p.tg_id)
        try:
            await svc.server_action(ctx, p.tg_id, server_id, "reinstall", {"os": (p.os or srv.os or "").strip()})
        except UserError as ex:
            raise bad(ex)
        return await view(await owned(server_id, p.tg_id))

    @r.post("/servers/{server_id}/delete")
    async def delete(server_id: int, p: SvcOwnerIn, _: None = Depends(auth)):
        """Удалить сервер владельца (как кнопка «Удалить» в bcloud): возврат остатка — по настройкам bcloud."""
        await client(p.tg_id)
        srv = await owned(server_id, p.tg_id)
        if srv.status == "deleted":
            return {"id": server_id, "status": "deleted", "refund_kop": 0}
        try:
            refund = await svc.cancel_server(ctx, p.tg_id, server_id)
        except UserError as ex:
            raise bad(ex)
        return {"id": server_id, "status": "deleted", "refund_kop": refund}

    @r.post("/servers/{server_id}/renew")
    async def renew(server_id: int, p: SvcOwnerIn, _: None = Depends(auth)):
        """Продлить на 30 дней с баланса владельца (как кнопка «Продлить» в bcloud)."""
        await client(p.tg_id)
        await owned(server_id, p.tg_id)
        try:
            await svc.renew_server(ctx, server_id, payer=p.tg_id)
        except UserError as ex:
            raise bad(ex)
        return await view(await owned(server_id, p.tg_id))

    @r.post("/servers/{server_id}/autorenew")
    async def autorenew(server_id: int, p: SvcAutoIn, _: None = Depends(auth)):
        """Включить или выключить автопродление сервера владельца."""
        await client(p.tg_id)
        await owned(server_id, p.tg_id)
        async with session() as s:
            srv = await s.get(Server, server_id)
            srv.auto_renew = p.value
            await s.commit()
        from .. import serverlog
        await serverlog.add(server_id, p.tg_id, "autorenew_on" if p.value else "autorenew_off")
        return {"id": server_id, "auto_renew": p.value}

    @r.post("/servers/{server_id}/bridge")
    async def bridge(server_id: int, p: SvcBridgeIn, _: None = Depends(auth)):
        """Отметка от Bobr Nodes: сервер — вход или выход моста. В кабинете он помечен, как в Bobr Nodes."""
        if p.role not in ("", "entry", "exit"):
            raise HTTPException(400, "role: entry, exit или пусто")
        await owned(server_id, p.tg_id)
        role, peer = p.role, (p.peer.strip()[:120] if p.role else "")
        link = ",".join(str(int(x)) for x in p.link[:20] if int(x) != server_id)[:200] if p.role else ""
        async with session() as s:
            srv = await s.get(Server, server_id)
            srv.bridge_role, srv.bridge_peer, srv.bridge_link = role, peer, link
            await s.commit()
        return {"id": server_id, "bridge_role": role, "bridge_peer": peer, "bridge_link": _ids(link)}

    @r.post("/servers/{server_id}/rename")
    async def rename(server_id: int, p: SvcRenameIn, _: None = Depends(auth)):
        await client(p.tg_id)
        try:
            return {"name": await svc.rename_server(ctx, p.tg_id, server_id, p.name)}
        except UserError as ex:
            raise bad(ex)

    return r


def _view(srv: Server) -> dict:
    return {"id": srv.id, "name": srv.name, "status": srv.status, "ip": srv.ip, "root_password": srv.root_password,
            "location": srv.location, "cpu": srv.cpu, "ram": srv.ram, "disk": srv.disk, "os": srv.os,
            "price_kop": svc.due_kop(srv), "expires_at": srv.expires_at.isoformat() if srv.expires_at else None,
            "auto_renew": bool(srv.auto_renew), "bridge_role": srv.bridge_role or "", "bridge_peer": srv.bridge_peer or "",
            "bridge_link": _ids(srv.bridge_link), "reinstalled_at": srv.reinstalled_at.isoformat() if srv.reinstalled_at else None,
            "reinstalling": svc.reinstalling(srv)}


def _ids(s: str | None) -> list[int]:
    return [int(x) for x in (s or "").split(",") if x.strip().isdigit()]
