"""Кладовщик, механик, тонны и килограммы, отчёты за день и месяц, загрузка на базе водителем, топливо с чеком.
Сервер, база и интерфейсы — настоящие; Ставтрэк и Firebase заменены имитациями."""
import base64
import io
from datetime import datetime, timedelta

from test_v2 import APP_HTML, PASSWORD, SHOTS, call, driver_token, env, weigh  # noqa: F401

JPG = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"photo" * 40).decode()


def jpeg_file(page, tmp_path, text, name):
    shot = page.evaluate("""(t) => { const c = document.createElement('canvas'); c.width = 320; c.height = 200;
        const g = c.getContext('2d'); g.fillStyle = '#eee'; g.fillRect(0, 0, 320, 200); g.fillStyle = '#000'; g.font = '30px sans-serif';
        g.fillText(t, 40, 110); return c.toDataURL('image/jpeg', 0.9); }""", text)
    f = tmp_path / name
    f.write_bytes(base64.b64decode(shot.split(",", 1)[1]))
    return str(f)


def bases_by_name(public, token):
    return {b["name"]: b for b in call(public, "/api/logist/bases", token=token)[1]["now"]["bases"]}


def test_storekeeper_receipts_in_tonnes_and_month_report(env, tmp_path):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    ids = {b["name"]: b["id"] for b in call(public, "/api/logist/bases", token=logist)[1]["all"]}
    assert call(public, "/api/logist/logists", "POST", {"login": "sklad", "name": "Кладовщик Мотяково",
                                                         "password": "parol-sklada", "role": "storekeeper"}, ctx.admin)[1]["error"] \
        .startswith("Отметьте базы")
    assert call(public, "/api/logist/logists", "POST", {"login": "sklad", "name": "Кладовщик Мотяково", "password": "parol-sklada",
                                                         "role": "storekeeper", "bases": [ids["Мотяково"]]}, ctx.admin)[0] == 200
    tok = call(public, "/api/logist/login", "POST", {"login": "sklad", "password": "parol-sklada"})[1]["token"]
    me = call(public, "/api/logist/me", token=tok)[1]
    assert me["role"] == "storekeeper" and me["bases"] == [ids["Мотяково"]]
    # видит только свою базу; заказы, водители и прочее — нет
    r = call(public, "/api/logist/bases", token=tok)[1]
    assert [b["name"] for b in r["now"]["bases"]] == ["Мотяково"] and [b["name"] for b in r["all"]] == ["Мотяково"]
    assert call(public, "/api/logist/orders", token=tok)[0] == 403
    assert call(public, "/api/logist/fleet-gas", token=tok)[0] == 403
    # остаток по замеру вносит логист; кладовщик — только приход на свою базу, в тоннах, с фото накладной
    month = datetime.now().strftime("%Y-%m")
    start = datetime.now().replace(day=1, hour=0, minute=5).strftime("%Y-%m-%dT%H:%M")
    assert call(public, "/api/logist/bases/moves", "POST", {"kind": "count", "base_id": ids["Мотяково"], "amount": "10",
                                                             "unit": "t", "ts": start}, logist)[0] == 200
    assert call(public, "/api/logist/bases/moves", "POST", {"kind": "count", "base_id": ids["Мотяково"], "amount": "1",
                                                             "unit": "t"}, tok)[0] == 403
    assert call(public, "/api/logist/bases/moves", "POST", {"kind": "receipt", "base_id": ids["Онуфриево"], "amount": "1",
                                                             "unit": "t"}, tok)[0] == 403
    code, res = call(public, "/api/logist/bases/moves", "POST", {"kind": "receipt", "base_id": ids["Мотяково"], "amount": "21,6",
                                                                  "unit": "t", "doc": "ТН-77", "photo": JPG}, tok)
    assert code == 200 and res["liters"] == 40000.0                      # 21,6 т при 0,54 кг/л
    mot = bases_by_name(public, tok)["Мотяково"]
    assert mot["t"] == 31.6 and mot["received_t"] == 21.6
    mv = [m for m in call(public, "/api/logist/bases", token=tok)[1]["moves"] if m["kind"] == "receipt"][0]
    assert mv["t"] == 21.6 and mv["photo"] and mv["mine"] and mv["created_by"] == "sklad"
    assert call(public, f"/api/logist/base-doc/{mv['id']}?t={tok}", raw=True)[0] == 200
    # отгрузка вручную в газовоз — тоже в тоннах
    assert call(public, "/api/logist/bases/moves", "POST", {"kind": "loading", "base_id": ids["Мотяково"], "amount": "5,4",
                                                             "unit": "t", "plate": "Т100АА26"}, logist)[0] == 200
    rep = call(public, f"/api/logist/bases/month-report?month={month}", token=tok)[1]
    assert [b["name"] for b in rep["bases"]] == ["Мотяково"]
    b = rep["bases"][0]
    assert (b["received_t"], b["loaded_t"], b["end_t"]) == (21.6, 5.4, 26.2) and b["receipts"] == 1
    code, raw = call(public, f"/api/logist/bases/month-report.xlsx?month={month}", token=tok, raw=True)
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(raw)).active
    assert ws["A3"].value == "Мотяково" and ws["G3"].value == 26.2
    full = call(public, f"/api/logist/bases/month-report?month={month}", token=logist)[1]
    assert {x["name"] for x in full["bases"]} == {"Мотяково", "Онуфриево"}

    # логист добавил свою базу вручную — у неё тоже считается остаток
    nb = call(public, "/api/logist/bases", "POST", {"name": "Дмитров"}, logist)[1]["id"]
    call(public, "/api/logist/bases/moves", "POST", {"kind": "receipt", "base_id": nb, "amount": "2,7", "unit": "t"}, logist)
    assert bases_by_name(public, logist)["Дмитров"]["liters"] == 5000

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        # ---- приложение: кладовщик входит тем же приложением
        phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU")
        page = phone.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "sklad")
        page.fill("#password", "parol-sklada")
        page.click("#enter")
        expect(page.locator("section.tank[data-base]")).to_have_count(1)
        expect(page.locator("section.tank").first).to_contain_text("26,2")
        expect(page.locator("article[data-move]")).to_contain_text("ТН-77")
        page.screenshot(path=SHOTS / "app-store-main.png")
        page.click("#new-receipt")
        page.fill("#receipt-tonnes", "5,4")
        page.locator("#receipt-tonnes").dispatch_event("input")
        expect(page.locator("#receipt-liters")).to_contain_text("10\xa0000 л")
        page.fill("#receipt-doc", "ТН-78")
        page.click("#save-receipt")
        expect(page.locator("#receipt-error")).to_contain_text("накладную")
        page.set_input_files("#receipt-photo-file", jpeg_file(page, tmp_path, "ТН-78", "tn78.jpg"))
        page.screenshot(path=SHOTS / "app-store-receipt.png", full_page=True)
        page.click("#save-receipt")
        expect(page.locator(".toast")).to_contain_text("Приход записан: 5,4 т")
        expect(page.locator("section.tank").first).to_contain_text("31,6")
        page.click("#tab-st-month")
        expect(page.locator(".card-m[data-base]")).to_contain_text("Остаток на конец месяца")
        expect(page.locator(".card-m .mrow.b")).to_contain_text("31,6 т")
        page.screenshot(path=SHOTS / "app-store-month.png")
        phone.close()
        # ---- кабинет кладовщика: только приход и отчёт
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "sklad")
        desk.fill("#l-pass", "parol-sklada")
        desk.click("#l-enter")
        expect(desk.locator("nav button[data-tab]")).to_have_count(3)
        expect(desk.locator("#base-count")).to_have_count(0)
        expect(desk.locator("#base-now .tank-card")).to_have_count(1)
        expect(desk.locator("#base-moves")).to_contain_text("+21,6 т")
        expect(desk.locator("#base-moves")).to_contain_text("−5,4 т")
        desk.screenshot(path=SHOTS / "store-cabinet.png", full_page=True)
        desk.click("nav [data-tab=monthrep]")
        expect(desk.locator("#monthrep")).to_contain_text("31,6 т")
        desk.click("#logout")
        # ---- логист: отчёт по базам за месяц в тоннах, все базы
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        desk.click("nav [data-tab=monthrep]")
        expect(desk.locator("#monthrep tbody tr[data-base]")).to_have_count(3)
        desk.screenshot(path=SHOTS / "month-report.png", full_page=True)
        desk.click("nav [data-tab=bases]")
        expect(desk.locator("#base-add")).to_be_visible()
        expect(desk.locator("[data-base] .amt-t").first).to_contain_text("т")
        browser.close()
    assert errors == []


