"""Танк-контейнеры с газом: где стоит каждый, кто привёз, кто увёз и сколько в нём газа.

Контейнер ездит между нашими базами на тягаче. «Привёз» прибавляет его газ к остатку базы, «Увёз» убирает тот,
что в контейнере остался. Для этого у каждой записи есть парная строка в движении базы (op_id 'cont:<id>'):
приход, у увоза — со знаком минус. Газ водитель указывает сам, а не указал — считаем по весам:
    газ = вес − тара тягача с прицепом − вес пустого контейнера − топливо.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS containers (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    number  TEXT NOT NULL UNIQUE,
    tare    REAL,                              -- вес пустого контейнера, кг
    tank_l  REAL,                              -- объём, л
    note    TEXT NOT NULL DEFAULT '',
    active  INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS container_moves (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id        TEXT UNIQUE,
    container_id INTEGER NOT NULL,
    kind         TEXT NOT NULL,                -- in: привёз на базу / out: увёз с базы
    base_id      INTEGER NOT NULL,
    driver_id    INTEGER,                      -- кто привёз или увёз
    driver       TEXT NOT NULL DEFAULT '',
    by_driver_id INTEGER,                      -- кто записал (водитель)
    by_name      TEXT NOT NULL DEFAULT '',
    plate        TEXT NOT NULL DEFAULT '',
    ts           TEXT NOT NULL,
    kg           REAL,                         -- газ в контейнере; пусто — не известно
    src          TEXT NOT NULL DEFAULT '',     -- hand: указали / scale: посчитано по весам
    comment      TEXT NOT NULL DEFAULT '',
    created      TEXT NOT NULL,
    deleted      TEXT
);
CREATE INDEX IF NOT EXISTS ix_cont_moves ON container_moves(container_id, ts);
"""
KINDS = {"in": "привёз", "out": "увёз"}
NEAR_H = 3              # взвешивание с контейнером и запись о нём — не дальше стольких часов
OUT_H = 48              # увёз и не отметил, что привёз: дольше не считаем, что контейнер на машине
SAME_H = 12             # то же самое записали двое — это одна и та же перевозка


def init(db):
    with db.lock:
        db.conn.executescript(SCHEMA)
        db.conn.commit()


