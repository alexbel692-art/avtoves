"""АвтоВес 2: приложение водителя, кабинет логиста, сверка с весами, внешний порт.

Весы и светофоры заменены заглушкой; база, серверный код и интерфейсы — настоящие.
Запуск: python -m pytest tests
"""
import asyncio
import io
import calendar
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db import DB  # noqa: E402
from app.web import build_app, build_public_app  # noqa: E402
from app.weighing import DriverError  # noqa: E402

APP_HTML = ROOT / "android/app/src/main/assets/app.html"
SHOTS = Path(__file__).resolve().parent / "shots"
PASSWORD = "parol-voditelya"


class FakeScale:
    def __init__(self):
        self.weight = 0.0

    def snapshot(self):
        return {"connected": True, "weight": self.weight, "stable": True, "indicator_stable": True,
                "overload": False, "raw": []}


class FakeCtrl:
    """Вместо контроллера весовой: записывает взвешивание так же, как настоящий fix_by_driver."""

    def __init__(self, db, scale):
        self.db, self.scale, self.events = db, scale, []

    def event(self, text):
        self.events.append(text)

    def snapshot(self):
        return {"state": "idle", "state_text": "Весы свободны", "warning": "", "plate": None, "last": None,
                "driver_mode": True}

    def fix_by_driver(self, driver, plate, direction, wait_sec=25, trailer=""):
        if self.scale.weight < 400:
            raise DriverError("на весах нет машины")
        res = self.db.add_weighing(plate, None, self.scale.weight, None, False, "", 24, kind=direction,
                                   source="driver", driver=driver, trailer=trailer)
        if direction == "tare":                  # как настоящий контроллер: «пустой вес» становится тарой
            res["tare"] = self.db.set_tare_from_weighing(res["weighing_id"])
        return {**res, "plate": plate, "trailer": trailer, "weight": self.scale.weight, "snapshots": [],
                "ts": datetime.now().isoformat(timespec="seconds")}


class FakePusher:
    """Вместо Firebase: запоминает, что и кому отправлено."""

    def __init__(self):
        self.sent = []

    def ready(self):
        return True

    def send(self, tokens, title, body):
        self.sent.append((tuple(tokens), title, body))
        return []


class Ctx:
    sim = None
    cameras: list = []
    config_path = ""

    def __init__(self, tmp_path):
        (tmp_path / "snapshots").mkdir()
        self.cfg = {"data_dir": str(tmp_path), "server": {"port": 0, "api_token": "", "operator_password": "x$y$z"},
                    "gas": {"enabled": True, "density": 0.54}, "weighing": {"driver_mode": True},
                    "logist": {"tolerance_pct": 2, "tolerance_l": 100}}
        self.db = DB(tmp_path / "t.db")
        self.scale = FakeScale()
        self.ctrl = FakeCtrl(self.db, self.scale)
        self.pusher = FakePusher()


def serve(app):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    return server, f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"


def call(base, path, method="GET", body=None, token=None, raw=False):
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read()
            return resp.status, (data if raw else json.loads(data))
    except urllib.error.HTTPError as err:
        data = err.read()
        try:
            return err.code, json.loads(data)
        except ValueError:
            return err.code, data


@pytest.fixture
def env(tmp_path):
    ctx = Ctx(tmp_path)
    local_srv, local = serve(build_app(ctx))
    public_srv, public = serve(build_public_app(ctx))
    db = ctx.db
    db.save_vehicle({"plate": "Т100АА26", "kind": "tractor", "tare": 8000})
    db.save_vehicle({"plate": "АВ123477", "kind": "trailer", "tare": 7000, "tank_l": 45000})
    db.save_vehicle({"plate": "ВЕ567877", "kind": "trailer", "tare": 7500, "tank_l": 28000})
    # Администратор создаётся сам; логистов, менеджеров и водителей добавляет он
    ctx.admin = admin_token(ctx, public)
    assert call(public, "/api/logist/logists", "POST", {"login": "Olga", "password": "parol-logista", "name": "Ольга",
                                                         "role": "logist"}, ctx.admin)[0] == 200
    code, res = call(public, "/api/logist/login", "POST", {"login": "olga", "password": "parol-logista"})
    assert code == 200
    logist = res["token"]
    for name, login in (("Иванов Сергей", "ivanov"), ("Петров Пётр", "petrov")):
        assert call(public, "/api/logist/drivers", "POST", {"name": name, "login": login, "password": PASSWORD}, ctx.admin)[0] == 200
    call(public, "/api/logist/clients", "POST", {"name": "АГЗС Север", "legal": True, "legal_name": "ООО «Север»", "manager": "Анна"}, logist)
    call(public, "/api/logist/clients", "POST", {"name": "Свой склад", "legal": False}, logist)
    yield ctx, local, public, logist
    local_srv.should_exit = public_srv.should_exit = True


def admin_password(ctx):
    text = (Path(ctx.cfg["data_dir"]) / "admin-password.txt").read_text(encoding="utf-8")
    return re.search(r"Пароль: (\S+)", text).group(1)


def admin_token(ctx, public):
    code, res = call(public, "/api/logist/login", "POST", {"login": "admin", "password": admin_password(ctx)})
    assert code == 200, res
    return res["token"]


def driver_token(public, login="ivanov"):
    code, res = call(public, "/api/app/login", "POST", {"login": login, "password": PASSWORD})
    assert code == 200, res
    return res["token"]


def weigh(ctx, public, token, direction, weight, moment, trailer="АВ123477"):
    ctx.scale.weight = weight
    code, res = call(public, "/api/app/weigh", "POST",
                     {"plate": "Т100АА26", "trailer": trailer, "direction": direction}, token)
    assert code == 200, res
    # Взвешивания в тесте идут подряд; расставляем их по времени, как в жизни
    ts = moment.isoformat(timespec="seconds")
    trip = ctx.db.q("SELECT * FROM trips ORDER BY updated DESC, id DESC LIMIT 1")[0]
    column = "w2_ts" if trip["w2_ts"] else "w1_ts"
    ctx.db.x(f"UPDATE trips SET {column}=? WHERE id=?", (ts, trip["id"]))
    return res


def unload(public, token, uid, liters, moment, client=None, **extra):
    op = {"op_id": "o" + uid, "type": "unload", "id": uid, "plate": "Т100АА26", "trailer": "АВ123477",
          "liters": liters, "at": moment.astimezone().isoformat(), **(client or {"client_id": 1}), **extra}
    code, res = call(public, "/api/app/sync", "POST", {"ops": [op]}, token)
    assert code == 200
    return res["results"][0]


def test_public_port_exposes_only_driver_app_and_logist(env):
    ctx, local, public, logist = env
    # Светофоры, настройки, журнал и рабочее место оператора наружу не выходят вообще
    for path, method in (("/api/light", "POST"), ("/api/barrier", "POST"), ("/api/manual", "POST"), ("/api/fix", "POST"),
                         ("/api/settings", "GET"), ("/api/settings", "POST"), ("/api/state", "GET"), ("/api/trips", "GET"),
                         ("/api/vehicles", "GET"), ("/api/drivers", "GET"), ("/api/driver/login", "POST"),
                         ("/api/1c/trips", "GET"), ("/api/sim/drive", "POST"), ("/driver", "GET"),
                         ("/snapshots/x.jpg", "GET"), ("/login", "GET")):
        code, _ = call(public, path, method, {} if method == "POST" else None)
        assert code in (404, 405), (path, code)
    # Первого логиста нельзя создать из интернета
    assert call(public, "/api/logist/status")[1]["setup"] is False
    assert call(public, "/api/logist/setup", "POST", {"login": "x", "password": "12345678"})[0] == 403
    # Всё остальное требует входа
    for path in ("/api/app/me", "/api/logist/me", "/api/logist/report", "/api/logist/notices", "/api/logist/refs"):
        assert call(public, path)[0] == 401
    # В локальной сети рабочее место оператора по-прежнему закрыто паролем оператора
    assert call(local, "/api/state")[0] == 401
    assert call(local, "/api/light", "POST", {"side": "a", "state": "green"})[0] == 401


def test_logins_lockout_and_password_change(env):
    ctx, local, public, logist = env
    token = driver_token(public)
    assert call(public, "/api/app/me", token=token)[1]["driver"]["name"] == "Иванов Сергей"
    # Токен водителя не открывает кабинет логиста и наоборот
    assert call(public, "/api/logist/me", token=token)[0] == 401
    assert call(public, "/api/app/me", token=logist)[0] == 401
    for _ in range(5):
        assert call(public, "/api/app/login", "POST", {"login": "petrov", "password": "wrong"})[0] == 401
    assert call(public, "/api/app/login", "POST", {"login": "petrov", "password": PASSWORD})[0] == 429
    # Смена пароля и отключение водителя отзывают вход
    call(public, "/api/logist/drivers", "POST", {"id": 1, "name": "Иванов Сергей", "login": "ivanov", "password": "novyi-parol"}, ctx.admin)
    assert call(public, "/api/app/me", token=token)[0] == 401
    assert call(public, "/api/app/login", "POST", {"login": "ivanov", "password": "novyi-parol"})[0] == 200
    call(public, "/api/logist/drivers", "POST", {"id": 1, "name": "Иванов Сергей", "login": "ivanov", "active": False}, ctx.admin)
    assert call(public, "/api/app/login", "POST", {"login": "ivanov", "password": "novyi-parol"})[0] == 401
    # Короткий пароль не принимается; пароли в ответах не отдаются
    assert call(public, "/api/logist/drivers", "POST", {"name": "Новый", "login": "n", "password": "123"}, ctx.admin)[0] == 400
    assert "pass_hash" not in json.dumps(call(public, "/api/logist/refs", token=logist)[1])


def test_admin_is_separate_user(env):
    from app.logist import ensure_admin, init_db
    ctx, local, public, logist = env
    admin_file = Path(ctx.cfg["data_dir"]) / "admin-password.txt"
    assert admin_file.is_file() and "Логин: admin" in admin_file.read_text(encoding="utf-8")
    # Подсказка, где пароль администратора, — только в локальной сети
    assert call(local, "/api/logist/status")[1]["admin_file"] == str(admin_file)
    assert call(public, "/api/logist/status")[1]["admin_file"] == ""
    me = call(public, "/api/logist/me", token=ctx.admin)[1]
    assert (me["role"], me["admin"]) == ("admin", True)
    assert call(public, "/api/logist/me", token=logist)[1]["admin"] is False

    # Логист не добавляет пользователей и не видит подключения; свой пароль менять может
    for path, method, body in (("/api/logist/drivers", "POST", {"name": "x", "login": "x", "password": "12345678"}),
                               ("/api/logist/logists", "POST", {"login": "hack", "password": "12345678", "role": "admin"}),
                               ("/api/logist/stavtrack", "GET", None), ("/api/logist/routing", "GET", None),
                               ("/api/logist/appinfo", "GET", None), ("/api/logist/amocrm", "GET", None)):
        assert call(public, path, method, body, logist)[0] == 403, path
    assert [u["login"] for u in call(public, "/api/logist/logists", token=logist)[1]] == ["olga"]
    olga_id = call(public, "/api/logist/logists", token=logist)[1][0]["id"]
    res = call(public, "/api/logist/logists", "POST", {"id": olga_id, "password": "novyi-parol-logista"}, logist)[1]
    assert res["ok"] and res["token"]
    # Администратор не работает с заявками и заказами — это кабинет логиста
    for path in ("/api/logist/orders", "/api/logist/amo/leads", "/api/logist/report.xlsx"):
        assert call(public, path, token=ctx.admin)[0] == 403, path

    # Администратор видит всех и добавляет второго администратора
    assert [(u["login"], u["role"]) for u in call(public, "/api/logist/logists", token=ctx.admin)[1]] == [
        ("admin", "admin"), ("olga", "logist")]
    assert call(public, "/api/logist/logists", "POST", {"login": "boss", "name": "Начальник", "password": "parol-bossa",
                                                         "role": "admin"}, ctx.admin)[0] == 200
    boss = call(public, "/api/logist/login", "POST", {"login": "boss", "password": "parol-bossa"})[1]["token"]
    assert call(public, "/api/logist/stavtrack", token=boss)[0] == 200
    # Сменил пароль — файл с первым паролем удаляется
    admin_id = call(public, "/api/logist/logists", token=ctx.admin)[1][0]["id"]
    res = call(public, "/api/logist/logists", "POST", {"id": admin_id, "password": "svoi-parol-admina"}, ctx.admin)[1]
    assert res["ok"] and not admin_file.exists()
    assert call(public, "/api/logist/me", token=res["token"])[1]["role"] == "admin"

    # Забыли пароль: новый пароль администратору (deploy/admin-password.sh)
    login, password = ensure_admin(ctx.db, ctx.cfg["data_dir"], reset=True)
    assert login == "admin" and admin_file.is_file()
    assert call(public, "/api/logist/login", "POST", {"login": "admin", "password": password})[0] == 200
    # Старые «логисты-администраторы» после обновления — обычные логисты
    ctx.db.x("UPDATE logists SET admin=1 WHERE login='olga'")
    init_db(ctx.db)
    assert ctx.db.q("SELECT admin FROM logists WHERE login='olga'")[0]["admin"] == 0
    assert ensure_admin(ctx.db, ctx.cfg["data_dir"]) is None     # администратор уже есть — второй не создаётся


def test_weighing_unloads_and_reconciliation(env):
    ctx, local, public, logist = env
    token = driver_token(public)
    t0 = datetime.now() - timedelta(hours=10)
    # Приехал пустой (15 000 кг = тара сцепки), залился, уехал с 13 500 кг газа = 25 000 л
    weigh(ctx, public, token, "arrival", 15000, t0)
    res = weigh(ctx, public, token, "departure", 28500, t0 + timedelta(hours=1))
    assert res["gas"]["liters"] == 25000
    me = call(public, "/api/app/me", token=token)[1]
    assert me["plate"] == "Т100АА26" and me["trailer"] == "АВ123477"
    assert me["road"]["left_l"] == 25000 and me["tanks"]["АВ123477"] == 45000

    assert unload(public, token, "u1", "15000,5", t0 + timedelta(hours=2))["ok"]
    assert unload(public, token, "u1", "15000,5", t0 + timedelta(hours=2))["ok"]       # повтор не задваивает
    assert unload(public, token, "u2", 9799.5, t0 + timedelta(hours=3), {"client_name": "ИП Смирнов"})["ok"]
    assert not unload(public, token, "u3", -5, t0 + timedelta(hours=3))["ok"]
    assert not unload(public, driver_token(public, "petrov"), "u1", 5, t0 + timedelta(hours=3))["ok"]
    assert call(public, "/api/app/me", token=token)[1]["road"]["left_l"] == 200

    # Вернулся с 54 кг газа (100 л): по весам отвёз 24 900 л, водитель записал 24 800 — в допуске
    weigh(ctx, public, token, "arrival", 15054, t0 + timedelta(hours=5))
    assert call(public, "/api/app/me", token=token)[1]["road"] is None
    day = t0.strftime("%Y-%m-%d")
    q = f"?from={day}&to={datetime.now():%Y-%m-%d}"
    [leg] = call(public, "/api/logist/legs" + q, token=logist)[1]
    assert (leg["out_l"], leg["in_l"], leg["scale_l"], leg["driver_l"], leg["diff_l"], leg["status"]) == \
        (25000, 100, 24900, 24800.0, 100, "ok")

    # Вторая поездка: по весам отвёз 24 900 л, а записал только 20 000 — расхождение
    weigh(ctx, public, token, "departure", 28554, t0 + timedelta(hours=6))
    unload(public, token, "u4", 20000, t0 + timedelta(hours=7))
    weigh(ctx, public, token, "arrival", 15108, t0 + timedelta(hours=8))
    legs = call(public, "/api/logist/legs" + q, token=logist)[1]
    assert [g["status"] for g in legs] == ["bad", "ok"] and legs[0]["diff_l"] == 4900

    notices = call(public, "/api/logist/notices", token=logist)[1]
    assert [g["diff_l"] for g in notices["legs"]] == [4900]
    assert [n["name"] for n in notices["new_clients"]] == ["ИП Смирнов"]
    assert {i["id"]: i["client"] for i in notices["invoices"]} == {"u1": "ООО «Север»", "u4": "ООО «Север»"}
    assert notices["count"] == 4 and call(public, "/api/logist/me", token=logist)[1]["notices"] == 4

    # Счёт: отметить, повтор отклоняется, вернуть
    assert call(public, "/api/logist/invoices/u1/done", "POST", token=logist)[0] == 200
    assert call(public, "/api/logist/invoices/u1/done", "POST", token=logist)[0] == 409
    done = call(public, "/api/logist/notices?invoices=done", token=logist)[1]["invoices"]
    assert done[0]["id"] == "u1" and done[0]["invoiced_by"] == "Ольга"
    # Новый клиент оказался юрлицом: счёт появляется и по уже записанной выгрузке
    call(public, "/api/logist/clients", "POST", {"id": 3, "name": "ИП Смирнов", "legal": True, "manager": "Пётр"}, logist)
    notices = call(public, "/api/logist/notices", token=logist)[1]
    assert {i["id"] for i in notices["invoices"]} == {"u2", "u4"} and notices["new_clients"] == []
    # Расхождение разобрано
    call(public, f"/api/logist/legs/{legs[0]['id']}/done", "POST", token=logist)
    assert call(public, "/api/logist/notices", token=logist)[1]["legs"] == []

    # Отчёт и Excel
    rep = call(public, "/api/logist/report" + q, token=logist)[1]
    assert rep["total"] == 44800.0 and rep["count"] == 3
    assert {r["name"]: r["liters"] for r in rep["by_client"]} == {"АГЗС Север": 35000.5, "ИП Смирнов": 9799.5}
    from openpyxl import load_workbook
    code, data = call(public, "/api/logist/report.xlsx" + q, token=logist, raw=True)
    book = load_workbook(io.BytesIO(data))
    assert book["Итого"]["B2"].value == 44800 and book["Сверка с весами"]["M2"].value == "расхождение"

    # Логист исправил выгрузку: расхождение уходит; водитель не может удалить выгрузку со счётом
    assert call(public, "/api/logist/unloads/u4", "PATCH", {"liters": 24850}, logist)[0] == 200
    assert call(public, "/api/logist/legs" + q, token=logist)[1][0]["status"] == "ok"
    res = call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "d", "type": "delete", "unload_id": "u1"}]}, token)[1]
    assert not res["results"][0]["ok"] and "счёт" in res["results"][0]["error"]


