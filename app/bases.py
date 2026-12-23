"""Остатки газа на базах (Онуфриево, Мотяково) и движение газа через базы.

Датчиков уровня в ёмкостях баз пока нет, поэтому остаток считается по движению:
    остаток = последний остаток по замеру + приход по документам − отгружено в газовозы + слито обратно на базу ± поправки.
Остаток по замеру логист вносит вручную (при запуске и при инвентаризации) — с этого момента счёт идёт заново.
Когда появятся датчики, их показания станут такими же «замерами».

Отгрузка в газовозы:
- на базе с весами АвтоВес — сама, по взвешиваниям (см. gasflow);
- на базе без весов — логист вносит вручную (машина, литры).
Отвезено клиентам с базы: выгрузка относится к базе, где эта машина последний раз заливалась до выгрузки.
"""
from __future__ import annotations

import re
from datetime import datetime

from .gasflow import Flow, move_kg

SCHEMA = """
CREATE TABLE IF NOT EXISTS bases (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL UNIQUE,
    scale     INTEGER NOT NULL DEFAULT 0,      -- 1: на этой базе весы АвтоВес, отгрузка считается по взвешиваниям
    capacity_l REAL,                           -- объём ёмкостей (газгольдеров) базы, л — для процента заполнения
    active    INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS base_moves (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    base_id   INTEGER NOT NULL,
    kind      TEXT NOT NULL,                   -- receipt: приход / count: остаток по замеру / loading: отгрузка в газовоз / adjust: поправка
    liters    REAL NOT NULL,                   -- для count — остаток; для adjust может быть меньше нуля
    ts        TEXT NOT NULL,
    plate     TEXT NOT NULL DEFAULT '',
    doc       TEXT NOT NULL DEFAULT '',        -- номер накладной
    comment   TEXT NOT NULL DEFAULT '',
    created   TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    deleted   TEXT
);
CREATE INDEX IF NOT EXISTS ix_base_moves ON base_moves(base_id, ts);
"""
DEFAULT_BASES = ("Онуфриево", "Мотяково")
DEFAULT_TANKS = {"Мотяково": (30000, 85000), "Онуфриево": (36000, 38000)}
KINDS = {"receipt": "Приход", "count": "Остаток по замеру", "loading": "Отгрузка в газовоз", "return": "Слили с машины на базу", "adjust": "Поправка"}


def init(db):
    with db.lock:
        db.conn.executescript(SCHEMA)
        if "capacity_l" not in {r[1] for r in db.conn.execute("PRAGMA table_info(bases)")}:
            db.conn.execute("ALTER TABLE bases ADD COLUMN capacity_l REAL")
        if "tanks" not in {r[1] for r in db.conn.execute("PRAGMA table_info(bases)")}:
            # ёмкости базы: объёмы через запятую, л. Общий объём базы — их сумма
            db.conn.execute("ALTER TABLE bases ADD COLUMN tanks TEXT NOT NULL DEFAULT ''")
        have = {r[1] for r in db.conn.execute("PRAGMA table_info(base_moves)")}
        # как ввели: количество и единицы (т / кг / л); фото накладной (путь в папке данных)
        # driver_id, op_id — загрузку на базе записал водитель из приложения (op_id не даёт задвоить при повторной отправке)
        for col, ddl in (("amount", "REAL"), ("unit", "TEXT NOT NULL DEFAULT ''"), ("photo", "TEXT NOT NULL DEFAULT ''"),
                         ("driver_id", "INTEGER"), ("op_id", "TEXT"), ("kg", "REAL")):
            if col not in have:
                db.conn.execute(f"ALTER TABLE base_moves ADD COLUMN {col} {ddl}")
        if not db.conn.execute("SELECT 1 FROM bases LIMIT 1").fetchone():
            for name in DEFAULT_BASES:
                db.conn.execute("INSERT INTO bases(name) VALUES(?)", (name,))
        # ёмкости на базах (со слов заказчика); ставятся один раз, дальше логист меняет их в «Базы и весы»
        if not db.conn.execute("SELECT 1 FROM kv WHERE key='base_tanks_init'").fetchone():
            for name, tanks in DEFAULT_TANKS.items():
                db.conn.execute("UPDATE bases SET tanks=?, capacity_l=? WHERE name=? AND tanks=''",
                                (",".join(str(t) for t in tanks), sum(tanks), name))
            db.conn.execute("INSERT INTO kv(key, value) VALUES('base_tanks_init', '1')")
        db.conn.commit()


