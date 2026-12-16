"""Заявки из amoCRM в кабинете логиста: обмен, доска по дням и базам, назначение водителя, заказ в приложении.

amoCRM заменён имитацией API v4 со сделками как в таблице логиста; база, сервер и интерфейсы — настоящие.
"""
import re
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from test_v2 import SHOTS, admin_password, call, driver_token, env, wait_push  # noqa: F401

TOKEN = "dolgosrochnyi-token"
F_DAY, F_DISTRICT, F_HIGHWAY, F_BASE, F_LITERS, F_COND, F_DRIVER = 101, 102, 103, 104, 105, 106, 107


class FakeAmo:
    """Имитация amoCRM API v4: сделки, контакты, пользователи, поля, воронки."""

    def __init__(self, day: str):
        self.calls = []
        stamp = int(datetime.strptime(day, "%Y-%m-%d").replace(hour=12).timestamp())
        now = int(time.time())
        self.leads = {
            70000101: self.lead(70000101, stamp, "Новая Москва", "Калужское шоссе", "Онуфриево", "4000", "", 501, 11, now),
            70000102: self.lead(70000102, stamp, "Солнечногорский", "Ленинградское шоссе", "Онуфриево", "2000",
                                "Шланг 30 м, лучше до обеда!", 502, 12, now),
            70000103: self.lead(70000103, stamp, "Раменский", "Рязанское шоссе", "", "3 500 л", "", 503, 11, now),
            70000104: self.lead(70000104, stamp, "Можайский", "Можайское шоссе", "Онуфриево", "5000", "", 504, 11, now,
                                status=143),
            70000105: self.lead(70000105, None, "Истринский", "Новорижское шоссе", "Онуфриево", "2800", "", 505, 11, now),
        }
        self.contacts = {
            501: ("[Д] Новая Москва  -  Андрей", ["+79004445566"]),
            502: ("[Д] Солнечногорский  -  Мария", ["+79001112233", "89001112233"]),
            503: ("[Д] Раменский  -  Павел", ["+79260000003"]),
            504: ("[Д] Можайский  -  Роман", ["89002223344"]),
            505: ("[Д] Истринский  -  Елена", ["89007778899"]),
        }

    @staticmethod
    def lead(lid, day_ts, district, highway, base, liters, cond, contact, user, updated, status=142000):
        values = [(F_DISTRICT, district), (F_HIGHWAY, highway), (F_BASE, base), (F_LITERS, liters), (F_COND, cond)]
        cfv = [{"field_id": fid, "field_name": "x", "values": [{"value": v}]} for fid, v in values if v]
        if day_ts:
            cfv.append({"field_id": F_DAY, "field_name": "Дата доставки", "field_type": "date", "values": [{"value": day_ts}]})
        return {"id": lid, "name": f"Сделка #{lid}", "status_id": status, "pipeline_id": 9, "responsible_user_id": user,
                "updated_at": updated, "custom_fields_values": cfv,
                "_embedded": {"contacts": [{"id": contact, "is_main": True}]}}

    def update(self, lid, **kw):
        lead = self.leads[lid]
        by = {cf["field_id"]: cf for cf in lead["custom_fields_values"]}
        for fid, v in kw.pop("fields", {}).items():
            if fid in by:
                by[fid]["values"] = [{"value": v}]
            else:
                lead["custom_fields_values"].append({"field_id": fid, "values": [{"value": v}]})
        lead.update(kw)
        lead["updated_at"] = int(time.time()) + 1

    def page(self, key, items, page, limit):
        chunk = items[(page - 1) * limit: page * limit]
        if not chunk:
            return None
        out = {"_embedded": {key: chunk}, "_links": {}}
        if page * limit < len(items):
            out["_links"]["next"] = {"href": "next"}
        return out

    def __call__(self, req, timeout=None):
        url = urllib.parse.urlparse(req.full_url)
        q = urllib.parse.parse_qs(url.query)
        self.calls.append(url.path)
        assert url.netloc == "demo-gaz.amocrm.ru", url.netloc
        if req.get_header("Authorization") != "Bearer " + TOKEN:
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
        page, limit = int(q.get("page", ["1"])[0]), int(q.get("limit", ["250"])[0])
        path = url.path.removeprefix("/api/v4/")
        if path == "leads/custom_fields":
            data = self.page("custom_fields", [
                {"id": F_DAY, "name": "Дата доставки", "type": "date"}, {"id": F_DISTRICT, "name": "Район", "type": "select"},
                {"id": F_HIGHWAY, "name": "Направление", "type": "select"}, {"id": F_BASE, "name": "База", "type": "select"},
                {"id": F_LITERS, "name": "Литры план", "type": "numeric"}, {"id": F_COND, "name": "Особые условия", "type": "textarea"},
                {"id": F_DRIVER, "name": "Водитель", "type": "text"}], page, limit)
        elif path == "leads/pipelines":
            data = self.page("pipelines", [{"id": 9, "name": "Доставка газа", "_embedded": {"statuses": [
                {"id": 142000, "name": "Заявка принята"}, {"id": 143, "name": "Закрыто и не реализовано"}]}}], page, limit)
        elif path == "users":
            data = self.page("users", [{"id": 11, "name": "Смирнова Анна Викторовна"},
                                       {"id": 12, "name": "Кузнецов Дмитрий Олегович"}], page, limit)
        elif path == "contacts":
            ids = [int(x) for x in q.get("filter[id][]", [])]
            data = self.page("contacts", [{"id": i, "name": self.contacts[i][0], "custom_fields_values": [
                {"field_code": "PHONE", "values": [{"value": p} for p in self.contacts[i][1]]}]} for i in ids], page, limit)
        elif path == "leads":
            since = int(q.get("filter[updated_at][from]", ["0"])[0])
            ids = {int(x) for x in q.get("filter[id][]", [])}
            items = sorted((x for x in self.leads.values() if x["updated_at"] >= since and (not ids or x["id"] in ids)),
                           key=lambda x: x["updated_at"])
            data = self.page("leads", json.loads(json.dumps(items)), page, limit)
        else:
            raise urllib.error.HTTPError(req.full_url, 404, "Not found", {}, io.BytesIO(b""))
        if data is None:
            raise urllib.error.HTTPError(req.full_url, 204, "No Content", {}, io.BytesIO(b""))
        return Resp(json.dumps(data).encode())