def test_weigh_errors_and_other_trailer(env):
    ctx, local, public, logist = env
    token = driver_token(public)
    ctx.scale.weight = 0
    code, res = call(public, "/api/app/weigh", "POST", {"plate": "Т100АА26", "trailer": "АВ123477", "direction": "arrival"}, token)
    assert code == 409 and "нет машины" in res["error"]
    assert call(public, "/api/app/weigh", "POST", {"plate": "Т100АА26", "direction": "sideways"}, token)[0] == 400
    assert call(public, "/api/app/photo/../../t.db?t=" + token)[0] in (400, 404)
    assert call(public, "/api/app/photo/2026-01-01/x.jpg?t=bad")[0] == 401
    # Вернулся с другим прицепом: сравнивать нельзя, расхождением это не считается
    t0 = datetime.now() - timedelta(hours=5)
    weigh(ctx, public, token, "arrival", 15000, t0)
    weigh(ctx, public, token, "departure", 28500, t0 + timedelta(hours=1))
    weigh(ctx, public, token, "arrival", 15500, t0 + timedelta(hours=3), trailer="ВЕ567877")
    legs = call(public, f"/api/logist/legs?from={t0:%Y-%m-%d}&to={datetime.now():%Y-%m-%d}", token=logist)[1]
    assert legs[-1]["status"] == "unknown"
    assert call(public, "/api/logist/notices", token=logist)[1]["legs"] == []


def test_driver_app_and_logist_cabinet_in_browser(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    SHOTS.mkdir(exist_ok=True)
    nb = " "
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # 360×720 при плотности 3 — снимки 1080×2160 подходят для страницы приложения в Google Play
        phone = browser.new_context(viewport={"width": 360, "height": 720}, device_scale_factor=3, locale="ru-RU")

        def store_shot(name, top="body"):
            # без всплывающих подсказок; нужный блок — у верхнего края экрана
            page.evaluate("""sel => { document.querySelectorAll('.toast').forEach(t => t.remove());
              const n = document.querySelector(sel); window.scrollTo(0, n === document.body ? 0 : n.getBoundingClientRect().top + scrollY - 12); }""", top)
            page.screenshot(path=SHOTS / "play" / name)
        (SHOTS / "play").mkdir(exist_ok=True)
        page = phone.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", "wrong-password")
        page.click("#enter")
        expect(page.locator(".error")).to_contain_text("Неверный логин")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        expect(page.locator("#no-vehicle")).to_be_visible()

        # Выбор тягача и прицепа, затем взвешивание через интернет
        page.click("#go-weigh")
        page.click("button.pick:has-text('Т100АА26')")
        page.click("button.pick:has-text('АВ123477')")
        page.click("#back")
        ctx.scale.weight = 15000
        page.click("#go-weigh")
        expect(page.locator("#live-weight")).to_have_text(f"15{nb}000 кг")
        page.screenshot(path=SHOTS / "weigh.png")
        store_shot("2-vzveshivanie.png")
        page.click("#arrival")
        expect(page.locator("#fixed-weight")).to_have_text(f"15{nb}000 кг")
        page.click("#back")
        ctx.scale.weight = 28500
        page.click("#go-weigh")
        page.click("#departure")
        expect(page.locator(".info")).to_contain_text(f"25{nb}000 л")
        page.click("#back")
        expect(page.locator("#left .v")).to_have_text(f"25{nb}000л")

        # Выгрузка; без связи остаётся в телефоне и считается в остатке
        page.click("#new-unload")
        page.select_option("#client", label="АГЗС Север")
        page.fill("#liters", "15000,5")
        page.click("#save-unload")
        expect(page.locator("#total")).to_have_text(f"15{nb}000,5")
        expect(page.locator("#state")).to_have_text("Все записи отправлены")
        expect(page.locator("#left .v")).to_have_text(f"10{nb}000л")
        phone.route("**/api/**", lambda route: route.abort())
        page.click("#new-unload")
        page.select_option("#client", "__new")
        page.fill("#client-new", "ИП Смирнов")
        page.click("#all-left")
        page.click("#save-unload")
        expect(page.locator("#state")).to_contain_text("Не отправлено записей: 1")
        expect(page.locator("#left .v")).to_have_text("0л")
        page.screenshot(path=SHOTS / "app.png", full_page=True)
        page.reload()
        expect(page.locator("#total")).to_have_text(f"25{nb}000,5")
        phone.unroute("**/api/**")
        page.reload()
        expect(page.locator("#state")).to_have_text("Все записи отправлены")
        assert len(ctx.db.q("SELECT 1 FROM unloads")) == 2

        # Логист присылает заказ частному лицу: он появляется в приложении, водитель отмечает оплату
        call(public, "/api/logist/clients", "POST", {"name": "Петров И. И.", "kind": "private", "address": "с. Южное, ул. Мира, 5"}, logist)
        call(public, "/api/logist/orders", "POST", {"client_id": 4, "liters": 500, "driver_id": 1, "day": datetime.now().strftime("%Y-%m-%d")}, logist)
        page.evaluate("window.dispatchEvent(new Event('online'))")
        expect(page.locator("#orders")).to_contain_text("с. Южное, ул. Мира, 5")
        expect(page.locator(".toast")).to_contain_text("Новый заказ")
        store_shot("1-zakazy.png")
        page.screenshot(path=SHOTS / "orders.png", full_page=True)
        page.click("#orders .order-done")
        assert page.input_value("#liters") == "500"
        store_shot("3-vygruzka.png")
        page.click("#save-unload")
        expect(page.locator("#unload-error")).to_contain_text("оплатил ли клиент")
        page.click("#pay-unpaid")
        page.click("#save-unload")
        page.click("#dialog-yes")       # больше остатка по весам: подтверждаем
        expect(page.locator("#orders")).to_have_count(0)
        expect(page.locator("#state")).to_have_text("Все записи отправлены")
        assert ctx.db.q("SELECT paid FROM unloads WHERE order_id IS NOT NULL")[0]["paid"] == "no"
        assert errors == []

        # Кабинет логиста на внешнем порту
        desk = browser.new_page(viewport={"width": 1280, "height": 900}, accept_downloads=True)
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        # Логист начинает с экрана «Сегодня»; сводка — отдельный раздел
        expect(desk.locator("main h1")).to_have_text("Сегодня")
        desk.click("nav [data-tab=home]")
        # Сводка: показатели и диаграммы
        expect(desk.locator("main h1")).to_have_text("Сводка")
        expect(desk.locator("#tiles")).to_contain_text("Ждут счёта")
        expect(desk.locator("#chart-days path.bar")).to_have_count(calendar.monthrange(datetime.now().year, datetime.now().month)[1])
        expect(desk.locator("#chart-clients .fill")).to_have_count(3)
        expect(desk.locator("#chart-drivers .name")).to_have_text(["Иванов Сергей"])
        desk.locator("#chart-days .hit").nth(datetime.now().day - 1).hover()
        expect(desk.locator(".tip")).to_contain_text("выгрузок: 3")
        desk.screenshot(path=SHOTS / "home.png")
        desk.click("#tiles button:has-text('Ждут счёта')")       # плитка ведёт в нужный раздел
        expect(desk.locator("main h1")).to_have_text("Уведомления")
        expect(desk.locator("nav [data-tab=notices]")).to_have_text("Уведомления (3)")
        expect(desk.locator("#unpaid")).to_contain_text("Петров И. И.")
        expect(desk.locator("#new-clients")).to_contain_text("ИП Смирнов")
        expect(desk.locator("#invoices tbody tr")).to_have_count(1)
        expect(desk.locator("#inv-card .seg button").first).to_have_text("Ждут счёта (1)")
        desk.screenshot(path=SHOTS / "notices.png", full_page=True)
        desk.click("#new-clients button:has-text('ИП Смирнов')")
        desk.select_option("dialog select[name=kind]", "legal")
        desk.click("dialog button[type=submit]")
        expect(desk.locator("#invoices tbody tr")).to_have_count(2)
        desk.locator("#invoices tr:has-text('ООО «Север»') button").click()
        expect(desk.locator("#invoices tbody tr")).to_have_count(1)
        desk.click("nav [data-tab=orders]")
        expect(desk.locator("#orders")).to_contain_text("не оплачено")
        desk.click("#add-order")
        desk.select_option("dialog select[name=client_id]", label="АГЗС Север")
        desk.fill("dialog input[name=liters]", "7000")
        desk.select_option("dialog select[name=driver_id]", label="Петров Пётр")
        desk.click("dialog button[type=submit]")
        expect(desk.locator("#orders tbody tr")).to_have_count(2)
        desk.screenshot(path=SHOTS / "orders-desk.png")
        desk.click("nav [data-tab=weighings]")
        expect(desk.locator("#weighings tbody tr")).to_have_count(2)
        desk.screenshot(path=SHOTS / "weighings.png")
        desk.click("nav [data-tab=report]")
        expect(desk.locator("#r-total")).to_have_text(f"25{nb}500,5")
        with desk.expect_download() as dl:
            desk.click("#xlsx")
        assert dl.value.suggested_filename.endswith(".xlsx")
        desk.click(".rep-g[data-group=client]")                  # разбивка по клиентам раскрывается по нажатию
        expect(desk.locator("#rep-break")).to_be_visible()
        desk.screenshot(path=SHOTS / "report.png", full_page=True)
        desk.fill("#r-from", "2001-01-01")
        desk.fill("#r-to", "2001-01-02")
        expect(desk.locator("#r-empty")).to_contain_text("Нет выгрузок за выбранный период")
        desk.screenshot(path=SHOTS / "report-empty.png")
        desk.click("nav [data-tab=legs]")
        expect(desk.locator("#legs")).to_contain_text("В рейсе")
        expect(desk.locator("#legs-kpis")).to_contain_text("Поездок")
        desk.screenshot(path=SHOTS / "legs.png")
        desk.route("https://tile.openstreetmap.org/**", lambda route: route.abort())
        desk.click("nav [data-tab=map]")
        expect(desk.locator("#fleet")).to_contain_text("Ставтрэк не подключён")
        desk.click("nav [data-tab=orders]")
        desk.click("#calc-route")
        desk.click("dialog button[type=submit]")
        expect(desk.locator("dialog .error")).to_contain_text("Нет координат адреса")
        desk.click("dialog button:has-text('Отмена')")
        desk.click("nav [data-tab=legs]")
        expect(desk.locator("#legs thead")).to_contain_text("Топливо, л")
        assert desk.evaluate("(() => { const b = document.querySelector('#legs').parentNode; return b.scrollWidth - b.clientWidth; })()") <= 1
        # У логиста нет пользователей и подключений — только свой пароль
        for hidden in ("drivers", "stavtrack", "routing", "amocrm", "driverapp", "clients"):
            expect(desk.locator(f"nav [data-tab={hidden}]")).to_have_count(0)
        desk.click("nav [data-tab=logists]")
        expect(desk.locator("main h1")).to_have_text("Мой пароль")
        expect(desk.locator("#logists tbody tr")).to_have_count(1)
        expect(desk.locator("#add-logist")).to_have_count(0)

        # Администратор: только пользователи и подключения
        desk.click("#logout")
        desk.fill("#l-login", "admin")
        desk.fill("#l-pass", admin_password(ctx))
        desk.click("#l-enter")
        expect(desk.locator("aside .brand small")).to_have_text("Администратор")
        expect(desk.locator("main h1")).to_have_text("Сотрудники")
        expect(desk.locator("nav button[data-tab]")).to_have_text(["Сотрудники", "Водители", "amoCRM", "Ставтрэк",
                                                         "Маршруты", "Приложение водителя", "Копии базы", "Журнал изменений"])
        expect(desk.locator("#logists tbody tr")).to_have_count(2)
        expect(desk.locator("#logists")).to_contain_text("Администратор")
        desk.click("nav [data-tab=drivers]")
        expect(desk.locator("#drivers tbody tr")).to_have_count(2)
        desk.click("nav [data-tab=routing]")
        expect(desk.locator("#routing-state")).to_contain_text("Не задан")
        desk.click("nav [data-tab=stavtrack]")
        expect(desk.locator("#st-state")).to_have_text("Выключено")
        desk.click("#st-check")
        expect(desk.locator("#st-error")).to_contain_text("логин и пароль")
        desk.click("#st-setup")
        expect(desk.locator("dialog input[name=url]")).to_have_value("https://wiafleet.online/api")
        desk.click("dialog button:has-text('Отмена')")
        desk.screenshot(path=SHOTS / "admin.png")
        small = browser.new_page(viewport={"width": 390, "height": 800})
        small.goto(public + "/logist")
        assert small.evaluate("document.documentElement.scrollWidth") <= 390
        assert errors == []
        browser.close()


def wait_push(ctx, n):
    for _ in range(100):
        if len(ctx.pusher.sent) >= n:
            return ctx.pusher.sent
        time.sleep(0.02)
    raise AssertionError(ctx.pusher.sent)


def test_orders_payment_and_manager_cabinet(env):
    ctx, local, public, logist = env
    token = driver_token(public)
    other = driver_token(public, "petrov")
    day = datetime.now().strftime("%Y-%m-%d")
    # Менеджеры и клиенты: частное лицо у Анны, юрлицо у Бориса
    for name, login in (("Анна", "anna"), ("Борис", "boris")):
        assert call(public, "/api/logist/logists", "POST", {"name": name, "login": login, "password": "parol-menedzhera", "role": "manager"}, ctx.admin)[0] == 200
    managers = {m["login"]: m["id"] for m in call(public, "/api/logist/refs", token=logist)[1]["managers"]}
    call(public, "/api/logist/clients", "POST", {"name": "Петров И. И.", "kind": "private", "address": "с. Южное, ул. Мира, 5", "manager_id": managers["anna"]}, logist)
    call(public, "/api/logist/clients", "POST", {"id": 1, "name": "АГЗС Север", "kind": "legal", "legal_name": "ООО «Север»", "manager_id": managers["boris"]}, logist)
    private_id = [c["id"] for c in call(public, "/api/logist/refs", token=logist)[1]["clients"] if c["name"] == "Петров И. И."][0]

    # Заказ водителю: уведомление уходит на его телефон, адрес берётся у клиента
    call(public, "/api/app/push-token", "POST", {"token": "phone-ivanov"}, token)
    code, res = call(public, "/api/logist/orders", "POST", {"client_id": private_id, "liters": 500, "driver_id": 1, "day": day, "note": "Позвонить заранее"}, logist)
    assert code == 200
    order_id = res["id"]
    call(public, "/api/logist/orders", "POST", {"client_id": 1, "liters": 12000, "driver_id": 1, "day": day}, logist)
    sent = wait_push(ctx, 2)
    assert sent[0] == (("phone-ivanov",), "Новый заказ", "Петров И. И.: 500 л. с. Южное, ул. Мира, 5")
    me = call(public, "/api/app/me", token=token)[1]
    assert [(o["client"], o["liters"], o["address"], bool(o["private"])) for o in me["orders"]] == [
        ("Петров И. И.", 500.0, "с. Южное, ул. Мира, 5", True), ("АГЗС Север", 12000.0, "", False)]
    assert call(public, "/api/app/me", token=other)[1]["orders"] == []

    def sync(tok, op):
        return call(public, "/api/app/sync", "POST", {"ops": [{"op_id": "x", **op}]}, tok)[1]["results"][0]

    base = {"type": "unload", "plate": "Т100АА26", "trailer": "АВ123477", "liters": 480}
    # Чужой заказ выполнить нельзя; у частного лица нужно отметить оплату
    assert not sync(other, {**base, "id": "z1", "order_id": order_id, "paid": True})["ok"]
    res = sync(token, {**base, "id": "p1", "order_id": order_id})
    assert not res["ok"] and "оплатил" in res["error"]
    assert sync(token, {**base, "id": "p1", "order_id": order_id, "paid": False})["ok"]
    assert sync(token, {**base, "id": "p1", "order_id": order_id, "paid": False})["ok"]
    # Второй заказ не получился
    second = me["orders"][1]["id"]
    assert sync(token, {"type": "order_fail", "order_id": second, "reason": "Закрыто"})["ok"]
    assert call(public, "/api/app/me", token=token)[1]["orders"] == []
    orders = call(public, f"/api/logist/orders?from={day}&to={day}", token=logist)[1]
    assert [(o["status"], o["fact"], o["paid"], o["reason"]) for o in orders] == [("done", 480.0, "no", ""), ("failed", None, None, "Закрыто")]

    # Логист видит неоплату и невыполненный заказ; заказ можно отправить заново, выполненный менять нельзя
    notices = call(public, "/api/logist/notices", token=logist)[1]
    assert [u["id"] for u in notices["unpaid"]] == ["p1"] and notices["unpaid"][0]["manager"] == "Анна"
    assert [o["reason"] for o in notices["failed_orders"]] == ["Закрыто"]
    assert call(public, "/api/logist/orders", "POST", {"id": order_id, "client_id": private_id, "liters": 1, "driver_id": 1, "day": day}, logist)[0] == 400
    assert call(public, f"/api/logist/orders/{order_id}/cancel", "POST", token=logist)[0] == 400
    assert call(public, "/api/logist/orders", "POST", {"id": second, "client_id": 1, "liters": 12000, "driver_id": 2, "day": day}, logist)[0] == 200
    assert len(call(public, "/api/app/me", token=other)[1]["orders"]) == 1
    assert call(public, f"/api/logist/orders/{second}/cancel", "POST", token=logist)[0] == 200
    assert call(public, "/api/app/me", token=other)[1]["orders"] == []

    # Кабинет менеджера: только свои клиенты, только оплаты и счета
    anna = call(public, "/api/logist/login", "POST", {"login": "anna", "password": "parol-menedzhera"})[1]["token"]
    boris = call(public, "/api/logist/login", "POST", {"login": "boris", "password": "parol-menedzhera"})[1]["token"]
    sync(token, {**base, "id": "l1", "client_id": 1, "liters": 9000})
    me_a = call(public, "/api/logist/me", token=anna)[1]
    assert me_a["role"] == "manager" and me_a["notices"] == 1
    n_a = call(public, "/api/logist/notices", token=anna)[1]
    assert [u["id"] for u in n_a["unpaid"]] == ["p1"] and n_a["invoices"] == [] and n_a["legs"] == []
    n_b = call(public, "/api/logist/notices", token=boris)[1]
    assert n_b["unpaid"] == [] and [i["id"] for i in n_b["invoices"]] == ["l1"]
    assert {u["id"] for u in call(public, "/api/logist/report", token=anna)[1]["unloads"]} == {"p1"}
    assert [c["name"] for c in call(public, "/api/logist/refs", token=anna)[1]["clients"]] == ["Петров И. И."]
    for path, method, body in (("/api/logist/orders", "GET", None), ("/api/logist/legs", "GET", None),
                               ("/api/logist/weighings", "GET", None), ("/api/logist/unloads/p1", "DELETE", None),
                               ("/api/logist/clients", "POST", {"name": "x"}), ("/api/logist/drivers", "POST", {"name": "x", "login": "x", "password": "12345678"}),
                               ("/api/logist/logists", "POST", {"login": "hack", "password": "12345678"})):
        assert call(public, path, method, body, anna)[0] == 403, path
    assert len(call(public, "/api/logist/logists", token=anna)[1]) == 1
    # Чужую оплату и чужой счёт отметить нельзя, свои можно
    assert call(public, "/api/logist/unloads/p1/paid", "POST", token=boris)[0] == 403
    assert call(public, "/api/logist/invoices/l1/done", "POST", token=anna)[0] == 403
    assert call(public, "/api/logist/unloads/p1/paid", "POST", token=anna)[0] == 200
    assert call(public, "/api/logist/unloads/p1/paid", "POST", token=anna)[0] == 409
    assert call(public, "/api/logist/invoices/l1/done", "POST", token=boris)[0] == 200
    assert call(public, "/api/logist/me", token=anna)[1]["notices"] == 0
    row = ctx.db.q("SELECT paid, paid_by FROM unloads WHERE id='p1'")[0]
    assert (row["paid"], row["paid_by"]) == ("yes", "Анна")


def test_weighing_photos_in_cabinet(env):
    ctx, local, public, logist = env
    token = driver_token(public)
    day = datetime.now().strftime("%Y-%m-%d")
    folder = Path(ctx.cfg["data_dir"]) / "snapshots" / day
    folder.mkdir()
    for name in ("120000_cam1.jpg", "120000_cam2.jpg"):
        (folder / name).write_bytes(b"\xff\xd8jpeg")
    weigh(ctx, public, token, "arrival", 15000, datetime.now())
    ctx.db.x("UPDATE weighings SET snapshots=?", (f"{day}/120000_cam1.jpg;{day}/120000_cam2.jpg",))
    [w] = call(public, f"/api/logist/weighings?from={day}&to={day}", token=logist)[1]
    assert w["kind"] == "arrival" and w["driver"] == "Иванов Сергей" and len(w["photos"]) == 2
    code, data = call(public, w["photos"][1], raw=True)
    assert code == 200 and data == b"\xff\xd8jpeg"
    assert call(public, w["photos"][0].split("?")[0] + "?t=" + token)[0] == 401
    assert call(public, f"/api/logist/photo/{day}/../../t.db?t={logist}")[0] in (400, 404)


class FakeWiaFleet:
    """Вместо Ставтрэка: те же адреса и формат ответов, что в его описании API."""

    def __init__(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse, Response
        from starlette.routing import Route
        self.fuel = 400.0
        self.age_min = 0
        self.lpg = 63.46
        self.expire_once = False
        self.logins = 0

        def authed(request):
            if self.expire_once:
                self.expire_once = False
                return False
            return request.headers.get("authorization") == f"Bearer tok{self.logins}"

        async def token(request):
            b = await request.json()
            if b != {"email": "ves@example.ru", "password": "st-parol"}:
                return Response("bad", 401)
            self.logins += 1
            return JSONResponse({"token": {"token": f"tok{self.logins}", "refreshToken": "r", "exp": "2030-01-01T00:00:00Z"}})

        async def devices(request):
            if not authed(request):
                return Response("", 401)
            return JSONResponse([{"id": 11, "name": "Вольво T100AA26"}, {"id": 12, "name": "Легковая"},
                                 {"id": 13, "name": "Бочка АВ1234 77"}])

        async def sensors(request):
            if not authed(request):
                return Response("", 401)
            if request.path_params["d"] == 13:
                return JSONResponse([{"id": 9, "deviceId": 13, "name": "Уровень ППМ", "type": "arbitrary", "param": "lls1", "unit": "%"},
                                     {"id": 10, "deviceId": 13, "name": "Плотность", "type": "arbitrary", "param": "dens"}])
            if request.path_params["d"] != 11:
                return JSONResponse([])
            return JSONResponse([{"id": 5, "deviceId": 11, "name": "ДУТ бак", "type": "fuel", "param": "fuel1", "unit": "л", "orderId": 1},
                                 # в Ставтрэке объём газа в цистерне тоже заведён с типом «топливо» — в ДУТ он не входит
                                 {"id": 8, "deviceId": 11, "name": "Объем жидкости, м3", "type": "fuel", "param": "vol", "visible": False},
                                 # и ещё один «топливный» датчик, который на деле повторяет объём газа (другое название)
                                 {"id": 14, "deviceId": 11, "name": "ДУТ 2", "type": "fuel", "param": "lls2", "visible": False},
                                 {"id": 15, "deviceId": 11, "name": "Объем СУГ, л", "type": "arbitrary", "param": "lpgv", "visible": False},
                                 {"id": 6, "deviceId": 11, "name": "Зажигание", "type": "ignition", "param": "ign", "orderId": 2},
                                 {"id": 7, "deviceId": 11, "name": "Служебный", "type": "voltage", "param": "pwr", "visible": False}])

        async def positions(request):
            if not authed(request):
                return Response("", 401)
            when = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=self.age_min)
            mine = {"deviceId": 11, "deviceTime": when.isoformat(timespec="seconds") + "Z", "latitude": 45.04,
                    "longitude": 41.97, "speed": 62.4, "address": "Ставрополь, ул. Ленина",
                    "sensorsAttributes": {"ДУТ бак": self.fuel, "Зажигание": True, "Объем жидкости, м3": 361.55, "ДУТ 2": 1887.63, "Объем СУГ, л": 1887.63}}
            other = {"deviceId": 12, "deviceTime": "2026-01-01T00:00:00Z", "latitude": 45.3, "longitude": 42.5,
                     "sensorsAttributes": {}}
            barrel = {"deviceId": 13, "deviceTime": mine["deviceTime"], "latitude": 45.04, "longitude": 41.97,
                      "sensorsAttributes": {"Уровень ППМ": self.lpg, "Плотность": -6.8e26, "user_param4_4": 1}}
            if "deviceIds" not in request.query_params:
                return JSONResponse([mine, other, barrel])
            if request.query_params["deviceIds"] == "13":
                return JSONResponse([barrel])
            if request.query_params["deviceIds"] != "11":
                return JSONResponse([other])
            when = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=self.age_min)
            return JSONResponse([{"deviceId": 11, "deviceTime": when.isoformat(timespec="seconds") + "Z",
                                  "latitude": 45.0, "longitude": 42.0,
                                  "sensorsAttributes": {"ДУТ бак": self.fuel, "Зажигание": True, "Объем жидкости, м3": 361.55, "ДУТ 2": 1887.63, "Объем СУГ, л": 1887.63}}])

        app = Starlette(routes=[Route("/api/session/token", token, methods=["POST"]), Route("/api/devices", devices),
                                Route("/api/devices/{d:int}/sensors", sensors), Route("/api/positions", positions)])
        self.server, base = serve(app)
        self.url = base + "/api"


