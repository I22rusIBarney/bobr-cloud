"""Перебор промокодов: неудачные попытки считаются, удачные — нет."""
import asyncio

import pytest

from app import account as acc
from app.services import UserError


def test_promo_bruteforce(monkeypatch):
    calls = []

    async def real(tg_id, code):
        calls.append(code)
        await asyncio.sleep(0)
        if code != "GOOD":
            raise UserError("Такого промокода нет или он больше не действует.")
        return {"ok": True}
    monkeypatch.setattr(acc, "_apply_promo", real)
    acc._promo_fails.clear()

    async def go():
        for _ in range(15):
            await acc.apply_promo(1, "good")            # удачные лимит не тратят
        assert 1 not in acc._promo_fails
        calls.clear()
        res = await asyncio.gather(*(acc.apply_promo(1, f"x{i}") for i in range(50)), return_exceptions=True)
        assert len(calls) == acc.PROMO_TRIES and all(isinstance(r, UserError) for r in res)
        with pytest.raises(UserError, match="Слишком много"):
            await acc.apply_promo(1, "GOOD")
        assert (await acc.apply_promo(2, "GOOD"))["ok"]  # другому не мешает
        acc._promo_fails[1] = [t - acc.PROMO_WINDOW - 1 for t in acc._promo_fails[1]]
        assert (await acc.apply_promo(1, "GOOD"))["ok"]
    asyncio.run(go())
    acc._promo_fails.clear()
