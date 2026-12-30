"""Настройки, которыми управляет админ через Mini App, и расчёт цен."""
from __future__ import annotations

import json
import re
import math
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .db import Setting

DEFAULTS: dict[str, Any] = {
    "markup_pct": 40.0,          # наценка на цену Astra, %
    "markup_fixed_rub": 0.0,     # фиксированная добавка к цене в месяц, ₽
    "round_to_rub": 10,          # округлять цену вверх до кратного N ₽ (1 = до рубля)
    "min_topup_rub": 100,
    "max_topup_rub": 20000,
    "auto_renew_default": True,
    "receipts_enabled": True,    # чеки самозанятого после пополнения
    "receipt_name": "Услуги хостинга (пополнение баланса)",
    "change_ip_price_rub": 150,  # у Astra смена IP стоит нам 100 ₽
    "extra_ip_price_rub": 150,   # дополнительный IPv4 в месяц (добавляется к продлению): у Astra — 100 ₽ за 30 дней
    "ipv6_price_rub": 30,        # подключить или сменить IPv6 /64: у Astra — 10 ₽
    "refund_pct": 80,            # возврат клиенту при удалении сервера: % от остатка срока
    "low_balance_rub": 1000,     # алерт админу, если баланс у Astra ниже
    "own_astra_balance": True,   # баланс главного администратора — его счёт у Astra (см. purse.py)
    "maintenance": False,        # закрыть продажи
    "hidden_presets": [],        # индексы тарифов Astra, скрытые из продажи
    "welcome_text": "🌍 Серверы в Европе\n⚡ Автоматическая выдача за 1–3 минуты\n🛡 Простое управление и удобная оплата",
    # платёжные провайдеры: можно включить один или оба — клиент выберет при пополнении
    "pay_yookassa_on": True,
    "pay_yookassa_label": "Карта или СБП · ЮKassa",
    "yk_method": "sbp",          # all — страница выбора ЮKassa | sbp — сразу СБП | bank_card — сразу карта
    "pay_platega_on": False,
    "pay_platega_label": "СБП или карта · Platega",
    # автоплатежи: включайте после того, как ЮKassa подключит рекуррентные платежи магазину
    "autopay_available": False,
    # реквизиты исполнителя и документы
    "service_name": "Bobr Cloud",
    "seller_name": "",
    "seller_inn": "",
    "seller_email": "",
    "seller_status": "плательщик налога на профессиональный доход (самозанятый)",
    "docs_version": 1,
    "docs_date": "",
    # поддержка провайдера, куда передаются технические проблемы (username без @)
    "provider_support": "AstraSupportroBot",
    # покупка сразу на несколько месяцев: скидка клиенту за срок (продление потом — помесячно)
    "periods_enabled": True,
    "period_3m_pct": 5,
    "period_6m_pct": 10,
    "period_1y_pct": 15,
    # обязательная подписка на канал/группу (бот должен быть там администратором)
    "sub_required": False,
    "sub_chat": "",              # @username или -100… для закрытых
    "sub_link": "",              # ссылка-приглашение (для закрытых каналов)
    "sub_title": "",             # название — подставляется при проверке
    "transfers_enabled": True,
    "shares_enabled": True,
    "custom_enabled": True,
    # минимальная конфигурация для ОС: код ОС → "cpu-ram-disk" (Windows на 1 ГБ не встанет)
    "os_requirements": {"win2022": "2-2-40"},
    "change_ip_cost_rub": 100,   # смена IP у Astra — столько платят клиенты без наценки
    "extra_ip_cost_rub": 100,    # доп. IPv4 у Astra — для клиентов без наценки
    "ipv6_cost_rub": 10,         # IPv6 у Astra — для клиентов без наценки
    "loc_announce": True,        # рассылка «Новости» о новой локации в продаже (только с согласием на рекламу)      # своя конфигурация (cpu/ram/disk) через конструктор Astra      # общий доступ к серверу для других клиентов
    "monitor_enabled": True,     # следить за доступностью серверов клиентов и сообщать о сбоях
    "confirm_codes": True,       # код из бота для удаления / сброса пароля в кабинете
    # удержание
    "abandon_enabled": True,     # напоминать о незавершённой оплате через час
    "abandon_promo_pct": 10,     # скидка через сутки (0 — без скидки)
    "abandon_promo_days": 3,
    "winback_enabled": True,     # предложение вернуться ушедшим клиентам
    "winback_after_days": 14,
    "winback_promo_pct": 15,
    "winback_promo_days": 7,
    # объявление в кабинете и боте
    "announce_text": "",
    "announce_level": "info",    # info | warn
    "announce_until": "",        # YYYY-MM-DD включительно, пусто — пока не уберёте
    # ограничение скорости канала по тарифам: "cpu-ram-disk" → "200 Мбит/с" (Astra не отдаёт это в API)
    "preset_speeds": {"1-1-10": "200 Мбит/с"},   # клиенты могут передавать серверы друг другу
    # реферальная программа (бонусы только на баланс)
    "ref_enabled": True,
    "ref_pct": 10,               # % от каждого пополнения приглашённого — пригласившему
    "ref_months": 6,             # сколько месяцев после приглашения начисляем (0 — всегда)
    "ref_welcome_rub": 100,      # бонус приглашённому после его первой оплаты
    # куда слать служебные события: чат (@канал или -100…), пусто — личка админов
    **{f"ev_{k}_on": True for k in ("alerts", "tickets", "sales", "locations", "payments", "referrals", "backups", "health", "security", "outages", "peer")},
    **{f"ev_{k}_chat": "" for k in ("alerts", "tickets", "sales", "locations", "payments", "referrals", "backups", "health", "security", "outages", "peer")},
    "health_enabled": True,      # мониторинг сервисов
    "health_interval_min": 5,    # как часто проверять, минут
    "health_daily": True,        # сводка раз в сутки
    "backup_hours": 0,           # резервная копия базы в Telegram каждые N часов (0 — выключено)
    # оформление кабинета
    "theme_bg": "none",          # none | aurora | night | ocean | sunset | forest | image
    "theme_bg_image": "",        # адрес своей картинки (заполняется при загрузке)
    "theme_effect": "none",      # auto (по календарю) | none | snow | newyear | halloween | leaves | hearts | flowers | confetti
    "theme_client_choice": True,  # клиенты могут выбрать свой фон
}

