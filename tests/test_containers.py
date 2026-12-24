"""Танк-контейнеры: кто привёз, кто увёз, газ в остатке базы, весы. Данные вымышлены."""
from datetime import datetime, timedelta

from test_gas import DAY, P, at, desk, iso, long_trips, move, now_t, scale_base  # noqa: F401
from test_v2 import APP_HTML, PASSWORD, SHOTS, call, driver_token, env, weigh  # noqa: F401

from app import containers

N1, N2 = "TCNU1234565", "HOYU7654321"


def ids(ctx):
    return {r["login"]: r["id"] for r in ctx.db.q("SELECT id, login FROM drivers")}


def send(public, tok, oid, **op):
    return call(public, "/api/app/sync", "POST", {"ops": [{"op_id": oid, "id": oid, "type": "container", **op}]}, tok)[1]["results"][0]


def test_number_check():
    assert containers.norm(" тсnu 123456-5") == "TCNU1234565"           # русские Т и С
    assert containers.iso_ok("CSQU3054383") and not containers.iso_ok("CSQU3054384") and containers.iso_ok("БАК12")


def test_brought_and_taken(env):
    ctx, local, public, logist = env
    drv, did = driver_token(public), ids(ctx)
    mot, onu = scale_base(ctx)
    move(ctx, onu, "count", 10, at(1))
    t = lambda h: at(h).astimezone().isoformat()      # noqa: E731
    op = {"number": N1, "kind": "in", "base_id": onu, "driver_id": did["ivanov"], "plate": P, "tonnes": 18.5, "at": t(8)}
    assert send(public, drv, "k1", **op)["ok"] and send(public, drv, "k1", **op)["ok"]            # повтор не задваивает
    assert now_t(public, logist, onu) == 28.5
    # второй водитель записал то же самое — не дважды
    other = driver_token(public, "petrov")
    res = send(public, other, "k2", **{**op, "at": t(9)})
    assert not res["ok"] and "Уже записано" in res["error"] and "Иванов" in res["error"]
    # увёз другой водитель, а записал Иванов: в контейнере осталось 0,5 т
    assert send(public, drv, "k3", number=N1, kind="out", base_id=onu, driver_id=did["petrov"], tonnes=0.5, at=t(15))["ok"]
    assert now_t(public, logist, onu) == 28
    me = call(public, "/api/app/me", token=drv)[1]
    assert [(m["kind"], m["driver"]) for m in me["container_moves"]] == [("out", "Петров Пётр"), ("in", "Иванов Сергей")]
    assert me["containers"][0]["last"]["kind"] == "out"
    # пустой на другую базу: остаток не меняется
    assert send(public, other, "k4", number=N1, kind="in", base_id=mot, driver_id=did["petrov"], tonnes=0, at=t(18))["ok"]
    assert now_t(public, logist, mot) == 50
    for bad, why in (({"kind": "x"}, "привёз или увёз"), ({"base_id": 99}, "базу"), ({"driver_id": 99}, "кто привёз"),
                     ({"number": "АБ"}, "Номер"), ({"tonnes": 90}, "от 0 до 40")):
        assert why in send(public, drv, "bad" + why, **{**op, "number": N2, **bad})["error"]
    # логист правит газ, запись базы меняется вместе; напрямую её удалить нельзя
    r = call(public, "/api/logist/containers", token=logist)[1]
    first = next(m for m in r["moves"] if m["op_id"] == "k1")
    assert call(public, f"/api/logist/container-moves/{first['id']}", "PATCH", {"driver_id": did["ivanov"], "tonnes": "17,5"}, logist)[0] == 200
    assert now_t(public, logist, onu) == 27
    bid = ctx.db.q("SELECT id FROM base_moves WHERE op_id=?", (f"cont:{first['id']}",))[0]["id"]
    assert call(public, f"/api/logist/bases/moves/{bid}", "DELETE", token=logist)[0] == 400
    assert call(public, f"/api/logist/container-moves/{first['id']}", "DELETE", token=logist)[0] == 200
    assert now_t(public, logist, onu) == 9.5
    rep = call(public, "/api/logist/gas-balance?month=" + DAY.strftime("%Y-%m"), token=logist)[1]
    assert {b["id"]: b["end_t"] for b in rep["bases"]}[onu] == 9.5
    assert call(public, "/api/logist/day-report?day=" + DAY.strftime("%Y-%m-%d"), token=logist)[0] == 200
    # водитель удаляет свою сегодняшнюю запись
    call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "d", "id": "k3", "type": "container_delete"}]}, drv)
    assert now_t(public, logist, onu) == 10
    # смотреть может кабинет остатков, менять — только логист
    assert call(public, "/api/logist/containers", "POST", {"number": N2}, drv)[0] in (401, 403)


