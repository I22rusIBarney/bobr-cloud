"""Расчёт «на что хватит баланса» в кабинете: настоящая функция со страницы, запущенная в node."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "app" / "web" / "cabinet.html"
DAY = 86_400_000
NOW = 1_798_000_000_000

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="нужен node")


def plan(servers, balance):
    src = PAGE.read_text(encoding="utf-8")
    fn = src[src.index("function payPlan("):src.index("/* конец payPlan */")]
    js = (f"{fn}\nconst S = {json.dumps(servers)}.map(s => ({{...s, expires_at: s.exp && new Date(s.exp).toISOString()}}));"
          f"const p = payPlan(S, {balance}, {NOW});"
          "console.log(JSON.stringify({ids: p.items.map(x => x.s.id), ok: p.items.map(x => x.ok), at: p.items.map(x => x.at),"
          " lack: p.first && p.first.lack, first: p.first && p.first.s.id, need: p.need, until: p.until}))")
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)


def srv(i, price, days, **kw):
    return {"id": i, "price_rub": price, "exp": NOW + int(days * DAY), "status": "active", "auto_renew": True, "role": "owner", **kw}


def test_two_rubles_short():
    p = plan([srv(2, 420, 5), srv(1, 280, 3)], 278.29)
    assert p["ids"] == [1, 2] and p["ok"] == [False, False]
    assert p["lack"] == pytest.approx(1.71) and p["need"] == pytest.approx(421.71)
    assert p["until"] == NOW + 2 * DAY  # списание за сутки до окончания


def test_later_cheap_server_not_covered_past_a_gap():
    p = plan([srv(1, 100, 2), srv(2, 500, 5), srv(3, 50, 9)], 200)
    assert p["ok"] == [True, False, False] and p["first"] == 2 and p["lack"] == 400


def test_covers_all_and_next_months():
    p = plan([srv(1, 100, 3), srv(2, 100, 10)], 350)
    assert p["ok"] == [True, True] and p["first"] is None and p["need"] == 0
    assert p["until"] == NOW + (10 - 1 + 30) * DAY  # третье списание прошло, на четвёртое не хватит


def test_ignored_servers_and_edges():
    p = plan([srv(1, 100, 3, role="member"), srv(2, 100, 3, auto_renew=False), srv(3, 100, 3, status="provisioning")], 0)
    assert p["ids"] == [] and p["until"] is None and p["need"] == 0
    assert plan([srv(1, 100, -2, status="suspended")], 0)["at"] == [NOW]  # просрочен — спишется сейчас
    assert plan([srv(1, 0, 3)], 0)["until"] is None  # бесплатный не зацикливает расчёт
    assert plan([srv(1, 1, 3)], 100_000)["until"] is None  # больше чем на год
