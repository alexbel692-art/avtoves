"""Копии базы, журнал изменений, проверка и исправление взвешиваний, просроченные заказы, запас газа, документы, напоминания."""
import gzip
import sqlite3
from datetime import date, datetime, timedelta
from urllib.parse import quote

from app import care
from app.db import DB
from test_v2 import APP_HTML, SHOTS, call, driver_token, env, unload, weigh  # noqa: F401

P, T1, T2 = "Т100АА26", "АВ123477", "ВЕ567877"
iso = lambda n: (date.today() + timedelta(days=n)).isoformat()  # noqa: E731


def log(public, token):
    return call(public, "/api/logist/audit", token=token)[1]


def test_backup_made_kept_and_downloaded(env):
    ctx, local, public, logist = env
    folder = ctx.cfg["data_dir"]
    at = datetime.combine(date.today(), datetime.min.time())
    assert not care.nightly_backup(ctx.db, folder, at.replace(hour=2))           # до трёх ночи — рано
    for n in range(20, 0, -1):
        care.make_backup(ctx.db, folder, date.today() - timedelta(days=n))
    assert care.nightly_backup(ctx.db, folder, at.replace(hour=4))
    assert not care.nightly_backup(ctx.db, folder, at.replace(hour=5))           # одна в сутки
    names = [b["name"] for b in care.backups(folder)]
    assert len(names) == 14 and names[0] == f"avtoves-{iso(0)}.db.gz"
    assert not list(care.backup_dir(folder).glob("making*"))
    # скачивает только администратор
    assert call(public, "/api/logist/backups", token=logist)[0] == 403
    assert call(public, "/api/logist/backups/" + names[0], token=logist)[0] == 403
    assert call(public, "/api/logist/backups/..%2Ft.db", token=ctx.admin)[0] == 404
    assert call(public, "/api/logist/backups", token=ctx.admin)[1]["downloaded"] is None
    code, data = call(public, "/api/logist/backups/" + names[0], token=ctx.admin, raw=True)
    assert code == 200
    f = care.backup_dir(folder) / "check.db"
    f.write_bytes(gzip.decompress(data))
    assert sqlite3.connect(f).execute("SELECT COUNT(*) FROM vehicles").fetchone()[0] == 3
    assert call(public, "/api/logist/backups", "POST", token=ctx.admin)[1]["downloaded"]


def test_audit_shows_was_and_now(env):
    ctx, local, public, logist = env
    drv = driver_token(public)
    unload(public, drv, "a1", 4000, datetime.now() - timedelta(minutes=5), paid="no")
    unload(public, drv, "a2", 700, datetime.now() - timedelta(minutes=4))
    assert call(public, "/api/logist/unloads/a1", "PATCH", {"liters": 3980}, logist)[0] == 200
    top = log(public, logist)[0]
    assert (top["who"], top["what"], top["was"], top["now"]) == ("Ольга", "Выгрузка", "литры 4 000", "литры 3 980")
    assert "Иванов Сергей" in top["object"] and "АГЗС Север" in top["object"]
    n = len(log(public, logist))
    call(public, "/api/logist/unloads/a1", "PATCH", {"liters": 3980}, logist)       # ничего не поменялось — не пишем
    assert len(log(public, logist)) == n
    call(public, "/api/logist/unloads/a1", "DELETE", token=logist)
    assert log(public, logist)[0]["was"] == "3 980 л" and log(public, logist)[0]["now"] == "удалена"
    call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "d2", "type": "delete", "unload_id": "a2"}]}, drv)
    assert log(public, logist)[0]["who"] == "водитель Иванов Сергей"
    # тара машины
    ctx.db.save_vehicle({**ctx.db.vehicle(P), "tare": 8200})
    assert log(public, logist)[0]["was"] == "тара, кг: 8000" and log(public, logist)[0]["now"] == "тара, кг: 8200"
    # база: приход и удаление
    base = call(public, "/api/logist/bases", token=logist)[1]["all"][0]
    mid = call(public, "/api/logist/bases/moves", "POST", {"kind": "receipt", "base_id": base["id"], "amount": 5, "unit": "t"}, logist)[1]["id"]
    call(public, f"/api/logist/bases/moves/{mid}", "DELETE", token=logist)
    assert [(a["what"], a["was"], a["now"]) for a in log(public, logist)[:2]] == [("База", "5 т", "удалено"), ("База", "", "5 т")]
    assert call(public, "/api/logist/audit", token=ctx.admin)[0] == 200


