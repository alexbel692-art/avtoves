"""Обзорный тур в приложении: водитель, механик и кладовщик при первом входе."""
from datetime import date

from test_v2 import APP_HTML, PASSWORD, SHOTS, call, env  # noqa: F401

SHOW = "window.AVTOVES_NO_TOUR = false; window.Android = { notify() {}, requestPush() {}, requestLocation() {} };"
P = "Т100АА26"


def login(browser, public, who, password, size=(390, 844), dark=False):
    page = browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="ru-RU").new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.add_init_script(SHOW)
    page.goto(APP_HTML.as_uri())
    page.fill("#server", public)
    page.fill("#login", who)
    page.fill("#password", password)
    page.click("#enter")
    return page


def walk(page, name):
    """Проходит тур до конца; карточка на каждом шаге целиком на экране и не закрывает подсвеченную кнопку."""
    from playwright.sync_api import expect
    titles = []
    total = int(page.locator("#tour-count").inner_text().split()[-1])
    for i in range(total):
        expect(page.locator("#tour-count")).to_have_text(f"{i + 1} из {total}")
        page.wait_for_timeout(120)
        titles.append(page.locator("#tour-title").inner_text())
        page.screenshot(path=SHOTS / f"tour-{name}-{i + 1}.png")
        card, spot = page.locator(".tour-card").bounding_box(), page.locator(".tour-spot").bounding_box()
        h, w = page.viewport_size["height"], page.viewport_size["width"]
        assert card["y"] >= 0 and card["y"] + card["height"] <= h and card["x"] >= 0 and card["x"] + card["width"] <= w, (titles[-1], card)
        if i:
            assert not page.locator(".tour-spot.none").count(), titles[-1]
            assert card["y"] >= spot["y"] + spot["height"] or card["y"] + card["height"] <= spot["y"], (titles[-1], card, spot)
        page.click("#tour-next")
    expect(page.locator("#tour")).to_have_count(0)
    return titles


def test_driver_tour(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # без машины и заказов, на маленьком телефоне
        page = login(browser, public, "ivanov", PASSWORD, (360, 640))
        expect(page.locator("#tour")).to_be_visible()
        assert len(walk(page, "driver-small")) == 10
        expect(page.locator("#tab-main")).to_have_attribute("aria-current", "page")
        page.reload()                                        # второй раз сам не открывается
        page.wait_for_timeout(1200)
        expect(page.locator("#tour")).to_have_count(0)
        assert page.errors == []
        # с машиной и заказом
        did = ctx.db.q("SELECT id FROM drivers WHERE login='ivanov'")[0]["id"]
        assert call(public, f"/api/logist/drivers/{did}/vehicle", "POST", {"plate": P}, logist)[0] == 200
        code, res = call(public, "/api/logist/orders", "POST", {"client_id": 1, "address": "Тестовая улица, 1",
                         "liters": 3000, "driver_id": did, "day": date.today().isoformat()}, logist)
        assert code == 200, res
        page = login(browser, public, "ivanov", PASSWORD)
        expect(page.locator("#tour")).to_be_visible()
        titles = walk(page, "driver")
        assert titles[3] == "Заказы" and titles[-2] == "Конец смены"
        # повтор с экрана «День»; «Назад» телефона — шаг назад, с первого шага — выход
        page.click("#tab-day")
        page.click("#show-tour")
        page.click("#tour-next")
        assert page.evaluate("avtovesBack()") and page.locator("#tour-count").inner_text() == "1 из 10"
        assert page.evaluate("avtovesBack()")
        expect(page.locator("#tour")).to_have_count(0)
        assert page.errors == []
        # тур ничего не записал и не снял водителя с машины
        assert ctx.db.q("SELECT as_plate FROM drivers WHERE id=?", (did,))[0]["as_plate"] == P
        assert not ctx.db.q("SELECT 1 FROM unloads") and not ctx.db.q("SELECT 1 FROM weighings")
        # «Пропустить» запоминается
        page = login(browser, public, "ivanov", PASSWORD)
        page.click("#tour-skip")
        page.reload()
        page.wait_for_timeout(1200)
        expect(page.locator("#tour")).to_have_count(0)
        browser.close()


def test_mechanic_and_storekeeper_tours(env):
    from playwright.sync_api import expect, sync_playwright
    ctx, local, public, logist = env
    base = call(public, "/api/logist/bases", token=logist)[1]["all"][0]["id"]
    for who, role, extra in (("mech", "mechanic", {}), ("sklad", "storekeeper", {"bases": [base]})):
        assert call(public, "/api/logist/logists", "POST", {"login": who, "name": "Проверка", "password": "parol-test1", "role": role, **extra}, ctx.admin)[0] == 200
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = login(browser, public, "mech", "parol-test1", (360, 640))
        expect(page.locator("#tour")).to_be_visible()
        assert walk(page, "mech")[-1] == "Готово"
        page.click("#tab-st-more")
        page.click("#show-tour")
        expect(page.locator("#tour")).to_be_visible()
        assert page.errors == []
        page = login(browser, public, "sklad", "parol-test1", (360, 640))
        expect(page.locator("#tour")).to_be_visible()
        assert len(walk(page, "store")) == 8
        expect(page.locator("#new-receipt")).to_be_visible()
        page.reload()
        page.wait_for_timeout(1200)
        expect(page.locator("#tour")).to_have_count(0)
        page.click("#tab-st-more")
        page.click("#show-tour")
        expect(page.locator("#tour")).to_be_visible()
        assert not ctx.db.q("SELECT 1 FROM base_moves WHERE kind='receipt'")      # тур ничего не записал
        assert page.errors == []
        browser.close()
