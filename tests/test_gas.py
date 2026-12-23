"""Баланс газа: базы и машины, взвешивания с пропусками, слив на базу, перелив, заказы прошлых дней. Все данные вымышлены."""
import asyncio
from datetime import date, datetime, timedelta

import pytest

from test_v2 import APP_HTML, PASSWORD, SHOTS, call, driver_token, env, unload, weigh  # noqa: F401

P, T1 = "Т100АА26", "АВ123477"          # тара сцепки 15 000 кг, цистерна 45 000 л; плотность в тестах 0,54
DAY = datetime.combine(date.today() - timedelta(days=1), datetime.min.time())      # рейсы — вчера, по часам
at = lambda h: DAY + timedelta(hours=h)      # noqa: E731
iso = lambda t: t.isoformat(timespec="seconds")      # noqa: E731


def desk(browser, public):
    page = browser.new_page(viewport={"width": 1366, "height": 900})
    page.goto(public + "/logist")
    page.fill("#l-login", "olga")
    page.fill("#l-pass", "parol-logista")
    page.click("#l-enter")
    return page


@pytest.fixture(autouse=True)
def long_trips(env):
    """Рейсы в тестах задним числом: рейс не должен закрываться по сроку раньше, чем мы его закончим."""
    add = env[0].db.add_weighing
    env[0].db.add_weighing = lambda *a, **k: add(*a[:6], 72, *a[7:], **k)


def scale_base(ctx, tonnes=50, hour=0):
    ctx.db.x("UPDATE bases SET scale=0")
    ctx.db.x("UPDATE bases SET scale=1 WHERE name='Мотяково'")
    b = {r["name"]: r["id"] for r in ctx.db.q("SELECT id, name FROM bases")}
    move(ctx, b["Мотяково"], "count", tonnes, at(hour))
    return b["Мотяково"], b["Онуфриево"]


def move(ctx, base, kind, t, when, plate=""):
    ctx.db.x("INSERT INTO base_moves(base_id,kind,liters,ts,plate,created,amount,unit,kg) VALUES(?,?,?,?,?,?,?,'t',?)",
             (base, kind, t * 1000 / 0.54, iso(when), plate, iso(when), t, t * 1000))


def now_t(public, logist, base):
    return {b["id"]: b["t"] for b in call(public, "/api/logist/bases", token=logist)[1]["now"]["bases"]}[base]


def balance(public, logist, day=None):
    code, r = call(public, "/api/logist/gas-balance?month=" + (day or DAY).strftime("%Y-%m"), token=logist)
    assert code == 200, r
    return r


def test_load_counted_when_one_weighing_is_missing(env):
    ctx, local, public, logist = env
    drv = driver_token(public)
    mot, _ = scale_base(ctx)
    weigh(ctx, public, drv, "arrival", 15000, at(6))
    weigh(ctx, public, drv, "departure", 25800, at(7))                  # +10,8 т
    assert now_t(public, logist, mot) == 39.2
    unload(public, drv, "a1", 10000, at(9))                             # −5,4 т: в цистерне 5,4
    # вернулся, залил ещё, но взвесился только на выезде: в цистерне было 5,4, стало 16,2 — залито 10,8
    weigh(ctx, public, drv, "departure", 31200, at(11))
    assert now_t(public, logist, mot) == 28.4
    r = balance(public, logist)
    assert [(x["plate"], x["t"]) for x in r["est"]] == [(P, 10.8)] and not r["gaps"]
    # сверка: этот выезд — не приезд, ложного расхождения нет; остаток в рейсе — от него
    legs = call(public, "/api/logist/legs?from=2000-01-01", token=logist)[1]
    assert [(g["status"], g["out_l"]) for g in legs] == [("open", 30000), ("unknown", 20000)]
    unload(public, drv, "a2", 20000, at(13))
    # приехал (5,4 т), залил 5,4 и уехал без взвешивания, слил 5,4, снова приехал с 5,4
    weigh(ctx, public, drv, "arrival", 20400, at(15))
    unload(public, drv, "a3", 10000, at(17))
    weigh(ctx, public, drv, "arrival", 20400, at(19))
    assert now_t(public, logist, mot) == 23.0
    r = balance(public, logist)
    truck = r["trucks"][0]
    assert truck["loaded_t"] == 27.0 and truck["sold_t"] == 21.6 and truck["end_t"] == 5.4 and truck["diff_t"] == 0
    base = {b["id"]: b for b in r["bases"]}[mot]
    assert (base["loaded_t"], base["est_t"], base["end_t"]) == (27.0, 16.2, 23.0)