def test_weigh_warnings():
    ok = dict(plate=P, trailer=T1, vehicle={"kind": "tractor"}, density=0.55, fuel_counted=True, tank_l=45000, by_sensor=None)
    w = lambda **k: care.weigh_warning(**{**ok, "gas_kg": 10000, **k})  # noqa: E731
    assert w() == "" and w(gas_kg=None) == "" and w(gas_kg=-150) == ""
    assert "не распознан" in w(plate="")
    assert "без прицепа" in w(trailer="")
    assert "меньше нуля" in w(gas_kg=-610) and "топливо" in w(gas_kg=-610, fuel_counted=False)
    assert "больше, чем объём" in w(gas_kg=26000)
    assert w(by_sensor=9000) == "" and "расходятся на 2 000 кг" in w(by_sensor=8000)
    # масса по датчикам: процент × объём × плотность, датчик массы — как есть; датчик не везде — не сравниваем
    from app.stavtrack import lpg_pct
    pct = [{"name": "Уровень ППМ", "value": 50, "unit": "%", "src": "прицеп"}]
    kg = lambda r, t: care.sensor_kg(r, t, 0.55, lpg_pct)  # noqa: E731
    assert kg(pct, {"прицеп": 40000}) == 11000
    assert kg(pct, {"прицеп": 40000, "машина": 10000}) is None
    assert kg([{"name": "Масса газа", "value": 12.5, "unit": "т", "src": "машина"}], {"машина": 40000}) == 12500
    assert kg([], {}) is None


def test_fix_weighing_moves_between_trips(tmp_path):
    """Номер не распознан или перепутан: взвешивание переходит в рейс нужной машины, газ считается заново."""
    db = DB(tmp_path / "x.db")
    db.save_vehicle({"plate": P, "tare": 8000})
    db.save_vehicle({"plate": "К200КК26", "tare": 9000})

    def add(plate, kg, kind, hour):
        wid = db.add_weighing(plate, None, kg, None, False, "", 24, kind=kind)["weighing_id"]
        ts = f"2026-12-20T{hour:02d}:00:00"
        db.x("UPDATE weighings SET ts=? WHERE id=?", (ts, wid))
        db.x("UPDATE trips SET w1_ts=CASE WHEN w1_id=? THEN ? ELSE w1_ts END, w2_ts=CASE WHEN w2_id=? THEN ? ELSE w2_ts END",
             (wid, ts, wid, ts))
        return wid
    # приезд без номера, выезд распознан: после исправления — один закрытый рейс
    a, b = add("", 9000, "arrival", 8), add(P, 18000, "departure", 9)
    assert len(db.trips()) == 2
    db.fix_weighing(a, plate=P, trailer="", driver=None, kind="arrival", trip_hours=24)
    t, = db.trips()
    assert (t["w1_id"], t["w2_id"], t["status"], t["gas_in"], t["gas_out"], t["comment"]) == (a, b, "closed", 1000, 10000, "")
    assert (t["gross"], t["tare"], t["net"], t["direction"]) == (18000, 9000, 9000, "out")
    # оба взвешивания на самом деле другой машины: переносим по одному
    db.fix_weighing(a, plate="К200КК26", trailer="", driver=None, kind="arrival", trip_hours=24)
    assert sorted((x["plate"], x["w1_id"], x["status"]) for x in db.trips()) == sorted([("К200КК26", a, "open"), (P, b, "open")])
    db.fix_weighing(b, plate="К200КК26", trailer="", driver=None, kind="departure", trip_hours=24)
    t, = db.trips()
    assert (t["plate"], t["w1_id"], t["w2_id"], t["gas_in"], t["gas_out"]) == ("К200КК26", a, b, 0, 9000)
    # перепутали «уехал» и «приехал»
    db.fix_weighing(b, plate="К200КК26", trailer="", driver=None, kind="arrival", trip_hours=24)
    assert len(db.trips()) == 2 and all(x["status"] == "open" for x in db.trips())
    assert {w["trip_id"] for w in db.q("SELECT trip_id FROM weighings")} == {x["id"] for x in db.trips()}


