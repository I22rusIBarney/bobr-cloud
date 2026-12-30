"""Баланс главного администратора — счёт у Astra: показ, покупка, продление, нехватка денег, выключатель."""
import asyncio
import os
import subprocess
import sys

from httpx import ASGITransport, AsyncClient


class Wallet:
    kop = 50_000
    down = False


async def main():
    from tests.test_flows import FakeAstra, FakeNalog, FakeYK, alert, notify
    from app import db as D, purse, services as svc
    from app.settings import save_settings
    from app.web.server import build_app
    from sqlalchemy import select
    await D.init_db()

    class Astra(FakeAstra):
        async def balance(s):
            if Wallet.down:
                raise RuntimeError("нет связи")
            return {"balance_rub": Wallet.kop / 100}
    ctx = svc.Ctx(astra=Astra(), yk=FakeYK(), nalog=FakeNalog(), notify=notify, alert_admin=alert)
    async with D.session() as s:
        s.add(D.User(tg_id=1, username="boss", balance_kop=29_000))
        s.add(D.User(tg_id=7, username="client7", balance_kop=100_000))
        await s.commit()
    purse.attach(ctx.astra.balance)
    H = {"Authorization": "Bearer svc-token"}

    async def inner(tg):
        async with D.session() as s:
            return (await s.get(D.User, tg)).balance_kop
    async with AsyncClient(transport=ASGITransport(app=build_app(ctx)), base_url="https://bot.test") as c:
        async def bal(tg):
            return (await c.get("/api/svc/balance", headers=H, params={"tg_id": tg})).json()
        assert await bal(1) == {"balance_kop": 50_000, "astra": True}
        assert (await bal(7))["balance_kop"] == 100_000
        top = (await c.get("/api/svc/topup", headers=H, params={"tg_id": 1})).json()
        assert top["astra"] and top["balance_kop"] == 50_000 and top["url"].startswith("https://t.me/") and not top["providers"]
        assert (await c.post("/api/svc/topup", headers=H, json={"tg_id": 1, "amount_rub": 500})).status_code == 400

        # покупка: по цене Astra, внутренний баланс не тронут; клиент платит как раньше
        buy = {"location": "nl", "os": "ubuntu2404", "idx": 0}
        r = await c.post("/api/svc/servers", headers=H, json={"tg_id": 1, **buy})
        assert r.status_code == 200, r.text
        assert r.json()["price_kop"] == 18_800 and await inner(1) == 29_000
        assert (await bal(1))["balance_kop"] == 50_000 - 18_800     # видно сразу, не дожидаясь Astra
        r7 = await c.post("/api/svc/servers", headers=H, json={"tg_id": 7, **buy})
        assert r7.json()["price_kop"] == 27_000 and await inner(7) == 73_000

        # продление сервера, купленного раньше с наценкой, — тоже по цене Astra; денег у Astra нет — отказ
        async with D.session() as s:
            srv = (await s.execute(select(D.Server).where(D.Server.tg_id == 1))).scalar_one()
            srv.price_kop, srv.status = 27_000, "active"
            await s.commit()
        assert svc.due_kop(srv) == 18_800
        Wallet.kop = 10_000
        purse._last = None
        try:
            await svc.renew_server(ctx, srv.id)
            raise AssertionError("продлили без денег")
        except svc.UserError as ex:
            assert "Astra" in str(ex)
        Wallet.kop = 60_000
        purse._last = None
        await svc.renew_server(ctx, srv.id)
        assert await inner(1) == 29_000
        from app import account
        h = await account.history(1)
        assert h[0]["title"] == "Продление · со счёта Astra" and h[0]["amount_rub"] == -188

        # Astra молчит: показываем последнее известное, без него — честная ошибка
        Wallet.down = True
        purse._last = (purse._last[0] - 1000, 41_200)
        assert (await bal(1))["balance_kop"] == 41_200
        purse._last = None
        assert (await c.get("/api/svc/balance", headers=H, params={"tg_id": 1})).status_code == 502
        Wallet.down = False

        # сервер удалён: внутрь ничего не возвращаем — остаток вернёт Astra
        assert await svc.cancel_server(ctx, 1, srv.id) == 0 if hasattr(svc, "cancel_server") else True
        assert await inner(1) == 29_000

        # выключили — всё как раньше, прежний баланс на месте
        async with D.session() as s:
            await save_settings(s, {"own_astra_balance": False})
        assert await bal(1) == {"balance_kop": 29_000, "astra": False}
    print("OK")


def test_purse(tmp_path):
    env = {**os.environ, "BOT_TOKEN": "1:x", "ADMIN_IDS": "1", "ASTRA_API_KEY": "k", "SERVICE_TOKEN": "svc-token",
           "WEBHOOK_SECRET": "sec", "PUBLIC_URL": "https://bot.test", "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/t.db", "PYTHONPATH": "."}
    r = subprocess.run([sys.executable, "-c", "import asyncio; from tests.test_purse import main; asyncio.run(main())"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout + r.stderr[-3000:]