def test_load_without_tare_and_first_weighing_ever(env):
    ctx, local, public, logist = env
    drv = driver_token(public)
    mot, _ = scale_base(ctx)
    ctx.db.x("UPDATE vehicles SET tare=NULL WHERE plate=?", (P,))
    weigh(ctx, public, drv, "departure", 25800, at(5))                  # сравнить не с чем
    assert now_t(public, logist, mot) == 50 and "раньше эта машина не взвешивалась" in balance(public, logist)["gaps"][0]["text"]
    unload(public, drv, "b1", 20000, at(6))
    weigh(ctx, public, drv, "arrival", 15000, at(8))
    weigh(ctx, public, drv, "departure", 25800, at(9))
    assert now_t(public, logist, mot) == 39.2
    # обычная машина на тех же весах — не газ
    for k, w, h in (("arrival", 9000, 10), ("departure", 19000, 11)):
        ctx.db.add_weighing("К777КК77", 1, w, None, False, "", 72, kind=k)
    assert now_t(public, logist, mot) == 39.2


def test_return_to_base_shortage_and_density(env):
    ctx, local, public, logist = env
    drv = driver_token(public)
    mot, onu = scale_base(ctx)
    weigh(ctx, public, drv, "arrival", 15000, at(6))
    weigh(ctx, public, drv, "departure", 25800, at(7))
    send = lambda **op: call(public, "/api/app/sync", "POST", {"ops": [{"op_id": op["id"], "plate": P, "trailer": T1, **op}]}, drv)[1]["results"][0]  # noqa: E731
    # вернулся с 5,4 т, слил их на базу с весами и записал; потом залил 10,8 и уехал: весы видят только +5,4
    unload(public, drv, "c1", 10000, at(8))
    weigh(ctx, public, drv, "arrival", 20400, at(10))
    assert send(type="base_return", id="r1", base_id=mot, tonnes=5.4, at=at(10.5).astimezone().isoformat())["ok"]
    assert send(type="base_return", id="r1", base_id=mot, tonnes=5.4, at=at(10.5).astimezone().isoformat())["ok"]      # повтор не задваивает
    assert now_t(public, logist, mot) == 44.6
    weigh(ctx, public, drv, "departure", 25800, at(11))
    assert now_t(public, logist, mot) == 33.8                           # 50 − 10,8 + 5,4 − 10,8
    # слив на другую базу в пути: из машины ушло, на базу пришло, расхождения нет
    move(ctx, onu, "count", 3, at(1))
    assert send(type="base_return", id="r2", base_id=onu, tonnes=2.7, at=at(12).astimezone().isoformat())["ok"]
    weigh(ctx, public, drv, "arrival", 23100, at(14))
    assert now_t(public, logist, onu) == 5.7
    leg = call(public, "/api/logist/legs?from=2000-01-01", token=logist)[1][0]
    assert leg["status"] == "ok" and leg["diff_l"] == 0 and leg["return_l"] == 5000
    me = call(public, "/api/app/me", token=drv)[1]
    assert [x["tonnes"] for x in me["base_returns"]] == [2.7, 5.4] and me["base_loads"] == []
    # замер: должно быть 33,8, оказалось 33,4 — недостача отдельно от поправок
    move(ctx, mot, "count", 33.4, at(20))
    move(ctx, mot, "adjust", 0.1, at(21))
    r = balance(public, logist)
    b = {x["id"]: x for x in r["bases"]}[mot]
    assert (b["short_t"], b["adjust_t"], b["end_t"]) == (-0.4, 0.1, 33.5)
    assert [(c["must_t"], c["fact_t"], c["diff_t"]) for c in r["counts"]] == [(33.8, 33.4, -0.4)]
    # сменили плотность — тонны, введённые тоннами, не изменились
    ctx.cfg["gas"]["density"] = 0.6
    assert now_t(public, logist, mot) == 33.5 and now_t(public, logist, onu) == 5.7
    assert call(public, "/api/logist/bases/month-report.xlsx?month=" + DAY.strftime("%Y-%m"), token=logist, raw=True)[0] == 200
    assert call(public, "/api/logist/day-report?day=" + DAY.strftime("%Y-%m-%d"), token=logist)[0] == 200