def test_driver_base_load_fuel_and_day_report(env, tmp_path):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    ids = {b["name"]: b["id"] for b in call(public, "/api/logist/bases", token=logist)[1]["all"]}
    call(public, "/api/logist/bases", "POST", {"id": ids["Онуфриево"], "name": "Онуфриево", "scale": True}, logist)
    call(public, "/api/logist/bases/moves", "POST", {"kind": "count", "base_id": ids["Мотяково"], "amount": "20", "unit": "t",
                                                      "ts": (datetime.now() - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M")}, logist)
    token = driver_token(public)
    now = datetime.now().astimezone()
    sync = lambda op: call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "x" + op["id"], **op}]}, token)[1]["results"][0]  # noqa: E731
    # загрузка на базе с весами — нельзя: там считается по взвешиванию
    bad = sync({"type": "base_load", "id": "bl0", "plate": "Т100АА26", "base_id": ids["Онуфриево"], "tonnes": "1", "at": now.isoformat()})
    assert not bad["ok"] and "весы АвтоВес" in bad["error"]
    assert sync({"type": "base_load", "id": "bl1", "plate": "Т100АА26", "trailer": "АВ123477", "base_id": ids["Мотяково"],
                 "tonnes": "5,4", "at": (now - timedelta(minutes=2)).isoformat()})["ok"]
    assert sync({"type": "base_load", "id": "bl1", "plate": "Т100АА26", "base_id": ids["Мотяково"], "tonnes": "5,4",
                 "at": now.isoformat()})["ok"]                          # повторная отправка не задваивает
    assert bases_by_name(public, logist)["Мотяково"]["t"] == 14.6
    assert call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "u1", "type": "unload", "id": "u1", "plate": "Т100АА26",
                                                           "trailer": "АВ123477", "liters": 4000, "client_id": 1,
                                                           "at": (now - timedelta(minutes=1)).isoformat()}]}, token)[1]["results"][0]["ok"]
    # дозаправка в пути — в тоннах; топливо — с чеком
    assert sync({"type": "refuel", "id": "r1", "plate": "Т100АА26", "tonnes": "1,08", "at": now.isoformat()})["ok"]
    assert ctx.db.q("SELECT liters, tonnes FROM refuels WHERE id='r1'")[0] == {"liters": 2000.0, "tonnes": 1.08}
    assert "чек" in sync({"type": "fuel", "id": "f0", "plate": "Т100АА26", "liters": 80, "at": now.isoformat()})["error"]
    assert sync({"type": "fuel", "id": "f1", "plate": "Т100АА26", "liters": 120.5, "photo": JPG,
                 "at": now.isoformat()})["ok"]
    # отчёт за день: литры и тонны, базы, журнал движения газа
    day = now.strftime("%Y-%m-%d")
    r = call(public, f"/api/logist/day-report?day={day}", token=logist)[1]
    assert (r["total_l"], r["total_t"], r["total_kg"]) == (4000, 2.16, 2160)
    assert r["drivers"][0]["driver"] == "Иванов Сергей" and r["drivers"][0]["t"] == 2.16
    mot = [b for b in r["bases"] if b["name"] == "Мотяково"][0]
    assert mot["loaded_kg"] == 5400 and mot["end_t"] == 14.6
    assert r["refuel_t"] == 1.08 and r["fuel"][0]["liters"] == 120.5
    kinds = [e["kind"] for e in r["journal"]]
    assert kinds.index("loading") < kinds.index("unload")
    un = [e for e in r["journal"] if e["kind"] == "unload"][0]
    assert un["base"] == "Мотяково" and un["who"] == "Иванов Сергей" and un["what"].startswith("АГЗС Север")
    ld = [e for e in r["journal"] if e["kind"] == "loading"][0]
    assert ld["who"] == "водитель Иванов Сергей" and ld["kg"] == 5400 and "АВ123477" in ld["comment"]
    code, raw = call(public, f"/api/logist/day-report.xlsx?day={day}", token=logist, raw=True)
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(raw))
    assert wb["Отчёт за день"]["B2"].value == 4000 and wb["Движение газа"].max_row == len(r["journal"]) + 1

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU")
        page = phone.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        page.click("#change-vehicle")
        page.click("button.pick:has-text('Т100АА26')")
        page.click("button.pick:has-text('АВ123477')")
        if page.locator("#vehicle-done").count():
            page.click("#vehicle-done")
        page.click("#new-refuel")
        expect(page.locator("#pick-base")).to_be_visible()
        page.screenshot(path=SHOTS / "app-fill-choice.png")
        page.click("#pick-base")
        expect(page.locator("#load-base option")).to_have_count(1)            # база с весами в списке не нужна
        page.fill("#load-tonnes", "2,7")
        page.screenshot(path=SHOTS / "app-base-load.png", full_page=True)
        page.click("#save-baseload")
        expect(page.locator(".toast")).to_contain_text("Загрузка записана: 2,7 т")
        page.click("#new-refuel")
        page.click("#pick-fuel")
        page.fill("#fuel-liters", "60")
        page.click("#save-fuel")
        expect(page.locator("#fuel-error")).to_contain_text("чек")
        page.set_input_files("#fuel-photo-file", jpeg_file(page, tmp_path, "ЧЕК 4200", "chek.jpg"))
        page.screenshot(path=SHOTS / "app-fuel.png", full_page=True)
        page.click("#save-fuel")
        expect(page.locator(".toast")).to_contain_text("Заправка топливом записана")
        page.click("#tab-day")
        expect(page.locator("#baseload-total")).to_have_text("8,1")
        expect(page.locator("#fuel-total")).to_have_text("180,5")
        expect(page.locator("#refuel-total")).to_have_text("1,08")
        page.screenshot(path=SHOTS / "app-day-fuel.png", full_page=True)
        phone.close()
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        desk.click("nav [data-tab=dayrep]")
        expect(desk.locator("#dayrep-total")).to_contain_text("4\xa0000 л")
        expect(desk.locator("#dayrep-total")).to_contain_text("2,16 т")
        expect(desk.locator("#gas-journal tr.j-loading")).to_have_count(2)
        expect(desk.locator("#gas-journal tr.j-unload")).to_contain_text("Мотяково")
        desk.screenshot(path=SHOTS / "day-report.png", full_page=True)
        desk.click("nav [data-tab=fuel]")
        expect(desk.locator("#fuel-cars")).to_contain_text("180,5")
        link = desk.locator("#fuel-rows a").first.get_attribute("href")
        assert desk.request.get(public + link).status == 200
        browser.close()
    assert errors == []