def wait_fuel(ctx, n):
    for _ in range(150):
        rows = ctx.db.q("SELECT * FROM weigh_fuel ORDER BY weighing_id")
        if len(rows) >= n:
            return rows
        time.sleep(0.02)
    raise AssertionError(rows)


def test_fuel_sensor_from_stavtrack_corrects_reconciliation(env):
    ctx, local, public, logist = env
    fake = FakeWiaFleet()
    token = driver_token(public)
    cfg = {"enabled": True, "url": fake.url, "email": "ves@example.ru", "password": "wrong", "fuel_density": "0,84", "max_age_min": 15}
    # Неверный пароль: понятная ошибка; пароль обратно не отдаётся; менеджеру и водителю настройки закрыты
    res = call(public, "/api/logist/stavtrack", "POST", cfg, ctx.admin)[1]
    assert res["password_set"] is True and "password" not in res
    code, res = call(public, "/api/logist/stavtrack/check", token=ctx.admin)
    assert code == 502 and "логин или пароль" in res["error"]
    assert call(public, "/api/logist/stavtrack", token=token)[0] == 401
    call(public, "/api/logist/stavtrack", "POST", {**cfg, "password": "st-parol"}, ctx.admin)
    check = call(public, "/api/logist/stavtrack/check", token=ctx.admin)[1]
    assert "vehicles" in check, check
    assert check["vehicles"] == [
        {"plate": "АВ123477", "kind": "trailer", "device": "Бочка АВ1234 77", "device_id": 13, "liters": None, "age_s": check["vehicles"][0]["age_s"],
         "note": "", "parts": [], "readings": [{"name": "Уровень ППМ", "type": "arbitrary", "value": 63.46, "unit": "%"}, {"name": "Плотность", "type": "arbitrary", "value": None, "unit": ""}], "sensors": ["user_param4_4", "Плотность", "Уровень ППМ"], "linked": False},
        {"plate": "Т100АА26", "kind": "tractor", "device": "Вольво T100AA26", "device_id": 11, "liters": 400.0, "age_s": check["vehicles"][1]["age_s"],
         "note": "", "parts": [{"name": "ДУТ бак", "value": 400.0, "use": True, "why": ""},
                               {"name": "Объем жидкости, м3", "value": 361.55, "use": False, "why": "датчик цистерны (по названию)"},
                               {"name": "ДУТ 2", "value": 1887.63, "use": False, "why": "повторяет «Объем СУГ, л» — это цистерна"}],
         "readings": [{"name": "ДУТ бак", "type": "fuel", "value": 400.0, "unit": "л"}, {"name": "Зажигание", "type": "ignition", "value": True, "unit": ""}],
         "sensors": ["ДУТ 2", "ДУТ бак", "Зажигание", "Объем СУГ, л", "Объем жидкости, м3"], "linked": False}]

    t0 = datetime.now() - timedelta(hours=6)
    weigh(ctx, public, token, "arrival", 15000, t0)
    fake.expire_once = True                      # токен истёк: программа входит заново сама
    weigh(ctx, public, token, "departure", 28500, t0 + timedelta(hours=1))      # 25 000 л газа, в баке 400 л
    assert [r["liters"] for r in wait_fuel(ctx, 2)] == [400.0, 400.0]
    unload(public, token, "f1", 24000, t0 + timedelta(hours=2), {"client_id": 2})
    # За рейс сожгли 100 л солярки (84 кг): без поправки весы приписали бы это газу
    fake.fuel = 300.0
    weigh(ctx, public, token, "arrival", 15456 - 84, t0 + timedelta(hours=4))
    wait_fuel(ctx, 3)
    q = f"?from={t0:%Y-%m-%d}&to={datetime.now():%Y-%m-%d}"
    [leg] = call(public, "/api/logist/legs" + q, token=logist)[1]
    assert (leg["fuel_out"], leg["fuel_in"], leg["fuel_fix_l"]) == (400.0, 300.0, 156)
    # Газ при каждом взвешивании — за вычетом топлива в баках (в таре топлива нет): 400 л × 0,84 = 336 кг
    assert (leg["out_l"], leg["in_l"], leg["scale_l"], leg["diff_l"], leg["status"]) == (24378, 222, 24156, 156, "ok")
    ws = call(public, "/api/logist/weighings" + q, token=logist)[1]
    assert [w["fuel"] for w in ws] == [300.0, 400.0, 400.0]
    assert [w["gas"] for w in ws] == [{"kg": 120.0, "l": 222, "fuel_counted": True},
                                      {"kg": 13164.0, "l": 24378, "fuel_counted": True},
                                      {"kg": -336.0, "l": -622, "fuel_counted": True}]   # тара здесь взвешена с баком
    # Датчики СУГ машины и её бочки записаны при каждом взвешивании
    assert ws[0]["lpg"] == [{"name": "Уровень ППМ", "type": "arbitrary", "value": 63.46, "unit": "%", "src": "прицеп"},
                            {"name": "Плотность", "type": "arbitrary", "value": None, "unit": "", "src": "прицеп"}]
    assert [w["lpg_pct"] for w in ws] == [63.5, 63.5, 63.5]          # заполнение цистерны в % при каждом взвешивании
    # В тару входит 400 л топлива: газ пересчитывается, сверка та же
    call(public, "/api/logist/stavtrack", "POST", {**cfg, "password": "", "fuel_in_tare_l": "400"}, ctx.admin)
    [leg] = call(public, "/api/logist/legs" + q, token=logist)[1]
    assert (leg["out_l"], leg["in_l"], leg["scale_l"], leg["diff_l"], leg["status"]) == (25000, 844, 24156, 156, "ok")
    call(public, "/api/logist/stavtrack", "POST", {**cfg, "password": "", "fuel_in_tare_l": "0"}, ctx.admin)

    # Взвешивание, записанное до исправления: ДУТ сложился с «ДУТ 2» (повтор объёма газа в цистерне).
    # Пересчёт вычитает сохранённое при взвешивании показание «Объем СУГ, л» и пересчитывает газ — один раз.
    last = ctx.db.q("SELECT w.id, w.trip_id FROM weighings w ORDER BY w.id DESC LIMIT 1")[0]
    gas_before = ctx.db.trip(last["trip_id"])["gas_in"]
    ctx.db.x("UPDATE weigh_fuel SET liters=2187.6, lpg=? WHERE weighing_id=?",
             (json.dumps([{"name": "Объем СУГ, л", "type": "arbitrary", "value": 1887.63, "unit": "", "src": "машина"}]), last["id"]))
    ctx.db.recalc_gas(last["trip_id"])
    assert ctx.db.trip(last["trip_id"])["gas_in"] < gas_before - 1000          # было: газ ушёл в минус из-за «топлива»
    ctx.db.x("UPDATE kv SET value=? WHERE key='fuel_fix_upto'", (str(last["id"]),))
    ctx.stavtrack.positions_cache = (0.0, {})
    assert ctx.stavtrack.repair_old_fuel() == 1
    row = ctx.db.q("SELECT liters, note FROM weigh_fuel WHERE weighing_id=?", (last["id"],))[0]
    assert row["liters"] == 300.0 and "пересчитано" in row["note"]
    assert ctx.db.trip(last["trip_id"])["gas_in"] == gas_before
    assert ctx.stavtrack.repair_old_fuel() == 0                                 # второй раз не вычитает

    # Карта: машина, её водитель, прицеп, заказы и топливо
    today_l = 24000.0 if (t0 + timedelta(hours=2)).date() == datetime.now().date() else 0      # прогон сразу после полуночи
    call(public, "/api/logist/orders", "POST", {"client_id": 1, "liters": 5000, "driver_id": 1, "day": f"{datetime.now():%Y-%m-%d}"}, logist)
    ctx.stavtrack.positions_cache = (0.0, {})      # позиции для карты кэшируются на 30 секунд
    m = call(public, "/api/logist/map", token=logist)[1]
    assert m["error"] is None and m["unlinked"] == []
    [car] = m["vehicles"]
    assert (car["plate"], car["lat"], car["lon"], car["speed"], car["fuel"], car["stale"]) == ("Т100АА26", 45.04, 41.97, 62, 300.0, False)
    assert (car["driver"], car["trailer"], car["today_l"], car["address"]) == ("Иванов Сергей", "АВ123477", today_l, "Ставрополь, ул. Ленина")
    assert [(o["client"], o["liters"]) for o in car["orders"]] == [("АГЗС Север", 5000.0)]
    # Все датчики машины (скрытые в Ставтрэке — нет) и датчик уровня в бочке со своего трекера
    assert car["device_id"] == 11 and car["sensors"] == [
        {"name": "ДУТ бак", "type": "fuel", "value": 300.0, "unit": "л"}, {"name": "Зажигание", "type": "ignition", "value": True, "unit": ""}]
    assert car["trailer_sensors"] == [{"name": "Уровень ППМ", "type": "arbitrary", "value": 63.46, "unit": "%"}, {"name": "Плотность", "type": "arbitrary", "value": None, "unit": ""}]
    assert call(public, "/api/logist/map", token=token)[0] == 401

    # Сводка для диаграмм; загрузка машин из Ставтрэка в справочник
    d = call(public, f"/api/logist/dashboard?month={t0:%Y-%m}", token=logist)[1]
    assert d["today"]["liters"] == today_l and d["total"]["count"] == 1
    assert d["clients"][0]["liters"] == 24000.0 and d["drivers"] == [{"name": "Иванов Сергей", "liters": 24000.0, "count": 1}]
    assert d["orders"] == {"new": 1, "done": 0, "failed": 0}
    assert call(public, "/api/logist/dashboard", token=token)[0] == 401
    assert call(public, "/api/logist/stavtrack/import", token=token)[0] == 401
    assert call(public, "/api/logist/stavtrack/import", token=ctx.admin)[1] == [{"device_id": 12, "name": "Легковая", "plate": ""}]
    code, res = call(public, "/api/logist/stavtrack/import", "POST", {"items": [{"device_id": 12, "name": "Легковая", "plate": ""}]}, ctx.admin)
    assert code == 400 and "госномер" in res["error"]
    res = call(public, "/api/logist/stavtrack/import", "POST", {"items": [{"device_id": 12, "name": "Легковая", "plate": "в222вв26", "kind": ""}]}, ctx.admin)[1]
    assert res == {"ok": True, "added": 1, "linked": 3}      # и машины, найденные по госномеру, привязаны насовсем
    assert {r["plate"]: r["device_id"] for r in ctx.db.q("SELECT * FROM st_links")} == {"В222ВВ26": 12, "Т100АА26": 11, "АВ123477": 13}
    car2 = ctx.db.vehicle("В222ВВ26")
    assert (car2["model"], car2["kind"]) == ("Легковая", "") and ctx.stavtrack.device_for("В222ВВ26")["id"] == 12
    assert call(public, "/api/logist/stavtrack/import", token=ctx.admin)[1] == []
    ctx.db.x("DELETE FROM st_links")
    ctx.db.x("DELETE FROM vehicles WHERE plate='В222ВВ26'")

    # «Пустой вес» с 200 л в баке: тара 14 000 кг уже с этим топливом. В рейсе в баке 250 л —
    # из газа вычитается только лишнее топливо: (250 − 200) × 0,84 = 42 кг, а не все 250 л.
    n = len(ctx.db.q("SELECT 1 FROM weigh_fuel"))
    fake.fuel = 200.0
    res = weigh(ctx, public, token, "tare", 14000, datetime.now(), trailer="")
    assert res["direction"] == "tare"
    wait_fuel(ctx, n + 1)
    tare_w = ctx.db.q("SELECT id FROM weighings WHERE kind='tare' ORDER BY id DESC LIMIT 1")[0]["id"]
    veh = ctx.db.vehicle("Т100АА26")
    assert (veh["tare"], veh["tare_wid"]) == (14000, tare_w)
    fake.fuel = 250.0
    weigh(ctx, public, token, "arrival", 16000, datetime.now(), trailer="")
    wait_fuel(ctx, n + 2)
    trip = ctx.db.q("SELECT * FROM trips WHERE plate='Т100АА26' ORDER BY id DESC LIMIT 1")[0]
    for _ in range(100):                     # газ досчитывается, когда придёт ДУТ
        trip = ctx.db.trip(trip["id"])
        if trip["fuel1_l"] == 250:           # до ответа датчика стоит показание соседнего взвешивания
            break
        time.sleep(0.02)
    assert (trip["tare_fuel_l"], trip["fuel1_l"], trip["gas_in"]) == (200.0, 250.0, 1958.0)
    # тару вписали руками — топливо в ней снова по настройке (0 л), взвешивание тары забыто
    ctx.db.save_vehicle({**ctx.db.vehicle("Т100АА26"), "tare": 13900})
    assert ctx.db.vehicle("Т100АА26")["tare_wid"] is None
    fake.fuel = 300.0

    # Устаревшие данные трекера в расчёт не идут, но видны с пометкой
    fake.age_min = 60
    weigh(ctx, public, token, "departure", 28500, t0 + timedelta(hours=5))
    last = wait_fuel(ctx, 6)[-1]
    assert last["liters"] is None and "устарели" in last["note"] and "300" in last["note"]
    # Ручная привязка к другому устройству: у него нет ДУТ
    call(public, "/api/logist/stavtrack/link", "POST", {"plate": "Т100АА26", "device_id": 12}, ctx.admin)
    v = next(x for x in call(public, "/api/logist/stavtrack/check", token=ctx.admin)[1]["vehicles"] if x["plate"] == "Т100АА26")
    assert v["device"] == "Легковая" and v["liters"] is None and v["linked"] is True
    # Ставтрэк недоступен: взвешивание всё равно проходит
    fake.server.should_exit = True
    time.sleep(0.3)
    ctx.stavtrack.save({})
    weigh(ctx, public, token, "arrival", 15500, t0 + timedelta(hours=5, minutes=30))
    assert "Ставтрэк" in wait_fuel(ctx, 7)[-1]["note"]

    # Кабинет: взвешивания с топливом по ДУТ, газом без топлива и СУГ в % (снимок для презентации)
    from playwright.sync_api import expect, sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 760})
        page.goto(public + "/logist")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=weighings]")
        page.locator("main input[type=date]").first.fill(f"{t0:%Y-%m-%d}")
        page.locator("main input[type=date]").first.dispatch_event("change")
        expect(page.locator(".lpg-pct").first).to_have_text("63,5 %")
        page.screenshot(path=SHOTS / "weighings-fuel.png")
        browser.close()