def norm(value) -> str:
    """«tcnu 123456-7» → TCNU1234567; русские буквы, похожие на латинские, заменяем."""
    s = str(value or "").upper().translate(str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX"))
    return re.sub(r"[^0-9A-ZА-ЯЁ]", "", s)


def iso_ok(number: str) -> bool:
    """Контрольная цифра ISO 6346. Номер другого вида не проверяем: контейнеры бывают и со своими номерами."""
    if not re.fullmatch(r"[A-Z]{4}\d{7}", number):
        return True
    codes, n = {}, 10
    for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if n % 11 == 0:
            n += 1
        codes[c] = n
        n += 1
    total = sum((codes.get(c) or int(c)) * 2 ** i if c.isalpha() else int(c) * 2 ** i for i, c in enumerate(number[:10]))
    return total % 11 % 10 == int(number[10])


def shift(ts: str, hours: float) -> str:
    return (datetime.fromisoformat(ts) + timedelta(hours=hours)).isoformat(timespec="seconds")


def carried(db) -> dict[str, list[dict]]:
    """Перевозки контейнеров по машинам — для расчёта газа по весам."""
    if not db.q("SELECT 1 FROM sqlite_master WHERE name='container_moves'"):
        return {}
    out: dict[str, list[dict]] = {}
    for m in db.q("SELECT plate, kind, ts FROM container_moves WHERE deleted IS NULL AND plate<>'' ORDER BY ts, id"):
        out.setdefault(m["plate"], []).append(m)
    return out


def aboard(moves: list[dict] | None, ts: str) -> bool:
    """Был ли контейнер на машине при взвешивании: тогда вес минус тара — это не газ в её цистерне.
    Рядом с записью считаем, что был: водитель отмечает и до весов, и после."""
    if not moves or not ts:
        return False
    if any(shift(ts, -NEAR_H) <= m["ts"] <= shift(ts, NEAR_H) for m in moves):
        return True
    before = [m for m in moves if m["ts"] <= ts]
    return bool(before) and before[-1]["kind"] == "out" and before[-1]["ts"] >= shift(ts, -OUT_H)


def by_scale(db, m: dict, c: dict) -> float | None:
    """Газ в контейнере по весам, кг: взвешивание при въезде (привёз) или при выезде (увёз)."""
    if not c.get("tare") or not m["plate"]:
        return None
    if not db.q("SELECT 1 FROM bases WHERE id=? AND scale=1", (m["base_id"],)):
        return None
    ws = db.q("SELECT id, ts, weight, trailer FROM weighings WHERE plate=? AND kind=? AND ts>=? AND ts<=?",
              (m["plate"], "arrival" if m["kind"] == "in" else "departure", shift(m["ts"], -NEAR_H), shift(m["ts"], NEAR_H)))
    if not ws:
        return None
    at = datetime.fromisoformat(m["ts"])
    w = min(ws, key=lambda x: abs((datetime.fromisoformat(x["ts"]) - at).total_seconds()))
    trailer = w.get("trailer") or ""
    if not trailer and (db.vehicle(m["plate"]) or {}).get("kind") == "tractor":
        return None                             # контейнер стоит на прицепе, а какой он, не известно: его вес стал бы «газом»
    tare = db.combo_tare(m["plate"], trailer)
    if not tare:
        return None
    dens, in_tare = db.fuel_settings()
    was = db.tare_fuel(m["plate"])
    fuel = db.fuel_near(w["id"])
    kg = w["weight"] - tare - c["tare"] - ((fuel - (in_tare if was is None else was)) * dens if fuel is not None else 0)
    return None if kg < -500 else max(0.0, round(kg))         # сильно меньше нуля — перепутана тара


def sync_base(db, mid: int, density: float):
    """Парная строка в движении базы: ровно одна на запись, с тем же газом."""
    m = db.q("SELECT m.*, c.number FROM container_moves m JOIN containers c ON c.id=m.container_id WHERE m.id=?", (mid,))[0]
    key = f"cont:{mid}"
    have = db.q("SELECT id FROM base_moves WHERE op_id=?", (key,))
    if m["deleted"] or not m["kg"]:
        db.x("UPDATE base_moves SET deleted=? WHERE op_id=? AND deleted IS NULL", (m["deleted"] or m["created"], key))
        return
    kg = m["kg"] if m["kind"] == "in" else -m["kg"]
    vals = (m["base_id"], round(kg / density, 1), m["ts"], m["plate"],
            f"контейнер {m['number']}: {KINDS[m['kind']]} {m['driver']}" + (", по весам" if m["src"] == "scale" else ""),
            m["by_name"], round(kg / 1000, 3), kg)
    if have:
        db.x("UPDATE base_moves SET base_id=?,liters=?,ts=?,plate=?,comment=?,created_by=?,amount=?,kg=?,deleted=NULL WHERE id=?",
             (*vals, have[0]["id"]))
    else:
        db.x("INSERT INTO base_moves(base_id,liters,ts,plate,comment,created_by,amount,kg,kind,doc,created,unit,op_id) "
             "VALUES(?,?,?,?,?,?,?,?,'receipt','',?,'t',?)", (*vals, m["created"], key))


def touched(db, plate: str, ts: str):
    """Запись появилась или исчезла: рейсы этой машины рядом пересчитать — был ли на ней контейнер."""
    if plate:
        for t in db.q("SELECT id FROM trips WHERE plate=? AND COALESCE(w2_ts, w1_ts)>=? AND w1_ts<=?",
                      (plate, shift(ts, -NEAR_H), shift(ts, OUT_H))):
            db.recalc_gas(t["id"])


def settle(db, density: float, plate: str = "", mid: int | None = None):
    """Газ, который не указали руками, — по весам. Взвеситься или получить ДУТ могли и позже записи."""
    since = (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
    for m in db.q("SELECT * FROM container_moves WHERE deleted IS NULL AND src<>'hand' AND (id=? OR ts>=?)", (mid, since)):
        if plate and m["plate"] != plate:
            continue
        c = db.q("SELECT * FROM containers WHERE id=?", (m["container_id"],))[0]
        kg = by_scale(db, m, c)
        if kg is not None and kg != m["kg"]:
            db.x("UPDATE container_moves SET kg=?, src='scale' WHERE id=?", (kg, m["id"]))
            sync_base(db, m["id"], density)


def moves(db, where: str = "", args: tuple = (), limit: int = 500) -> list[dict]:
    rows = db.q("SELECT m.*, c.number, c.tank_l, b.name AS base FROM container_moves m JOIN containers c ON c.id=m.container_id "
                "JOIN bases b ON b.id=m.base_id WHERE m.deleted IS NULL" + (" AND " + where if where else "") +
                " ORDER BY m.ts DESC, m.id DESC LIMIT ?", (*args, limit))
    return [{"id": m["id"], "op_id": m["op_id"], "container_id": m["container_id"], "number": m["number"], "kind": m["kind"],
             "base_id": m["base_id"], "base": m["base"], "driver_id": m["driver_id"], "driver": m["driver"], "by": m["by_name"],
             "by_driver_id": m["by_driver_id"], "plate": m["plate"], "ts": m["ts"], "src": m["src"], "comment": m["comment"],
             "t": None if m["kg"] is None else round(m["kg"] / 1000, 3)} for m in rows]


def state(db) -> list[dict]:
    """Где сейчас каждый контейнер: последняя запись о нём."""
    last = {}
    for m in moves(db, "m.id IN (SELECT id FROM container_moves x WHERE x.deleted IS NULL AND x.container_id=m.container_id "
                       "ORDER BY x.ts DESC, x.id DESC LIMIT 1)", (), 5000):
        last[m["container_id"]] = m
    return [{"id": c["id"], "number": c["number"], "tare": c["tare"], "tank_l": c["tank_l"], "note": c["note"],
             "ok": iso_ok(c["number"]), "last": last.get(c["id"])}
            for c in db.q("SELECT * FROM containers WHERE active=1 ORDER BY number")]


def twin(db, cid: int, kind: str, base_id: int, ts: str) -> dict | None:
    """Та же перевозка, уже записанная другим: последняя запись до этой — такая же и недавно."""
    prev = moves(db, "m.container_id=? AND m.ts<=?", (cid, shift(ts, 1)), 1)
    m = prev[0] if prev else None
    return m if m and m["kind"] == kind and m["base_id"] == base_id and m["ts"] >= shift(ts, -SAME_H) else None