def test_mechanic_mileage_service_and_alerts(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    assert call(public, "/api/logist/logists", "POST", {"login": "meh", "name": "Механик Пётр", "password": "parol-mehanika",
                                                         "role": "mechanic"}, ctx.admin)[0] == 200
    tok = call(public, "/api/logist/login", "POST", {"login": "meh", "password": "parol-mehanika"})[1]["token"]
    assert call(public, "/api/logist/bases", token=tok)[0] == 403
    assert call(public, "/api/logist/orders", token=tok)[0] == 403
    # телефон механика — для уведомлений
    app_tok = call(public, "/api/app/login", "POST", {"login": "meh", "password": "parol-mehanika"})[1]
    assert app_tok["staff"]["role"] == "mechanic"
    assert call(public, "/api/logist/push-token", "POST", {"token": "phone-meh"}, app_tok["token"])[0] == 200
    # пробег из Ставтрэка
    stv = ctx.stavtrack
    km = {"Т100АА26": 120000.0}
    stv.ready = lambda: True
    stv.mileage_km = lambda plate: km.get(plate)
    ctx.check_service()
    car = {v["plate"]: v for v in call(public, "/api/mech/vehicles", token=tok)[1]["vehicles"]}["Т100АА26"]
    assert car["km"] == 120000 and car["km_src"] == "tracker" and car["stage"] == "none"
    # механик сверил с одометром: дальше к трекеру прибавляется поправка
    call(public, "/api/mech/mileage", "POST", {"plate": "Т100АА26", "km": "121 000"}, tok)
    km["Т100АА26"] = 120500.0
    ctx.check_service()
    car = {v["plate"]: v for v in call(public, "/api/mech/vehicles", token=tok)[1]["vehicles"]}["Т100АА26"]
    assert car["km"] == 121500
    # работа ТО каждые 5000 км, последний раз на 116 800 → осталось 300 км → «скоро»
    assert "километров или дней" in call(public, "/api/mech/plans", "POST", {"plate": "Т100АА26", "name": "Масло"}, tok)[1]["error"]
    pid = call(public, "/api/mech/plans", "POST", {"plate": "Т100АА26", "name": "Замена масла и фильтров", "every_km": "5000",
                                                    "last_km": "116800", "parts": "масло 40 л, фильтр масляный"}, tok)[1]["id"]
    call(public, "/api/mech/plans", "POST", {"plate": "Т100АА26", "name": "Тормозные колодки", "every_km": 30000,
                                              "every_days": 365}, tok)
    sent = ctx.check_service()
    assert sent == ["Т100АА26: Замена масла и фильтров — через 300 км. Купить: масло 40 л, фильтр масляный"]
    assert ctx.pusher.sent[-1] == (("phone-meh",), "Скоро ТО", sent[0])
    assert ctx.check_service() == []                                   # одно уведомление на работу
    km["Т100АА26"] = 120900.0                                          # пробег прошёл срок → «пора»
    assert ctx.check_service()[0].startswith("Т100АА26: Замена масла и фильтров — просрочено на 100 км")
    r = call(public, "/api/mech/vehicles", token=tok)[1]
    car = {v["plate"]: v for v in r["vehicles"]}["Т100АА26"]
    assert car["stage"] == "due" and car["plans"][0]["id"] == pid and car["plans"][1]["stage"] == "ok"
    assert [(a["plan_id"], a["stage"]) for a in r["alerts"]] == [(pid, "due")]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        # ---- приложение механика
        phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU")
        page = phone.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "meh")
        page.fill("#password", "parol-mehanika")
        page.click("#enter")
        expect(page.locator("article.alert-m").first).to_contain_text("Замена масла")
        expect(page.locator("button.car-row[data-plate='Т100АА26']")).to_contain_text("121\xa0900 км")
        page.screenshot(path=SHOTS / "app-mech-main.png")
        page.click("button.car-row[data-plate='Т100АА26']")
        expect(page.locator(f"article.plan-m[data-plan='{pid}']")).to_contain_text("Купить: масло 40 л")
        page.screenshot(path=SHOTS / "app-mech-car.png", full_page=True)
        page.locator(f"article.plan-m[data-plan='{pid}'] button.main").click()
        expect(page.locator("#prompt-input")).to_have_value("121900")
        page.click("#prompt-yes")
        expect(page.locator(".toast")).to_contain_text("Отмечено")
        expect(page.locator(f"article.plan-m[data-plan='{pid}']")).to_contain_text("через 5\xa0000 км")
        phone.close()
        # ---- кабинет механика
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "meh")
        desk.fill("#l-pass", "parol-mehanika")
        desk.click("#l-enter")
        expect(desk.locator(".car-card[data-plate='Т100АА26']")).to_contain_text("121\xa0900 км")
        expect(desk.locator(".car-card[data-plate='Т100АА26'] ul.plans li")).to_have_count(2)
        desk.locator(".car-card[data-plate='Т100АА26'] .add-plan").click()
        desk.fill("dialog input[name=name]", "Замена ремня ГРМ")
        desk.fill("dialog input[name=every_km]", "60000")
        desk.click("dialog button[type=submit]")
        expect(desk.locator(".car-card[data-plate='Т100АА26'] ul.plans li")).to_have_count(3)
        desk.screenshot(path=SHOTS / "mechanic-cabinet.png", full_page=True)
        browser.close()
    assert errors == []
    log = call(public, "/api/mech/log?plate=" + "%D0%A2100%D0%90%D0%9026", token=tok)[1]
    assert log[0]["name"] == "Замена масла и фильтров" and log[0]["km"] == 121900