def test_map_in_browser(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    fake = FakeWiaFleet()
    token = driver_token(public)
    call(public, "/api/logist/stavtrack", "POST", {"enabled": True, "url": fake.url, "email": "ves@example.ru", "password": "st-parol", "fuel_density": 0.84, "max_age_min": 15}, ctx.admin)
    weigh(ctx, public, token, "arrival", 15000, datetime.now() - timedelta(hours=2))
    call(public, "/api/logist/orders", "POST", {"client_id": 1, "liters": 5000, "driver_id": 1, "day": f"{datetime.now():%Y-%m-%d}", "address": "с. Южное"}, logist)

    # Вместо серверов OpenStreetMap — свой: плитки карты сервер АвтоВес берёт сам и хранит у себя
    import base64
    import http.server
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    seen = []

    class Tiles(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("User-Agent")))
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self.wfile.write(png)

        def log_message(self, *a):
            pass
    tiles = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Tiles)
    threading.Thread(target=tiles.serve_forever, daemon=True).start()
    ctx.tile_url = f"http://127.0.0.1:{tiles.server_port}/{{z}}/{{x}}/{{y}}.png"
    import urllib.request
    import urllib.error
    try:
        urllib.request.urlopen(public + "/api/logist/tiles/7/80/45.png")
        raise AssertionError("без входа плитки не отдаются")
    except urllib.error.HTTPError as ex:
        assert ex.code == 401
    for _ in range(2):
        body = urllib.request.urlopen(public + f"/api/logist/tiles/7/80/45.png?t={logist}").read()
        assert body == png
    assert len(seen) == 1 and seen[0][0] == "/7/80/45.png" and seen[0][1].startswith("AvtoVes/")   # второй раз — из кэша
    for bad in ("/api/logist/tiles/7/200/45.png", "/api/logist/tiles/25/1/1.png"):
        try:
            urllib.request.urlopen(public + bad + f"?t={logist}")
            raise AssertionError(bad)
        except urllib.error.HTTPError as ex:
            assert ex.code == 404
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        osm_direct = []
        page.route("https://tile.openstreetmap.org/**", lambda route: (osm_direct.append(route.request.url), route.abort()))
        page.goto(public + "/logist")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=map]")
        expect(page.locator(".car-mark")).to_have_count(1)
        expect(page.locator("img.leaflet-tile-loaded").first).to_be_visible()
        assert osm_direct == [] and len(seen) > 1          # браузер к OpenStreetMap не ходит
        page.click(".car-mark:has-text('Т100АА26')")             # нажатие на машину: без окна на карте, раскрывается её карточка справа
        expect(page.locator(".leaflet-popup")).to_have_count(0)
        expect(page.locator(".car-mark.sel")).to_have_count(1)
        popup = page.locator(".vcard.sel .vdetail")
        expect(popup).to_have_attribute("open", "")
        expect(popup).to_contain_text("Иванов Сергей")
        expect(popup).to_contain_text("АГЗС Север")
        expect(popup).to_contain_text("топливо: 400 л")
        expect(popup.locator(".sensors").first).to_contain_text("ДУТ бак")
        expect(popup).to_contain_text("Уровень ППМ")
        expect(popup).to_contain_text("63,46 %")
        expect(popup).not_to_contain_text("user_param")              # лишнее из трекера не показываем
        expect(popup.locator("td.empty-v")).to_have_text(["нет данных"])   # плотность с ошибкой расчёта
        expect(page.locator("#fleet .chips span")).to_have_text(["ДУТ бак: 400 л", "Уровень ППМ: 63,46 %"])
        expect(page.locator(".car-mark .pill")).to_contain_text("Т100АА26")
        page.evaluate("updateMap()")                                  # обновление раз в 30 секунд
        page.wait_for_timeout(500)
        expect(page.locator(".car-mark")).to_have_count(1)
        expect(page.locator(".car-mark.sel")).to_have_count(1)          # выбор машины сохраняется при обновлении
        expect(page.locator("#map-error")).to_have_text("")
        SHOTS.mkdir(exist_ok=True)
        page.screenshot(path=SHOTS / "map.png")
        page.locator(".vcard.sel").screenshot(path=SHOTS / "map-car.png")
        page.click("nav [data-tab=report]")       # уход с карты не оставляет ошибок
        page.click("nav [data-tab=map]")
        expect(page.locator(".car-mark")).to_have_count(1)

        # Загрузка машин из Ставтрэка (администратор): окно со списком устройств
        page.click("#logout")
        page.fill("#l-login", "admin")
        page.fill("#l-pass", admin_password(ctx))
        page.click("#l-enter")
        page.click("nav [data-tab=stavtrack]")
        page.click("#st-import")
        expect(page.locator("#st-import-table tbody tr")).to_have_count(1)
        page.fill("#st-import-table input[type=text]", "В222ВВ26")
        page.check("#st-import-table input[type=checkbox]")
        page.screenshot(path=SHOTS / "import.png")
        page.click("dialog button[type=submit]")
        expect(page.locator("#st-info")).to_contain_text("Загружено машин: 1")
        assert ctx.db.vehicle("В222ВВ26")["model"] == "Легковая"
        page.click("#logout")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        expect(page.locator("main h1")).to_have_text("Сегодня")

        # Яндекс Карты вместо OpenStreetMap: ключ задан — карта рисуется через их программу
        res = call(public, "/api/logist/routing", "POST", {"map_provider": "yandex", "map_key": "map-key", "mode": "truck", "has_trailer": True}, ctx.admin)[1]
        assert res["map_provider"] == "yandex" and res["map_key_set"] is True and "map_key" not in res
        assert call(public, "/api/logist/me", token=logist)[1]["map"] == {"provider": "yandex", "key": "map-key"}
        asked = []

        def ymaps_stub(route):
            asked.append(route.request.url)
            route.fulfill(content_type="application/javascript", body=YMAPS_STUB)
        page.route("https://api-maps.yandex.ru/**", ymaps_stub)
        page.reload()
        page.click("nav [data-tab=map]")
        expect(page.locator("#map-state")).to_contain_text("Яндекс Карты")
        expect(page.locator("#map .ym-mark")).to_have_count(2)       # две машины
        assert asked == ["https://api-maps.yandex.ru/2.1/?apikey=map-key&lang=ru_RU"]
        page.click("#fleet button:has-text('Т100АА26')")
        expect(page.locator(".vcard.sel .vdetail")).to_contain_text("Иванов Сергей")
        expect(page.locator("#map .ym-open")).to_have_count(0)
        page.click("nav [data-tab=report]")
        page.click("nav [data-tab=map]")
        expect(page.locator("#map .ym-mark")).to_have_count(2)

        # Карта Ставтрэка по гео-ссылке: их страница, рядом наш список машин с датчиками
        code, res = call(public, "/api/logist/routing", "POST", {"map_provider": "stavtrack", "map_url": "javascript:alert(1)"}, ctx.admin)
        assert code == 400 and "https://" in res["error"]
        code, res = call(public, "/api/logist/routing", "POST", {"map_provider": "stavtrack", "map_url": ""}, ctx.admin)
        assert code == 400 and "гео-ссылку" in res["error"]
        geo = "https://wiafleet.online/geo/abc123"
        res = call(public, "/api/logist/routing", "POST", {"map_provider": "stavtrack", "map_url": geo, "mode": "truck", "has_trailer": True}, ctx.admin)[1]
        assert res["map_provider"] == "stavtrack" and res["map_url"] == geo
        page.route("https://wiafleet.online/geo/**", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body="<h1>Карта Ставтрэка</h1>"))
        page.reload()
        page.click("nav [data-tab=map]")
        expect(page.locator("#map iframe")).to_have_attribute("src", geo)
        expect(page.frame_locator("#map iframe").locator("h1")).to_have_text("Карта Ставтрэка")
        expect(page.locator("#map-state a")).to_have_attribute("href", geo)
        expect(page.locator("#fleet .chips")).to_contain_text("ДУТ бак")
        page.click("#fleet button:has-text('Т100АА26')")         # без маркеров кнопка ничего не ломает
        assert errors == []
        browser.close()


# Заглушка программы Яндекс Карт (API 2.1): только то, чем пользуется кабинет
YMAPS_STUB = """
window.ymaps = {
  ready(fn) { if (fn) fn(); return Promise.resolve(); },
  Map: function (id) {
    const box = document.getElementById(id);
    const self = this;
    this.zoom = 7;
    this.geoObjects = {
      add(pm) { const n = document.createElement('div'); n.className = 'ym-mark'; n.textContent = pm.props.iconContent || pm.props.hintContent; box.append(n); pm.node = n; pm.box = box; },
      removeAll() { box.replaceChildren(); },
    };
    this.getZoom = () => self.zoom;
    this.setCenter = (c, z) => { self.zoom = z; };
    this.setBounds = () => {};
    this.destroy = () => box.replaceChildren();
  },
  Placemark: function (point, props, options) {
    const pm = this;
    this.props = props;
    this.opened = false;
    this.balloon = {
      isOpen: () => pm.opened,
      open() { pm.opened = true; const n = document.createElement('div'); n.className = 'ym-open'; n.innerHTML = props.balloonContent; pm.box.append(n); },
    };
  },
};
"""