def test_fuel_sensor_answered_once(env):
    ctx, local, public, logist = env
    drv = driver_token(public)
    mot, _ = scale_base(ctx)
    weigh(ctx, public, drv, "arrival", 15336, at(6))
    weigh(ctx, public, drv, "departure", 26136, at(7))
    ctx.db.x("UPDATE weighings SET ts=? WHERE kind='arrival'", (iso(at(1)),))         # датчики далеко друг от друга по времени
    w = {r["kind"]: r["id"] for r in ctx.db.q("SELECT id, kind FROM weighings")}
    ctx.db.x("INSERT OR REPLACE INTO weigh_fuel(weighing_id, plate, liters) VALUES(?,?,400)", (w["departure"], P))
    ctx.db.recalc_gas(ctx.db.q("SELECT id FROM trips")[0]["id"], force=True)
    t = ctx.db.q("SELECT gas_in, gas_out FROM trips")[0]
    assert (t["gas_in"], t["gas_out"]) == (0, 10800) and now_t(public, logist, mot) == 39.2


def test_truck_gas_stays_in_total_after_day_close(env):
    ctx, local, public, logist = env
    drv, now = driver_token(public), datetime.now()
    did = ctx.db.q("SELECT id FROM drivers WHERE login='ivanov'")[0]["id"]
    ctx.db.x("UPDATE vehicles SET gas_fleet=1 WHERE plate=?", (T1,))
    call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": P, "trailer": T1}, logist)
    ctx.db.x("UPDATE drivers SET as_at=?", ((now - timedelta(minutes=9)).isoformat(timespec="milliseconds"),))
    weigh(ctx, public, drv, "arrival", 15000, now - timedelta(minutes=6))
    weigh(ctx, public, drv, "departure", 25800, now - timedelta(minutes=5))
    unload(public, drv, "d1", 5000, now - timedelta(minutes=2))
    call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "z", "type": "day_close", "at": now.astimezone().isoformat()}]}, drv)
    r = call(public, "/api/logist/fleet-gas", token=logist)[1]
    t = next(x for x in r["trucks"] if x["plate"] == T1)
    assert t["scale_l"] is None and t["calc_l"] == 15000 and r["total_l"] == 15000