class Resp:
    def __init__(self, raw):
        self.raw = raw

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def board(public, logist, day):
    code, res = call(public, f"/api/logist/amo/leads?day={day}", token=logist)
    assert code == 200, res
    return res


def test_amocrm_requests_to_driver_app(env):
    ctx, local, public, logist = env
    day = datetime.now().strftime("%Y-%m-%d")
    fake = FakeAmo(day)
    ctx.amocrm.opener = fake

    # Подключение: неверный ключ не принимается, верный — поля сделки определяются по названиям
    assert call(public, "/api/logist/amocrm", "POST", {"domain": "https://demo-gaz.amocrm.ru/leads/pipeline/9",
                                                         "token": "wrong", "enabled": True}, ctx.admin)[0] == 200
    code, res = call(public, "/api/logist/amocrm/meta", token=ctx.admin)
    assert code == 502 and "ключ" in res["error"]
    code, s = call(public, "/api/logist/amocrm", "POST", {"domain": "demo-gaz", "token": TOKEN, "enabled": True}, ctx.admin)
    assert code == 200 and s["domain"] == "demo-gaz.amocrm.ru" and s["token_set"] and "token" not in s
    assert s["fields"] == {"day": F_DAY, "district": F_DISTRICT, "highway": F_HIGHWAY, "base": F_BASE,
                           "liters": F_LITERS, "conditions": F_COND}
    assert s["ready"]
    assert call(public, "/api/logist/amocrm", "POST", {"domain": "evil.example.com", "enabled": True}, ctx.admin)[0] == 400
    assert call(public, "/api/logist/amocrm", "POST", {"domain": "demo-gaz", "enabled": False}, logist)[0] == 403

    # Обмен: закрытая и сделка без даты в заявки не попадают; база по району, если в сделке пусто
    code, res = call(public, "/api/logist/amo/sync", "POST", token=logist)
    assert code == 200, res
    b = board(public, logist, day)
    assert b["amo"]["ready"] and b["amo"]["last_error"] == ""
    rows = [(l["base"], l["district"], l["highway"], l["liters"], l["client"], l["phone"], l["manager"]) for l in b["leads"]]
    assert rows == [
        ("Мотяково", "Раменский", "Рязанское шоссе", 3500.0, "[Д] Раменский - Павел", "+79260000003", "Смирнова Анна Викторовна"),
        ("Онуфриево", "Новая Москва", "Калужское шоссе", 4000.0, "[Д] Новая Москва - Андрей", "+79004445566",
         "Смирнова Анна Викторовна"),
        ("Онуфриево", "Солнечногорский", "Ленинградское шоссе", 2000.0, "[Д] Солнечногорский - Мария",
         "+79001112233, 89001112233", "Кузнецов Дмитрий Олегович"),
    ]
    assert b["leads"][0]["url"] == "https://demo-gaz.amocrm.ru/leads/detail/70000103"
    assert [d["name"] for d in b["drivers"]] == ["Иванов Сергей", "Петров Пётр"]
    assert b["days"] == [{"day": day, "n": 3, "free": 3}]

    # Логист выбирает водителя: заказ уходит в приложение с телефоном и условиями
    token, other = driver_token(public), driver_token(public, "petrov")
    call(public, "/api/app/push-token", "POST", {"token": "phone-ivanov"}, token)
    call(public, "/api/app/push-token", "POST", {"token": "phone-petrov"}, other)
    code, res = call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000102, "driver_id": 1}, logist)
    assert code == 200, res
    sent = wait_push(ctx, 1)
    assert sent[-1] == (("phone-ivanov",), "Новый заказ",
                        "[Д] Солнечногорский - Мария: 2000 л. Солнечногорский, Ленинградское шоссе")
    me = call(public, "/api/app/me", token=token)[1]
    (o,) = me["orders"]
    assert (o["client"], o["liters"], o["day"], o["phone"], bool(o["private"])) == (
        "[Д] Солнечногорский - Мария", 2000.0, day, "+79001112233, 89001112233", True)
    assert o["note"] == ("Тел.: +79001112233, 89001112233. Шланг 30 м, лучше до обеда! "
                         "Менеджер: Кузнецов Дмитрий Олегович")
    lead = [l for l in board(public, logist, day)["leads"] if l["lead_id"] == 70000102][0]
    assert (lead["order_status"], lead["driver"]) == ("new", "Иванов Сергей")

    # Передать другому водителю: первому — «Заказ снят», второму — новый заказ
    assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000102, "driver_id": 2}, logist)[0] == 200
    sent = wait_push(ctx, 3)
    assert sent[1][:2] == (("phone-ivanov",), "Заказ снят") and sent[2][:2] == (("phone-petrov",), "Новый заказ")
    assert call(public, "/api/app/me", token=token)[1]["orders"] == []
    assert len(call(public, "/api/app/me", token=other)[1]["orders"]) == 1
    clients = [c for c in call(public, "/api/logist/refs", token=logist)[1]["clients"] if c["name"].startswith("[Д]")]
    assert len(clients) == 1 and clients[0]["private"] == 1 and clients[0]["phone"] == "+79001112233, 89001112233"

    # Сделку поменяли в amoCRM: водитель видит новые литры; закрыли — заказ снимается
    fake.update(70000102, fields={F_LITERS: "2500"})
    assert call(public, "/api/logist/amo/sync", "POST", token=logist)[0] == 200
    assert call(public, "/api/app/me", token=other)[1]["orders"][0]["liters"] == 2500.0
    assert wait_push(ctx, 4)[3][1] == "Заказ изменён"
    fake.update(70000102, status_id=143)
    assert call(public, "/api/logist/amo/sync", "POST", token=logist)[0] == 200
    assert call(public, "/api/app/me", token=other)[1]["orders"] == []
    assert wait_push(ctx, 5)[4] == (("phone-petrov",), "Заказ отменён", "[Д] Солнечногорский - Мария: сделка закрыта в amoCRM")
    assert [l["lead_id"] for l in board(public, logist, day)["leads"]] == [70000103, 70000101]

    # Снять водителя с заявки; заявку без литров отправить нельзя
    assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000101, "driver_id": 1}, logist)[0] == 200
    assert len(call(public, "/api/app/me", token=token)[1]["orders"]) == 1
    assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000101, "driver_id": None}, logist)[0] == 200
    assert call(public, "/api/app/me", token=token)[1]["orders"] == []
    fake.update(70000103, fields={F_LITERS: ""})
    call(public, "/api/logist/amo/sync", "POST", token=logist)
    code, res = call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000103, "driver_id": 1}, logist)
    assert code == 400 and "литры" in res["error"]

    # Водитель выполнил заявку — на доске «Выполнена» с фактом
    assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000101, "driver_id": 1}, logist)[0] == 200
    oid = call(public, "/api/app/me", token=token)[1]["orders"][0]["id"]
    op = {"op_id": "a1", "type": "unload", "id": "amo-1", "plate": "Т100АА26", "trailer": "АВ123477", "liters": 3980,
          "order_id": oid, "paid": True, "at": datetime.now().astimezone().isoformat()}
    assert call(public, "/api/app/sync", "POST", {"ops": [op]}, token)[1]["results"][0]["ok"]
    lead = [l for l in board(public, logist, day)["leads"] if l["lead_id"] == 70000101][0]
    assert (lead["order_status"], lead["fact"], lead["paid"], lead["plate"]) == ("done", 3980.0, "yes", "Т100АА26")
    assert (lead["seal"], lead["warranty"], lead["color"]) == ("", None, "#1d5fbf")     # старое приложение: не указано
    code, res = call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000101, "driver_id": 2}, logist)
    assert code == 400 and "выполнена" in res["error"]

    # Доступ: настройки — только администратору, доска — только логисту
    assert call(public, "/api/logist/logists", "POST", {"name": "Анна", "login": "anna", "password": "parol-menedzhera",
                                                          "role": "manager"}, ctx.admin)[0] == 200
    anna = call(public, "/api/logist/login", "POST", {"login": "anna", "password": "parol-menedzhera"})[1]["token"]
    for path in ("/api/logist/amo/leads", "/api/logist/amocrm"):
        assert call(public, path, token=anna)[0] == 403
    assert call(public, "/api/logist/amo/leads")[0] == 401