class FakeYandex:
    """Вместо Яндекса: геокодер и матрица расстояний в формате из их документации."""
    PLACES = {  # адрес → (широта, долгота, точность)
        "база": (45.00, 42.00, "exact"), "с. Южное, ул. Мира, 5": (45.00, 42.30, "exact"),
        "г. Северск, АГЗС": (45.00, 42.10, "street"), "х. Дальний": (45.00, 42.20, "other")}

    def __init__(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        self.matrix_calls = []

        async def geocode(request):
            q = request.query_params
            if q.get("apikey") != "geo-key":
                return JSONResponse({"statusCode": 403}, 403)
            assert q["lang"] == "ru_RU" and q["format"] == "json"
            place = self.PLACES.get(q["geocode"])
            if not place:
                return JSONResponse({"response": {"GeoObjectCollection": {"featureMember": []}}})
            return JSONResponse({"response": {"GeoObjectCollection": {"featureMember": [{"GeoObject": {
                "Point": {"pos": f"{place[1]} {place[0]}"},
                "metaDataProperty": {"GeocoderMetaData": {"precision": place[2], "text": "Россия, " + q["geocode"]}}}}]}}})

        async def matrix(request):
            q = request.query_params
            if q.get("apikey") != "route-key":
                return JSONResponse({"errors": ["Key not found"]}, 401)
            origins = [tuple(map(float, p.split(","))) for p in q["origins"].split("|")]
            dests = [tuple(map(float, p.split(","))) for p in q["destinations"].split("|")]
            assert len(origins) * len(dests) <= 100
            self.matrix_calls.append((len(origins), len(dests), q["mode"], q.get("has_trailer")))
            # все точки на одной дороге: время пропорционально разнице долготы, 1 км = 1 минута
            rows = [{"elements": [{"status": "OK", "distance": {"value": round(abs(a[1] - b[1]) * 100000)},
                                   "duration": {"value": round(abs(a[1] - b[1]) * 6000)}} for b in dests]} for a in origins]
            return JSONResponse({"rows": rows})

        self.server, self.url = serve(Starlette(routes=[Route("/v1", geocode), Route("/v2/distancematrix", matrix)]))


def test_addresses_and_route_from_yandex(env):
    ctx, local, public, logist = env
    fake = FakeYandex()
    token = driver_token(public)
    day = f"{datetime.now():%Y-%m-%d}"
    ctx.routing.save({"geocoder_url": fake.url + "/v1", "router_url": fake.url + "/v2/distancematrix"})

    def client(body):
        code, res = call(public, "/api/logist/clients", "POST", body, logist)
        assert code == 200, res
        return next(c for c in call(public, "/api/logist/refs", token=logist)[1]["clients"] if c["id"] == res["id"])

    # Без ключа клиент сохраняется, но без координат
    c = client({"name": "Южное", "kind": "own", "address": "с. Южное, ул. Мира, 5"})
    assert c["lat"] is None and c["geo_precision"] == "error" and "ключ" in c["geo_text"]
    # Ключи и база: ключи обратно не отдаются; неверный адрес базы — понятная ошибка
    code, res = call(public, "/api/logist/routing", "POST", {"geocoder_key": "geo-key", "router_key": "route-key", "base_address": "нет такого", "mode": "truck", "has_trailer": True}, ctx.admin)
    assert code == 400 and "Адрес не найден" in res["error"]
    # ключ Геокодера появился — координаты клиенту без них находятся сами, без пересохранения
    for _ in range(100):
        got = ctx.db.q("SELECT lat, lon, geo_precision FROM clients WHERE id=?", (c["id"],))[0]
        if got["lat"] is not None:
            break
        time.sleep(0.05)
    assert (got["lat"], got["lon"], got["geo_precision"]) == (45.0, 42.3, "exact")
    res = call(public, "/api/logist/routing", "POST", {"base_address": "база", "mode": "truck", "has_trailer": True}, ctx.admin)[1]
    assert (res["base_lat"], res["base_lon"], res["base_precision"]) == (45.0, 42.0, "exact")
    assert res["geocoder_key_set"] and res["router_key_set"] and "geo-key" not in json.dumps(res) and "route-key" not in json.dumps(res)
    assert call(public, "/api/logist/routing", token=token)[0] == 401

    # Адреса: точный, неточный, ручные координаты, ненайденный
    far = client({"id": c["id"], "name": "Южное", "kind": "own", "address": "с. Южное, ул. Мира, 5"})
    assert (far["lat"], far["lon"], far["geo_precision"]) == (45.0, 42.3, "exact")
    near = client({"name": "Северск", "kind": "own", "address": "г. Северск, АГЗС"})
    assert near["geo_precision"] == "street" and near["lon"] == 42.1
    mid = client({"name": "Дальний", "kind": "own", "address": "х. Дальний", "coords": "45.0, 42.2"})
    assert (mid["lat"], mid["lon"], mid["geo_precision"]) == (45.0, 42.2, "manual")
    lost = client({"name": "Потерянный", "kind": "own", "address": "д. Несуществующая"})
    assert lost["lat"] is None and "не найден" in lost["geo_text"]
    assert call(public, "/api/logist/clients", "POST", {"name": "Кривой", "kind": "own", "coords": "сорок пять"}, logist)[0] == 400

    # Заказы в неудобном порядке: дальний, ближний, средний
    for cid, liters in ((far["id"], 100), (near["id"], 200), (mid["id"], 300)):
        call(public, "/api/logist/orders", "POST", {"client_id": cid, "liters": liters, "driver_id": 1, "day": day}, logist)
    call(public, "/api/app/push-token", "POST", {"token": "phone"}, token)
    before = len(ctx.pusher.sent)
    code, res = call(public, "/api/logist/orders/route", "POST", {"driver_id": 1, "day": day}, logist)
    assert code == 200, res
    assert res["order"] in (["Северск", "Дальний", "Южное"], ["Южное", "Дальний", "Северск"])
    assert (res["km"], res["minutes"], res["saved_minutes"]) == (60.0, 60, 20)
    assert fake.matrix_calls[-1] == (4, 4, "truck", "true")
    mine = call(public, "/api/app/me", token=token)[1]["orders"]
    assert [o["client"] for o in mine] == res["order"] and mine[0]["lat"] == 45.0
    assert "Маршрут изменён" in [p[1] for p in wait_push(ctx, before + 1)]

    # В приложении водителя: весь маршрут одной кнопкой в Яндекс Картах, точки в рассчитанном порядке
    from playwright.sync_api import expect, sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.add_init_script("window.Android = { routes: [], notify() {}, requestPush() {}, openRoute(p) { this.routes.push(p); } };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        expect(page.locator("#route-all")).to_contain_text("3 точ.")
        page.click("#route-all")
        page.click("#route-maps")                     # выбор: Яндекс Навигатор или Яндекс Карты
        page.locator("#orders article .nav").first.click()
        page.click("#route-maps")
        coords = {o["client"]: f'{o["lat"]:g},{o["lon"]:g}' for o in mine}
        assert page.evaluate("window.Android.routes") == ["~".join(coords[n] for n in res["order"]), coords[res["order"][0]]]
        browser.close()

    # Заказ с адресом без координат: расчёт объясняет, что исправить
    call(public, "/api/logist/orders", "POST", {"client_id": lost["id"], "liters": 50, "driver_id": 1, "day": day}, logist)
    code, res = call(public, "/api/logist/orders/route", "POST", {"driver_id": 1, "day": day}, logist)
    assert code == 400 and "Потерянный" in res["error"]
    # Свой адрес заказа ищется отдельно от адреса клиента
    oid = call(public, f"/api/logist/orders?from={day}&to={day}", token=logist)[1][-1]["id"]
    call(public, "/api/logist/orders", "POST", {"id": oid, "client_id": lost["id"], "liters": 50, "driver_id": 1, "day": day, "address": "г. Северск, АГЗС"}, logist)
    assert call(public, "/api/logist/orders/route", "POST", {"driver_id": 1, "day": day}, logist)[0] == 200
    # Больше точек, чем помещается в один запрос Яндекса (100 ячеек): матрица собирается частями
    for i in range(8):
        call(public, "/api/logist/orders", "POST", {"client_id": mid["id"], "liters": 10 + i, "driver_id": 1, "day": day}, logist)
    fake.matrix_calls.clear()
    assert call(public, "/api/logist/orders/route", "POST", {"driver_id": 1, "day": day}, logist)[0] == 200
    assert [c[:2] for c in fake.matrix_calls] == [(7, 13), (6, 13)]
    # Неверный ключ: понятная ошибка без самого ключа
    ctx.routing.save({"router_key": "bad-key"})
    code, res = call(public, "/api/logist/orders/route", "POST", {"driver_id": 1, "day": day}, logist)
    assert code == 502 and "ключ API не принят" in res["error"] and "bad-key" not in res["error"]
    # Карта показывает клиентов с координатами и базу
    m = call(public, "/api/logist/map", token=logist)[1]
    assert m["base"] == {"lat": 45.0, "lon": 42.0} and {c["name"] for c in m["clients"]} == {"Южное", "Северск", "Дальний"}


def test_dashboard_by_days_and_months(env):
    """Сводка: продажи по дням месяца, по месяцам за год, сравнение с прошлым месяцем; менеджер видит только своих."""
    ctx, local, public, logist = env
    db = ctx.db
    for name, login in (("Анна Ким", "anna"), ("Борис Лев", "boris")):
        call(public, "/api/logist/logists", "POST", {"name": name, "login": login, "password": "parol-menedzhera", "role": "manager"}, ctx.admin)
    anna_id, boris_id = [r["id"] for r in db.q("SELECT id FROM logists WHERE role='manager' ORDER BY login")]
    call(public, "/api/logist/clients", "POST", {"id": 1, "name": "АГЗС Север", "kind": "legal", "manager_id": anna_id}, logist)
    call(public, "/api/logist/clients", "POST", {"name": "Петров И. И.", "kind": "private", "manager_id": boris_id}, logist)
    call(public, "/api/logist/clients", "POST", {"name": "ООО Юг", "kind": "legal", "manager_id": anna_id}, logist)
    ids = {r["name"]: r["id"] for r in db.q("SELECT id, name FROM clients")}
    n = [0]

    def sold(day, client, liters, driver="Иванов Сергей", paid=None):
        n[0] += 1
        db.x("INSERT INTO unloads(id, driver_id, driver, plate, client_id, liters, ts, created, paid) VALUES(?,?,?,?,?,?,?,?,?)",
             (f"d{n[0]}", 1, driver, "Т100АА26", ids[client], liters, day + "T10:00:00", day + "T10:00:00", paid or ""))
    # Март 2026: 3 дня продаж; февраль 2026 для сравнения; май 2025 (почти год назад) и апрель 2025 (вне года)
    sold("2026-03-02", "АГЗС Север", 10000)
    sold("2026-03-02", "Петров И. И.", 1000, "Петров Пётр", "no")
    sold("2026-03-15", "ООО Юг", 6000)
    sold("2026-03-31", "Свой склад", 3000, paid="yes")
    sold("2026-02-10", "АГЗС Север", 16000)
    sold("2025-04-30", "АГЗС Север", 999)
    sold("2025-04-01", "АГЗС Север", 5000)
    sold("2026-03-20", "АГЗС Север", 7777)
    db.x("UPDATE unloads SET deleted='2026-03-21' WHERE liters=7777")          # удалённые не считаются

    assert call(public, "/api/logist/dashboard?month=2026-13", token=logist)[0] == 400
    d = call(public, "/api/logist/dashboard?month=2026-03", token=logist)[1]
    assert (d["month"], d["days_in"], d["current"], d["upto"]) == ("2026-03", 31, False, 31)
    assert d["total"] == {"liters": 20000.0, "count": 4, "clients": 4}
    assert d["prev"] == {"liters": 16000.0, "count": 1, "clients": 1, "month": "2026-02"}
    assert [x["liters"] for x in d["days"] if x["liters"]] == [11000.0, 6000.0, 3000.0]
    assert d["days"][1] == {"day": "2026-03-02", "liters": 11000.0, "count": 2, "future": False}
    assert [m["month"] for m in d["months"]][0] == "2025-04" and d["months"][-1]["month"] == "2026-03" and len(d["months"]) == 12
    assert d["months"][0]["liters"] == 5999.0 and d["months"][-2]["liters"] == 16000.0
    assert d["split"] == [{"name": "Юрлица", "liters": 16000.0, "count": 2}, {"name": "Частные лица", "liters": 1000.0, "count": 1},
                          {"name": "Свои точки", "liters": 3000.0, "count": 1}]
    assert d["managers"] == [{"name": "Анна Ким", "liters": 16000.0, "count": 2}, {"name": "Без менеджера", "liters": 3000.0, "count": 1},
                             {"name": "Борис Лев", "liters": 1000.0, "count": 1}]
    assert d["drivers"][1] == {"name": "Петров Пётр", "liters": 1000.0, "count": 1}
    assert d["pay"] == {"yes": 0, "no": 1}

    # Менеджер: только свои клиенты, без водителей-заказов-менеджеров
    anna = call(public, "/api/logist/login", "POST", {"login": "anna", "password": "parol-menedzhera"})[1]["token"]
    a = call(public, "/api/logist/dashboard?month=2026-03", token=anna)[1]
    assert a["total"]["liters"] == 16000.0 and a["prev"]["liters"] == 16000.0 and a["managers"] is None and a["orders"] is None
    assert {c["name"] for c in a["clients"]} == {"АГЗС Север", "ООО Юг"} and a["split"][1]["liters"] == 0

    # Текущий месяц сравнивается с тем же числом дней прошлого месяца
    now = datetime.now()
    prev_y, prev_m = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    prev_days = calendar.monthrange(prev_y, prev_m)[1]
    if now.day < prev_days:
        sold(f"{prev_y}-{prev_m:02d}-{prev_days:02d}", "АГЗС Север", 500)       # после «сегодняшнего» числа — не в сравнении
    sold(f"{prev_y}-{prev_m:02d}-01", "АГЗС Север", 800)
    sold(now.strftime("%Y-%m-%d"), "ООО Юг", 1200)
    c = call(public, "/api/logist/dashboard", token=logist)[1]
    assert c["current"] and c["upto"] == now.day and c["prev"]["liters"] == 800.0 and c["today"]["liters"] == 1200.0
    assert [x["future"] for x in c["days"]].count(False) == now.day

    from playwright.sync_api import expect, sync_playwright
    SHOTS.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 1000})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=home]")
        expect(page.locator("#m-title")).to_contain_text(str(now.year))
        expect(page.locator("#m-next")).to_be_disabled()
        # Клик по месяцу на годовой диаграмме открывает его
        for _ in range((now.year - 2026) * 12 + now.month - 3 - 1):
            page.click("#m-prev")
        expect(page.locator("#m-title")).to_have_text("Апрель 2026")
        page.locator("#chart-months .hit").nth(10).click()
        expect(page.locator("#m-title")).to_have_text("Март 2026")
        expect(page.locator("#hero-liters")).to_have_text("20 000 л")
        expect(page.locator("#hero-delta")).to_contain_text("+25 %")
        expect(page.locator("#chart-split")).to_contain_text("Юрлица")
        expect(page.locator("#chart-split")).to_contain_text("80 %")
        expect(page.locator("#chart-managers .name")).to_have_text(["Анна Ким", "Без менеджера", "Борис Лев"])
        page.locator("#chart-days .hit").nth(1).hover()
        expect(page.locator(".tip")).to_have_text("02.03: 11 000 л, выгрузок: 2")
        page.screenshot(path=SHOTS / "dashboard.png", full_page=True)
        # Менеджер
        page.click("#logout")
        page.fill("#l-login", "anna")
        page.fill("#l-pass", "parol-менеджера".replace("менеджера", "menedzhera"))
        page.click("#l-enter")
        expect(page.locator("#chart-managers")).to_have_count(0)
        expect(page.locator("#chart-clients .name")).to_have_count(1)
        page.set_viewport_size({"width": 390, "height": 844})
        page.reload()
        expect(page.locator("#chart-days")).to_be_visible()
        page.screenshot(path=SHOTS / "dashboard-phone.png", full_page=True)
        assert errors == []
        browser.close()


