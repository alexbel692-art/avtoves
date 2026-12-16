"""Остатки газа на базах (Онуфриево, Мотяково) и движение газа через базы.

Датчиков уровня в ёмкостях баз пока нет, поэтому остаток считается по движению:
    остаток = последний остаток по замеру + приход по документам − отгружено в газовозы ± поправки.
Остаток по замеру логист вносит вручную (при запуске и при инвентаризации) — с этого момента счёт идёт заново.
Когда появятся датчики, их показания станут такими же «замерами».

Отгрузка в газовозы:
- на базе с весами АвтоВес — сама, по взвешиваниям: газ при выезде − газ при заезде (рейс весовой);
- на базе без весов — логист вносит вручную (машина, литры).
Отвезено клиентам с базы: выгрузка относится к базе, где эта машина последний раз заливалась до выгрузки.
"""
from __future__ import annotations

import re
from datetime import datetime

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
KINDS = {"receipt": "Приход", "count": "Остаток по замеру", "loading": "Отгрузка в газовоз", "adjust": "Поправка"}


def init(db):
    with db.lock:
        db.conn.executescript(SCHEMA)
        if "capacity_l" not in {r[1] for r in db.conn.execute("PRAGMA table_info(bases)")}:
            db.conn.execute("ALTER TABLE bases ADD COLUMN capacity_l REAL")
        if "tanks" not in {r[1] for r in db.conn.execute("PRAGMA table_info(bases)")}:
            # ёмкости базы: объёмы через запятую, л. Общий объём базы — их сумма
            db.conn.execute("ALTER TABLE bases ADD COLUMN tanks TEXT NOT NULL DEFAULT ''")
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


def scale_loadings(db, density: float, start: str = "", end: str = "9999") -> list[dict]:
    """Отгрузки на базе с весами: по каждому рейсу «заехал → уехал» — сколько газа залили в машину."""
    base = db.q("SELECT id, name FROM bases WHERE scale=1 AND active=1 ORDER BY id LIMIT 1")
    if not base:
        return []
    rows = db.q("SELECT id, plate, trailer, w2_ts, gas_in, gas_out FROM trips WHERE status<>'cancelled' "
                "AND w2_ts IS NOT NULL AND gas_in IS NOT NULL AND gas_out IS NOT NULL AND w2_ts>=? AND w2_ts<=? "
                "ORDER BY w2_ts", (start, end))
    return [{"id": f"t{r['id']}", "base_id": base[0]["id"], "kind": "loading", "source": "scale", "ts": r["w2_ts"],
             "plate": r["plate"], "trailer": r.get("trailer") or "",
             "liters": round((r["gas_out"] - r["gas_in"]) / density), "doc": "", "comment": "по весам"}
            for r in rows]


def manual_moves(db, start: str = "", end: str = "9999") -> list[dict]:
    return [r | {"source": "manual"} for r in db.q(
        "SELECT m.*, b.name AS base FROM base_moves m JOIN bases b ON b.id=m.base_id "
        "WHERE m.deleted IS NULL AND m.ts>=? AND m.ts<=? ORDER BY m.ts", (start, end))]


def balances(db, density: float) -> dict:
    """Остатки сейчас: по каждой базе и вместе."""
    loads = scale_loadings(db, density)
    out = []
    for b in db.q("SELECT * FROM bases WHERE active=1 ORDER BY id"):
        count = db.q("SELECT * FROM base_moves WHERE base_id=? AND kind='count' AND deleted IS NULL "
                     "ORDER BY ts DESC, id DESC LIMIT 1", (b["id"],))
        since = count[0]["ts"] if count else ""
        moves = db.q("SELECT kind, liters FROM base_moves WHERE base_id=? AND deleted IS NULL AND kind<>'count' AND ts>?",
                     (b["id"], since))
        received = sum(m["liters"] for m in moves if m["kind"] == "receipt")
        loaded = sum(m["liters"] for m in moves if m["kind"] == "loading")
        adjust = sum(m["liters"] for m in moves if m["kind"] == "adjust")
        if b["scale"]:
            loaded += sum(x["liters"] for x in loads if x["ts"] > since and x["base_id"] == b["id"])
        start = count[0]["liters"] if count else 0.0
        liters = round(start + received - loaded + adjust)
        cap = b.get("capacity_l")
        pct = round(max(0, liters) / cap * 100, 1) if cap else None
        # по ёмкостям — пропорционально объёму: датчиков в ёмкостях нет, остаток известен по базе целиком
        tanks = [{"capacity_l": t, "liters": round(t * pct / 100) if pct is not None else None}
                 for t in tank_list(b.get("tanks"))]
        out.append({"id": b["id"], "name": b["name"], "scale": bool(b["scale"]), "capacity_l": cap, "tanks": tanks,
                    "pct": pct,
                    "liters": liters,
                    "count_l": round(start) if count else None, "count_ts": since or None,
                    "received_l": round(received), "loaded_l": round(loaded), "adjust_l": round(adjust)})
    cap = sum(x["capacity_l"] or 0 for x in out)
    total = sum(x["liters"] for x in out)
    return {"bases": out, "total": total, "capacity_l": cap or None,
            "pct": round(max(0, total) / cap * 100, 1) if cap and all(x["capacity_l"] for x in out) else None,
            "at": datetime.now().isoformat(timespec="seconds")}


def loading_events(db, density: float) -> list[dict]:
    """Все заливки газа в машины (по весам и вручную), чтобы понять, с какой базы газ у клиента."""
    ev = [{"plate": x["plate"], "ts": x["ts"], "base_id": x["base_id"]}
          for x in scale_loadings(db, density) if x["liters"] > 0]
    ev += [{"plate": m["plate"], "ts": m["ts"], "base_id": m["base_id"]}
           for m in manual_moves(db) if m["kind"] == "loading" and m["plate"]]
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

    for m in manual_moves(db, start, end):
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