def tank_list(text) -> list[float]:
    """«30000, 85 000» → [30000.0, 85000.0]."""
    out = []
    for part in re.split(r"[;,+\n]+", str(text or "")):
        part = part.replace(" ", "").replace("\xa0", "").replace(",", ".")
        if part:
            out.append(float(part))
    return out


def scale_loadings(db, density: float, start: str = "", end: str = "9999", flow: Flow | None = None) -> list[dict]:
    """Отгрузки на базе с весами: сколько газа залили в машину. Нет въезда, выезда или тары — расчётно (est)."""
    return [x for x in (flow or Flow(db, density)).loads()[0] if start <= x["ts"] <= end]


def manual_moves(db, start: str = "", end: str = "9999", density: float = 0.55, base_id: int | None = None) -> list[dict]:
    """Записи по базам. Масса — как ввели; литры считаем из неё по нынешней плотности."""
    rows = db.q("SELECT m.*, b.name AS base FROM base_moves m JOIN bases b ON b.id=m.base_id "
                "WHERE m.deleted IS NULL AND m.ts>=? AND m.ts<=?" + (" AND m.base_id=?" if base_id else "") + " ORDER BY m.ts, m.id",
                (start, end, base_id) if base_id else (start, end))
    for r in rows:
        kg = move_kg(r, density)
        r.update(source="manual", kg_x=kg, kg=round(kg), liters=round(kg / density, 1))
    return rows


def base_state(db, b: dict, density: float, before: str = "", loads: list | None = None, moves: list | None = None) -> dict:
    """Остаток базы на момент before (не включая его; '' — сейчас): от последнего замера до этого момента.
    Считаем в килограммах; литры — по плотности."""
    end = before or "9999"
    loads = scale_loadings(db, density) if loads is None else loads
    moves = manual_moves(db, "", "9999", density, b["id"]) if moves is None else moves
    counts = [m for m in moves if m["kind"] == "count" and m["ts"] < end]
    count = counts[-1] if counts else None
    since = count["ts"] if count else ""
    kg = {"receipt": 0.0, "loading": 0.0, "return": 0.0, "adjust": 0.0}
    for m in moves:
        if m["kind"] != "count" and since < m["ts"] < end:
            kg[m["kind"]] += m["kg_x"]
    if b["scale"]:
        kg["loading"] += sum(x["kg"] for x in loads if since < x["ts"] < end and x["base_id"] == b["id"])
    total = (count["kg_x"] if count else 0.0) + kg["receipt"] - kg["loading"] + kg["return"] + kg["adjust"]
    return {"liters": round(total / density), "kg": total, "count": count, "since": since, "received": kg["receipt"] / density,
            "loaded": kg["loading"] / density, "returned": kg["return"] / density, "adjust": kg["adjust"] / density}


def shortages(db, b: dict, density: float, loads: list, start: str = "", end: str = "9999", moves: list | None = None) -> list[dict]:
    """Замеры базы за период: сколько должно было быть и сколько оказалось. Первый замер сравнивать не с чем."""
    moves = manual_moves(db, "", "9999", density, b["id"]) if moves is None else moves
    out = []
    for m in moves:
        if m["kind"] != "count" or not start <= m["ts"] <= end:
            continue
        s = base_state(db, b, density, m["ts"], loads, moves)
        if s["count"]:
            out.append({"ts": m["ts"], "base": b["name"], "must_t": round(s["kg"] / 1000, 3), "fact_t": round(m["kg_x"] / 1000, 3),
                        "diff_t": round((m["kg_x"] - s["kg"]) / 1000, 3), "since": s["since"]})
    return out