def test_driver_app_store_info_and_privacy(env):
    """Сведения для Google Play: политика конфиденциальности на обоих портах, настройка только у администратора."""
    ctx, local, public, logist = env
    import urllib.request
    for base in (public, local):
        html = urllib.request.urlopen(base + "/privacy").read().decode()
        assert "Политика конфиденциальности" in html and "Firebase" in html and "{company}" not in html
    info = call(public, "/api/logist/appinfo", token=ctx.admin)[1]
    assert info["company"] == "" and info["push"] is True and info["drivers"] == 2 and info["push_drivers"] == 0
    res = call(public, "/api/logist/appinfo", "POST", {"company": "ООО «Газ <Юг>»", "contact": "ves@example.ru"}, ctx.admin)[1]
    assert res["company"] == "ООО «Газ <Юг>»"
    html = urllib.request.urlopen(public + "/privacy").read().decode()
    assert "ООО «Газ &lt;Юг&gt;»" in html and "ves@example.ru" in html and "<Юг>" not in html
    # Менеджер и водитель настраивать не могут
    call(public, "/api/logist/logists", "POST", {"name": "Анна", "login": "anna", "password": "parol-menedzhera", "role": "manager"}, ctx.admin)
    anna = call(public, "/api/logist/login", "POST", {"login": "anna", "password": "parol-menedzhera"})[1]["token"]
    assert call(public, "/api/logist/appinfo", token=anna)[0] == 403
    assert call(public, "/api/logist/appinfo", "POST", {"company": "x"}, driver_token(public))[0] == 401

    from playwright.sync_api import expect, sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(public + "/logist")
        page.fill("#l-login", "admin")
        page.fill("#l-pass", admin_password(ctx))
        page.click("#l-enter")
        page.click("nav [data-tab=driverapp]")
        expect(page.locator("#app-info")).to_contain_text("ООО «Газ <Юг>»")
        expect(page.locator("#app-info")).to_contain_text("/privacy")
        expect(page.locator("#app-info")).to_contain_text("0 из 2")
        # Адрес сервера по умолчанию из сборки подставляется в приложение водителя
        app = browser.new_page()
        app.route("**/config.js", lambda route: route.fulfill(content_type="application/javascript", body="window.AVTOVES_SERVER = 'ves.example.ru';"))
        app.goto(APP_HTML.as_uri())
        expect(app.locator("#server")).to_have_value("ves.example.ru")
        browser.close()


def test_firebase_key_from_admin_cabinet_and_test_push(env):
    ctx, local, public, logist = env
    f = Path(ctx.cfg["data_dir"]) / "firebase.json"
    key = {"type": "service_account", "project_id": "avtoves-driver", "client_email": "push@avtoves-driver.iam.gserviceaccount.com",
           "private_key": "-----BEGIN PRIVATE KEY-----\nMII\n-----END PRIVATE KEY-----\n", "private_key_id": "1"}
    # Только администратор; google-services.json вместо ключа — понятная ошибка
    assert call(public, "/api/logist/appinfo/firebase", "POST", key, logist)[0] == 403
    code, res = call(public, "/api/logist/appinfo/firebase", "POST", {"project_info": {"project_id": "x"}, "client": []}, ctx.admin)
    assert code == 400 and "google-services.json" in res["error"] and not f.exists()

    # Google не принял ключ — файл не остаётся
    def refuse():
        raise RuntimeError("invalid_grant: ключ отозван")
    ctx.pusher.check, ctx.pusher.creds = refuse, None
    code, res = call(public, "/api/logist/appinfo/firebase", "POST", key, ctx.admin)
    assert code == 400 and "invalid_grant" in res["error"] and not f.exists()
    del ctx.pusher.check
    code, res = call(public, "/api/logist/appinfo/firebase", "POST", key, ctx.admin)
    assert code == 200 and res["project"] == "avtoves-driver"
    assert json.loads(f.read_text())["client_email"] == key["client_email"] and (f.stat().st_mode & 0o777) == 0o600

    # Проверочное уведомление: у водителя без подписки — подсказка, с подпиской — уходит на телефон
    code, res = call(public, "/api/logist/appinfo/test-push", "POST", {"driver_id": 2}, ctx.admin)
    assert code == 400 and "не включил уведомления" in res["error"]
    call(public, "/api/app/push-token", "POST", {"token": "phone-ivanov"}, driver_token(public))
    code, res = call(public, "/api/logist/appinfo/test-push", "POST", {"driver_id": 1}, ctx.admin)
    assert (code, res) == (200, {"ok": True, "phones": 1, "dead": 0})
    assert ctx.pusher.sent[-1] == (("phone-ivanov",), "Проверка уведомлений", "АвтоВес: уведомления о заказах работают")
    info = call(public, "/api/logist/appinfo", token=ctx.admin)[1]
    assert [(d["name"], d["phones"]) for d in info["push_list"]] == [("Иванов Сергей", 1), ("Петров Пётр", 0)]
    assert call(public, "/api/logist/appinfo/firebase", "DELETE", token=ctx.admin)[0] == 200 and not f.exists()


def test_lpg_percent_at_unload_and_refuels(env):
    """СУГ в цистерне (%) по датчику ППМ при каждой выгрузке; дозаправка цистерны газом в пути и её учёт."""
    from playwright.sync_api import expect, sync_playwright
    from app.stavtrack import lpg_pct
    ctx, local, public, logist = env
    # Процент: датчик в % — как есть; в литрах — от объёма цистерны; бочка важнее машины
    assert lpg_pct([{"name": "Уровень ППМ", "value": 63.46, "unit": "%", "src": "машина"}], {}) == 63.5
    assert lpg_pct([{"name": "Объём СУГ", "value": 9000, "unit": "л", "src": "прицеп"}], {"прицеп": 45000}) == 20.0
    assert lpg_pct([{"name": "Уровень", "value": 50, "unit": "%", "src": "машина"},
                    {"name": "Уровень", "value": 30, "unit": "%", "src": "прицеп"}], {}) == 30.0
    assert lpg_pct([{"name": "Плотность", "value": 0.5, "unit": "г/см3", "src": "машина"}], {}) is None

    stv = ctx.stavtrack
    stv.ready = lambda: True
    asked = []

    def fake_lpg(plate, trailer=""):
        asked.append((plate, trailer))
        return [{"name": "Уровень ППМ", "type": "", "value": 9000, "unit": "л", "src": "прицеп"}]
    stv.lpg_readings = fake_lpg
    token = driver_token(public)
    now = datetime.now()
    assert unload(public, token, "u-now", 1200, now)["ok"]
    assert unload(public, token, "u-late", 300, now - timedelta(hours=2))["ok"]     # без связи, отправлена позже
    for _ in range(100):
        if len(ctx.db.q("SELECT * FROM unload_lpg")) == 2:
            break
        time.sleep(0.05)
    rows = {r["unload_id"]: r for r in ctx.db.q("SELECT * FROM unload_lpg")}
    assert rows["u-now"]["pct"] == 20.0 and asked == [("Т100АА26", "АВ123477")]
    assert rows["u-late"]["pct"] is None and "позже" in rows["u-late"]["note"]
    day = now.strftime("%Y-%m-%d")
    rep = call(public, f"/api/logist/report?from={(now - timedelta(days=1)).strftime('%Y-%m-%d')}&to={day}", token=logist)[1]
    assert {u["id"]: u["lpg_pct"] for u in rep["unloads"]} == {"u-now": 20.0, "u-late": None}
    assert call(public, "/api/app/me", token=token)[1]["unloads"][0]["lpg_pct"] == 20.0
    stv.ready = lambda: False

    # Точки заправки заводит логист; менеджер и водитель — нет
    assert call(public, "/api/logist/stations", "POST", {"name": "АГЗС Газпром, Минское ш. 45 км"}, logist)[0] == 200
    assert call(public, "/api/logist/stations", "POST", {"name": "Налив на базе Мотяково", "address": "Онуфриево"}, logist)[0] == 200
    assert call(public, "/api/logist/stations", "POST", {"name": "налив на базе мотяково"}, logist)[0] == 409
    assert call(public, "/api/logist/stations", token=ctx.admin)[0] == 403
    stations = {s["name"]: s["id"] for s in call(public, "/api/logist/stations", token=logist)[1]}
    me = call(public, "/api/app/me", token=token)[1]
    assert [s["name"] for s in me["stations"]] == ["АГЗС Газпром, Минское ш. 45 км", "Налив на базе Мотяково"]

    def refuel(rid, liters, moment, station="Налив на базе Мотяково", **extra):
        op = {"op_id": "r" + rid, "type": "refuel", "id": rid, "plate": "Т100АА26", "station_id": stations.get(station),
              "liters": liters, "at": moment.astimezone().isoformat(), **extra}
        return call(public, "/api/app/sync", "POST", {"ops": [op]}, token)[1]["results"][0]

    # Сверка: выезд → долили газ в пути → возврат; отвезено по весам = при выезде + долито − при возврате
    t0 = now - timedelta(hours=5)
    weigh(ctx, public, token, "arrival", 15500, t0 - timedelta(hours=1))
    weigh(ctx, public, token, "departure", 40800, t0)
    assert refuel("f1", 5000, t0 + timedelta(hours=1), comment="долили до 85 %")["ok"]
    assert refuel("f1", 5000, t0 + timedelta(hours=1))["ok"]                       # повтор не задваивает
    assert "Точка заправки не найдена" in refuel("f3", 10, now, station_id=99999)["error"]      # точка по желанию, но своя
    assert "больше нуля" in refuel("f4", 0, now)["error"]
    weigh(ctx, public, token, "arrival", 20000, t0 + timedelta(hours=3))
    leg = [g for g in call(public, "/api/logist/legs?from=" + (now - timedelta(days=1)).strftime("%Y-%m-%d") + f"&to={day}",
                           token=logist)[1] if g["start"] == t0.isoformat(timespec="seconds")][0]
    assert leg["refuel_l"] == 5000
    assert leg["scale_l"] == leg["out_l"] + 5000 - leg["in_l"]
    assert refuel("f5", 600, now, station="АГЗС Газпром, Минское ш. 45 км")["ok"]
    r = call(public, f"/api/logist/refuels?from={(now - timedelta(days=1)).strftime('%Y-%m-%d')}&to={day}", token=logist)[1]
    assert r["total"] == 5600 and len(r["refuels"]) == 2
    assert sum(d["liters"] for d in r["days"]) == 5600 and r["days"][0]["drivers"]["Иванов Сергей"] >= 600
    code, raw = call(public, f"/api/logist/report.xlsx?from={day}&to={day}", token=logist, raw=True)
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(raw))
    assert [c.value for c in wb["Дозаправки газом"][1]] == ["Дата и время", "Водитель", "Машина", "Точка заправки", "Газа, л",
                                                         "Накладная", "Комментарий"]
    assert [c.value for c in wb["Выгрузки"][1]][6:9] == ["Цена за литр, ₽", "Сумма, ₽", "Форма оплаты"]
    assert "Долито в пути, л" in [c.value for c in wb["Сверка с весами"][1]]
    assert [c.value for c in wb["Выгрузки"][1]][-1] == "СУГ в цистерне после выгрузки, %"
    assert call(public, "/api/logist/refuels/f5", "DELETE", token=logist)[0] == 200
    assert call(public, f"/api/logist/refuels?from={(now - timedelta(days=1)).strftime('%Y-%m-%d')}&to={day}",
                token=logist)[1]["total"] == 5000

    # В приложении: кнопка «Заправка», выбор точки, литры; итог на экране «День»
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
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
        page.click("#new-refuel")
        page.click("#pick-gas")                                      # газ в цистерну, а не топливо в бак
        page.select_option("#station", label="АГЗС Газпром, Минское ш. 45 км")
        page.fill("#refuel-tonnes", "1,89")                          # тонны; 1,89 т при 0,54 кг/л = 3 500 л
        page.locator("#refuel-tonnes").dispatch_event("input")
        expect(page.locator("#refuel-liters-hint")).to_contain_text("3\xa0500 л")
        page.click("#save-refuel")                                   # без фото накладной не записывается
        expect(page.locator("#refuel-error")).to_contain_text("накладную")
        shot = page.evaluate("""() => { const c = document.createElement('canvas'); c.width = 320; c.height = 200;
            const g = c.getContext('2d'); g.fillStyle = '#eee'; g.fillRect(0, 0, 320, 200); g.fillStyle = '#000'; g.font = '30px sans-serif';
            g.fillText('ТТН 0042', 60, 110); return c.toDataURL('image/jpeg', 0.9); }""")
        import base64
        import tempfile
        waybill = Path(tempfile.mkdtemp()) / "nakladnaya.jpg"
        waybill.write_bytes(base64.b64decode(shot.split(",", 1)[1]))
        page.set_input_files("#doc-photo-file", str(waybill))
        expect(page.locator(".photo-preview img")).to_be_visible()
        page.screenshot(path=SHOTS / "app-refuel.png", full_page=True)
        page.click("#save-refuel")
        expect(page.locator(".toast")).to_contain_text("Дозаправка записана")
        page.click("#tab-day")
        # f1 (5 000 л) попадает в сегодняшний день, только если тест идёт не сразу после полуночи
        same_day = (t0 + timedelta(hours=1)).date() == datetime.now().date()
        expect(page.locator("#refuel-total")).to_have_text("4,59" if same_day else "1,89")      # тонны
        expect(page.locator(".trip.lpg, .meta.lpg").first).to_contain_text("20 %")
        page.screenshot(path=SHOTS / "app-day-refuel.png", full_page=True)
        # В кабинете: итог дозаправок, точки заправки карточками
        desk = browser.new_page(viewport={"width": 1366, "height": 900})
        desk.on("pageerror", lambda e: errors.append(str(e)))
        desk.goto(public + "/logist")
        desk.fill("#l-login", "olga")
        desk.fill("#l-pass", "parol-logista")
        desk.click("#l-enter")
        desk.click("nav [data-tab=refuels]")
        expect(desk.locator("#rf-total")).not_to_have_text("0")
        expect(desk.locator("#stations .st-item")).to_have_count(2)
        expect(desk.locator("#refuels")).to_contain_text("3\xa0500")
        expect(desk.locator("#refuels a.seal-photo")).to_have_text("фото накладной")
        rid = ctx.db.q("SELECT id FROM refuels WHERE liters=3500")[0]["id"]
        link = desk.locator("#refuels a.seal-photo").get_attribute("href")
        assert desk.request.get(public + link).status == 200                    # фото открывается по ссылке из кабинета
        desk.screenshot(path=SHOTS / "refuels.png", full_page=True)
        browser.close()
    assert errors == []
    for _ in range(100):
        row = ctx.db.q("SELECT liters, station, doc_photo FROM refuels WHERE liters=3500")
        if row and row[0]["doc_photo"]:
            break
        time.sleep(0.05)
    assert row[0]["station"] == "АГЗС Газпром, Минское ш. 45 км" and row[0]["doc_photo"].startswith("waybills/")