def test_driver_issue_to_mechanic_with_check(env, tmp_path):
    """Водитель пишет механику «перегорела лампочка», механик ставит ✅ — водитель видит «Сделано» и получает пуш."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    call(public, "/api/logist/logists", "POST", {"login": "meh", "name": "Механик Пётр", "password": "parol-mehanika",
                                                  "role": "mechanic"}, ctx.admin)
    mtok = call(public, "/api/app/login", "POST", {"login": "meh", "password": "parol-mehanika"})[1]["token"]
    call(public, "/api/logist/push-token", "POST", {"token": "phone-meh"}, mtok)
    dtok = driver_token(public)
    call(public, "/api/app/push-token", "POST", {"token": "phone-ivanov"}, dtok)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU")
        page = phone.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        page.click("#change-vehicle")
        page.click("button.pick:has-text('Т100АА26')")
        page.click("button.pick:has-text('АВ123477')")
        if page.locator("#vehicle-done").count():
            page.click("#vehicle-done")
        page.click("#open-issues")
        page.click("#save-issue")
        expect(page.locator("#issue-error")).to_contain_text("Напишите")
        page.fill("#issue-text", "Перегорела лампочка ближнего света слева")
        page.set_input_files("#issue-photo-file", jpeg_file(page, tmp_path, "ФАРА", "fara.jpg"))
        page.click("#save-issue")
        expect(page.locator(".toast")).to_contain_text("Отправлено механику")
        expect(page.locator("article.issue .st")).to_have_text("Ждёт")
        page.fill("#issue-text", "Заменить щётки стеклоочистителя")
        page.click("#save-issue")
        expect(page.locator("article.issue")).to_have_count(2)
        page.screenshot(path=SHOTS / "app-issue.png", full_page=True)
        sent = [s for s in ctx.pusher.sent if s[0] == ("phone-meh",)]
        assert sent[0][1] == "Водитель: Т100АА26" and "лампочка" in sent[0][2]
        # механик в приложении: заявки сверху, ✅
        mech = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU").new_page()
        mech.on("pageerror", lambda e: errors.append(str(e)))
        mech.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        mech.goto(APP_HTML.as_uri())
        mech.fill("#server", public)
        mech.fill("#login", "meh")
        mech.fill("#password", "parol-mehanika")
        mech.click("#enter")
        expect(mech.locator("article.issue-m")).to_have_count(2)
        expect(mech.locator("button.car-row[data-plate='Т100АА26']")).to_contain_text("заявок: 2")
        mech.screenshot(path=SHOTS / "app-mech-issues.png")
        mech.locator("article.issue-m:has-text('лампочка') button.ok-btn").click()
        mech.fill("#prompt-input", "заменил лампу H7")
        mech.click("#prompt-yes")
        expect(mech.locator(".toast")).to_contain_text("Отмечено")
        expect(mech.locator("article.issue-m")).to_have_count(1)
        assert ctx.pusher.sent[-1][0] == ("phone-ivanov",) and ctx.pusher.sent[-1][1] == "Механик: сделано ✅"
        # кабинет механика: оставшаяся заявка, ✅ мышкой
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "meh")
        desk.fill("#l-pass", "parol-mehanika")
        desk.click("#l-enter")
        expect(desk.locator("#mech-issues .issue-row")).to_have_count(1)
        expect(desk.locator(".car-card[data-plate='Т100АА26'] .issue-row.done")).to_contain_text("заменил лампу H7")
        desk.screenshot(path=SHOTS / "mechanic-issues.png", full_page=True)
        desk.click("#mech-issues .ok-btn")
        desk.click("dialog button[type=submit]")
        expect(desk.locator("#mech-issues")).to_have_count(0)
        # водитель видит ✅
        page.goto(APP_HTML.as_uri())                                   # при запуске приложение забирает новое с сервера
        expect(page.locator("#open-issues")).not_to_contain_text("ждут ремонта")
        page.click("#open-issues")
        expect(page.locator("article.issue.done")).to_have_count(2)
        expect(page.locator("article.issue.done:has-text('лампочка')")).to_contain_text("заменил лампу H7")
        page.screenshot(path=SHOTS / "app-issue-done.png", full_page=True)
        browser.close()
    assert errors == []
    hist = call(public, "/api/mech/issues?plate=%D0%A2100%D0%90%D0%9026", token=mtok)[1]
    assert len(hist) == 2 and all(h["done_at"] for h in hist)


def test_driver_passes_order_to_another_driver(env):
    """Водитель не может выполнить заказ — передаёт его другому водителю с комментарием; логист видит это."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    day = datetime.now().strftime("%Y-%m-%d")
    oid = call(public, "/api/logist/orders", "POST", {"client_id": 1, "liters": 3000, "driver_id": 1, "day": day}, logist)[1]["id"]
    petrov = driver_token(public, "petrov")
    call(public, "/api/app/push-token", "POST", {"token": "phone-petrov"}, petrov)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        page = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU").new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        page.click("article.order button.fail")
        page.click("#pick-pass")
        page.click("#pass-send")
        expect(page.locator(".dialog .error")).to_contain_text("Выберите")
        page.select_option("#pass-driver", label="Петров Пётр")
        page.fill("#pass-comment", "Сломался компрессор, Петрову по пути")
        page.screenshot(path=SHOTS / "app-pass-order.png")
        page.click("#pass-send")
        expect(page.locator(".toast")).to_contain_text("Заказ передан: Петров Пётр")
        expect(page.locator("article.order")).to_have_count(0)
        for _ in range(50):
            row = ctx.db.q("SELECT driver_id FROM orders WHERE id=?", (oid,))[0]
            if row["driver_id"] == 2:
                break
            page.wait_for_timeout(100)
        row = ctx.db.q("SELECT driver_id, pass_from, pass_note FROM orders WHERE id=?", (oid,))[0]
        assert row == {"driver_id": 2, "pass_from": "Иванов Сергей", "pass_note": "Сломался компрессор, Петрову по пути"}
        assert ctx.pusher.sent[-1][0] == ("phone-petrov",) and ctx.pusher.sent[-1][1] == "Заказ от Иванов Сергей"
        # у Петрова заказ с пометкой, кто передал
        me = call(public, "/api/app/me", token=petrov)[1]
        assert [o["pass_from"] for o in me["orders"]] == ["Иванов Сергей"]
        # повторная отправка той же передачи ничего не ломает, чужой заказ передать нельзя
        again = call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "z1", "type": "order_pass", "id": "zz", "order_id": oid,
                                                                "to_driver_id": 1, "at": datetime.now().astimezone().isoformat()}]},
                     driver_token(public))[1]["results"][0]
        assert not again["ok"] and "не ваш" in again["error"]
        # логист: уведомление о передаче
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        desk.click("nav [data-tab=notices]")
        expect(desk.locator("#passed-orders")).to_contain_text("Сломался компрессор")
        expect(desk.locator("#passed-orders")).to_contain_text("Петров Пётр")
        desk.screenshot(path=SHOTS / "notice-passed.png", full_page=True)
        desk.click("#passed-orders button:has-text('Понятно')")
        expect(desk.locator("#passed-orders")).to_have_count(0)
        browser.close()
    assert errors == []