def test_fix_weighing_api(env):
    ctx, local, public, logist = env
    drv, now = driver_token(public), datetime.now()
    weigh(ctx, public, drv, "departure", 25000, now - timedelta(hours=1), trailer="")
    w = call(public, "/api/logist/weighings", token=logist)[1][0]
    assert "без прицепа" in w["warn"]
    fix = lambda **k: call(public, f"/api/logist/weighings/{w['id']}", "POST",  # noqa: E731
                           {"plate": P, "trailer": T1, "kind": "departure", "driver_id": 2, **k}, logist)
    assert fix(plate="")[0] == 400 and fix(plate=T2)[0] == 400 and fix(trailer="Х000ХХ00")[0] == 400 and fix(kind="tare")[0] == 400
    assert call(public, f"/api/logist/weighings/{w['id']}", "POST", {"plate": P}, drv)[0] in (401, 403)
    assert fix()[0] == 200
    w = call(public, "/api/logist/weighings", token=logist)[1][0]
    assert (w["trailer"], w["driver"], w["warn"], w["gas"]["kg"]) == (T1, "Петров Пётр", "", 10000)
    a = log(public, logist)[0]
    assert a["what"] == "Взвешивание" and a["was"] == "прицеп —; водитель Иванов Сергей" and a["now"] == f"прицеп {T1}; водитель Петров Пётр"


def test_overdue_orders_and_gas_for_tomorrow(env):
    ctx, local, public, logist = env
    order = lambda **k: call(public, "/api/logist/orders", "POST",  # noqa: E731
                             {"client_id": 1, "driver_id": 1, "liters": 3000, "day": iso(0), **k}, logist)[1]["id"]
    late, later = order(), order(liters=500)
    count = lambda: call(public, "/api/logist/me", token=logist)[1]["notices"]  # noqa: E731
    before = count()
    ctx.db.x("UPDATE orders SET day=? WHERE id IN (?,?)", (iso(-1), late, later))
    ctx.db.x("UPDATE orders SET amo_lead_id=77 WHERE id=?", (later,))
    n = call(public, "/api/logist/notices", token=logist)[1]
    assert [o["id"] for o in n["overdue_orders"]] == [late, later] and count() == before + 2
    assert any("Не закрыт заказ" in a["text"] for a in call(public, "/api/logist/today", token=logist)[1]["attention"])
    assert call(public, f"/api/logist/orders/{later}/today", "POST", token=logist)[0] == 400       # дата живёт в amoCRM
    assert call(public, f"/api/logist/orders/{late}/today", "POST", token=logist)[0] == 200
    assert ctx.db.q("SELECT day FROM orders WHERE id=?", (late,))[0]["day"] == iso(0)
    assert call(public, f"/api/logist/orders/{later}/cancel", "POST", token=logist)[0] == 200 and count() == before
    # завтра: 30 000 л, на базе 20 000 л
    order(day=iso(1), liters=30000)
    t = lambda: call(public, "/api/logist/today", token=logist)[1]["tomorrow"]  # noqa: E731
    assert (t()["need_l"], t()["have_l"]) == (30000, None)                                         # замеров нет — не угадываем
    base = call(public, "/api/logist/bases", token=logist)[1]["all"][0]
    call(public, "/api/logist/bases/moves", "POST", {"kind": "count", "base_id": base["id"], "amount": 20000, "unit": "l"}, logist)
    assert t()["short_l"] == 10000 and len(t()["unknown"]) == 1
    order(day=iso(1), liters=500)
    assert t()["need_l"] == 30500 and t()["count"] == 2