def test_gas_stock_on_bases(env):
    """Остатки газа на базах: замер + приход по накладным − отгрузка (по весам и вручную); статистика за месяц."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    now = datetime.now()
    hm = lambda d: d.strftime("%Y-%m-%dT%H:%M")      # noqa: E731
    r = call(public, "/api/logist/bases", token=logist)[1]
    ids = {b["name"]: b["id"] for b in r["all"]}
    assert list(ids) == ["Онуфриево", "Мотяково"]
    # Весы АвтоВес — на Мотяково; остатки по замеру — от них идёт счёт
    assert call(public, "/api/logist/bases", "POST", {"id": ids["Мотяково"], "name": "Мотяково", "scale": True}, logist)[0] == 200
    mv = lambda **b: call(public, "/api/logist/bases/moves", "POST", b, logist)   # noqa: E731
    assert mv(kind="count", base_id=ids["Онуфриево"], amount="100 000", unit="l", ts=hm(now - timedelta(hours=6)))[0] == 200
    assert mv(kind="count", base_id=ids["Мотяково"], amount=50000, unit="l", ts=hm(now - timedelta(hours=6)))[0] == 200
    code, res = mv(kind="receipt", base_id=ids["Мотяково"], amount="20", unit="t", ts=hm(now - timedelta(hours=5)), doc="ТН-118")
    assert code == 200 and res["liters"] == round(20000 / 0.54, 1)
    assert mv(kind="loading", base_id=ids["Онуфриево"], amount=10000, unit="l", ts=hm(now - timedelta(hours=4)))[0] == 400   # без машины
    code, res = mv(kind="loading", base_id=ids["Онуфриево"], amount=10000, unit="l", plate="в222вв26", ts=hm(now - timedelta(hours=4)))
    loading_id = res["id"]
    assert mv(kind="receipt", base_id=ids["Онуфриево"], amount=0, unit="l")[0] == 400

    # Газовоз залился на Мотяково (весы): газ при выезде − газ при заезде
    token = driver_token(public)
    weigh(ctx, public, token, "arrival", 15500, now - timedelta(hours=3))          # 500 кг газа в цистерне
    weigh(ctx, public, token, "departure", 28500, now - timedelta(hours=2))        # 13 500 кг
    assert unload(public, token, "b1", 12000, now - timedelta(hours=1))["ok"]
    r = call(public, "/api/logist/bases", token=logist)[1]
    now_l = {b["name"]: b["liters"] for b in r["now"]["bases"]}
    loaded = round(13000 / 0.54)
    assert now_l == {"Онуфриево": 90000, "Мотяково": 50000 + round(20000 / 0.54) - loaded}
    assert r["now"]["total"] == sum(now_l.values())
    stats = {b["name"]: (b["received"], b["loaded"], b["delivered"]) for b in r["stats"]["bases"]}
    if (now - timedelta(hours=5)).month == now.month and (now - timedelta(hours=1)).month == now.month:
        assert stats == {"Онуфриево": (0, 10000, 0), "Мотяково": (round(20000 / 0.54), loaded, 12000)}
    assert any(m["source"] == "scale" and m["liters"] == loaded for m in r["moves"])

    # Новый замер обнуляет счёт; удалённая запись не считается
    assert call(public, f"/api/logist/bases/moves/{loading_id}", "DELETE", token=logist)[0] == 200
    assert {b["name"]: b["liters"] for b in call(public, "/api/logist/bases", token=logist)[1]["now"]["bases"]}["Онуфриево"] == 100000
    assert mv(kind="count", base_id=ids["Мотяково"], amount=40000, unit="l", ts=hm(now))[0] == 200
    assert {b["name"]: b["liters"] for b in call(public, "/api/logist/bases", token=logist)[1]["now"]["bases"]}["Мотяково"] == 40000
    assert call(public, "/api/logist/bases", token=ctx.admin)[0] == 403

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=bases]")
        expect(page.locator("#base-total .v")).to_contain_text("140")
        page.click("#base-receipt")
        page.select_option("dialog select[name=base_id]", label="Онуфриево")
        expect(page.locator("dialog select[name=unit]")).to_have_value("t")     # приход на базу — в тоннах
        page.fill("dialog input[name=amount]", "2,7")                            # 2,7 т при 0,54 кг/л = 5 000 л
        page.fill("dialog input[name=doc]", "ТН-119")
        page.click("dialog button[type=submit]")
        expect(page.locator(f"[data-base='{ids['Онуфриево']}'] .v")).to_contain_text("105")
        expect(page.locator("#base-moves")).to_contain_text("ТН-119")
        # объём ёмкостей → процент заполнения на газгольдере
        page.click("#base-setup")
        page.fill(f"dialog input[name=cap_{ids['Онуфриево']}]", "210000")
        page.fill(f"dialog input[name=cap_{ids['Мотяково']}]", "100000")
        page.click("dialog button[type=submit]")
        expect(page.locator(f"[data-base='{ids['Онуфриево']}'] svg.tk")).to_have_count(1)       # одна ёмкость вместо двух
        expect(page.locator(f"[data-base='{ids['Онуфриево']}'] svg.tk")).to_have_attribute("aria-label", "заполнено на 50 %")
        expect(page.locator("#base-total svg.tk text")).to_have_text("47%")
        page.screenshot(path=SHOTS / "bases.png", full_page=True)
        page.click("nav [data-tab=today]")
        expect(page.locator("#today-bases .tank-card.total")).to_contain_text("47%")
        page.screenshot(path=SHOTS / "today.png", full_page=True)
        browser.close()
    assert errors == []


def test_weighing_controller_reweigh_after_filling_and_tare(tmp_path):
    """Весовая: запись водителя заменяет автоматическую без номера; заправка прямо на весах — новое
    взвешивание без съезда; повтор того же веса не пишется; «пустой вес» сохраняет тару без рейса."""
    from app.weighing import FIXED, FREE, WeighingController

    class Scale:
        weight = 0.0

        def snapshot(self):
            return {"connected": True, "weight": self.weight, "stable": True, "overload": False}

    class IO:
        def set_light(self, side, state, force=False):
            pass

        def ir_blocked(self):
            return False

        def pulse_barrier(self, side):
            pass

    class Tracker:
        def best(self, *a, **k):
            return None

    db = DB(tmp_path / "w.db")
    cfg = {"data_dir": str(tmp_path), "scale": {"min_weight": 400, "empty_weight": 200},
           "weighing": {"auto_fix": True, "driver_mode": False, "clear_time": 0, "trip_max_hours": 24,
                        "plate_window_sec": 60, "mode": "through"}}
    scale = Scale()
    c = WeighingController(cfg, scale, IO(), Tracker(), [], db)
    c._enter_free()
    drv = {"id": 1, "name": "Чекушин"}
    # заехал пустым: вес записался сам, без номера (камера не прочитала) — водитель уточняет «приехал»
    scale.weight = 13580
    c._tick()
    c._tick()
    assert c.state == FIXED and db.q("SELECT plate, source FROM weighings") == [{"plate": "", "source": "auto"}]
    c.fix_by_driver(drv, "В766КО790", "arrival", wait_sec=1)
    rows = db.q("SELECT plate, kind, source, trip_id FROM weighings")
    assert len(rows) == 1 and rows[0]["plate"] == "В766КО790" and rows[0]["kind"] == "arrival"
    assert len(db.q("SELECT id FROM trips")) == 1                       # рейс от автозаписи убран
    # тот же вес ещё раз — не пишется, понятная причина
    with pytest.raises(DriverError, match="Приезд уже записан: 13580"):
        c.fix_by_driver(drv, "В766КО790", "departure", wait_sec=1)
    # заправили прямо на весах: вес изменился — «уехал» записывается без съезда
    scale.weight = 30000
    res = c.fix_by_driver(drv, "В766КО790", "departure", wait_sec=1)
    t = db.trip(res["trip"]["id"])
    assert t["status"] == "closed" and t["net"] == 16420
    with pytest.raises(DriverError, match="Убытие уже записано"):
        c.fix_by_driver(drv, "В766КО790", "departure", wait_sec=1)
    # съехал, весы освободились; потом заехал пустым и записал «пустой вес» — это тара, рейса нет
    scale.weight = 0
    c._tick()
    assert c.state == FREE
    scale.weight = 13500
    c._tick()
    res = c.fix_by_driver(drv, "В766КО790", "tare", wait_sec=1)
    assert res["trip"] is None and res["tare"]["tare"] == 13500
    assert db.vehicle("В766КО790")["tare"] == 13500
    assert db.q("SELECT kind, trip_id FROM weighings ORDER BY id DESC LIMIT 1") == [{"kind": "tare", "trip_id": None}]


def test_lpg_percent_comes_from_percent_sensor():
    """СУГ в цистерне — по датчику процента; «Объем жидкости» (объём газа) идёт в расчёт, только если процента нет."""
    from app.stavtrack import lpg_pct
    vol = {"name": "Объем жидкости, м3", "value": 1887.63, "unit": "", "src": "машина"}
    pct = {"name": "Процент СУГ", "value": 8.24, "unit": "", "src": "машина"}
    assert lpg_pct([vol, pct], {"машина": 20000}) == 8.2            # объём стоит первым — всё равно берётся процент
    assert lpg_pct([vol], {"машина": 20000}) == 9.4                 # процента нет — из объёма и объёма цистерны
    assert lpg_pct([vol, {**pct, "value": None}], {"машина": 20000}) == 9.4


def test_weighing_without_dut_takes_nearest_dut(tmp_path):
    """Нет связи со Ставтрэком при взвешивании — топливо берётся с ближайшего взвешивания этой машины."""
    from app.stavtrack import Stavtrack
    db = DB(tmp_path / "f.db")
    Stavtrack(db)                                   # таблица ДУТ взвешиваний
    db.save_vehicle({"plate": "А111АА77", "tare": 13000})
    a = db.add_weighing("А111АА77", None, 14000, None, False, "", 24, kind="arrival")
    db.x("INSERT INTO weigh_fuel(weighing_id, plate, liters, note) VALUES(?,?,?,?)", (a["weighing_id"], "А111АА77", 200.0, ""))
    b = db.add_weighing("А111АА77", None, 30000, None, False, "", 24, kind="departure")
    db.x("INSERT INTO weigh_fuel(weighing_id, plate, liters, note) VALUES(?,?,?,?)",
         (b["weighing_id"], "А111АА77", None, "Нет связи со Ставтрэком"))
    assert db.fuel_at(b["weighing_id"]) is None and db.fuel_near(b["weighing_id"]) == 200.0
    db.x("UPDATE trips SET fuel2_l=NULL")            # как в старых рейсах до этой версии
    assert db.fill_missing_fuel() == 1
    t = db.trip(a["trip"]["id"])
    assert (t["fuel1_l"], t["fuel2_l"], t["gas_in"], t["gas_out"]) == (200.0, 200.0, 832.0, 16832.0)
    assert db.fill_missing_fuel() == 0


def test_gas_by_vehicle_ledger(env):
    """«Газ по машинам»: взвешивания, выгрузки и дозаправки по машине с остатком в цистерне после каждой."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    token = driver_token(public)
    ctx.db.save_vehicle({"plate": "Т100АА26", "tare": 9000, "kind": "tractor"})
    ctx.db.save_vehicle({"plate": "АВ123477", "tare": 6000, "kind": "trailer"})
    day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if datetime.now().hour < 1:                     # прогон сразу после полуночи — берём вчера
        day -= timedelta(days=1)

    def weighed(direction, kg, hour):
        weigh(ctx, public, token, direction, kg, day + timedelta(hours=hour))
        ctx.db.x("UPDATE weighings SET ts=? WHERE id=(SELECT MAX(id) FROM weighings)",
                 ((day + timedelta(hours=hour)).isoformat(timespec="seconds"),))
    weighed("arrival", 15000, 0.1)                  # пустая: газа 0
    weighed("departure", 28500, 0.2)                # 13 500 кг = 25 000 л
    unload(public, token, "g1", 5000, day + timedelta(hours=0.3))
    ctx.db.x("INSERT INTO refuels(id, driver_id, driver, plate, station, liters, ts, created) VALUES(?,?,?,?,?,?,?,?)",
             ("r1", 1, "Иванов Сергей", "Т100АА26", "АГЗС Север", 1000, (day + timedelta(hours=0.4)).isoformat(timespec="seconds"),
              datetime.now().isoformat(timespec="seconds")))
    unload(public, token, "g2", 6000, day + timedelta(hours=0.5))
    weighed("arrival", 15000 + 8046, 0.6)          # по расчёту 15 000 л, весы — 14 900 л
    from urllib.parse import quote
    q = f"?plate={quote('Т100АА26')}&from={day:%Y-%m-%d}&to={day:%Y-%m-%d}"
    r = call(public, "/api/logist/vehicle-gas" + q, token=logist)[1]
    assert [(e["type"], e.get("delta_l"), e.get("scale_l"), e["balance_l"]) for e in r["rows"]] == [
        ("arrival", None, 0, 0), ("departure", 25000, 25000, 25000), ("unload", -5000, None, 20000),
        ("refuel", 1000, None, 21000), ("unload", -6000, None, 15000), ("arrival", None, 14900, 14900)]
    assert r["rows"][-1]["diff_l"] == -100
    assert r["totals"] == {"opening_l": None, "closing_l": 14900, "loaded_l": 25000, "refueled_l": 1000,
                           "unloaded_l": 11000, "returned_l": 0, "through_l": 26000, "diff_l": -100}
    assert call(public, "/api/logist/vehicle-gas" + q, token=token)[0] == 401
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist#gascar")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=gascar]")
        page.fill("#gc-from", f"{day:%Y-%m-%d}")
        expect(page.locator("#gc-table tbody tr")).to_have_count(6)
        expect(page.locator("#gc-through")).to_contain_text("26 000 л")
        page.reload()                                    # раздел остаётся открытым после обновления
        expect(page.locator("main h1")).to_have_text("Газ по машинам")
        page.screenshot(path=SHOTS / "gas-by-vehicle.png", full_page=True)
        browser.close()
    assert errors == []