def test_weighing_without_tare_names_vehicle(env):
    ctx, local, public, logist = env
    token = driver_token(public)
    day = datetime.now().strftime("%Y-%m-%d")
    ctx.db.x("UPDATE vehicles SET tare=NULL WHERE plate IN ('Т100АА26', 'АВ123477')")
    weigh(ctx, public, token, "arrival", 18880, datetime.now())
    [w] = call(public, f"/api/logist/weighings?from={day}&to={day}", token=logist)[1]
    assert w["gas"] is None and w["no_tare"] == ["Т100АА26", "АВ123477"]


def test_app_update_prompt(env, tmp_path):
    """Сервер берёт новую сборку из выпуска GitHub, приложение предлагает «Обновить» и отдаёт ссылку телефону."""
    import json as _json
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    upd = ctx.updates
    assert call(public, "/api/app/update")[1] == {"build": 0}
    apk = b"PK\x03\x04" + b"x" * 200_000
    files = {"https://api.github.com/repos/o/r/releases/latest": _json.dumps({"assets": [
                 {"name": "AvtoVes.apk", "browser_download_url": "https://dl/apk"},
                 {"name": "version.json", "browser_download_url": "https://dl/ver"}]}).encode(),
             "https://dl/ver": b'{"build": 120, "version": "2.6"}', "https://dl/apk": apk}
    upd.repo = "o/r"
    upd._get = lambda url, timeout=30: files[url]
    upd.refresh()
    upd.checked = 10 ** 12                                     # фоновая проверка в тесте не нужна
    info = call(public, "/api/app/update")[1]
    assert info == {"build": 120, "version": "2.6", "size": len(apk), "url": "/api/app/update.apk"}
    code, raw = call(public, "/api/app/update.apk", raw=True)
    assert code == 200 and raw == apk
    files["https://dl/ver"] = b'{"build": 119, "version": "2.5"}'   # старее того, что есть, — не трогаем
    assert upd.refresh()["build"] == 120

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        for build, expect_box in ((116, True), (120, False)):
            page = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU").new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {}, fromPlay() { return false; },"
                                 f" appBuild() {{ return {build}; }}, installUpdate(u) {{ window.__upd = u; }} }};")
            page.goto(APP_HTML.as_uri())
            page.fill("#server", public)
            page.fill("#login", "ivanov")
            page.fill("#password", PASSWORD)
            page.click("#enter")
            expect(page.locator("#change-vehicle")).to_be_visible()
            page.reload()
            if expect_box:
                expect(page.locator("#update-box")).to_contain_text("Доступна новая версия АвтоВес 2.6")
                page.screenshot(path=SHOTS / "app-update.png")
                page.click("#update-now")
                assert page.evaluate("window.__upd") == public + "/api/app/update.apk"
                page.evaluate("avtovesUpdateState('install')")
                expect(page.locator("#update-state")).to_contain_text("Установить")
            else:
                page.wait_for_timeout(2500)
                expect(page.locator("#update-box")).to_have_count(0)
            page.context.close()
        browser.close()
    assert errors == []


def test_cistern_sensor_named_fuel_is_not_diesel(tmp_path):
    """В Ставтрэке датчик цистерны назван «топливо»: 4 891 л при 25,36 % СУГ — это газ, а не бак.
    Такое показание не вычитается из веса, а старые взвешивания пересчитываются."""
    from app.db import DB
    from app.stavtrack import Stavtrack
    db = DB(tmp_path / "f.db")
    stv = Stavtrack(db)
    sensors = [{"id": 1, "name": "Уровень топлива", "type": "fuel", "unit": "л"},
               {"id": 2, "name": "Процент СУГ", "type": "fuel", "unit": "%"},
               {"id": 3, "name": "Масса продукта, т", "type": "", "unit": "т"}]
    stv.sensors = lambda dev_id: sensors
    pos = {"sensorsAttributes": {"Уровень топлива": 4891.2, "Процент СУГ": 25.36, "Масса продукта, т": 2.82}}
    part = stv.fuel_parts({"id": 7, "name": "Т427УР790"}, pos)[0]
    assert part["use"] is False and "цистерна" in part["why"] and "25.36 %" in part["why"]
    assert stv.fuel_of({"id": 7, "name": "Т427УР790"}, pos)["liters"] is None
    # настоящий ДУТ бака заведён в Ставтрэке без типа «топливо» — программа находит его сама
    sensors.append({"id": 4, "name": "ДУТ бак тягача", "type": "arbitrary", "unit": "л"})
    sensors.append({"id": 5, "name": "Расход топлива", "type": "arbitrary", "unit": "л/ч"})
    pos["sensorsAttributes"].update({"ДУТ бак тягача": 385.0, "Расход топлива": 31.0})
    assert stv.fuel_of({"id": 7, "name": "Т427УР790"}, pos)["liters"] == 385.0
    sensors[:] = sensors[:3]
    del pos["sensorsAttributes"]["ДУТ бак тягача"]
    # обычный бак 420 л — топливо
    pos["sensorsAttributes"]["Уровень топлива"] = 420.0
    assert stv.fuel_parts({"id": 7, "name": "Т427УР790"}, pos)[0]["use"] is True
    # старое взвешивание с «ДУТ» 4 891 л: газ был занижен на 4 891 × 0,84 кг
    db.save_vehicle({"plate": "Т427УР790", "tare": 13000})
    a = db.add_weighing("Т427УР790", None, 18880, None, False, "", 24, kind="arrival")
    db.x("INSERT INTO weigh_fuel(weighing_id, plate, liters, note) VALUES(?,?,?,?)", (a["weighing_id"], "Т427УР790", 4891.2, ""))
    db.recalc_gas(a["trip"]["id"], force=True)
    assert db.trip(a["trip"]["id"])["gas_in"] < 2000
    assert stv.repair_big_fuel() == 1
    assert db.trip(a["trip"]["id"])["gas_in"] == 5880.0
    assert "нет ДУТ бака" in db.q("SELECT note FROM weigh_fuel")[0]["note"]
    assert stv.repair_big_fuel() == 0