TYPES = {k: type(v) for k, v in DEFAULTS.items()}
THEME_BGS = ("none", "aurora", "night", "ocean", "sunset", "forest", "image")
THEME_EFFECTS = ("auto", "none", "snow", "newyear", "halloween", "leaves", "hearts", "flowers", "confetti")


def coerce(key: str, value: Any) -> Any:
    if key not in DEFAULTS:
        raise KeyError(key)
    t = TYPES[key]
    if t is bool:
        return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
    if t is list:
        return [int(x) for x in value]
    if t is dict and key == "os_requirements":
        out = {}
        for k, v in dict(value or {}).items():
            v = str(v or "").strip()
            if v and re.fullmatch(r"[a-z0-9._-]{2,32}", str(k)) and re.fullmatch(r"\d{1,3}-\d{1,3}-\d{1,5}", v):
                out[str(k)] = v
        return out
    if t is dict:
        out = {}
        for k, v in dict(value or {}).items():
            v = re.sub(r"^\s*до\s+", "", str(v or "")).strip()[:30]
            if v and re.fullmatch(r"\d+-\d+-\d+", str(k)):
                out[str(k)] = v
        return dict(list(out.items())[:100])
    if t is int:
        return int(float(value))
    if t is float:
        return float(value)
    return str(value)


async def load_settings(s: AsyncSession) -> dict[str, Any]:
    from sqlalchemy import select

    out = dict(DEFAULTS)
    for row in (await s.execute(select(Setting))).scalars():
        if row.key in DEFAULTS:
            try:
                out[row.key] = coerce(row.key, json.loads(row.value))
            except Exception:
                pass
    from . import purse
    purse.enabled = out["own_astra_balance"]
    return out


