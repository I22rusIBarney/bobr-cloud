"""Клиент реселлерского API Astra VPS (https://astravps.co/reseller)."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from .config import env


class AstraError(Exception):
    """Ответ API с ошибкой (4xx/5xx). Деньги Astra, как правило, не списала."""

    def __init__(self, status: int, payload: Any, retry_after: float | None = None):
        self.status = status
        self.payload = payload
        self.retry_after = retry_after  # заголовок Retry-After (секунды), если Astra его прислала
        super().__init__(f"Astra API {status}: {payload}")

    @property
    def transient(self) -> bool:
        """Временный сбой на стороне Astra (шлюз, перегрузка) — стоит повторить позже."""
        return self.status in TRANSIENT_STATUSES

    @property
    def code(self) -> str:
        if isinstance(self.payload, dict):
            return str(self.payload.get("error", ""))
        return ""


TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


def _idem(key: str | None) -> dict:
    """Заголовок Idempotency-Key (1–128 символов): Astra выполняет запрос с одним ключом только один раз."""
    return {"headers": {"Idempotency-Key": key[:128]}} if key else {}
_RETRY_DELAYS = (1.0, 3.0)   # повторы только для чтения: GET безопасно переспросить


def _short_html(text: str) -> str:
    """HTML-страница ошибки nginx → «502 Bad Gateway», а не простыня разметки."""
    m = re.search(r"<title>(.*?)</title>", text, re.I | re.S) or re.search(r"<h1>(.*?)</h1>", text, re.I | re.S)
    return " ".join(m.group(1).split()) if m else " ".join(re.sub(r"<[^>]+>", " ", text).split())[:200]


def is_transient(ex: BaseException) -> bool:
    """Сетевая ошибка или 5xx/429 от Astra — сбой временный, не повод будить админа с первого раза."""
    return isinstance(ex, (httpx.TransportError, AstraUncertain)) or (isinstance(ex, AstraError) and ex.transient)


class AstraUncertain(Exception):
    """Сеть/таймаут: неизвестно, выполнилась ли операция. Автоматически не возвращаем деньги."""


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class Astra:
    def __init__(self) -> None:
        e = env()
        self._http = httpx.AsyncClient(
            base_url=e.astra_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {e.astra_api_key}"},
            timeout=httpx.Timeout(30.0, connect=10.0),
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _req(self, method: str, path: str, *, mutating: bool = False, **kw) -> Any:
        delays = () if mutating or method != "GET" else _RETRY_DELAYS
        for attempt in range(len(delays) + 1):
            try:
                return await self._once(method, path, mutating=mutating, **kw)
            except (AstraError, httpx.TransportError) as ex:
                if attempt >= len(delays) or not is_transient(ex):
                    raise
                wait = delays[attempt]
                if isinstance(ex, AstraError) and ex.retry_after:
                    wait = max(wait, min(ex.retry_after, 30.0))  # Astra просит подождать — ждём, но не дольше 30 с
                await asyncio.sleep(wait)
        raise AssertionError("unreachable")

    async def _once(self, method: str, path: str, *, mutating: bool, **kw) -> Any:
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as ex:
            if mutating:
                raise AstraUncertain(f"{method} {path}: {ex!r}") from ex
            raise
        try:
            data = r.json()
        except ValueError:
            data = {"raw": _short_html(r.text) if "<" in r.text else r.text[:500]}
        if r.status_code >= 400:
            try:
                ra = float(r.headers.get("Retry-After", ""))
            except ValueError:
                ra = None
            raise AstraError(r.status_code, data, ra)
        return data

    # --- чтение ---
    async def catalog(self) -> dict:
        return await self._req("GET", "/catalog")

    async def balance(self) -> dict:
        return await self._req("GET", "/balance")

    async def servers(self) -> list[dict]:
        return (await self._req("GET", "/servers")).get("servers", [])

    async def server(self, sid: int) -> dict:
        return (await self._req("GET", f"/servers/{sid}")).get("server", {})

    # --- запись ---
    async def quote(self, *, location: str, cpu: int, ram: int, disk: int, period: str = "1m") -> dict:
        """Стоимость своей конфигурации без создания сервера и без списания."""
        return await self._req("POST", "/quote", json={"location": location, "cpu": cpu, "ram": ram, "disk": disk, "period": period})

    async def change_ip_status(self, sid: int, operation_id: str | None = None, request_key: str | None = None) -> dict:
        """Текущий IP и операция смены IP (время, статус) — для проверки после таймаута.
        operation_id или request_key (наш Idempotency-Key) привязывают ответ к нашей операции, а не к чужой."""
        params = {k: v for k, v in (("operation_id", operation_id), ("request_key", request_key)) if v}
        return await self._req("GET", f"/servers/{sid}/change-ip/status", **({"params": params} if params else {}))

    async def operation(self, status_url: str) -> dict:
        """Статус фоновой операции по status_url из ответа Astra (создание сервера и др.)."""
        return await self._req("GET", status_url)

    async def create(self, *, location: str, os: str, name: str, period: str = "1m", password: str | None = None,
                     idx: int | None = None, cpu: int | None = None, ram: int | None = None, disk: int | None = None,
                     key: str | None = None) -> dict:
        """Готовый тариф (idx) или своя конфигурация (cpu, ram, disk).
        key — Idempotency-Key: повтор с тем же ключом не создаёт второй сервер и не списывает деньги ещё раз."""
        body = {"location": location, "os": os, "period": period, "name": name[:60]}
        if idx is not None:
            body["idx"] = idx
        else:
            body.update(cpu=cpu, ram=ram, disk=disk)
        if password:
            body["password"] = password
        return await self._req("POST", "/servers", json=body, mutating=True, **_idem(key))

    async def action(self, sid: int, action: str, body: dict | None = None, key: str | None = None) -> dict:
        # переустановка и сброс пароля у Astra отвечают долго — 30 с бывает мало, ответ теряется, хотя операция идёт
        slow = action in ("reinstall", "password")
        kw = {"timeout": httpx.Timeout(120.0, connect=10.0)} if slow else {}
        return await self._req("POST", f"/servers/{sid}/{action}", json=body or {}, mutating=True, **kw, **_idem(key))

    # --- дополнительный IPv4 и IPv6 ---
    async def add_ip(self, sid: int, key: str) -> dict:
        """Купить дополнительный IPv4 (у Astra 100 ₽ за 30 дней, billing=monthly). Итог — в add_ip_status."""
        return await self._req("POST", f"/servers/{sid}/add-ip", json={"billing": "monthly"}, mutating=True, **_idem(key))

    async def add_ip_status(self, sid: int, op_id: str) -> dict:
        return await self._req("GET", f"/servers/{sid}/add-ip/status", params={"operation_id": op_id})

    async def ipv6(self, sid: int, op: str, key: str) -> dict:
        """op: add (10 ₽) | change (10 ₽) | delete (бесплатно). Итог — в ipv6_status."""
        return await self._req("POST", f"/servers/{sid}/ipv6/{op}", json={}, mutating=True, **_idem(key))

    async def ipv6_status(self, sid: int, op_id: str) -> dict:
        return await self._req("GET", f"/servers/{sid}/ipv6/status", params={"operation_id": op_id})

    # --- ограничения за чужой SNI ---
    async def sni_incidents(self, service_id: int, status: str = "open") -> list[dict]:
        r = await self._req("GET", "/sni-incidents", params={"service_id": service_id, "status": status, "limit": 20})
        return (r or {}).get("incidents") or []

    async def sni_act(self, incident_id: str, act: str, body: dict | None = None) -> dict:
        """act: unlock (24 часа на исправление) | correction ({"domains": [...]}) | dispute (оспорить)."""
        return await self._req("POST", f"/sni-incidents/{incident_id}/{act}", json=body or {}, mutating=True)

    async def os_available(self) -> list[str]:
        """Системы, доступные для заказа прямо сейчас (недоступный Windows Astra не подменяет другим)."""
        return ((await self._req("GET", "/os")) or {}).get("os") or []

    # --- уведомления (вебхуки) ---
    async def webhook_get(self) -> dict:
        return await self._req("GET", "/webhook")

    async def webhook_put(self, url: str) -> dict:
        """Включить уведомления на url. Каждый вызов выдаёт новый секрет подписи — его надо сохранить."""
        return await self._req("PUT", "/webhook", json={"url": url}, mutating=True)

    async def webhook_delete(self) -> dict:
        return await self._req("DELETE", "/webhook", mutating=True)

    async def webhook_events(self) -> dict:
        return await self._req("GET", "/webhook/events")

    async def delete(self, sid: int) -> dict:
        return await self._req("DELETE", f"/servers/{sid}", mutating=True)