def test_amocrm_requests_in_browser(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    day = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    fake = FakeAmo(day)
    fake.leads[70000105] = FakeAmo.lead(70000105, int(datetime.strptime(tomorrow, "%Y-%m-%d").replace(hour=12).timestamp()),
                                        "Истринский", "Новорижское шоссе", "Онуфриево", "2800", "", 505, 11, int(time.time()))
    ctx.amocrm.opener = fake
    SHOTS.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist")

        def login(user, password):
            page.fill("#l-login", user)
            page.fill("#l-pass", password)
            page.click("#l-enter")
        login("olga", "parol-logista")
        expect(page.locator("main h1")).to_have_text("Сегодня")

        # Заявки до подключения — подсказка, кто подключает
        page.click("nav button[data-tab='requests']")
        expect(page.locator("#req-off")).to_contain_text("Подключает администратор")
        expect(page.locator("nav button[data-tab='amocrm']")).to_have_count(0)

        # Подключение amoCRM администратором
        page.click("#logout")
        login("admin", admin_password(ctx))
        page.click("nav button[data-tab='amocrm']")
        page.click("#amo-setup")
        page.fill("dialog input[name='domain']", "demo-gaz.amocrm.ru")
        page.fill("dialog input[name='token']", TOKEN)
        page.select_option("dialog select[name='enabled']", "1")
        page.click("dialog button[type='submit']")
        expect(page.locator("#amo-info")).to_contain_text("заявки забираются каждые 5 мин")
        page.click("#amo-check")
        expect(page.locator("#amo-ok")).to_contain_text("полей сделки 7, воронок 1")
        expect(page.locator("#amo-info")).to_contain_text("Поле «Литры план»Литры план")
        page.screenshot(path=SHOTS / "amocrm-settings.png", full_page=True)

        # Доска заявок у логиста: по базам, назначение водителя из списка
        page.click("#logout")
        login("olga", "parol-logista")
        page.click("nav button[data-tab='requests']")
        page.click("#req-sync")
        expect(page.locator("#req-ok")).to_contain_text("Обновлено из amoCRM")
        expect(page.locator(".req-base h2")).to_have_text(["Мотяково", "Онуфриево"])
        expect(page.locator("#req-total")).to_have_text("9\xa0500")
        expect(page.locator(".req-days button")).to_have_count(2)
        row = page.locator("tr[data-lead='70000101']")
        expect(row).to_contain_text("Не назначен")
        row.locator("select").select_option(label="Иванов Сергей")
        expect(page.locator("tr[data-lead='70000101']")).to_contain_text("У водителя в приложении")
        expect(page.locator("tr[data-lead='70000101'] select")).to_have_value("1")
        expect(page.locator("tr[data-lead='70000101']")).not_to_have_class("free")
        page.locator("tr[data-lead='70000102'] select").select_option(label="Петров Пётр")
        expect(page.locator("tr[data-lead='70000102']")).to_contain_text("У водителя в приложении")
        page.screenshot(path=SHOTS / "amocrm-requests.png", full_page=True)

        # Завтрашний день — одна заявка
        page.click(".req-days button >> nth=1")
        expect(page.locator("#requests tbody tr[data-lead]")).to_have_count(1)
        expect(page.locator("#requests")).to_contain_text("Истринский")
        browser.close()
    assert errors == []
    orders = ctx.db.q("SELECT driver_id, liters, amo_lead_id FROM orders ORDER BY id")
    assert [(o["driver_id"], o["liters"], o["amo_lead_id"]) for o in orders] == [(1, 4000.0, 70000101), (2, 2000.0, 70000102)]


def hook(public, secret, body: str):
    req = urllib.request.Request(f"{public}/api/amocrm/hook/{secret}", method="POST", data=body.encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def wait_for(check, what):
    for _ in range(100):
        if check():
            return
        time.sleep(0.05)
    raise AssertionError(what)


def test_parse_amocrm_webhook():
    from app.amocrm import hook_leads, parse_form
    body = ("leads%5Bupdate%5D%5B0%5D%5Bid%5D=70000101&leads%5Bupdate%5D%5B0%5D%5Bstatus_id%5D=45097963"
            "&leads%5Bupdate%5D%5B0%5D%5Bcustom_fields%5D%5B0%5D%5Bid%5D=828019"
            "&leads%5Bupdate%5D%5B0%5D%5Bcustom_fields%5D%5B0%5D%5Bvalues%5D%5B0%5D%5Bvalue%5D=4500"
            "&leads%5Bstatus%5D%5B0%5D%5Bid%5D=70000102&leads%5Bdelete%5D%5B0%5D%5Bid%5D=70000103"
            "&account%5Bsubdomain%5D=demo-gaz")
    p = parse_form(body.encode())
    assert p["leads"]["update"][0]["custom_fields"][0]["values"][0]["value"] == "4500"
    assert p["account"]["subdomain"] == "demo-gaz"
    assert hook_leads(p) == ({70000101, 70000102}, {70000103})
    assert hook_leads(parse_form(b"contacts[update][0][id]=5")) == (set(), set())
    # Поля amoCRM компании (как в gaslk) узнаются по id, даже если названы иначе
    from app.amocrm import guess_fields
    g = guess_fields([{"id": 825487, "name": "Желаемая дата", "type": "date"}, {"id": 828019, "name": "Количество", "type": "numeric"},
                      {"id": 825393, "name": "Куда везти", "type": "text"}, {"id": 1, "name": "Район", "type": "select"}])
    assert g == {"day": 825487, "liters": 828019, "address": 825393, "district": 1}


def test_amocrm_webhook_updates_requests_at_once(env, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="amocrm")
    ctx, local, public, logist = env
    day = datetime.now().strftime("%Y-%m-%d")
    fake = FakeAmo(day)
    ctx.amocrm.opener = fake
    s = call(public, "/api/logist/amocrm", "POST", {"domain": "demo-gaz", "token": TOKEN, "enabled": True}, ctx.admin)[1]
    url = s["hook_url"]
    assert url.startswith(public + "/api/amocrm/hook/") and "hook_secret" not in s
    secret = url.rsplit("/", 1)[1]
    assert call(public, "/api/logist/amocrm", token=logist)[0] == 403        # адрес с секретом — только администратору
    assert call(public, "/api/amo/sync", "POST", token=logist)[0] == 404
    assert call(public, "/api/logist/amo/sync", "POST", token=logist)[0] == 200
    call(public, "/api/app/push-token", "POST", {"token": "phone-ivanov"}, driver_token(public))
    assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": 70000101, "driver_id": 1}, logist)[0] == 200

    # Чужой или пустой секрет и другой аккаунт amoCRM — отказ
    assert hook(public, "wrong", "leads[update][0][id]=70000101")[0] == 404
    assert hook(public, secret, "leads[update][0][id]=70000101&account[subdomain]=other")[0] == 403

    # Сделку изменили — вебхук, и заявка с заказом водителя обновляются без ожидания обмена
    fake.update(70000101, fields={F_LITERS: "4500"})
    code, res = hook(public, secret, "leads[update][0][id]=70000101&leads[update][0][status_id]=142000"
                                     "&account[subdomain]=demo-gaz")
    assert (code, res) == (200, {"ok": True, "leads": 1})

    def lead(lid):
        return next((x for x in call(public, f"/api/logist/amo/leads?day={day}", token=logist)[1]["leads"]
                     if x["lead_id"] == lid), None)
    wait_for(lambda: lead(70000101)["liters"] == 4500.0, "литры из вебхука")
    wait_for(lambda: ctx.db.q("SELECT liters FROM orders")[0]["liters"] == 4500.0, "заказ водителя обновлён")
    wait_push(ctx, 2)
    assert ctx.pusher.sent[1][1] == "Заказ изменён"

    # Новая сделка — сразу на доске
    fake.leads[70000199] = FakeAmo.lead(70000199, int(datetime.strptime(day, "%Y-%m-%d").replace(hour=12).timestamp()),
                                        "Клинский", "Ленинградское шоссе", "", "6000", "Первый залив!", 501, 12,
                                        int(time.time()))
    assert hook(public, secret, "leads[add][0][id]=70000199&account[subdomain]=demo-gaz")[0] == 200
    wait_for(lambda: lead(70000199) is not None, "новая сделка из вебхука")
    assert (lead(70000199)["base"], lead(70000199)["conditions"]) == ("Онуфриево", "Первый залив!")

    # Сделку удалили — заявка пропадает, заказ у водителя снимается
    del fake.leads[70000101]
    assert hook(public, secret, "leads[delete][0][id]=70000101&account[subdomain]=demo-gaz")[0] == 200
    wait_for(lambda: lead(70000101) is None, "удалённая сделка")
    wait_push(ctx, 3)
    assert ctx.pusher.sent[2][1] == "Заказ отменён"
    st = call(public, "/api/logist/amocrm", token=ctx.admin)[1]
    assert st["hook_count"] == 3 and st["last_hook"]
    # Каждый вебхук виден в журнале сервера (journalctl -u avtoves)
    text = caplog.text
    assert "amoCRM вебхук отклонён: неверный адрес" in text and "amoCRM вебхук отклонён: Вебхук от другого аккаунта" in text
    assert "amoCRM вебхук принят: события update, изменены сделки 70000101, удалены —" in text
    assert "amoCRM вебхук принят: события add, изменены сделки 70000199" in text
    assert "amoCRM вебхук принят: события delete, изменены сделки —, удалены 70000101" in text
    assert "amoCRM вебхук обработан: сделок 1, изменилось заявок 1" in text
    assert "amoCRM обмен: получено сделок" in text

    # Новый адрес: старый перестаёт работать
    s2 = call(public, "/api/logist/amocrm", "POST", {"domain": "demo-gaz", "enabled": True, "new_hook_secret": True},
              ctx.admin)[1]
    assert s2["hook_url"] != url
    assert hook(public, secret, "leads[update][0][id]=70000102")[0] == 404


def test_driver_calls_client_and_opens_yandex_navigator(env):
    """В заказе водителя: «Позвонить» (несколько номеров — выбор) и «Маршрут» в Яндекс Навигаторе или Картах."""
    from playwright.sync_api import expect, sync_playwright
    from test_v2 import APP_HTML, PASSWORD
    ctx, local, public, logist = env
    day = datetime.now().strftime("%Y-%m-%d")
    ctx.amocrm.opener = FakeAmo(day)
    call(public, "/api/logist/amocrm", "POST", {"domain": "demo-gaz", "token": TOKEN, "enabled": True}, ctx.admin)
    call(public, "/api/logist/amo/sync", "POST", token=logist)
    for lid in (70000102, 70000103):               # два номера / один номер; адрес без координат
        assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": lid, "driver_id": 1}, logist)[0] == 200
    ctx.db.x("UPDATE orders SET lat=55.75, lon=37.62 WHERE amo_lead_id=70000103")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        page.add_init_script("window.Android = { calls: [], routes: [], notify() {}, requestPush() {},"
                             " dial(p) { this.calls.push(p); }, route(a, p, t) { this.routes.push([a, p, t]); } };")
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        first, second = page.locator("#orders article").nth(0), page.locator("#orders article").nth(1)
        expect(first).to_contain_text("[Д] Солнечногорский - Мария")
        expect(first.locator("button.call")).to_have_text("Позвонить")
        expect(first.locator("button.nav")).to_have_text("Маршрут")
        # следующий заказ — крупно, остальные свёрнуты под «Дальше»
        expect(page.locator("#more-orders summary")).to_contain_text("Дальше: 1 заказ")
        expect(second).to_be_hidden()
        page.click("#more-orders summary")
        page.screenshot(path=SHOTS / "app-call-route.png")
        # Снимок для страницы в Google Play (1080×2160): заказ с кнопками звонка и маршрута
        store = browser.new_page(viewport={"width": 360, "height": 720}, device_scale_factor=3, locale="ru-RU")
        store.add_init_script("window.Android = { notify() {}, requestPush() {} };")
        store.goto(APP_HTML.as_uri())
        store.fill("#server", public)
        store.fill("#login", "ivanov")
        store.fill("#password", PASSWORD)
        store.click("#enter")
        expect(store.locator("#orders article").first.locator("button.call")).to_be_visible()
        store.evaluate("window.scrollTo(0, document.querySelector('#orders').getBoundingClientRect().top + scrollY - 70)")
        (SHOTS / "play").mkdir(exist_ok=True)
        store.screenshot(path=SHOTS / "play" / "4-zvonok-marshrut.png")

        # Два номера — выбор, один номер — сразу набор
        first.locator("button.call").click()
        expect(page.locator(".sheet .pick-app")).to_have_text(["+79001112233", "89001112233"])
        page.screenshot(path=SHOTS / "app-call-pick.png")
        page.click("#call-1")
        second.locator("button.call").click()
        assert page.evaluate("window.Android.calls") == ["89001112233", "+79260000003"]

        # Маршрут: без координат — по адресу, с координатами — в точку; Навигатор или Карты на выбор
        first.locator("button.nav").click()
        expect(page.locator(".sheet .pick-app")).to_have_text(["Яндекс Навигатор", "Яндекс Карты"])
        page.screenshot(path=SHOTS / "app-route-pick.png")
        page.click("#route-navi")
        second.locator("button.nav").click()
        page.click("#route-maps")
        assert page.evaluate("window.Android.routes") == [
            ["navi", "", "Солнечногорский, Ленинградское шоссе"], ["maps", "55.75,37.62", ""]]
        browser.close()
    assert errors == []


def test_driver_colors_seal_and_warranty(env):
    """Свой цвет у каждого водителя на доске заявок; пломба и гарантийный талон в выгрузке."""
    from playwright.sync_api import expect, sync_playwright
    from test_v2 import APP_HTML, PASSWORD
    ctx, local, public, logist = env
    day = datetime.now().strftime("%Y-%m-%d")
    ctx.amocrm.opener = FakeAmo(day)
    call(public, "/api/logist/amocrm", "POST", {"domain": "demo-gaz", "token": TOKEN, "enabled": True}, ctx.admin)
    call(public, "/api/logist/amo/sync", "POST", token=logist)
    # Цвета разные сразу; администратор может поменять
    colors = {d["name"]: d["color"] for d in call(public, "/api/logist/refs", token=ctx.admin)[1]["drivers"]}
    assert colors == {"Иванов Сергей": "#1d5fbf", "Петров Пётр": "#e8590c"}
    assert call(public, "/api/logist/drivers", "POST", {"name": "Новый Водитель", "login": "novyi", "password": PASSWORD},
                ctx.admin)[0] == 200
    assert {d["color"] for d in call(public, "/api/logist/refs", token=ctx.admin)[1]["drivers"]} == {"#1d5fbf", "#e8590c", "#2b8a3e"}
    assert call(public, "/api/logist/drivers", "POST", {"id": 2, "name": "Петров Пётр", "login": "petrov", "color": "red"},
                ctx.admin)[0] == 400
    assert call(public, "/api/logist/drivers", "POST", {"id": 2, "name": "Петров Пётр", "login": "petrov", "color": "#AE3EC9"},
                ctx.admin)[0] == 200
    for lid, did in ((70000101, 1), (70000102, 2), (70000103, 1)):
        assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": lid, "driver_id": did}, logist)[0] == 200
    b = call(public, f"/api/logist/amo/leads?day={day}", token=logist)[1]
    assert {l["lead_id"]: l["color"] for l in b["leads"]} == {70000103: "#1d5fbf", 70000101: "#1d5fbf", 70000102: "#ae3ec9"}

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # Приложение водителя: номер пломбы и галочка «Гарантийный талон выдан»
        page = browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        page.add_init_script("window.Android = { notify() {}, requestPush() {} };")
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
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
        page.locator("#orders article", has_text="Новая Москва").locator("button.order-done").click()
        page.click("#pay-cash")
        page.fill("#unload-price", "32,5")
        page.fill("#seal", "ГП 004512")
        page.check("#warranty")
        page.screenshot(path=SHOTS / "app-seal.png")
        page.click("#save-unload")
        expect(page.locator(".toast")).to_contain_text("Выгрузка записана")

        def stored():
            rows = ctx.db.q("SELECT seal, warranty, liters, price, pay, paid FROM unloads")
            return rows[0] if rows else None
        for _ in range(100):
            if stored():
                break
            time.sleep(0.05)
        assert dict(stored()) == {"seal": "ГП 004512", "warranty": 1, "liters": 4000.0, "price": 32.5, "pay": "cash", "paid": "yes"}

        # Доска логиста: строки водителей в их цветах, легенда, у выполненной — пломба и талон
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        desk.click("nav button[data-tab='requests']")
        expect(desk.locator("tr[data-lead='70000102']")).to_have_class("drv")
        assert desk.locator("tr[data-lead='70000102']").get_attribute("style") == "--drv:#ae3ec9"
        expect(desk.locator("#drv-legend button[data-driver]")).to_have_count(2)
        expect(desk.locator("#drv-legend button[data-driver]").first).to_contain_text("Иванов Сергей")
        expect(desk.locator("nav button[data-tab='clients']")).to_have_count(0)      # раздел «Клиенты» скрыт
        # Клик по водителю — только его заявки на день; ещё клик или «Все водители» — снова все
        desk.click("#drv-legend button[data-driver='1']")
        expect(desk.locator("#requests tbody tr[data-lead]")).to_have_count(2)
        expect(desk.locator("tr[data-lead='70000102']")).to_have_count(0)
        expect(desk.locator("#drv-picked")).to_contain_text("Иванов Сергей: заявок на")
        expect(desk.locator("#drv-picked")).to_contain_text("осталось сделать: 1")
        expect(desk.locator("#drv-legend button[data-driver='1']")).to_have_attribute("aria-pressed", "true")
        desk.screenshot(path=SHOTS / "amocrm-driver-filter.png", full_page=True)
        desk.click("#drv-all")
        expect(desk.locator("#requests tbody tr[data-lead]")).to_have_count(3)
        # заявки по районам: заголовок района, районы по алфавиту, без района — в конце
        tables = desk.locator("table#requests").evaluate_all(
            "ts => ts.map(t => [...t.querySelectorAll('tr.dist-h')].map(r => r.dataset.district))")
        assert any(tables)
        for dists in tables:                                  # в каждой базе — своя сортировка
            assert dists == sorted([d for d in dists if d], key=str.casefold) + [d for d in dists if not d]
            assert len(dists) == len(set(dists))
        desk.click("#drv-legend button[data-driver='2']")
        expect(desk.locator("#requests tbody tr[data-lead]")).to_have_count(1)
        desk.click("#drv-legend button[data-driver='2']")
        expect(desk.locator("#drv-picked")).to_have_count(0)
        expect(desk.locator("tr[data-lead='70000101']")).to_contain_text("пломба № ГП 004512, талон выдан")
        desk.screenshot(path=SHOTS / "amocrm-colors.png", full_page=True)
        # В отчёте выгрузок и в Excel
        desk.click("nav button[data-tab='report']")
        expect(desk.locator("#unloads")).to_contain_text("пломба № ГП 004512, талон выдан")
        browser.close()
    assert errors == []
    code, raw = call(public, f"/api/logist/report.xlsx?from={day}&to={day}", token=logist, raw=True)
    import io as _io
    from openpyxl import load_workbook
    sh = load_workbook(_io.BytesIO(raw))["Выгрузки"]
    assert [c.value for c in sh[1]][-3:-1] == ["Номер пломбы", "Гарантийный талон"]
    assert [c.value for c in sh[2]][-3:-1] == ["ГП 004512", "выдан"]
    # Логист может исправить пломбу и талон
    uid = ctx.db.q("SELECT id FROM unloads")[0]["id"]
    assert call(public, f"/api/logist/unloads/{uid}", "PATCH", {"seal": "ГП 004513", "warranty": False}, logist)[0] == 200
    assert dict(ctx.db.q("SELECT seal, warranty FROM unloads")[0]) == {"seal": "ГП 004513", "warranty": 0}


def test_new_driver_app_and_dispatcher(env, tmp_path):
    """Следующий заказ крупно, «Еду/На месте», цистерна по датчику, клавиатура, фото пломбы, база по GPS, оформление;
    у логиста: «Сегодня», диспетчерская с перетаскиванием и загрузкой, день водителя, поиск, уведомления."""
    import base64
    from playwright.sync_api import expect, sync_playwright
    from test_v2 import APP_HTML, PASSWORD
    ctx, local, public, logist = env
    day = datetime.now().strftime("%Y-%m-%d")
    ctx.amocrm.opener = FakeAmo(day)
    call(public, "/api/logist/amocrm", "POST", {"domain": "demo-gaz", "token": TOKEN, "enabled": True}, ctx.admin)
    call(public, "/api/logist/amo/sync", "POST", token=logist)
    ctx.routing.save({"base_lat": 55.60, "base_lon": 36.80})
    ctx.db.x("UPDATE vehicles SET tank_l=30000 WHERE plate='Т100АА26'")
    # Датчик ППМ через Ставтрэк: в цистерне 10 % (бочка 45 000 л → 4 500 л)
    stv = ctx.stavtrack
    stv.ready = lambda: True
    stv.lpg_readings = lambda plate, trailer="": [{"name": "Уровень ППМ", "value": 10, "unit": "%", "src": "прицеп"}]
    for lid in (70000101, 70000102):        # 4 000 л и 2 000 л Иванову
        assert call(public, "/api/logist/amo/assign", "POST", {"lead_id": lid, "driver_id": 1}, logist)[0] == 200
    token = driver_token(public)

    # API: «Еду», «На месте», фото пломбы
    oid = call(public, "/api/app/me", token=token)[1]["orders"][0]["id"]
    me = call(public, "/api/app/me?plate=" + urllib.parse.quote("Т100АА26") + "&trailer=" + urllib.parse.quote("АВ123477"), token=token)[1]
    assert me["base"] == {"lat": 55.6, "lon": 36.8, "radius_m": 400}
    assert me["tank_live"]["pct"] == 10.0 and me["tank_live"]["liters"] == 4500
    sync = lambda op: call(public, "/api/app/sync", "POST", {"ops": [{"op_id": op.get("id", "x") + op["type"], **op}]}, token)[1]["results"][0]  # noqa: E731
    assert sync({"type": "order_status", "order_id": oid, "stage": "go", "at": datetime.now().astimezone().isoformat()})["ok"]
    assert not sync({"type": "order_status", "order_id": oid, "stage": "fly"})["ok"]
    jpg = b"\xff\xd8\xff\xe0" + b"photo" * 40
    bad = sync({"type": "unload", "id": "ph0", "plate": "Т100АА26", "liters": 10, "client_id": 1,
                "seal_photo": "data:image/png;base64," + base64.b64encode(b"png").decode()})
    assert not bad["ok"] and "JPEG" in bad["error"]
    assert sync({"type": "unload", "id": "ph1", "plate": "Т100АА26", "liters": 100, "client_id": 1, "seal": "П-1",
                 "seal_photo": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()})["ok"]
    code, raw = call(public, f"/api/logist/seal/ph1?t={logist}", raw=True)
    assert code == 200 and raw == jpg
    assert call(public, f"/api/logist/seal/ph1?t={token}")[0] == 401
    rep = call(public, f"/api/logist/report?from={day}&to={day}", token=logist)[1]
    assert [u["seal_photo"] for u in rep["unloads"] if u["id"] == "ph1"] == [True]
    # «Сегодня», день водителя, поиск, события
    t = call(public, "/api/logist/today", token=logist)[1]
    assert (t["leads"]["total"], t["leads"]["free"], t["leads"]["go"], t["leads"]["assigned"]) == (3, 1, 1, 1)
    assert [r["name"] for r in t["on_road"]] == ["Иванов Сергей"]
    dd = call(public, f"/api/logist/driver-day?driver_id=1&day={day}", token=logist)[1]
    assert [e["kind"] for e in dd["events"]] == ["go", "unload"] and dd["unloaded"] == 100
    found = call(public, "/api/logist/search?q=" + urllib.parse.quote("9001112233"), token=logist)[1]["results"]
    assert any(r["kind"] == "Заявка" and "Мария" in r["title"] for r in found)
    assert any(r["kind"] == "Водитель" for r in call(public, "/api/logist/search?q=" + urllib.parse.quote("иванов"), token=logist)[1]["results"])
    since = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
    kinds = {e["kind"] for e in call(public, "/api/logist/live?since=" + since, token=logist)[1]["events"]}
    assert {"go", "unload", "lead"} <= kinds
    stv.lpg_readings = lambda plate, trailer="": [{"name": "Уровень ППМ", "value": 10, "unit": "%", "src": "прицеп"}]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        # ---- приложение водителя (телефон на базе: GPS в 100 м от весов)
        phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, locale="ru-RU",
                                    geolocation={"latitude": 55.6008, "longitude": 36.8}, permissions=["geolocation"])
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
        expect(page.locator("#at-base")).to_contain_text("Вы на базе")
        expect(page.locator("#tank-pct")).to_contain_text("10 %")
        expect(page.locator("#orders article.first")).to_contain_text("Следующий заказ")
        expect(page.locator("#orders article.first .chip.go")).to_contain_text("в пути с")
        expect(page.locator("#stage-here")).to_be_visible()
        page.screenshot(path=SHOTS / "app2-main.png")
        page.click("#stage-here")
        expect(page.locator("#orders article.first .chip.here")).to_contain_text("на месте с")
        # 4 500 л в цистерне меньше следующего заказа? Нет: 4 000 л. После выгрузки 100 л — тоже хватает.
        expect(page.locator("#tank-warn")).to_have_count(0)
        # Выгрузка: своя клавиатура, фото пломбы
        page.locator("#orders article.first button.order-done").click()
        expect(page.locator("#liters")).to_have_value("4000")
        page.click("#minus-500")
        expect(page.locator("#liters")).to_have_value("3500")
        page.fill("#liters", "")
        for k in ("3", "9", "8", "0"):
            page.click(f".numpad .key:text-is('{k}')")
        expect(page.locator("#liters")).to_have_value("3980")
        page.click("#pay-cash")
        page.fill("#unload-price", "32,5")
        page.fill("#seal", "ГП 7001")
        shot = page.evaluate("""() => { const c = document.createElement('canvas'); c.width = 320; c.height = 200;
            const g = c.getContext('2d'); g.fillStyle = '#c33'; g.fillRect(0, 0, 320, 200); g.fillStyle = '#fff'; g.font = '40px sans-serif';
            g.fillText('ГП 7001', 60, 110); return c.toDataURL('image/jpeg', 0.9); }""")
        photo = tmp_path / "plomba.jpg"
        photo.write_bytes(base64.b64decode(shot.split(",", 1)[1]))
        page.set_input_files("#seal-photo-file", str(photo))
        expect(page.locator(".photo-preview img")).to_be_visible()
        page.screenshot(path=SHOTS / "app2-unload.png", full_page=True)
        page.click("#save-unload")
        expect(page.locator(".toast")).to_contain_text("Выгрузка записана")
        for _ in range(100):
            row = ctx.db.q("SELECT seal_photo FROM unloads WHERE seal='ГП 7001'")
            if row and row[0]["seal_photo"]:
                break
            time.sleep(0.05)
        assert row[0]["seal_photo"].startswith("seals/")
        # Итог смены и оформление
        page.click("#tab-day")
        expect(page.locator("#shift")).to_contain_text("всё отправлено")
        page.click("#theme button[data-theme=dark]")
        expect(page.locator("html")).to_have_class("theme-dark")
        page.screenshot(path=SHOTS / "app2-day-dark.png", full_page=True)
        page.click("#theme button[data-theme=sun]")
        page.click("#tab-main")
        page.screenshot(path=SHOTS / "app2-sun.png")
        phone.close()

        # ---- кабинет логиста
        desk = browser.new_page(viewport={"width": 1440, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        expect(desk.locator("main h1")).to_have_text("Сегодня")
        expect(desk.locator("#today-free .v")).to_have_text("1")
        expect(desk.locator("main")).to_contain_text("Никто не отметил «Еду к клиенту»")      # Иванов уже слил газ
        desk.screenshot(path=SHOTS / "cab-today.png", full_page=True)
        desk.click("nav [data-tab=dispatch]")
        board = desk.locator("#board")
        expect(board.locator(".dcol.free .dcard")).to_have_count(1)
        desk.screenshot(path=SHOTS / "cab-dispatch-before.png")
        # Перетащить свободную заявку (3 500 л) Петрову
        desk.locator(".dcol.free .dcard").drag_to(desk.locator(".dcol[data-driver='2']"))
        expect(desk.locator(".dcol[data-driver='2'] .dcard")).to_have_count(1)
        expect(board.locator(".dcol.free .dcard")).to_have_count(0)
        # Иванову: заявки 2 000 л, в цистерне по весам неизвестно → объём цистерны
        expect(desk.locator(".dcol[data-driver='1'] .loadtxt")).to_contain_text("из")
        desk.screenshot(path=SHOTS / "cab-dispatch.png", full_page=True)
        desk.locator(".dcol[data-driver='1'] .dname button").click()
        expect(desk.locator("#timeline li")).to_have_count(4)        # едет, на месте, две выгрузки
        desk.screenshot(path=SHOTS / "cab-timeline.png")
        desk.click("dialog button:has-text('Закрыть')")
        # Уведомление о событии водителя без перезагрузки
        desk.evaluate("pollLive()")
        desk.wait_for_timeout(300)
        assert sync({"type": "order_status", "order_id": ctx.db.q("SELECT id FROM orders WHERE driver_id=2")[0]["id"], "stage": "go"})["ok"] is False
        other = driver_token(public, "petrov")
        o2 = call(public, "/api/app/me", token=other)[1]["orders"][0]["id"]
        call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "g2", "type": "order_status", "order_id": o2, "stage": "go"}]}, other)
        desk.evaluate("pollLive()")
        expect(desk.locator("#toasts .toast-ev.go")).to_contain_text("Петров Пётр едет к клиенту")
        # Поиск, тёмная тема, компактные таблицы
        expect(desk.locator(".dcol[data-driver='2'] .dstate")).to_have_text("едет")      # доска обновилась сама
        desk.fill("#search", "9001112233")
        desk.press("#search", "Enter")
        expect(desk.locator("#search-results")).to_contain_text("Мария")
        expect(desk.locator("html")).to_have_class(re.compile(r"\bdark\b"))                 # тёмная тема — по умолчанию
        expect(desk.locator("#theme-dark")).to_have_attribute("aria-pressed", "true")
        desk.click("nav [data-tab=dispatch]")
        desk.screenshot(path=SHOTS / "cab-dispatch-dark.png")
        desk.click("#theme-light")
        expect(desk.locator("html")).not_to_have_class(re.compile(r"\bdark\b"))
        expect(desk.locator("#theme-light")).to_have_attribute("aria-pressed", "true")
        desk.screenshot(path=SHOTS / "cab-dispatch-light.png")
        desk.reload()                                                       # выбор запоминается
        expect(desk.locator("html")).not_to_have_class(re.compile(r"\bdark\b"))
        desk.click("#theme-dark")
        expect(desk.locator("html")).to_have_class(re.compile(r"\bdark\b"))
        mobile = browser.new_page(viewport={"width": 390, "height": 844})
        mobile.goto(public + "/logist")
        mobile.fill("#l-login", "olga")
        mobile.fill("#l-pass", "parol-logista")
        mobile.click("#l-enter")
        mobile.click("nav [data-tab=dispatch]")
        expect(mobile.locator("#board")).to_be_visible()
        assert mobile.evaluate("document.documentElement.scrollWidth") <= 390
        mobile.screenshot(path=SHOTS / "cab-dispatch-phone.png")
        # телефон: на главной разделы раскрыты плитками, на остальных — свёрнуты, раскрываются кнопкой
        expect(mobile.locator("nav [data-tab=map]")).to_be_hidden()
        mobile.click("nav .m-more")
        mobile.click("nav [data-tab=bases]")
        expect(mobile.locator("#base-now")).to_be_visible()
        assert mobile.evaluate("document.documentElement.scrollWidth") <= 390
        mobile.click("nav [data-tab=today]")
        expect(mobile.locator("nav [data-tab=map]")).to_be_visible()
        expect(mobile.locator("#today-free")).to_be_visible()
        assert mobile.evaluate("document.documentElement.scrollWidth") <= 390
        mobile.screenshot(path=SHOTS / "cab-today-phone.png", full_page=True)
        browser.close()
    assert errors == []