async def save_settings(s: AsyncSession, patch: dict[str, Any]) -> dict[str, Any]:
    for k, v in patch.items():
        v = coerce(k, v)
        if k == "markup_pct" and not (-50 <= v <= 1000):
            raise ValueError("markup_pct вне диапазона")
        if k == "theme_bg" and v not in THEME_BGS:
            raise ValueError("неизвестный фон")
        if k == "theme_effect" and v not in THEME_EFFECTS:
            raise ValueError("неизвестный эффект")
        if k in ("period_3m_pct", "period_6m_pct", "period_1y_pct") and not (0 <= v <= 50):
            raise ValueError("Скидка за срок — от 0 до 50%")
        if k == "yk_method" and v not in ("all", "sbp", "bank_card"):
            raise ValueError("Способ ЮKassa: all, sbp или bank_card")
        if k == "health_interval_min" and not (1 <= v <= 60):
            raise ValueError("Интервал проверок — от 1 до 60 минут")
        if k == "backup_hours" and v not in (0, 6, 12, 24, 48, 168):
            raise ValueError("Частота бэкапов: 0, 6, 12, 24, 48 или 168 часов")
        if k in ("abandon_promo_pct", "winback_promo_pct") and not (0 <= v <= 50):
            raise ValueError("Скидка — от 0 до 50%")
        if k in ("abandon_promo_days", "winback_promo_days") and not (1 <= v <= 30):
            raise ValueError("Срок скидки — от 1 до 30 дней")
        if k == "winback_after_days" and not (3 <= v <= 60):
            raise ValueError("Через сколько дней предлагать вернуться — от 3 до 60")
        if k == "announce_level" and v not in ("info", "warn"):
            raise ValueError("Тип объявления: info или warn")
        if k == "announce_until" and v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise ValueError("Дата объявления в формате ГГГГ-ММ-ДД")
        if k == "announce_text" and len(v) > 500:
            raise ValueError("Объявление — до 500 символов")
        if k == "ref_pct" and not (0 <= v <= 50):
            raise ValueError("Реферальный процент — от 0 до 50")
        if k in ("ref_months", "ref_welcome_rub") and v < 0:
            raise ValueError("Значение не может быть отрицательным")
        if k == "round_to_rub" and v < 1:
            raise ValueError("round_to_rub >= 1")
        row = await s.get(Setting, k)
        if row is None:
            s.add(Setting(key=k, value=json.dumps(v)))
        else:
            row.value = json.dumps(v)
    await s.commit()
    return await load_settings(s)


def sell_price_kop(cost_rub: float, cfg: dict[str, Any]) -> int:
    """Цена клиенту в копейках: (себестоимость * (1+наценка) + фикс), округлённая вверх."""
    raw = cost_rub * (1 + cfg["markup_pct"] / 100.0) + cfg["markup_fixed_rub"]
    step = max(1, int(cfg["round_to_rub"]))
    rub = math.ceil(round(raw, 6) / step) * step
    return int(rub * 100)


def no_markup_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    """Настройки цен для клиента без наценки: себестоимость, округлённая вверх до рубля."""
    return {**cfg, "markup_pct": 0.0, "markup_fixed_rub": 0.0, "round_to_rub": 1}


def user_price_cfg(cfg: dict[str, Any], user: Any) -> dict[str, Any]:
    """Настройки цен для конкретного клиента: без наценки, своя наценка или общая."""
    if user is None:
        return cfg
    from . import purse
    if getattr(user, "no_markup", False) or purse.own(getattr(user, "tg_id", None)):
        return {**no_markup_cfg(cfg), "hidden_presets": cfg["hidden_presets"]}
    pct = getattr(user, "markup_pct", None)
    if pct is not None:
        return {**cfg, "markup_pct": float(pct)}
    return cfg


def cost_kop(cost_rub: float) -> int:
    return int(round(cost_rub * 100))


def fmt_rub(kop: int) -> str:
    rub = kop / 100
    return f"{rub:,.0f}".replace(",", " ") + " ₽" if kop % 100 == 0 else f"{rub:,.2f}".replace(",", " ") + " ₽"


# ───────── секреты интеграций (ЮKassa, Мой налог) ─────────
# Хранятся в той же таблице под префиксом "secret:", наружу через load_settings не попадают.

SECRET_KEYS = ("yk_shop_id", "yk_secret", "nalog_inn", "nalog_password", "platega_merchant_id", "platega_secret",
               "astra_wh_secret")  # ключ подписи уведомлений Astra


async def get_secrets(s: AsyncSession) -> dict[str, str]:
    out = {k: "" for k in SECRET_KEYS}
    for k in SECRET_KEYS:
        row = await s.get(Setting, "secret:" + k)
        if row:
            out[k] = row.value
    return out


async def set_secrets(s: AsyncSession, patch: dict[str, str]) -> None:
    for k, v in patch.items():
        if k not in SECRET_KEYS:
            raise KeyError(k)
        row = await s.get(Setting, "secret:" + k)
        if row is None:
            s.add(Setting(key="secret:" + k, value=v))
        else:
            row.value = v
    await s.commit()


def announcement(cfg: dict[str, Any]) -> dict | None:
    """Действующее объявление для кабинета и бота или None."""
    text = (cfg.get("announce_text") or "").strip()
    if not text:
        return None
    until = cfg.get("announce_until") or ""
    if until:
        from datetime import date
        try:
            if date.today() > date.fromisoformat(until):
                return None
        except ValueError:
            pass
    return {"text": text, "level": cfg.get("announce_level") or "info", "until": until or None}