def test_reminders_docs_low_base_and_open_day(env):
    ctx, local, public, logist = env
    db = ctx.db
    noon = datetime.combine(date.today(), datetime.min.time()).replace(hour=12)
    assert ctx.check_reminders(noon) == []
    # документы: механик и логист; за 30 и за 7 дней, и когда срок прошёл
    save = lambda until, tok=logist, **k: call(public, "/api/logist/docs", "POST", {"plate": T1, "kind": "tank", "until": until, **k}, tok)  # noqa: E731
    assert save("завтра")[0] == 400 and save(iso(5), kind="passport")[0] == 400 and save(iso(5), driver_token(public))[0] in (401, 403)
    assert save(iso(25))[0] == 200
    assert [w for r, w in ctx.check_reminders(noon) if r == "mechanic"] and ctx.check_reminders(noon) == []
    assert len(ctx.check_reminders(noon + timedelta(days=20))) == 1 and len(ctx.check_reminders(noon + timedelta(days=26))) == 1
    assert any("Поверка цистерны" in a["text"] and a["tab"] == "docs" for a in call(public, "/api/logist/today", token=logist)[1]["attention"])
    save(iso(400))
    assert not call(public, "/api/logist/docs", token=logist)[1]["soon"]
    save("")
    assert call(public, "/api/logist/docs", token=logist)[1]["vehicles"][0]["docs"] == {}
    # мало газа на базе: своему кладовщику один раз на случай
    a, b = call(public, "/api/logist/bases", token=logist)[1]["all"][:2]
    for i, base in enumerate((a, b)):
        call(public, "/api/logist/logists", "POST", {"login": f"sklad{i}", "name": "К", "password": "parol-sklada", "role": "storekeeper",
                                                     "bases": [base["id"]]}, ctx.admin)
        tok = call(public, "/api/app/login", "POST", {"login": f"sklad{i}", "password": "parol-sklada"})[1]["token"]
        call(public, "/api/logist/push-token", "POST", {"token": f"phone{i}"}, tok)
    count = lambda t: call(public, "/api/logist/bases/moves", "POST", {"kind": "count", "base_id": a["id"], "amount": t, "unit": "t"}, logist)  # noqa: E731
    count(12)
    assert ctx.check_reminders(noon) == []
    assert call(public, "/api/logist/bases", "POST", {"id": a["id"], "name": a["name"], "low_t": "15"}, logist)[0] == 200
    assert [r for r, _ in ctx.check_reminders(noon)] == ["storekeeper"] and ctx.check_reminders(noon) == []
    import time
    time.sleep(0.5)
    assert [s[0] for s in ctx.pusher.sent if s[1] == "Мало газа на базе"] == [("phone0",)]
    db.x("UPDATE base_moves SET ts='2026-01-01T00:00:00'")
    count(20)
    assert ctx.check_reminders(noon) == []
    db.x("UPDATE base_moves SET ts='2026-01-01T00:00:00'")
    count(9)
    assert len(ctx.check_reminders(noon)) == 1                                   # газ привезли и он снова кончился
    # вечером: водитель работал и не закрыл день
    drv = driver_token(public)
    call(public, "/api/logist/drivers/1/vehicle", "POST", {"plate": P, "trailer": T1}, logist)
    evening = noon.replace(hour=20)
    assert ctx.check_reminders(evening) == []                                    # сегодня не ездил
    unload(public, drv, "z1", 100, datetime.now())
    assert ctx.check_reminders(noon) == [] and [r for r, _ in ctx.check_reminders(evening)] == ["driver"]
    assert ctx.check_reminders(evening) == []