def test_weights_with_container(env):
    """База с весами: контейнер не принимается за газ в машине, а его газ считается по весам."""
    ctx, local, public, logist = env
    drv, did = driver_token(public), ids(ctx)
    mot, _ = scale_base(ctx, hour=-20)
    now = datetime.now()
    ctx.db.save_vehicle({"plate": "ЕЕ111177", "kind": "trailer", "tare": 6000})                    # площадка под контейнер
    assert call(public, "/api/logist/containers", "POST", {"number": N1, "tare": "4000", "tank_l": "24000"}, logist)[0] == 200
    weigh(ctx, public, drv, "arrival", 8000 + 6000 + 4000 + 11000, now - timedelta(minutes=50), trailer="ЕЕ111177")
    weigh(ctx, public, drv, "departure", 14000, now - timedelta(minutes=20), trailer="ЕЕ111177")
    ago = lambda m: (now - timedelta(minutes=m)).astimezone().isoformat()      # noqa: E731
    assert send(public, drv, "w1", number=N1, kind="in", base_id=mot, driver_id=did["ivanov"], plate=P, tonnes=None, at=ago(40))["ok"]
    r = call(public, "/api/logist/containers", token=logist)[1]
    assert (r["moves"][0]["t"], r["moves"][0]["src"]) == (11, "scale")
    assert now_t(public, logist, mot) == 61                             # 50 + 11, и ничего лишнего по весам
    assert ctx.db.q("SELECT gas_in, gas_out FROM trips") == [{"gas_in": None, "gas_out": None}]
    # запись удалили — рейс снова считается как обычный
    call(public, f"/api/logist/container-moves/{r['moves'][0]['id']}", "DELETE", token=logist)
    assert ctx.db.q("SELECT gas_in, gas_out FROM trips") == [{"gas_in": 15000, "gas_out": 0}]


def test_container_screens(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    did = ids(ctx)
    mot, onu = scale_base(ctx)
    call(public, "/api/logist/containers", "POST", {"number": N1, "tare": "4000"}, logist)
    call(public, f"/api/logist/drivers/{did['ivanov']}/vehicle", "POST", {"plate": P, "trailer": ""}, logist)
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
        # тягач без прицепа-цистерны: везёт контейнер и может взвешиваться
        page.click("#open-boxes")
        page.click("#box-in")
        page.select_option("#box-base", str(onu))
        page.select_option("#box-number", N1)
        for k in "12,5":
            page.click(f".numpad .keys button:text-is('{k}')")
        page.screenshot(path=SHOTS / "cont-app-form.png", full_page=True)
        page.click("#save-box")
        expect(page.locator(f"[data-box='{N1}']")).to_contain_text("привёз Иванов Сергей")
        # новый номер с опечаткой, увёз другой водитель
        page.click("#box-out")
        page.select_option("#box-number", "+")
        page.fill("#box-new", "tcnu 123456 7")
        expect(page.locator("#box-hint")).to_contain_text("опечатку")
        page.select_option("#box-base", str(onu))
        page.select_option("#box-number", N1)
        page.select_option("#box-driver", str(did["petrov"]))
        page.click("#box-empty")
        page.click("#save-box")
        expect(page.locator(f"[data-box='{N1}']")).to_contain_text("увёз Петров Пётр")
        page.wait_for_function("!document.querySelector('.box-move.pending')")
        page.screenshot(path=SHOTS / "cont-app.png", full_page=True)
        page.locator(".box-move").first.get_by_text("Удалить").click()
        page.locator(".dialog button:has-text('Удалить')").click()
        expect(page.locator(f"[data-box='{N1}']")).to_contain_text("привёз Иванов Сергей")
        page.click(".top button")
        page.evaluate("screen = 'vehicle'; render()")
        page.click("#with-box")
        page.click("#vehicle-done")
        page.click("#go-weigh")
        expect(page.locator("#arrival")).to_be_visible()
        for _ in range(50):
            if len(ctx.db.q("SELECT 1 FROM container_moves WHERE deleted IS NOT NULL")) == 1:
                break
            page.wait_for_timeout(100)
        assert now_t(public, logist, onu) == 12.5
        # кабинет
        web = desk(browser, public)
        web.on("pageerror", lambda e: errors.append(str(e)))
        web.click("nav button:has-text('Контейнеры')")
        expect(web.locator(f"[data-cont='{N1}']")).to_contain_text("База Онуфриево")
        web.click("#cont-move")
        web.select_option("dialog [name=container_id]", label=N1)
        web.select_option("dialog [name=kind]", "out")
        web.select_option("dialog [name=base_id]", str(onu))
        web.select_option("dialog [name=driver_id]", str(did["petrov"]))
        web.click("dialog button[type=submit]")
        expect(web.locator("#cont-moves tbody tr")).to_have_count(2)
        expect(web.locator(f"[data-cont='{N1}']")).to_contain_text("В пути")            # та же минута, но позже
        expect(web.locator("#cont-blank")).to_contain_text("1")
        web.screenshot(path=SHOTS / "cont-web.png", full_page=True)
        assert web.evaluate("[...document.querySelectorAll('.scroll')].filter((x) => x.scrollWidth > x.clientWidth + 1).length") == 0
        browser.close()
    assert errors == []