def test_forgotten_refuel_added_later(env, tmp_path):
    """Водитель забыл записать дозаправку: логист вносит её в кабинете задним числом, водитель — с выбором времени."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    yesterday = (datetime.now() - timedelta(days=1)).replace(hour=14, minute=30, second=0, microsecond=0)
    assert "Выберите водителя" in call(public, "/api/logist/refuels", "POST", {"amount": "3,3"}, logist)[1]["error"]
    code, res = call(public, "/api/logist/refuels", "POST", {"driver_id": 1, "plate": "Т100АА26", "amount": "3,3", "unit": "t",
                                                              "ts": yesterday.strftime("%Y-%m-%dT%H:%M"), "comment": "забыл в приложении"}, logist)
    assert code == 200, res
    r = ctx.db.q("SELECT * FROM refuels WHERE id=?", (res["id"],))[0]
    assert (r["driver"], r["plate"], r["tonnes"], r["liters"], r["ts"][:16]) == \
        ("Иванов Сергей", "Т100АА26", 3.3, 6111.1, yesterday.strftime("%Y-%m-%dT%H:%M"))
    assert r["comment"] == "внёс логист olga: забыл в приложении"
    assert call(public, "/api/logist/refuels", "POST", {"driver_id": 1, "amount": "1", "ts": "x"}, driver_token(public, "petrov"))[0] == 401
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        desk.click("nav [data-tab=refuels]")
        desk.click("#add-refuel")
        desk.select_option("dialog select[name=driver_id]", label="Петров Пётр")
        desk.select_option("dialog select[name=plate]", label="Т100АА26")
        desk.fill("dialog input[name=amount]", "2200")
        desk.select_option("dialog select[name=unit]", label="литры")
        desk.screenshot(path=SHOTS / "refuel-add-logist.png")
        desk.click("dialog button[type=submit]")
        expect(desk.locator("#refuels")).to_contain_text("Петров Пётр")
        expect(desk.locator("#refuels")).to_contain_text("внёс логист olga")
        # водитель: дозаправка с выбором времени
        page = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU").new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        page.click("#change-vehicle")
        page.click("button.pick:has-text('Т100АА26')")
        page.click("button.pick:has-text('АВ123477')")
        if page.locator("#vehicle-done").count():
            page.click("#vehicle-done")
        page.click("#new-refuel")
        page.click("#pick-gas")
        expect(page.locator("#refuel-at")).to_be_visible()
        earlier = datetime.now() - timedelta(hours=5)
        page.fill("#refuel-at", earlier.strftime("%Y-%m-%dT%H:%M"))
        page.fill("#refuel-tonnes", "1,1")
        page.locator("#refuel-tonnes").dispatch_event("input")
        page.set_input_files("#doc-photo-file", jpeg_file(page, tmp_path, "ТН-5", "tn5.jpg"))
        page.screenshot(path=SHOTS / "app-refuel-when.png", full_page=True)
        page.click("#save-refuel")
        expect(page.locator(".toast")).to_contain_text("Дозаправка записана")
        for _ in range(50):
            rows = ctx.db.q("SELECT ts FROM refuels WHERE driver_id=1 AND tonnes=1.1")
            if rows:
                break
            page.wait_for_timeout(100)
        assert rows and rows[0]["ts"][:16] == earlier.strftime("%Y-%m-%dT%H:%M")
        browser.close()
    assert errors == []


def test_tare_fix_recalculates_recent_gas(tmp_path):
    """Тару исправили в справочнике — газ по весам у свежих взвешиваний пересчитывается, старые не трогаются."""
    from app.db import DB
    db = DB(tmp_path / "t.db")
    db.save_vehicle({"plate": "Т618СН797", "tare": 13000})
    fresh = db.add_weighing("Т618СН797", None, 12460, None, False, "", 24, kind="arrival")
    old = db.add_weighing("Т618СН797", None, 15000, None, False, "", 24, kind="arrival")
    db.x("UPDATE trips SET w1_ts=? WHERE id=?", ((datetime.now() - timedelta(days=30)).isoformat(timespec="seconds"), old["trip"]["id"]))
    assert db.trip(fresh["trip"]["id"])["gas_in"] == -540.0          # тара была вписана с ошибкой
    db.save_vehicle({"plate": "Т618СН797", "tare": 10270})
    assert db.trip(fresh["trip"]["id"])["gas_in"] == 2190.0
    assert db.trip(old["trip"]["id"])["gas_in"] == 2000.0             # старый рейс — по прежней таре


def test_day_close_frees_vehicle(env):
    """Водитель закрыл день — он снят с машины и на сервере, и в телефоне; новое назначение поздняя запись не снимает."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    did = ctx.db.q("SELECT id FROM drivers WHERE login='ivanov'")[0]["id"]
    assign = lambda who, plate="Т100АА26": call(public, f"/api/logist/drivers/{who}/vehicle", "POST", {"plate": plate}, logist)[0]  # noqa: E731
    row = lambda: ctx.db.q("SELECT as_plate, as_by FROM drivers WHERE id=?", (did,))[0]  # noqa: E731
    assert assign(did) == 200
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
        expect(page.locator("#change-vehicle")).to_contain_text("100")
        page.click("nav button:has-text('День')")
        page.click("#close-day")
        page.click("#dialog-yes")
        expect(page.locator("#day-closed")).to_contain_text("Машина свободна")
        expect(page.locator("#close-day")).to_have_count(0)
        for _ in range(50):
            if row()["as_plate"] == "":
                break
            page.wait_for_timeout(100)
        assert row() == {"as_plate": "", "as_by": "день закрыт"}
        page.screenshot(path=SHOTS / "app-day-closed.png", full_page=True)
        # после перезапуска приложения машина не возвращается
        page.reload()
        expect(page.locator("#no-vehicle")).to_be_visible()
        page.wait_for_timeout(500)
        expect(page.locator("#no-vehicle")).to_be_visible()
        browser.close()
    assert errors == []
    log = ctx.db.q("SELECT * FROM assign_log WHERE driver_id=? ORDER BY id DESC LIMIT 1", (did,))[0]
    assert log["ended_at"] and log["end_reason"] == "водитель закрыл день"
    # машину можно отдать другому; вернули Иванову — вчерашнее закрытие без связи её уже не снимет
    other = ctx.db.q("SELECT id FROM drivers WHERE login='petrov'")[0]["id"]
    assert assign(other) == 200 and assign(other, "") == 200 and assign(did) == 200
    late = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
    res = call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "x", "type": "day_close", "at": late}]}, driver_token(public))[1]
    assert res["results"][0]["ok"] and row()["as_plate"] == "Т100АА26"


