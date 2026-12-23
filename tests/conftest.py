"""Обзорный тур приложения сам открывается при первом входе. В остальных тестах он закрыл бы кнопки, поэтому выключен;
тест тура включает его обратно: window.AVTOVES_NO_TOUR = false."""
import pytest


@pytest.fixture(autouse=True)
def no_tour(monkeypatch):
    from playwright.sync_api import Browser

    def quiet(name):
        make = getattr(Browser, name)

        def wrapped(self, **kw):
            c = make(self, **kw)
            c.add_init_script("window.AVTOVES_NO_TOUR = true;")
            return c
        monkeypatch.setattr(Browser, name, wrapped)
    quiet("new_context")
    quiet("new_page")
