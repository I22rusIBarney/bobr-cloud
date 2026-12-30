"""Баланс главного администратора — его счёт у Astra.

Серверы у Astra в любом случае оплачиваются со счёта владельца сервиса. Держать для него ещё и внутренний баланс нет
смысла: его пришлось бы пополнять самому себе. Поэтому для главного администратора (первый в ADMIN_IDS) показываем
счёт у Astra, услуги считаем по себестоимости, а внутренний баланс не трогаем: деньги списывает сама Astra.
Остальных клиентов и администраторов это не касается. Выключается настройкой own_astra_balance.
"""
from __future__ import annotations

import asyncio
import logging
import time

from .config import env

log = logging.getLogger(__name__)
TTL = 60             # сколько секунд показываем прочитанный баланс
FRESH = 5            # перед списанием — не старше этого
WAIT = 8
TOPUP_URL = "https://t.me/astravpsbot"
SPEND = {"purchase", "renew", "change_ip", "upgrade", "upgrade_settle", "extra_ip", "ipv6"}

enabled = True       # настройка own_astra_balance: обновляется при каждом чтении настроек
_fetch = None        # async () -> ответ Astra /balance; подключает main.py
_last: tuple[float, int] | None = None   # (когда прочитали, копейки)
_lock = asyncio.Lock()


def attach(fetch) -> None:
    global _fetch, _last
    _fetch, _last = fetch, None


def owner_id() -> int:
    ids = [x for x in env().admin_ids.replace(" ", "").split(",") if x]
    return int(ids[0]) if ids else 0


def own(tg_id) -> bool:
    """Этот клиент платит прямо со счёта у Astra."""
    return bool(_fetch and enabled and tg_id and int(tg_id) == owner_id())


async def balance(max_age: float = TTL) -> int | None:
    """Счёт у Astra в копейках. Astra не ответила — последнее известное значение, не было его — None."""
    global _last
    async with _lock:
        if _last and time.monotonic() - _last[0] < max_age:
            return _last[1]
        try:
            b = await asyncio.wait_for(_fetch(), WAIT)
            _last = (time.monotonic(), int(round(float(b["balance_rub"]) * 100)))
        except Exception as ex:  # noqa: BLE001 — баланс нужен для показа; платёж в любом случае проверит сама Astra
            log.warning("баланс Astra: %s", ex)
        return _last[1] if _last else None


async def shown(user) -> int:
    """Баланс, который видит клиент."""
    if user is None:
        return 0
    if not own(user.tg_id):
        return user.balance_kop
    return await balance() or 0


async def allows(delta_kop: int) -> bool:
    """Хватает ли на счёте. Astra не ответила — не мешаем: при нехватке денег откажет она сама."""
    if delta_kop >= 0:
        return True
    b = await balance(FRESH)
    return b is None or b + delta_kop >= 0


def spent(delta_kop: int) -> None:
    """Списание или его отмена: показываем сразу, а при следующем чтении спросим Astra."""
    global _last
    if _last:
        _last = (time.monotonic() - TTL + FRESH, _last[1] + delta_kop)