def test_raw_param_is_not_second_tank(tmp_path):
    """«user_param4_4» с типом «топливо» — объём газа в цистерне: к ДУТ не прибавляется и не мешает ему, если сам молчит."""
    from app.db import DB
    from app.stavtrack import Stavtrack
    stv = Stavtrack(DB(tmp_path / "r.db"))
    sensors = [{"id": 1, "name": "ДУТ", "type": "fuel", "unit": "л"}, {"id": 2, "name": "user_param4_4", "type": "fuel", "unit": "л"}]
    stv.sensors = lambda dev_id: sensors
    dev = {"id": 7, "name": "У 687 КА 790"}
    fuel = lambda **v: stv.fuel_of(dev, {"sensorsAttributes": v})  # noqa: E731
    assert fuel(ДУТ=151.0, user_param4_4=0.61)["liters"] == 151.0
    assert fuel(ДУТ=151.0, user_param4_4=1200.0)["liters"] == 151.0          # меньше 1500 л — раньше прибавлялось
    assert fuel(ДУТ=151.0, user_param4_4=float("nan"))["liters"] == 151.0    # датчик цистерны молчит — ДУТ остаётся
    sensors.append({"id": 3, "name": "ДУТ 2", "type": "fuel", "unit": "л"})
    assert fuel(**{"ДУТ": 151.0, "ДУТ 2": 100.0})["liters"] == 251.0         # два бака складываются
    sensors[:] = [{"id": 2, "name": "user_param4_4", "type": "fuel", "unit": "л"}]
    assert fuel(user_param4_4=300.0)["liters"] == 300.0                      # другого датчика нет — берём его


def test_mileage_in_metres_labelled_km(tmp_path):
    from app.db import DB
    from app.stavtrack import Stavtrack
    stv = Stavtrack(DB(tmp_path / "m.db"))
    sensor = {"id": 1, "name": "Пробег", "type": "odometer", "unit": "км"}
    stv.sensors = lambda dev_id: [sensor]
    stv.device_for = lambda plate: {"id": 7, "name": plate}
    got = lambda v: (setattr(stv, "positions", lambda: {7: {"sensorsAttributes": {"Пробег": v}}}), stv.mileage_km("Т427УР790"))[1]  # noqa: E731
    assert got(153582000) == 153582.0 and got(153582) == 153582.0
    sensor["unit"] = "м"
    assert got(1500000) == 1500.0


def test_import_offers_device_of_deleted_vehicle(env):
    """Машину удалили из справочника, привязка к Ставтрэку осталась: её снова можно загрузить."""
    ctx, local, public, logist = env
    ctx.stavtrack.devices = lambda: [{"id": 501, "name": "М 111 ММ 790"}, {"id": 502, "name": "М 222 ММ 790"}]
    ctx.db.save_vehicle({"plate": "М222ММ790"})
    ctx.db.x("INSERT INTO st_links(plate, device_id) VALUES('М111ММ790', 501), ('М222ММ790', 502)")
    ctx.db.x("UPDATE logists SET admin=1, role='admin' WHERE login='olga'")
    code, got = call(public, "/api/logist/stavtrack/import", token=logist)
    assert code == 200 and [(g["device_id"], g["plate"]) for g in got] == [(501, "М111ММ790")]
    assert call(public, "/api/logist/stavtrack/import", "POST", {"items": [{"device_id": 501, "plate": "М111ММ790"}]}, logist)[0] == 200
    assert ctx.db.vehicle("М111ММ790") and call(public, "/api/logist/stavtrack/import", token=logist)[1] == []


