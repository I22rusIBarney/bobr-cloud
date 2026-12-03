"""События безопасности сервера: входы по SSH и блокировки fail2ban.

bcloud harden ставит на сервер маленький хук: он дописывает события в data/host-events.jsonl
(папка data общая у сервера и контейнера бота). Бот читает файл каждые 30 секунд:
о каждом входе по SSH сообщает сразу, о блокировках — сводкой, а при массовом подборе
пароля — отдельным предупреждением.

Доступ по SSH (открыт / закрыт / открыт на время) переключается из админки. Бот не трогает сервер сам: он пишет
желаемый режим в data/ssh-mode, а служба на сервере (bcloud _ssh: systemd по изменению файла и раз в минуту)
открывает или закрывает порт SSH в файрволе и пишет фактическое состояние в data/ssh-state. Сам бот SSH не
использует — работе бота закрытый порт не мешает. Если бот не работает 15 минут, а SSH закрыт, сервер открывает
его сам, чтобы не остаться без доступа.
"""
from __future__ import annotations

import html
import json
import logging
import os
import time
from datetime import datetime, timezone

from .db import Setting, session
from . import events

log = logging.getLogger(__name__)

ATTACK_BANS, ATTACK_WINDOW = 20, 600   # 20+ блокировок за 10 минут — похоже на атаку
_bans: list[float] = []
_logins: list[dict] = []
_attack_alert_ts = 0.0
SSH_WANT, SSH_STATE = "ssh-mode", "ssh-state"
SSH_AGENT_STALE = 300          # служба на сервере обновляет состояние раз в минуту
SSH_TEMP_MIN = (15, 24 * 60)   # «открыть на время»: от 15 минут до суток
_ssh_seen: dict | None = None  # последнее увиденное состояние — чтобы сообщать о переменах


def _dir() -> str:
    from .health import _data_dir
    return _data_dir()


def events_file() -> str:
    return os.path.join(_dir(), "host-events.jsonl")


def hardened() -> dict | None:
    try:
        with open(os.path.join(_dir(), ".hardened")) as f:
            return json.load(f)
    except Exception:
        return None