def tonnes(liters, density: float) -> float | None:
    return None if liters is None else round(liters * density / 1000, 3)


def balances(db, density: float, only: set | None = None) -> dict:
    """Остатки сейчас: по каждой базе и вместе. only — id баз (кладовщик видит только свои)."""
    loads = scale_loadings(db, density)
    out = []
    for b in db.q("SELECT * FROM bases WHERE active=1 ORDER BY id"):
        if only is not None and b["id"] not in only:
            continue
        s = base_state(db, b, density, "", loads)
        liters, count = s["liters"], s["count"]
        cap = b.get("capacity_l")
        pct = round(max(0, liters) / cap * 100, 1) if cap else None
        # по ёмкостям — пропорционально объёму: датчиков в ёмкостях нет, остаток известен по базе целиком
        tanks = [{"capacity_l": t, "liters": round(t * pct / 100) if pct is not None else None}
                 for t in tank_list(b.get("tanks"))]
        out.append({"id": b["id"], "name": b["name"], "scale": bool(b["scale"]), "capacity_l": cap, "tanks": tanks,
                    "pct": pct, "liters": liters, "t": tonnes(liters, density),
                    "count_l": round(count["liters"]) if count else None, "count_ts": s["since"] or None,
                    "received_l": round(s["received"]), "loaded_l": round(s["loaded"]), "adjust_l": round(s["adjust"]),
                    "returned_t": tonnes(s["returned"], density),
                    "received_t": tonnes(s["received"], density), "loaded_kg": round(s["loaded"] * density)})
    cap = sum(x["capacity_l"] or 0 for x in out)
    total = sum(x["liters"] for x in out)
    return {"bases": out, "total": total, "t": tonnes(total, density), "capacity_l": cap or None,
            "pct": round(max(0, total) / cap * 100, 1) if cap and out and all(x["capacity_l"] for x in out) else None,
            "at": datetime.now().isoformat(timespec="seconds")}


def next_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y + m // 12}-{m % 12 + 1:02d}"


def month_report(db, density: float, month: str, only: set | None = None) -> dict:
    """Отчёт за месяц в тоннах по каждой базе."""
    start, end = month + "-01", next_month(month) + "-01"
    r = period_report(db, density, start, end, only)
    return {"month": month, "bases": r["bases"], "total": r["total"], "density": density}


def period_report(db, density: float, start: str, end: str, only: set | None = None, flow: Flow | None = None) -> dict:
    """Базы за период [start, end), т: было, приход, вернули с машин, отгружено, поправки, недостача при замере, осталось."""
    loads = scale_loadings(db, density, flow=flow)
    out, counts = [], []
    t_ = lambda kg: round(kg / 1000, 3)      # noqa: E731
    for b in db.q("SELECT * FROM bases ORDER BY id"):
        if only is not None and b["id"] not in only:
            continue
        every = manual_moves(db, "", "9999", density, b["id"])
        moves = [m for m in every if start <= m["ts"] < end]
        if not b["active"] and not moves:
            continue
        first, last = base_state(db, b, density, start, loads, every), base_state(db, b, density, end, loads, every)
        kg = {k: sum(m["kg_x"] for m in moves if m["kind"] == k) for k in ("receipt", "loading", "return", "adjust")}
        mine = [x for x in loads if b["scale"] and start <= x["ts"] < end and x["base_id"] == b["id"]]
        kg["loading"] += sum(x["kg"] for x in mine)
        found = [c for c in shortages(db, b, density, loads, start, end, every) if c["ts"] < end]
        counts += found
        # всё, что не объясняется приходом и отгрузкой: поправки, разница по замерам и самый первый замер
        other = last["kg"] - first["kg"] - kg["receipt"] - kg["return"] + kg["loading"]
        out.append({"id": b["id"], "name": b["name"], "start_t": t_(first["kg"]), "received_t": t_(kg["receipt"]),
                    "returned_t": t_(kg["return"]), "loaded_t": t_(kg["loading"]), "other_t": t_(other), "end_t": t_(last["kg"]),
                    "adjust_t": t_(kg["adjust"]), "short_t": round(sum(c["diff_t"] for c in found), 3), "counts": len(found),
                    "est_t": t_(sum(x["kg"] for x in mine if x["est"])), "known": first["count"] is not None,
                    "counted": last["count"] is not None,
                    # первый замер внутри периода: счёт пошёл от него
                    "first_t": next((t_(m["kg_x"]) for m in moves if m["kind"] == "count"), None) if first["count"] is None else None,
                    "start_l": first["liters"], "end_l": last["liters"], "receipts": sum(1 for m in moves if m["kind"] == "receipt")})
    keys = ("start_t", "received_t", "returned_t", "loaded_t", "other_t", "adjust_t", "short_t", "end_t")
    return {"bases": out, "counts": sorted(counts, key=lambda c: c["ts"], reverse=True),
            "total": {k: round(sum(x[k] or 0 for x in out), 3) for k in keys}}