def test_parts_and_repairs(env, tmp_path):
    """Запчасти машины: нужна → заказана со сроком → пришла → установлена; ремонт со сроком; учёт, уведомления, Excel."""
    import openpyxl
    from datetime import date
    from urllib.parse import quote
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    call(public, "/api/logist/logists", "POST", {"login": "meh", "name": "Механик Пётр", "password": "parol-mehanika", "role": "mechanic"}, ctx.admin)
    m = call(public, "/api/app/login", "POST", {"login": "meh", "password": "parol-mehanika"})[1]["token"]
    call(public, "/api/logist/push-token", "POST", {"token": "phone-meh"}, m)
    P = "Т100АА26"
    day = lambda n: (date.today() + timedelta(days=n)).isoformat()  # noqa: E731
    car = lambda: next(v for v in call(public, "/api/mech/vehicles", token=m)[1]["vehicles"] if v["plate"] == P)  # noqa: E731
    call(public, "/api/mech/mileage", "POST", {"plate": P, "km": "121900"}, m)
    # логист и водитель менять не могут, логист — видит
    assert call(public, "/api/mech/parts", "POST", {"plate": P, "name": "Фильтр"}, logist)[0] == 403
    assert call(public, "/api/mech/vehicles", token=logist)[0] == 200
    assert "машину" in call(public, "/api/mech/parts", "POST", {"name": "Фильтр"}, m)[1]["error"]
    # заявка водителя → запчасть по ней: водитель видит, что она заказана и когда ждать
    drv = driver_token(public)
    call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "i", "type": "issue", "id": "iss-1", "plate": P, "text": "Скрипят тормоза",
                                                    "at": datetime.now().isoformat()}]}, drv)
    pid = call(public, "/api/mech/parts", "POST", {"plate": P, "name": "Колодки тормозные", "qty": "2 шт", "issue_id": "iss-1"}, m)[1]["id"]
    state = lambda: call(public, "/api/app/me", token=drv)[1]["issues"][0]["parts"]  # noqa: E731
    assert state() == "нужна запчасть"
    step = lambda **b: call(public, f"/api/mech/parts/{pid}/status", "POST", b, m)  # noqa: E731
    assert "дата" in step(status="ordered", eta="2026-13-40")[1]["error"]
    assert step(status="ordered", eta=day(-2), supplier="Автодеталь", price="12 400")[0] == 200
    assert car()["parts"][0]["late_days"] == 2 and state().startswith("запчасть заказана, ждём")
    # срок прошёл — одно уведомление; перенесли срок и он снова прошёл — ещё одно
    assert ctx.check_late_parts()[0][0] == "Запчасть задерживается" and ctx.pusher.sent[-1][0] == ("phone-meh",)
    assert ctx.check_late_parts() == []
    step(status="ordered", eta=day(-1))
    assert len(ctx.check_late_parts()) == 1
    step(status="ordered", eta=day(5))
    # ремонт обещан раньше, чем придут запчасти, — программа это показывает
    assert "раньше" in call(public, "/api/mech/repairs", "POST", {"plate": P, "title": "Тормоза", "eta": day(-3)}, m)[1]["error"]
    rid = call(public, "/api/mech/repairs", "POST", {"plate": P, "title": "Тормоза", "eta": day(2)}, m)[1]["id"]
    c = car()
    assert c["stands"] and c["repairs"][0]["parts_later"] == day(5)
    ref = next(v for v in call(public, "/api/logist/refs", token=logist)[1]["vehicles"] if v["plate"] == P)
    assert ref["repair"].startswith("в ремонте до")

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        page = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU").new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {}, requestLocation() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "meh")
        page.fill("#password", "parol-mehanika")
        page.click("#enter")
        expect(page.locator(f"button.car-row[data-plate='{P}']")).to_contain_text("В ремонте до")
        page.click("#tab-m-parts")
        expect(page.locator(f"article[data-repair='{rid}']")).to_contain_text("позже срока ремонта")
        page.click("#add-part")
        page.select_option("#part-plate", P)
        page.fill("#part-name", "Фильтр масляный")
        page.screenshot(path=SHOTS / "app-part-form.png")
        page.click("#sheet-yes")
        new = page.locator("article.part-m", has_text="Фильтр масляный")
        expect(new).to_contain_text("Заказать")
        new.locator("button.next").click()
        page.fill("#ord-eta", day(1))
        page.fill("#ord-supplier", "Магазин у базы")
        page.fill("#ord-price", "1 500")
        page.click("#sheet-yes")
        expect(new).to_contain_text("завтра")
        page.screenshot(path=SHOTS / "app-parts.png", full_page=True)
        new.locator("button.next").click()
        page.click("#dialog-yes")
        expect(new).to_contain_text("Пришла")
        new.locator("button.next").click()
        expect(page.locator("#ins-km")).to_have_value("121900")
        page.click("#sheet-yes")
        expect(new).to_have_count(0)
        # машина: запчасти, ремонт, история с суммой
        page.click("#tab-m-cars")
        page.click(f"button.car-row[data-plate='{P}']")
        page.screenshot(path=SHOTS / "app-mech-car-parts.png", full_page=True)
        page.click("#car-hist")
        expect(page.locator("#hist-total")).to_contain_text("1\xa0500")
        page.screenshot(path=SHOTS / "app-part-history.png", full_page=True)
        page.locator("header button, .top button").first.click()
        page.locator(f"article[data-repair='{rid}'] button.done").click()
        page.fill("#fin-note", "Заменили колодки")
        page.click("#sheet-yes")
        expect(page.locator(f"article[data-repair='{rid}']")).to_have_count(0)
        # кабинет механика
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        call(public, f"/api/mech/repairs/{rid}/done", "POST", {"undo": True}, m)
        desk.goto(public + "/logist")
        desk.fill("#l-login", "meh")
        desk.fill("#l-pass", "parol-mehanika")
        desk.click("#l-enter")
        desk.click("nav [data-tab=parts]")
        expect(desk.locator(f"#repairs tr[data-repair='{rid}']")).to_contain_text("сдвиньте срок")
        expect(desk.locator("#parts-year")).to_contain_text("1\xa0500")
        desk.click("#add-part")
        desk.select_option("dialog select[name=plate]", P)
        desk.fill("dialog input[name=name]", "Лампа H7")
        desk.fill("dialog input[name=eta]", day(3))
        desk.select_option("dialog select[name=status]", "ordered")
        desk.click("dialog button[type=submit]")
        expect(desk.locator("#parts tr", has_text="Лампа H7")).to_contain_text("через 3 дн")
        desk.screenshot(path=SHOTS / "parts-cabinet.png", full_page=True)
        desk.locator("#parts button.link").first.click()
        expect(desk.locator("#parts-hist")).to_contain_text("Фильтр масляный")
        browser.close()
    assert errors == []
    h = call(public, "/api/mech/parts?plate=" + quote(P), token=m)[1]
    assert h["installed_n"] == 1 and h["installed_rub"] == 1500 and h["repairs"][0]["days"] == 1
    fid = next(p for p in h["parts"] if p["status"] == "installed")["id"]
    assert next(p for p in h["parts"] if p["id"] == fid)["installed_km"] == 121900
    # отметили по ошибке — вернули назад, из затрат ушло
    call(public, f"/api/mech/parts/{fid}/status", "POST", {"status": "arrived"}, m)
    assert call(public, "/api/mech/parts?plate=" + quote(P), token=m)[1]["installed_rub"] == 0
    import urllib.request
    req = urllib.request.Request(public + "/api/mech/parts.xlsx", headers={"Authorization": "Bearer " + m})
    f = tmp_path / "z.xlsx"
    f.write_bytes(urllib.request.urlopen(req).read())
    wb = openpyxl.load_workbook(f)
    assert wb.sheetnames == ["Запчасти", "Ремонты", "Затраты"] and wb["Запчасти"]["B2"].value == "Колодки тормозные"