def _read_and_clear() -> list[dict]:
    path = events_file()
    taken = path + ".reading"
    if not os.path.exists(taken):  # остаток после сбоя прошлой проверки — сначала его
        try:  # забираем файл целиком переименованием: хост пишет его от root, а новые строки уйдут уже в новый файл
            os.replace(path, taken)
        except FileNotFoundError:
            return []
    try:
        with open(taken, encoding="utf-8", errors="replace") as f:
            data = f.read()
    except PermissionError:  # хук записал файл с правами только для root — эти события не прочитать, но дальше работаем
        log.warning("события хоста: нет доступа к %s — обновите хук командой bcloud harden", taken)
        data = ""
    os.remove(taken)
    out = []
    for line in data.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _json_file(name: str) -> dict | None:
    try:
        with open(os.path.join(_dir(), name), encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def ssh_info() -> dict:
    """Режим доступа по SSH: что выбрано в админке и что сейчас на сервере."""
    want = _json_file(SSH_WANT) or {}
    st = _json_file(SSH_STATE)
    agent = bool(st and st.get("supported") and time.time() - float(st.get("ts") or 0) < SSH_AGENT_STALE)
    mode = want.get("mode") if want.get("mode") in ("open", "closed") else None
    return {"mode": mode, "until": want.get("until") if mode == "open" else None, "agent": agent,
            "open": bool(st.get("open")) if agent else None, "ports": (st or {}).get("ports"),
            "reason": (st or {}).get("reason") if agent else None}


def ssh_set(mode: str, minutes: int | None = None) -> dict:
    """Записать желаемый режим. Применит его служба на сервере в течение нескольких секунд."""
    if mode not in ("open", "closed"):
        raise ValueError("Неизвестный режим")
    data: dict = {"mode": mode, "ts": int(time.time())}
    if mode == "open" and minutes:
        lo, hi = SSH_TEMP_MIN
        if not lo <= int(minutes) <= hi:
            raise ValueError(f"Время — от {lo} минут до {hi // 60} часов")
        data["until"] = int(time.time()) + int(minutes) * 60
    path = os.path.join(_dir(), SSH_WANT)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:  # подменяем целиком: файл мог остаться от root, но папка — наша
        json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return ssh_info()


def _hm(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M UTC")


async def _ssh_tick(ctx) -> None:
    """Сообщить в «Безопасность», когда SSH на сервере открылся или закрылся."""
    global _ssh_seen
    i = ssh_info()
    if not i["agent"]:
        return
    cur = {"open": i["open"], "reason": i["reason"]}
    prev, _ssh_seen = _ssh_seen, cur
    if prev is None or prev["open"] == cur["open"]:
        return
    if cur["open"]:
        if cur["reason"] == "bot_down":
            text = ("🔓 <b>SSH открыт автоматически</b>\n\nБот не работал больше 15 минут, а вход по SSH был закрыт — "
                    "сервер открыл его, чтобы вы не остались без доступа. Закрыть снова — в админке: Состояние → Безопасность.")
        else:
            text = "🔓 <b>Вход по SSH открыт</b>" + (f" до {_hm(i['until'])}" if i["until"] else "")
    else:
        text = "🔒 <b>Вход по SSH закрыт</b>" + (" — время вышло" if cur["reason"] == "timer" else "") + \
               "\n\nПорт SSH закрыт файрволом, уже открытые сеансы продолжают работать."
    await events.emit(ctx, "security", text)


async def _known_ips() -> list[str]:
    async with session() as s:
        row = await s.get(Setting, "sec_known_ips")
    try:
        return json.loads(row.value) if row else []
    except ValueError:
        return []


async def _remember_ip(ip: str) -> None:
    ips = [x for x in await _known_ips() if x != ip][-49:] + [ip]
    async with session() as s:
        row = await s.get(Setting, "sec_known_ips")
        if row is None:
            s.add(Setting(key="sec_known_ips", value=json.dumps(ips)))
        else:
            row.value = json.dumps(ips)
        await s.commit()


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M UTC")


async def tick(ctx) -> None:
    global _attack_alert_ts
    try:
        await _ssh_tick(ctx)
    except Exception:
        log.exception("ssh state")
    try:
        evs = _read_and_clear()
    except Exception:
        log.exception("host events")
        return
    now = time.time()
    for ev in evs:
        ts = float(ev.get("ts") or now)
        if ev.get("type") == "login":
            user, ip = str(ev.get("user", "?"))[:32], str(ev.get("ip", "?"))[:64]
            known = ip in await _known_ips()
            _logins.append({"user": user, "ip": ip, "ts": ts, "new": not known})
            del _logins[:-20]
            await events.emit(ctx, "security",
                              f"🔐 <b>Вход на сервер по SSH</b>" + ("" if known else " · <b>новый IP</b>") +
                              f"\n\n👤 {html.escape(user)}\n🌐 <code>{html.escape(ip)}</code>\n🕐 {_when(ts)}"
                              + ("" if known else "\n\nЕсли это были не вы — срочно смените пароль и ключи SSH."))
            if not known:
                await _remember_ip(ip)
        elif ev.get("type") == "ban":
            _bans.append(ts)
    cutoff = now - 24 * 3600
    _bans[:] = [t for t in _bans if t > cutoff]
    recent = sum(1 for t in _bans if t > now - ATTACK_WINDOW)
    if recent >= ATTACK_BANS and now - _attack_alert_ts > 3600:
        _attack_alert_ts = now
        await events.emit(ctx, "security", f"⚠️ <b>Подбор паролей к серверу</b>\n\nЗа 10 минут fail2ban заблокировал {recent} IP. "
                          "Защита работает, но если атака не стихает — проверьте, что вход по паролю отключён (bcloud security).")


async def daily_line() -> str:
    h = hardened()
    if not h:
        return "🛡 Защита сервера не настроена — выполните на сервере bcloud harden"
    now = time.time()
    bans = sum(1 for t in _bans if t > now - 24 * 3600)
    logins = sum(1 for x in _logins if x["ts"] > now - 24 * 3600)
    i = ssh_info()
    ssh = "" if not i["agent"] else (" · SSH закрыт" if not i["open"] else "")
    return f"🛡 За сутки: заблокировано IP — {bans}, входов по SSH — {logins}{ssh}"


def info() -> dict:
    now = time.time()
    return {"hardened": hardened(), "bans_24h": sum(1 for t in _bans if t > now - 24 * 3600),
            "logins": list(reversed(_logins))[:10], "ssh": ssh_info()}