def test_overfill_warning(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    drv, now = driver_token(public), datetime.now()
    ctx.db.x("UPDATE vehicles SET gas_fleet=1, tank_l=20000 WHERE plate=?", (T1,))
    weigh(ctx, public, drv, "arrival", 15000, now - timedelta(minutes=6))
    res = weigh(ctx, public, drv, "departure", 24720, now - timedelta(minutes=5))        # 18 000 л из 20 000 = 90 %
    assert res["gas"]["pct"] == 90 and res["gas"]["over_l"] == 1000
    ctx.db.x("UPDATE drivers SET as_plate=?, as_trailer=?, as_at=? WHERE login='ivanov'", (P, T1, iso(now)))
    asyncio.run(ctx.check_fleet_alerts())
    notes = lambda: [a["text"] for a in call(public, "/api/logist/notices", token=logist)[1]["fleet_alerts"]]      # noqa: E731
    assert notes() == ["Перелив: цистерна заполнена на 90 %, можно не больше 85 % (по весам)"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = desk(browser, public)
        page.click("nav button:has-text('Базы и остатки')")
        expect(page.locator(f"[data-truck='{T1}'] .over")).to_contain_text("Перелив: 90 %")
        page.locator("#fleet-gas").screenshot(path=SHOTS / "gas-overfill.png")
        browser.close()
    assert call(public, "/api/logist/gas-limit", "POST", {"pct": "20"}, logist)[0] == 400
    assert call(public, "/api/logist/gas-limit", "POST", {"pct": "92"}, logist)[0] == 200
    asyncio.run(ctx.check_fleet_alerts())
    assert notes() == []


def test_balance_page_wrong_sale_and_old_order(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    drv = driver_token(public)
    did = ctx.db.q("SELECT id FROM drivers WHERE login='ivanov'")[0]["id"]
    mot, onu = scale_base(ctx)
    weigh(ctx, public, drv, "arrival", 15000, at(6))
    weigh(ctx, public, drv, "departure", 25800, at(7))
    assert unload(public, drv, "w1", 5000, at(9), {"client_name": "База Онуфриево"}, paid=False)["ok"]
    weigh(ctx, public, drv, "departure", 31200, at(11))
    ctx.db.x("UPDATE weighings SET ts=?", (iso(at(7)),))
    day = DAY.strftime("%Y-%m-%d")
    oid = call(public, "/api/logist/orders", "POST", {"client_id": 1, "liters": 3000, "driver_id": did, "day": date.today().isoformat()}, logist)[1]["id"]
    ctx.db.x("UPDATE orders SET day=? WHERE id=?", (day, oid))
    assert [t for r, t in ctx.check_reminders(datetime.now().replace(hour=19, minute=10)) if "Не закрыто заказов: 1" in t]
    assert not [t for r, t in ctx.check_reminders(datetime.now().replace(hour=19, minute=40)) if "Не закрыто заказов" in t]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        page = desk(browser, public)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.click("nav button:has-text('Баланс газа')")
        if DAY.month != date.today().month:
            page.click("[aria-label='Предыдущий месяц']")
        expect(page.locator("#bal-wrong")).to_contain_text("База Онуфриево: 5 000 л")
        page.screenshot(path=SHOTS / "gas-balance.png", full_page=True)
        over = page.evaluate("[...document.querySelectorAll('.scroll')].filter((x) => x.scrollWidth > x.clientWidth + 1).map((x) => x.querySelector('table').id)")
        assert over == []
        page.click("#bal-wrong button")
        page.click("dialog button:has-text('Перенести')")
        expect(page.locator("#bal-wrong")).to_have_count(0)
        assert now_t(public, logist, onu) == 2.7 and not ctx.db.q("SELECT 1 FROM unloads WHERE deleted IS NULL")
        # заказ прошлого дня закрывает логист — литры ложатся на тот день
        page.click("nav button:has-text('Уведомления')")
        page.click(f"[data-overdue='{oid}'] button:has-text('Отвезли')")
        assert page.input_value("dialog [name=plate]") == P
        page.fill("dialog [name=ts]", day + "T14:00")
        page.screenshot(path=SHOTS / "gas-close-order.png")
        page.click("dialog button[type=submit]")
        expect(page.locator(f"[data-overdue='{oid}']")).to_have_count(0)
        u = ctx.db.q("SELECT ts, liters, plate, trailer FROM unloads WHERE deleted IS NULL")
        assert u == [{"ts": day + "T14:00:00", "liters": 3000, "plate": P, "trailer": T1}]
        assert errors == []
        browser.close()


def test_app_return_and_backdated_order(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    drv, now = driver_token(public), datetime.now()
    did = ctx.db.q("SELECT id FROM drivers WHERE login='ivanov'")[0]["id"]
    mot, onu = scale_base(ctx)
    ctx.db.x("UPDATE vehicles SET tank_l=20000 WHERE plate=?", (T1,))
    call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": P, "trailer": T1}, logist)
    weigh(ctx, public, drv, "arrival", 15000, now - timedelta(minutes=2))
    oid = call(public, "/api/logist/orders", "POST", {"client_id": 1, "liters": 3000, "driver_id": did, "day": date.today().isoformat()}, logist)[1]["id"]
    ctx.db.x("UPDATE orders SET day=? WHERE id=?", (DAY.strftime("%Y-%m-%d"), oid))
    ctx.scale.weight = 25800
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        page = browser.new_context(viewport={"width": 390, "height": 844}, locale="ru-RU").new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        # выезд с полной цистерной
        page.click("#go-weigh")
        page.click("#departure")
        expect(page.locator("#overfill")).to_contain_text("Лишних примерно 3 000 л")
        page.screenshot(path=SHOTS / "gas-app-overfill.png")
        page.click("#weigh-done")
        expect(page.locator("#tank-over")).to_be_visible()
        # слив на базу
        page.click("#new-unload")
        page.click("#to-base")
        page.select_option("#load-base", str(mot))
        for k in "1,62":
            page.click(f".numpad .keys button:text-is('{k}')")
        page.screenshot(path=SHOTS / "gas-app-return.png", full_page=True)
        page.click("#save-baseload")
        expect(page.locator("#left .v")).to_contain_text("17 000")
        expect(page.locator("#tank-over")).to_have_count(0)
        # заказ прошлого дня: водитель сам указывает, когда слил
        page.click(".order-done")
        assert page.input_value("#unload-when").startswith(DAY.strftime("%Y-%m-%d"))
        page.fill("#unload-when", DAY.strftime("%Y-%m-%d") + "T15:30")
        page.screenshot(path=SHOTS / "gas-app-old-order.png", full_page=True)
        page.click("#save-unload")
        for _ in range(50):
            if ctx.db.q("SELECT 1 FROM unloads"):
                break
            page.wait_for_timeout(100)
        page.click("#tab-day")
        expect(page.locator("#basereturn-total")).to_have_text("1,62")
        browser.close()
    assert errors == []
    assert ctx.db.q("SELECT ts, liters FROM unloads") == [{"ts": DAY.strftime("%Y-%m-%d") + "T15:30:00", "liters": 3000}]
    assert ctx.db.q("SELECT kind, kg, base_id FROM base_moves WHERE driver_id=?", (did,)) == [{"kind": "return", "kg": 1620, "base_id": mot}]
