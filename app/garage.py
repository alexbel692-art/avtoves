"""Механик: пробег машин, плановое ТО по пробегу или сроку, заправки топливом (дизель) с чеками.

Пробег берётся из Ставтрэка (одометр трекера). Он может не совпадать с панелью машины: механик один раз вводит
показания одометра, дальше к пробегу трекера прибавляется поправка. Без трекера механик вносит пробег вручную.

ТО: механик заводит работы по машине — «Замена масла: каждые 15 000 км или 365 дней, купить: масло 40 л, фильтр».
Когда до работы остаётся меньше warn_km (2000 км) или warn_days (7 дней) — «скоро», когда пробег или срок прошёл — «пора».
О каждом переходе механик получает уведомление один раз; после «ТО выполнено» счёт начинается заново.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from . import care, parts

SCHEMA = """
CREATE TABLE IF NOT EXISTS fuel_fills (
    id         TEXT PRIMARY KEY,              -- код с телефона: повторная отправка не задваивает
    driver_id  INTEGER NOT NULL,
    driver     TEXT NOT NULL DEFAULT '',
    plate      TEXT NOT NULL,
    liters     REAL NOT NULL,
    sum_rub    REAL,
    ts         TEXT NOT NULL,
    km         REAL,                          -- пробег в момент заправки (если известен)
    photo      TEXT NOT NULL DEFAULT '',      -- фото чека: путь в папке данных
    comment    TEXT NOT NULL DEFAULT '',
    created    TEXT NOT NULL,
    deleted    TEXT
);
CREATE INDEX IF NOT EXISTS ix_fuel_fills ON fuel_fills(plate, ts);
CREATE TABLE IF NOT EXISTS mileage (
    plate      TEXT PRIMARY KEY,
    tracker_km REAL,                          -- последний пробег по трекеру
    tracker_at TEXT,
    offset_km  REAL NOT NULL DEFAULT 0,       -- поправка до одометра машины
    manual_km  REAL,                          -- без трекера: пробег, который внёс механик
    manual_at  TEXT
);
CREATE TABLE IF NOT EXISTS service_plans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plate      TEXT NOT NULL,
    name       TEXT NOT NULL,
    every_km   REAL,
    every_days INTEGER,
    parts      TEXT NOT NULL DEFAULT '',      -- что закупить к работе
    last_km    REAL,                          -- когда делали последний раз
    last_date  TEXT,
    warn_km    REAL NOT NULL DEFAULT 2000,
    warn_days  INTEGER NOT NULL DEFAULT 7,
    active     INTEGER NOT NULL DEFAULT 1,
    created    TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS service_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id    INTEGER,
    plate      TEXT NOT NULL,
    name       TEXT NOT NULL,
    km         REAL,
    day        TEXT NOT NULL,
    comment    TEXT NOT NULL DEFAULT '',
    created    TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT ''
);
-- заявки водителя механику: «перегорела лампочка», «стучит подвеска»; механик ставит ✅, когда сделано
CREATE TABLE IF NOT EXISTS issues (
    id         TEXT PRIMARY KEY,              -- код из приложения: повторная отправка не задваивает
    driver_id  INTEGER NOT NULL,
    driver     TEXT NOT NULL,
    plate      TEXT NOT NULL,
    text       TEXT NOT NULL,
    photo      TEXT NOT NULL DEFAULT '',
    created    TEXT NOT NULL,
    done_at    TEXT,
    done_by    TEXT NOT NULL DEFAULT '',
    done_note  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS issues_plate ON issues(plate, created);
CREATE TABLE IF NOT EXISTS service_alerts (
    plan_id    INTEGER NOT NULL,
    stage      TEXT NOT NULL,                 -- soon / due
    at         TEXT NOT NULL,
    seen       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (plan_id, stage)
);
"""


def init(db):
    with db.lock:
        db.conn.executescript(SCHEMA)
        db.conn.commit()


def km_of(db, plate: str) -> dict:
    """Пробег сейчас: {'km', 'src': 'tracker'|'manual'|None, 'at'}."""
    row = (db.q("SELECT * FROM mileage WHERE plate=?", (plate,)) or [None])[0]
    if not row:
        return {"km": None, "src": None, "at": None}
    if row["tracker_km"] is not None and (not row["manual_at"] or (row["tracker_at"] or "") >= row["manual_at"]):
        return {"km": round(row["tracker_km"] + (row["offset_km"] or 0)), "src": "tracker", "at": row["tracker_at"]}
    if row["manual_km"] is not None:
        return {"km": round(row["manual_km"]), "src": "manual", "at": row["manual_at"]}
    return {"km": None, "src": None, "at": None}


def save_tracker_km(db, plate: str, km: float, at: str):
    db.x("INSERT INTO mileage(plate, tracker_km, tracker_at) VALUES(?,?,?) ON CONFLICT(plate) DO UPDATE SET "
         "tracker_km=excluded.tracker_km, tracker_at=excluded.tracker_at", (plate, km, at))


def set_odometer(db, plate: str, km: float, at: str):
    """Механик ввёл показания одометра: с трекером — считаем поправку, без трекера — пробег вручную."""
    row = (db.q("SELECT * FROM mileage WHERE plate=?", (plate,)) or [None])[0]
    if row and row["tracker_km"] is not None:
        db.x("UPDATE mileage SET offset_km=?, manual_km=NULL, manual_at=NULL, tracker_at=? WHERE plate=?",
             (km - row["tracker_km"], at, plate))
    else:
        db.x("INSERT INTO mileage(plate, manual_km, manual_at) VALUES(?,?,?) ON CONFLICT(plate) DO UPDATE SET "
             "manual_km=excluded.manual_km, manual_at=excluded.manual_at", (plate, km, at))


def plan_state(p: dict, km: float | None, today: date | None = None) -> dict:
    """Сколько осталось до работы и её состояние: ok / soon / due / unknown."""
    today = today or date.today()
    left_km = due_km = left_days = due_day = None
    if p.get("every_km") and p.get("last_km") is not None:
        due_km = p["last_km"] + p["every_km"]
        if km is not None:
            left_km = round(due_km - km)
    if p.get("every_days") and p.get("last_date"):
        d = date.fromisoformat(p["last_date"][:10]) + timedelta(days=int(p["every_days"]))
        due_day, left_days = d.isoformat(), (d - today).days
    if left_km is None and left_days is None:
        stage = "unknown"
    elif (left_km is not None and left_km <= 0) or (left_days is not None and left_days <= 0):
        stage = "due"
    elif (left_km is not None and left_km <= (p.get("warn_km") or 0)) or \
            (left_days is not None and left_days <= (p.get("warn_days") or 0)):
        stage = "soon"
    else:
        stage = "ok"
    return {"due_km": due_km, "left_km": left_km, "due_day": due_day, "left_days": left_days, "stage": stage}


STAGE_ORDER = {"due": 0, "soon": 1, "unknown": 2, "ok": 3}


def plan_text(p: dict, st: dict) -> str:
    """«Т100АА26: Замена масла — через 320 км. Купить: масло 40 л»."""
    parts = []
    if st["left_km"] is not None:
        parts.append(f"просрочено на {abs(st['left_km'])} км" if st["left_km"] <= 0 else f"через {st['left_km']} км")
    if st["left_days"] is not None:
        parts.append(f"просрочено на {abs(st['left_days'])} дн" if st["left_days"] <= 0 else f"через {st['left_days']} дн")
    out = f"{p['plate']}: {p['name']} — {', '.join(parts) or 'срок не известен'}"
    return out + (f". Купить: {p['parts']}" if p.get("parts") else "")


def vehicles(db, today: date | None = None) -> list[dict]:
    """Машины для механика: пробег, работы ТО и их состояние, топливо за текущий месяц."""
    month = (today or date.today()).isoformat()[:7]
    fuel = {r["plate"]: r for r in db.q(
        "SELECT plate, SUM(liters) AS l, SUM(COALESCE(sum_rub,0)) AS rub, COUNT(*) AS n FROM fuel_fills "
        "WHERE deleted IS NULL AND ts>=? AND ts<? GROUP BY plate", (month + "-01", month + "-32"))}
    # заявки водителей: открытые и сделанные за последние 7 дней (чтобы водитель видел ✅)
    week = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
    issues: dict[str, list] = {}
    for i in db.q("SELECT id, plate, driver, text, photo<>'' AS photo, created, done_at, done_by, done_note FROM issues "
                  "WHERE done_at IS NULL OR done_at>=? ORDER BY created DESC", (week,)):
        issues.setdefault(i["plate"], []).append({**i, "photo": bool(i["photo"])})
    plans: dict[str, list] = {}
    for p in db.q("SELECT * FROM service_plans WHERE active=1 ORDER BY id"):
        plans.setdefault(p["plate"], []).append(p)
    out = []
    shop = parts.by_car(db, today)
    papers = {v["plate"]: v["docs"] for v in care.docs(db, today)}
    nothing = {"parts": [], "repairs": [], "parts_year_rub": 0.0, "parts_year_n": 0, "parts_eta": None}
    for v in db.vehicles():
        if v.get("blocked"):
            continue
        km = km_of(db, v["plate"])
        rows = []
        for p in plans.get(v["plate"], []):
            st = plan_state(p, km["km"], today)
            rows.append({**p, **st, "text": plan_text(p, st)})
        rows.sort(key=lambda r: (STAGE_ORDER[r["stage"]], r["left_km"] if r["left_km"] is not None else 10**9))
        f = fuel.get(v["plate"]) or {}
        iss = issues.get(v["plate"], [])
        work = shop.get(v["plate"], nothing)
        out.append({**work, "docs": papers.get(v["plate"], {}), "stands": any(r["stands"] for r in work["repairs"]), "issues": iss, "open_issues": sum(1 for i in iss if not i["done_at"]), "plate": v["plate"], "model": v.get("model") or "", "kind": v.get("kind") or "",
                    "km": km["km"], "km_src": km["src"], "km_at": km["at"], "plans": rows,
                    "stage": rows[0]["stage"] if rows else "none",
                    "fuel_month_l": round(f.get("l") or 0, 1), "fuel_month_rub": round(f.get("rub") or 0, 2),
                    "fuel_month_n": f.get("n") or 0})
    order = {**STAGE_ORDER, "none": 4}
    # машина стоит в ремонте — первой; с открытой заявкой водителя — сразу за «Пора ТО»
    out.sort(key=lambda v: (v["kind"] == "trailer", min(order[v["stage"]], 1 if v["open_issues"] else 9, -1 if v["stands"] else 9),
                            v["plate"]))
    return out


def fuel_month(db, month: str) -> dict:
    """Заправки топливом за месяц: по машинам (литры, рубли, расход на 100 км по пробегу) и списком."""
    rows = db.q("SELECT * FROM fuel_fills WHERE deleted IS NULL AND ts>=? AND ts<? ORDER BY ts DESC",
                (month + "-01", month + "-32"))
    cars: dict[str, dict] = {}
    for r in rows:
        c = cars.setdefault(r["plate"], {"plate": r["plate"], "liters": 0.0, "rub": 0.0, "n": 0, "kms": []})
        c["liters"] += r["liters"]
        c["rub"] += r["sum_rub"] or 0
        c["n"] += 1
        if r["km"] is not None:
            c["kms"].append(r["km"])
    out = []
    for c in cars.values():
        run = max(c["kms"]) - min(c["kms"]) if len(c["kms"]) > 1 else None
        out.append({"plate": c["plate"], "liters": round(c["liters"], 1), "rub": round(c["rub"], 2), "n": c["n"],
                    "run_km": round(run) if run else None})
    out.sort(key=lambda c: -c["liters"])
    return {"month": month, "cars": out, "rows": [{**r, "photo": bool(r["photo"])} for r in rows],
            "total_l": round(sum(c["liters"] for c in out), 1), "total_rub": round(sum(c["rub"] for c in out), 2)}


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
