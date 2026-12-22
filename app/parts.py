"""Механик: запчасти по каждой машине и ремонты.

Запчасть проходит путь: нужна → заказана (поставщик, цена, срок доставки) → пришла → установлена (дата, пробег).
Установленные остаются историей машины: что, когда, на каком пробеге поставили и сколько это стоило.
Ремонт: что делаем, примерный срок готовности, стоит ли машина. Логист видит, какая машина в ремонте и до какого числа.
Срок доставки или ремонта прошёл — механик получает уведомление один раз; перенёс срок — предупредим заново.
"""
from __future__ import annotations

from datetime import date, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS parts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    plate        TEXT NOT NULL,
    name         TEXT NOT NULL,
    article      TEXT NOT NULL DEFAULT '',      -- номер детали по каталогу
    qty          TEXT NOT NULL DEFAULT '',      -- «2 шт», «40 л»
    supplier     TEXT NOT NULL DEFAULT '',
    price        REAL,                          -- за всё, ₽ (если известна)
    note         TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'need',  -- need / ordered / arrived / installed
    eta          TEXT,                          -- когда привезут, примерно
    issue_id     TEXT NOT NULL DEFAULT '',      -- по какой заявке водителя
    created      TEXT NOT NULL,
    created_by   TEXT NOT NULL DEFAULT '',
    ordered_at   TEXT,
    arrived_at   TEXT,
    installed_at TEXT,
    installed_km REAL,
    deleted      TEXT
);
CREATE INDEX IF NOT EXISTS parts_plate ON parts(plate, status);
CREATE TABLE IF NOT EXISTS repairs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plate      TEXT NOT NULL,
    title      TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    stands     INTEGER NOT NULL DEFAULT 1,      -- 1 — машина стоит, 0 — пока ездит
    started    TEXT NOT NULL,
    eta        TEXT,                            -- когда будет готова, примерно
    created    TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    done_at    TEXT,
    done_by    TEXT NOT NULL DEFAULT '',
    done_note  TEXT NOT NULL DEFAULT '',
    done_km    REAL,
    deleted    TEXT
);
CREATE INDEX IF NOT EXISTS repairs_plate ON repairs(plate, done_at);
-- о каком просроченном сроке уже предупредили (срок перенесли — ключ другой, предупредим снова)
CREATE TABLE IF NOT EXISTS late_sent (kind TEXT NOT NULL, ref INTEGER NOT NULL, eta TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (kind, ref, eta));
"""
STEPS = ("need", "ordered", "arrived", "installed")


def init(db):
    with db.lock:
        db.conn.executescript(SCHEMA)
        db.conn.commit()


def ru(day: str | None) -> str:
    return f"{day[8:10]}.{day[5:7]}" if day else ""


def late_days(eta: str | None, today: date) -> int:
    """На сколько дней прошёл срок (0 — ещё не прошёл или срока нет)."""
    return max(0, (today - date.fromisoformat(eta)).days) if eta else 0


def part_row(p: dict, today: date | None = None) -> dict:
    today = today or date.today()
    return {**p, "late_days": late_days(p["eta"], today) if p["status"] == "ordered" else 0}


def set_status(db, p: dict, status: str, now: str, km: float | None = None):
    """Перевести запчасть на шаг. Шаг назад (ошиблись кнопкой) стирает даты следующих шагов."""
    at = {"ordered": p["ordered_at"], "arrived": p["arrived_at"], "installed": p["installed_at"]}
    pos = STEPS.index(status)
    for i, s in enumerate(STEPS[1:], 1):
        at[s] = None if i > pos else (now if s == status and p["status"] != status else at[s])
    db.x("UPDATE parts SET status=?, ordered_at=?, arrived_at=?, installed_at=?, installed_km=? WHERE id=?",
         (status, at["ordered"], at["arrived"], at["installed"],
          (km if km is not None else p["installed_km"]) if status == "installed" else None, p["id"]))


def by_car(db, today: date | None = None) -> dict[str, dict]:
    """Для каждой машины: запчасти в работе, открытые ремонты, затраты за год, когда придёт последняя запчасть."""
    today = today or date.today()
    empty = lambda: {"parts": [], "repairs": [], "parts_year_rub": 0.0, "parts_year_n": 0, "parts_eta": None}  # noqa: E731
    out: dict[str, dict] = {}
    for p in db.q("SELECT * FROM parts WHERE deleted IS NULL AND status<>'installed' ORDER BY id"):
        out.setdefault(p["plate"], empty())["parts"].append(part_row(p, today))
    for s in db.q("SELECT plate, COUNT(*) AS n, SUM(COALESCE(price, 0)) AS rub FROM parts WHERE deleted IS NULL "
                  "AND status='installed' AND installed_at>=? GROUP BY plate", (f"{today.year}-01-01",)):
        out.setdefault(s["plate"], empty()).update(parts_year_rub=round(s["rub"] or 0, 2), parts_year_n=s["n"])
    for c in out.values():
        order = {"arrived": 0, "need": 1, "ordered": 2}
        c["parts"].sort(key=lambda p: (-p["late_days"], order[p["status"]], p["eta"] or "9999", p["id"]))
        waits = [p["eta"] for p in c["parts"] if p["status"] == "ordered" and p["eta"]]
        c["parts_eta"] = max(waits) if waits else None
    for r in db.q("SELECT * FROM repairs WHERE deleted IS NULL AND done_at IS NULL ORDER BY stands DESC, id"):
        c = out.setdefault(r["plate"], empty())
        # запчасти приедут позже, чем обещан ремонт, — срок ремонта пора сдвинуть
        clash = c["parts_eta"] if r["eta"] and c["parts_eta"] and c["parts_eta"] > r["eta"] else None
        c["repairs"].append({**r, "stands": bool(r["stands"]), "late_days": late_days(r["eta"], today), "parts_later": clash})
    return out


def standing(db) -> dict[str, str]:
    """Машины, которые стоят в ремонте: {госномер: 'в ремонте до 25.12'}."""
    out: dict[str, str] = {}
    for r in db.q("SELECT plate, eta FROM repairs WHERE deleted IS NULL AND done_at IS NULL AND stands=1 ORDER BY eta IS NULL, eta"):
        out[r["plate"]] = "в ремонте" + (f" до {ru(r['eta'])}" if r["eta"] else "")
    return out


def history(db, plate: str) -> dict:
    """Учёт по машине: все запчасти, все ремонты и сколько потрачено."""
    parts = [part_row(p) for p in db.q("SELECT * FROM parts WHERE deleted IS NULL AND plate=? "
                                       "ORDER BY COALESCE(installed_at, created) DESC, id DESC LIMIT 500", (plate,))]
    repairs = [{**r, "stands": bool(r["stands"]), "days": repair_days(r)} for r in db.q(
        "SELECT * FROM repairs WHERE deleted IS NULL AND plate=? ORDER BY started DESC, id DESC LIMIT 200", (plate,))]
    done = [p for p in parts if p["status"] == "installed"]
    return {"plate": plate, "parts": parts, "repairs": repairs, "installed_n": len(done),
            "installed_rub": round(sum(p["price"] or 0 for p in done), 2),
            "stood_days": sum(r["days"] for r in repairs if r["stands"])}


def repair_days(r: dict) -> int:
    end = date.fromisoformat(r["done_at"][:10]) if r["done_at"] else date.today()
    return max(1, (end - date.fromisoformat(r["started"][:10])).days + 1)


def check_late(db, today: date | None = None) -> list[tuple[str, str]]:
    """Просроченные доставки и ремонты, о которых ещё не предупреждали: [(заголовок, текст)]."""
    today = today or date.today()
    now, out = datetime.now().isoformat(timespec="seconds"), []
    late = today.isoformat()
    todo = [("part", p, "Запчасть задерживается", f"{p['plate']}: {p['name']}, ждали {ru(p['eta'])}"
             + (f", {p['supplier']}" if p["supplier"] else ""))
            for p in db.q("SELECT * FROM parts WHERE deleted IS NULL AND status='ordered' AND eta<?", (late,))]
    todo += [("repair", r, "Срок ремонта прошёл", f"{r['plate']}: {r['title']}, обещали {ru(r['eta'])}")
             for r in db.q("SELECT * FROM repairs WHERE deleted IS NULL AND done_at IS NULL AND eta<?", (late,))]
    for kind, r, title, text in todo:
        if db.q("SELECT 1 FROM late_sent WHERE kind=? AND ref=? AND eta=?", (kind, r["id"], r["eta"])):
            continue
        db.x("INSERT INTO late_sent(kind, ref, eta, at) VALUES(?,?,?,?)", (kind, r["id"], r["eta"], now))
        out.append((title, text))
    return out


def issue_text(db, issue_id: str) -> str:
    """Водителю под его заявкой: что с запчастями — «заказано, ждём 25.12»."""
    rows = db.q("SELECT status, eta FROM parts WHERE issue_id=? AND deleted IS NULL", (issue_id,))
    if not rows:
        return ""
    if any(r["status"] == "need" for r in rows):
        return "нужна запчасть"
    waits = [r["eta"] or "" for r in rows if r["status"] == "ordered"]
    if waits:
        return "запчасть заказана" + (f", ждём {ru(max(waits))}" if max(waits) else "")
    return "запчасть пришла" if any(r["status"] == "arrived" for r in rows) else ""