def test_logist_assigns_vehicle_to_driver(env):
    """Логист назначает водителю машину и прицеп — приложение водителя переключается на них само."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    ctx.db.save_vehicle({"plate": "Т100АА26", "kind": "tractor", "tank_l": 45000})
    ctx.db.save_vehicle({"plate": "АВ123477", "kind": "trailer", "tank_l": 45000})
    ctx.db.save_vehicle({"plate": "М222ММ77", "kind": ""})
    token = driver_token(public)
    did = call(public, "/api/app/me", token=token)[1]["driver"]["id"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script("window.Android = { notify() {}, requestPush() {} };")
        page.goto(APP_HTML.as_uri())
        page.fill("#server", public)
        page.fill("#login", "ivanov")
        page.fill("#password", PASSWORD)
        page.click("#enter")
        expect(page.locator("#change-vehicle")).to_be_visible()
        # логист назначил сцепку
        code, res = call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": "Т100АА26", "trailer": "АВ123477"}, logist)
        assert code == 200, res
        me = call(public, "/api/app/me", token=token)[1]
        assert me["assigned"]["plate"] == "Т100АА26" and me["assigned"]["trailer"] == "АВ123477" and me["plate"] == "Т100АА26"
        page.evaluate("sync(true)")
        expect(page.locator("#change-vehicle")).to_contain_text("Т100АА26")
        expect(page.locator("#change-vehicle")).to_contain_text("АВ123477")
        expect(page.locator(".toast")).to_contain_text("Логист назначил машину")
        page.click("#change-vehicle")
        expect(page.locator("#assigned-hint")).to_contain_text("Т100АА26 + АВ123477")
        page.screenshot(path=SHOTS / "app-assigned-vehicle.png")
        # водитель может сменить сам; новое назначение логиста снова переключит
        page.click("button.pick:has-text('М222ММ77')")
        page.click("#vehicle-done")
        expect(page.locator("#change-vehicle")).to_contain_text("М222ММ77")
        call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": "Т100АА26"}, logist)
        page.evaluate("sync(true)")
        expect(page.locator("#change-vehicle")).to_contain_text("Т100АА26")
        browser.close()
    assert errors == []
    # в диспетчерской машина водителя — назначенная
    day = datetime.now().strftime("%Y-%m-%d")
    drv = next(d for d in call(public, f"/api/logist/amo/leads?day={day}", token=logist)[1]["drivers"] if d["id"] == did)
    assert (drv["plate"], drv["trailer"], drv["assigned"]["plate"]) == ("Т100АА26", "", "Т100АА26")
    # одну машину двум водителям не дать; прицеп вместо машины, неизвестный номер — понятные ошибки
    other = next(d["id"] for d in ctx.db.q("SELECT id FROM drivers WHERE id<>? AND active=1", (did,)))
    code, res = call(public, f"/api/logist/drivers/{other}/vehicle", "POST", {"plate": "Т100АА26"}, logist)
    assert code == 409 and "уже назначена" in res["error"]
    assert "прицеп" in call(public, f"/api/logist/drivers/{other}/vehicle", "POST", {"plate": "АВ123477"}, logist)[1]["error"]
    assert "нет в справочнике" in call(public, f"/api/logist/drivers/{other}/vehicle", "POST", {"plate": "Х999ХХ99"}, logist)[1]["error"]
    assert call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": "Т100АА26"}, token)[0] == 401
    # снять назначение
    assert call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": ""}, logist)[0] == 200
    assert call(public, "/api/app/me", token=token)[1]["assigned"] is None


def test_assignment_released_after_trip(env):
    """Один водитель — одна машина; вернулась машина на базу после рейса — назначение снимается, остаётся в отчётах."""
    ctx, local, public, logist = env
    ctx.db.save_vehicle({"plate": "М222ММ77", "kind": "", "tank_l": 12000})
    ctx.db.save_vehicle({"plate": "М333ММ77", "kind": "", "tank_l": 12000})
    token = driver_token(public)
    me = call(public, "/api/app/me", token=token)[1]["driver"]
    drv = ctx.db.q("SELECT * FROM drivers WHERE id=?", (me["id"],))[0]
    # водитель раньше взвешивался на другой машине — в «Газовозах» он только на назначенной
    ctx.db.add_weighing("М333ММ77", None, 20000, None, False, "", 24, kind="arrival", driver=drv)
    ctx.db.add_weighing("М333ММ77", None, 26000, None, False, "", 24, kind="departure", driver=drv)
    import time as _t
    _t.sleep(1.1)
    assert call(public, f"/api/logist/drivers/{me['id']}/vehicle", "POST", {"plate": "М222ММ77"}, logist)[0] == 200
    names = lambda: {t["plate"]: t["driver"] for t in call(public, "/api/logist/fleet-gas", token=logist)[1]["trucks"]}  # noqa: E731
    assert names()["М222ММ77"] == drv["name"] and names()["М333ММ77"] == ""
    # приехал на налив, уехал к клиентам — назначение держится
    _t.sleep(1.1)
    ctx.db.add_weighing("М222ММ77", None, 14000, None, False, "", 24, kind="arrival", driver=drv)
    ctx.db.add_weighing("М222ММ77", None, 20000, None, False, "", 24, kind="departure", driver=drv)
    assert call(public, "/api/app/me", token=token)[1]["assigned"]["plate"] == "М222ММ77"
    # вернулся на базу — рейс закрыт, назначение снято, водитель и машина свободны
    _t.sleep(1.1)
    ctx.db.add_weighing("М222ММ77", None, 14500, None, False, "", 24, kind="arrival", driver=drv)
    me2 = call(public, "/api/app/me", token=token)[1]
    assert me2["assigned"] is None
    assert names()["М222ММ77"] == ""
    # в отчётах водитель остался
    assert ctx.db.q("SELECT COUNT(*) AS n FROM weighings WHERE plate='М222ММ77' AND driver_id=?", (me["id"],))[0]["n"] == 3
    # история назначений: кто, на чём, кто назначил, почему снято, сколько рейсов
    h = call(public, "/api/logist/assignments?from=2000-01-01&to=2100-01-01", token=logist)[1]
    row = next(x for x in h["rows"] if x["plate"] == "М222ММ77")
    assert row["driver"] == drv["name"] and row["by"] and not row["open"]
    assert row["end_reason"].startswith("рейс закрыт") and row["trips"] == 1
    assert drv["name"] in [d["name"] for d in h["drivers"]]
    # новое назначение — открытая строка; переназначение закрывает её с причиной
    call(public, f"/api/logist/drivers/{me['id']}/vehicle", "POST", {"plate": "М333ММ77"}, logist)
    call(public, f"/api/logist/drivers/{me['id']}/vehicle", "POST", {"plate": "М222ММ77"}, logist)
    rows = call(public, f"/api/logist/assignments?from=2000-01-01&to=2100-01-01&driver={me['id']}", token=logist)[1]["rows"]
    assert rows[0]["plate"] == "М222ММ77" and rows[0]["open"]
    assert rows[1]["plate"] == "М333ММ77" and rows[1]["end_reason"] == "назначена другая машина"
    from playwright.sync_api import expect, sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist#assignments")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=assignments]")
        expect(page.locator("#asg-table")).to_contain_text("едет сейчас")
        page.click("#asg-all")
        expect(page.locator("#asg-table")).to_contain_text("рейс закрыт")
        page.screenshot(path=SHOTS / "assignments.png")
        browser.close()
    assert errors == []


def test_stock_cabinet_balances_and_movement(env):
    """Кабинет остатков и движения: только остатки на базах и газ по машинам, за всё время, без правок."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    assert call(public, "/api/logist/logists", "POST", {"login": "ostatki", "name": "Бухгалтерия", "password": "parol-ostatkov",
                                                         "role": "stock"}, ctx.admin)[0] == 200
    tok = call(public, "/api/logist/login", "POST", {"login": "ostatki", "password": "parol-ostatkov"})[1]["token"]
    bid = call(public, "/api/logist/bases", token=logist)[1]["all"][0]["id"]
    old = (datetime.now() - timedelta(days=70)).strftime("%Y-%m-%dT10:00")
    assert call(public, "/api/logist/bases/moves", "POST", {"kind": "receipt", "base_id": bid, "amount": 5000, "unit": "l",
                                                            "ts": old, "doc": "ТН-1"}, logist)[0] == 200
    me = call(public, "/api/logist/me", token=tok)[1]
    assert me["role"] == "stock" and me["notices"] == 0
    # видит остатки и движение за всё время (приход два месяца назад — тоже), по месяцам
    r = call(public, "/api/logist/bases?month=all", token=tok)[1]
    assert any(m["doc"] == "ТН-1" for m in r["moves"]) and r["stats"]["total"]["received"] >= 5000
    assert all(len(d["day"]) == 7 for b in r["stats"]["bases"] for d in b["days"])
    assert call(public, "/api/logist/vehicle-gas?from=2000-01-01", token=tok)[0] == 200
    # менять ничего нельзя, и других разделов нет
    assert call(public, "/api/logist/bases/moves", "POST", {"kind": "receipt", "base_id": bid, "amount": 1, "unit": "l"}, tok)[0] == 403
    for path in ("/api/logist/report", "/api/logist/notices", "/api/logist/today", "/api/logist/dashboard", "/api/logist/orders"):
        assert call(public, path, token=tok)[0] == 403, path
    assert call(public, "/api/logist/refs", token=tok)[1]["clients"] == []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist")
        expect(page.locator(".login-page .lg-brand h1")).to_have_text("АвтоВес")
        page.screenshot(path=SHOTS / "login.png")
        page.fill("#l-login", "ostatki")
        page.fill("#l-pass", "parol-ostatkov")
        page.click("#l-enter")
        expect(page.locator("aside .brand small")).to_have_text("Кабинет остатков и движения")
        expect(page.locator("nav button[data-tab]")).to_have_text(["Остатки на базах", "Баланс газа", "Контейнеры", "Отчёт за месяц, т", "Газ по машинам", "Отчёт за день", "Топливо по машинам", "Мой пароль"])
        expect(page.locator("#base-receipt")).to_have_count(0)
        page.click("#base-all")
        expect(page.locator("#base-month")).to_have_text("всё время")
        expect(page.locator("#base-moves")).to_contain_text("ТН-1")
        page.screenshot(path=SHOTS / "stock-cabinet.png", full_page=True)
        page.click("nav [data-tab=gascar]")
        page.click("#gc-all")
        expect(page.locator("#gc-all")).to_have_attribute("aria-pressed", "true")
        browser.close()
    assert errors == []


def test_fleet_gas_on_bases_page(env):
    """«Остатки на базах» → «Газовозы»: газ в каждой цистерне по датчику СУГ × объём цистерны; новый газовоз."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    fake = FakeWiaFleet()
    call(public, "/api/logist/stavtrack", "POST", {"enabled": True, "url": fake.url, "email": "ves@example.ru", "password": "st-parol",
                                                   "fuel_density": "0,84", "max_age_min": 15}, ctx.admin)
    ctx.db.save_vehicle({"plate": "Т100АА26", "kind": "tractor"})
    ctx.db.save_vehicle({"plate": "АВ123477", "kind": "trailer", "tank_l": 45000})
    did = call(public, "/api/app/me", token=driver_token(public))[1]["driver"]["id"]
    assert call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": "Т100АА26", "trailer": "АВ123477"}, logist)[0] == 200
    # новый газовоз — одиночка с цистерной 12 000 л
    assert call(public, "/api/logist/fleet-gas", "POST", {"plate": "м555мм77", "kind": "", "tank_l": "12 000"}, logist)[0] == 200
    assert "тягач" in call(public, "/api/logist/fleet-gas", "POST", {"plate": "Т100АА26", "tank_l": 1000}, logist)[1]["error"]
    assert "100 000" in call(public, "/api/logist/fleet-gas", "POST", {"plate": "М555ММ77", "tank_l": 0}, logist)[1]["error"]
    r = call(public, "/api/logist/fleet-gas", token=logist)[1]
    trucks = {t["plate"]: t for t in r["trucks"]}
    assert {"АВ123477", "М555ММ77"} <= set(trucks) and "Т100АА26" not in trucks   # тягач без цистерны в списке не нужен
    t = trucks["АВ123477"]
    assert (t["tractor"], t["pct"], t["liters"], t["tank_l"]) == ("Т100АА26", 63.5, 28575, 45000)
    assert trucks["М555ММ77"]["liters"] is None and trucks["М555ММ77"]["tank_l"] == 12000
    assert r["total_l"] == sum(x["liters"] if x["liters"] is not None else (x["scale_l"] or 0) for x in r["trucks"])
    assert r["capacity_l"] == sum(x["tank_l"] for x in r["trucks"])
    assert trucks["М555ММ77"]["why"]                 # почему нет процента — видно в карточке
    assert trucks["АВ123477"]["at"] and trucks["АВ123477"]["age_s"] is not None    # время показания трекера, а не запроса
    # машина справочника без объёма: её можно выбрать в «Добавить газовоз», а потом убрать из блока
    ctx.db.save_vehicle({"plate": "К321КК26", "model": "КамАЗ"})
    assert "К321КК26" in [c["plate"] for c in call(public, "/api/logist/fleet-gas", token=logist)[1]["choice"]]
    assert "Т100АА26" not in [c["plate"] for c in call(public, "/api/logist/fleet-gas", token=logist)[1]["choice"]]
    assert call(public, "/api/logist/fleet-gas", "POST", {"plate": "К321КК26", "tank_l": ""}, logist)[0] == 200
    r2 = call(public, "/api/logist/fleet-gas", token=logist)[1]
    assert "К321КК26" in [t["plate"] for t in r2["trucks"]] and "К321КК26" not in [c["plate"] for c in r2["choice"]]
    assert call(public, "/api/logist/fleet-gas", "POST", {"plate": "К321КК26", "remove": True}, logist)[0] == 200
    assert "К321КК26" not in [t["plate"] for t in call(public, "/api/logist/fleet-gas", token=logist)[1]["trucks"]]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist#bases")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=bases]")
        card = page.locator("[data-truck='АВ123477']")
        expect(card).to_contain_text("28\xa0575 л")
        expect(card).to_contain_text("с тягачом Т100АА26")
        expect(page.locator("#fleet-total")).to_have_text(f"{r['total_l']:,} л".replace(",", "\xa0"))
        page.click("#add-truck")
        page.fill("dialog input[name=plate]", "Р777РР77")
        page.select_option("dialog select[name=kind]", "trailer")
        page.fill("dialog input[name=tank_l]", "30000")
        page.click("dialog button[type=submit]")
        expect(page.locator("[data-truck='Р777РР77']")).to_contain_text("из 30\xa0000 л")
        page.locator("#fleet-gas").screenshot(path=SHOTS / "fleet-gas.png")
        browser.close()
    assert errors == []
    fake.server.should_exit = True


def test_lpg_readings_take_fuel_typed_tank_sensors(tmp_path):
    """Датчики СУГ с типом «топливо» в Ставтрэке попадают в газ цистерны, ДУТ бака — нет."""
    from app.stavtrack import Stavtrack, lpg_pct
    db = DB(tmp_path / "l.db")
    stv = Stavtrack(db)
    db.save_vehicle({"plate": "А111АА77", "tank_l": 20000})
    stv.device_for = lambda number: {"id": 7}
    stv.call = lambda path, params=None: [{"deviceId": 7}]
    stv.readings = lambda dev, pos: [
        {"name": "ДУТ бак", "type": "fuel", "value": 300, "unit": "л"},
        {"name": "Процент СУГ", "type": "fuel", "value": 64.0, "unit": "%"},
        {"name": "Объем жидкости, м3", "type": "fuel", "value": 12800, "unit": ""},
        {"name": "Напряжение", "type": "voltage", "value": 27, "unit": "В"}]
    got = stv.lpg_readings("А111АА77")
    assert [r["name"] for r in got] == ["Процент СУГ", "Объем жидкости, м3"]
    assert lpg_pct(got, stv.tanks("А111АА77")) == 64.0


def test_gas_fleet_seeded_with_all_vehicles(tmp_path):
    """При обновлении в «Газовозы» сразу попадают все машины справочника, кроме тягачей и стоп-листа."""
    import sqlite3
    path = tmp_path / "s.db"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE vehicles (plate TEXT PRIMARY KEY, model TEXT NOT NULL DEFAULT '', counterparty TEXT NOT NULL DEFAULT '', "
                      "driver TEXT NOT NULL DEFAULT '', tare REAL, blocked INTEGER NOT NULL DEFAULT 0, comment TEXT NOT NULL DEFAULT '', "
                      "kind TEXT NOT NULL DEFAULT '');"
                      "INSERT INTO vehicles(plate, kind) VALUES('В766КО790', ''), ('Т100АА26', 'tractor'), ('АВ123477', 'trailer');"
                      "INSERT INTO vehicles(plate, blocked) VALUES('Х000ХХ77', 1);")
    con.commit()
    con.close()
    db = DB(path)
    assert [v["plate"] for v in db.vehicles() if v["gas_fleet"]] == ["АВ123477", "В766КО790"]
    db.x("UPDATE vehicles SET gas_fleet=0")
    assert not [v for v in DB(path).vehicles() if v["gas_fleet"]]     # только один раз


def test_fleet_alerts_for_logist(env):
    """Уведомления логисту: трекер газовоза молчит больше часа, газа в цистерне меньше 10 %; сами снимаются."""
    import asyncio
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    fake = FakeWiaFleet()
    call(public, "/api/logist/stavtrack", "POST", {"enabled": True, "url": fake.url, "email": "ves@example.ru", "password": "st-parol",
                                                   "fuel_density": "0,84", "max_age_min": 15}, ctx.admin)
    ctx.db.save_vehicle({"plate": "АВ123477", "kind": "trailer", "tank_l": 45000})

    def check(**kw):
        for k, v in kw.items():
            setattr(fake, k, v)
        ctx.tank_cache.clear()
        asyncio.run(ctx.check_fleet_alerts())
        return {a["kind"]: a for a in call(public, "/api/logist/notices", token=logist)[1]["fleet_alerts"]}

    assert check() == {}
    low = check(lpg=6.4)
    assert set(low) == {"low"} and "6,4 %" in low["low"]["text"]
    assert set(check(lpg=12)) == {"low"}                                          # между 10 и 15 % тревога держится
    assert check(lpg=40) == {}                                                   # газа снова много — снята сама
    silent = check(age_min=95)
    assert set(silent) == {"silent"} and "1 ч 35 мин" in silent["silent"]["text"]
    before = call(public, "/api/logist/me", token=logist)[1]["notices"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        page.goto(public + "/logist#notices")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=notices]")
        box = page.locator("#fleet-alerts")
        expect(box).to_contain_text("АВ123477")
        expect(box).to_contain_text("Трекер молчит")
        page.screenshot(path=SHOTS / "fleet-alerts.png")
        box.locator("button:has-text('Разобрано')").click()
        expect(page.locator("#fleet-alerts")).to_have_count(0)
        browser.close()
    assert call(public, "/api/logist/me", token=logist)[1]["notices"] == before - 1
    assert check() == {}                                     # разобрано — не всплывает снова, пока трекер молчит
    fake.server.should_exit = True


def test_base_tanks(env):
    """На базах несколько ёмкостей: Мотяково 30 000 + 85 000 л, Онуфриево 36 000 + 38 000 л; логист их меняет."""
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    r = call(public, "/api/logist/bases", token=logist)[1]
    now = {b["name"]: b for b in r["now"]["bases"]}
    assert [t["capacity_l"] for t in now["Мотяково"]["tanks"]] == [30000, 85000] and now["Мотяково"]["capacity_l"] == 115000
    assert [t["capacity_l"] for t in now["Онуфриево"]["tanks"]] == [36000, 38000] and now["Онуфриево"]["capacity_l"] == 74000
    mot = now["Мотяково"]
    call(public, "/api/logist/bases/moves", "POST", {"kind": "count", "base_id": mot["id"], "amount": "57500", "unit": "l"}, logist)
    mot = {b["name"]: b for b in call(public, "/api/logist/bases", token=logist)[1]["now"]["bases"]}["Мотяково"]
    assert mot["pct"] == 50 and [t["liters"] for t in mot["tanks"]] == [15000, 42500]
    # логист поменял ёмкости; ошибка — понятная
    assert "через запятую" in call(public, "/api/logist/bases", "POST", {"id": mot["id"], "name": "Мотяково", "tanks": "abc"}, logist)[1]["error"]
    assert call(public, "/api/logist/bases", "POST", {"id": mot["id"], "name": "Мотяково", "tanks": "30 000; 85000, 5000"}, logist)[0] == 200
    mot = {b["name"]: b for b in call(public, "/api/logist/bases", token=logist)[1]["now"]["bases"]}["Мотяково"]
    assert mot["capacity_l"] == 120000 and len(mot["tanks"]) == 3
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(public + "/logist#bases")
        page.fill("#l-login", "olga")
        page.fill("#l-pass", "parol-logista")
        page.click("#l-enter")
        page.click("nav [data-tab=bases]")
        card = page.locator(f"[data-base='{mot['id']}']")
        expect(card.locator(".bt")).to_have_count(3)
        expect(card).to_contain_text("Ёмкость 2 · 85 000 л")
        # третью ёмкость убираем кнопкой на самой бочке, потом добавляем новую
        card.locator(".bt[data-tank='3']").click()
        page.select_option("dialog select[name=drop]", "1")
        page.click("dialog button[type=submit]")
        expect(card.locator(".bt")).to_have_count(2)
        expect(card).to_contain_text("из 115 000 л")
        page.screenshot(path=SHOTS / "base-tanks.png")
        card.locator("button.add-tank").click()
        page.fill("dialog input[name=cap]", "50 000")
        page.click("dialog button[type=submit]")
        expect(card.locator(".bt")).to_have_count(3)
        expect(card).to_contain_text("Ёмкость 3 · 50 000 л")
        expect(card).to_contain_text("из 165 000 л")
        browser.close()
    assert errors == []