def loading_events(db, density: float) -> list[dict]:
    """Все заливки газа в машины (по весам и вручную), чтобы понять, с какой базы газ у клиента."""
    ev = [{"plate": x["plate"], "ts": x["ts"], "base_id": x["base_id"]}
          for x in scale_loadings(db, density) if x["liters"] > 0]
    ev += [{"plate": m["plate"], "ts": m["ts"], "base_id": m["base_id"]}
           for m in manual_moves(db, density=density) if m["kind"] == "loading" and m["plate"]]
    ev.sort(key=lambda e: e["ts"])
    return ev


def month_stats(db, density: float, month: str) -> dict:
    """Сколько газа прошло через каждую базу за месяц: приход, отгрузка в газовозы, отвезено клиентам.
    month='all' — за всё время, по месяцам вместо дней."""
    if month == "all":
        start, end, key = "", "9999", lambda ts: ts[:7]
    else:
        start, end, key = month + "-01", month + "-31T23:59:59", lambda ts: ts[:10]
    bases = {b["id"]: b["name"] for b in db.q("SELECT id, name FROM bases ORDER BY id")}
    rows: dict = {}

    def cell(base_id, day):
        return rows.setdefault(base_id, {}).setdefault(day, {"received": 0.0, "loaded": 0.0, "delivered": 0.0})

    for m in manual_moves(db, start, end, density):
        if m["kind"] == "receipt":
            cell(m["base_id"], key(m["ts"]))["received"] += m["liters"]
        elif m["kind"] == "loading":
            cell(m["base_id"], key(m["ts"]))["loaded"] += m["liters"]
    for x in scale_loadings(db, density, start, end):
        cell(x["base_id"], key(x["ts"]))["loaded"] += x["liters"]
    events = loading_events(db, density)
    for u in db.q("SELECT plate, liters, ts FROM unloads WHERE deleted IS NULL AND ts>=? AND ts<=?", (start, end)):
        src = [e for e in events if e["plate"] == u["plate"] and e["ts"] <= u["ts"]]
        cell(src[-1]["base_id"] if src else 0, key(u["ts"]))["delivered"] += u["liters"]
    out = []
    for base_id, days in rows.items():
        tot = {k: round(sum(d[k] for d in days.values())) for k in ("received", "loaded", "delivered")}
        out.append({"id": base_id, "name": bases.get(base_id, "База не определена"), **tot,
                    "days": [{"day": d, **{k: round(v) for k, v in vals.items()}} for d, vals in sorted(days.items())]})
    out.sort(key=lambda x: (x["id"] == 0, x["id"]))
    total = {k: sum(x[k] for x in out) for k in ("received", "loaded", "delivered")}
    return {"month": month, "bases": out, "total": total}