def test_care_in_browser(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    drv, now = driver_token(public), datetime.now()
    weigh(ctx, public, drv, "arrival", 14000, now - timedelta(minutes=50))
    unload(public, drv, "b1", 4000, now)
    call(public, "/api/logist/orders", "POST", {"client_id": 1, "driver_id": 1, "liters": 3000, "day": iso(0)}, logist)
    ctx.db.x("UPDATE orders SET day=?", (iso(-1),))
    call(public, "/api/logist/orders", "POST", {"client_id": 1, "driver_id": 1, "liters": 9000, "day": iso(1)}, logist)
    base = call(public, "/api/logist/bases", token=logist)[1]["all"][0]
    call(public, "/api/logist/bases/moves", "POST", {"kind": "count", "base_id": base["id"], "amount": 5000, "unit": "l"}, logist)
    call(public, "/api/logist/logists", "POST", {"login": "meh", "name": "Механик", "password": "parol-mehanika", "role": "mechanic"}, ctx.admin)
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch()

        def login(user, password, **k):
            page = browser.new_context(viewport={"width": 1366, "height": 900}, accept_downloads=True).new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(public + "/logist")
            page.fill("#l-login", user)
            page.fill("#l-pass", password)
            page.click("#l-enter")
            return page
        d = login("olga", "parol-logista")
        expect(d.locator("#tomorrow-gas")).to_contain_text("не хватает 4\xa0000 л")
        expect(d.locator("#today-attention")).to_contain_text("Газа меньше нуля")
        d.screenshot(path=SHOTS / "care-today.png", full_page=True)
        d.locator("#today-attention button", has_text="Не закрыт заказ").click()
        d.click("#overdue-orders button.primary")
        expect(d.locator("#overdue-orders")).to_have_count(0)
        # меню: группа сворачивается и запоминается
        d.click("nav button.group:has-text('Газ')")
        expect(d.locator("nav [data-tab=weighings]")).to_be_hidden()
        d.reload()
        expect(d.locator("nav [data-tab=report]")).to_be_visible()
        expect(d.locator("nav [data-tab=weighings]")).to_be_hidden()
        d.click("nav button.group:has-text('Газ')")
        # взвешивание: подозрительное → исправили прицеп
        d.click("nav [data-tab=weighings]")
        expect(d.locator("#weighings .w-warn")).to_contain_text("Газа меньше нуля")
        d.screenshot(path=SHOTS / "care-weighings.png", full_page=True)
        d.locator("#weighings button", has_text="Исправить").click()
        d.select_option("dialog select[name=trailer]", T2)
        d.select_option("dialog select[name=driver_id]", label="Петров Пётр")
        d.click("dialog button[type=submit]")
        expect(d.locator("#weighings")).to_contain_text(T2)
        expect(d.locator("#weighings")).to_contain_text("Петров Пётр")
        for tab in ("report", "legs"):                       # таблицы помещаются без прокрутки вбок
            d.click(f"nav [data-tab={tab}]")
            d.wait_for_timeout(400)
            d.screenshot(path=SHOTS / f"care-{tab}.png", full_page=True)
        d.click("nav [data-tab=report]")
        expect(d.locator("#unloads")).to_be_visible()
        assert d.evaluate("(() => { const b = document.querySelector('#unloads').parentNode; return b.scrollWidth - b.clientWidth; })()") <= 1
        d.click("nav [data-tab=audit]")
        expect(d.locator("#audit")).to_contain_text(f"прицеп {T2}")
        d.screenshot(path=SHOTS / "care-audit.png", full_page=True)
        d.click("nav [data-tab=docs]")
        d.click(f"#docs tr[data-plate='{T1}'] [data-doc=tank]")
        d.fill("dialog input[name=until]", iso(12))
        d.click("dialog button[type=submit]")
        expect(d.locator(f"#docs tr[data-plate='{T1}']")).to_contain_text("осталось 12 дн")
        d.screenshot(path=SHOTS / "care-docs.png", full_page=True)
        d.click("nav [data-tab=bases]")
        d.click("#base-setup")
        d.fill(f"dialog input[name=low_{base['id']}]", "7,5")
        d.click("dialog button[type=submit]")
        expect(d.locator("dialog[open]")).to_have_count(0)
        assert ctx.db.q("SELECT low_t FROM bases WHERE id=?", (base["id"],))[0]["low_t"] == 7.5
        # администратор: копия базы
        from test_v2 import admin_password
        a = login("admin", admin_password(ctx))
        a.click("nav [data-tab=backups]")
        a.click("#backup-now")
        with a.expect_download() as got:
            a.click("#backups .b-get")
        assert got.value.suggested_filename == f"avtoves-{iso(0)}.db.gz"
        expect(a.locator("#backup-warn")).to_contain_text("Последний раз")
        a.screenshot(path=SHOTS / "care-backups.png", full_page=True)
        # приложение механика: срок документа
        m = browser.new_context(viewport={"width": 390, "height": 844}, locale="ru-RU").new_page()
        m.on("pageerror", lambda e: errors.append(str(e)))
        m.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        m.goto(APP_HTML.as_uri())
        m.fill("#server", public)
        m.fill("#login", "meh")
        m.fill("#password", "parol-mehanika")
        m.click("#enter")
        expect(m.locator("article[data-paper]")).to_contain_text("осталось 12 дн")
        m.screenshot(path=SHOTS / "care-app-cars.png", full_page=True)
        m.click(f"button.car-row[data-plate='{P}']")
        m.click("button[data-paper=osago]")
        m.fill("#paper-until", iso(100))
        m.click("#sheet-yes")
        expect(m.locator("button[data-paper=osago]")).to_contain_text(iso(100)[:4])
        m.screenshot(path=SHOTS / "care-app-docs.png", full_page=True)
        browser.close()
    assert errors == []


def test_scale_gas_disappears_after_day_close(env):
    """Газовозы: «по весам» видно, пока смена идёт; после «Закрыть день» или на следующий день — нет."""
    ctx, local, public, logist = env
    drv, now = driver_token(public), datetime.now()
    call(public, "/api/logist/drivers/1/vehicle", "POST", {"plate": P, "trailer": T1}, logist)
    ctx.db.x("UPDATE drivers SET as_at=?", ((now - timedelta(minutes=5)).isoformat(timespec="milliseconds"),))
    at = now - timedelta(minutes=2)
    weigh(ctx, public, drv, "arrival", 15000, at - timedelta(minutes=1))
    weigh(ctx, public, drv, "departure", 25800, at)
    card = lambda: next(t for t in call(public, "/api/logist/fleet-gas", token=logist)[1]["trucks"] if t["plate"] == T1)["scale_l"]  # noqa: E731
    assert card() == 20000
    # забыл закрыть: утренний выезд пропадает на следующий день, ночной рейс — нет
    day = datetime.combine(date.today(), datetime.min.time())
    iso = lambda t: t.isoformat(timespec="seconds")  # noqa: E731
    start = lambda h: ctx.db.x("UPDATE trips SET w1_ts=?, w2_ts=?", (iso(day + timedelta(hours=h - 1)), iso(day + timedelta(hours=h))))  # noqa: E731
    start(8)
    assert ctx.road_now(P, day + timedelta(hours=23)) and not ctx.road_now(P, day + timedelta(hours=25))
    start(22)
    assert ctx.road_now(P, day + timedelta(hours=30)) and not ctx.road_now(P, day + timedelta(hours=35))
    ctx.db.x("UPDATE trips SET w1_ts=?, w2_ts=?", (iso(at - timedelta(minutes=1)), iso(at)))
    assert card() == 20000
    assert call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "c1", "type": "day_close", "at": datetime.now().astimezone().isoformat()}]}, drv)[1]["results"][0]["ok"]
    assert card() is None
    # сверка с весами и взвешивания остаются
    assert call(public, "/api/logist/legs", token=logist)[1][0]["left_l"] == 20000
