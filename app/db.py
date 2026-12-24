"""База данных SQLite: взвешивания, рейсы, справочник ТС, водители."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS weighings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    plate       TEXT NOT NULL DEFAULT '',
    plate_conf  REAL,
    weight      REAL NOT NULL,
    side_in     TEXT,
    auto        INTEGER NOT NULL DEFAULT 1,
    trip_id     INTEGER,
    snapshots   TEXT NOT NULL DEFAULT '',
    operator    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS trips (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plate       TEXT NOT NULL DEFAULT '',
    w1_id       INTEGER,
    w1_ts       TEXT,
    w1          REAL,
    w2_id       INTEGER,
    w2_ts       TEXT,
    w2          REAL,
    gross       REAL,
    tare        REAL,
    net         REAL,
    direction   TEXT NOT NULL DEFAULT '',   -- in: ввоз (первое брутто), out: вывоз (первая тара)
    cargo       TEXT NOT NULL DEFAULT '',
    counterparty TEXT NOT NULL DEFAULT '',
    driver      TEXT NOT NULL DEFAULT '',
    comment     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',  -- open / closed / cancelled
    exported_1c INTEGER NOT NULL DEFAULT 0,
    updated     TEXT
);
CREATE INDEX IF NOT EXISTS ix_trips_plate ON trips(plate, status);
CREATE INDEX IF NOT EXISTS ix_trips_ts ON trips(w1_ts);
CREATE TABLE IF NOT EXISTS vehicles (
    plate        TEXT PRIMARY KEY,
    model        TEXT NOT NULL DEFAULT '',
    counterparty TEXT NOT NULL DEFAULT '',
    driver       TEXT NOT NULL DEFAULT '',
    tare         REAL,              -- известная тара (необязательно)
    blocked      INTEGER NOT NULL DEFAULT 0,
    comment      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS drivers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    phone        TEXT NOT NULL DEFAULT '',
    pin_hash     TEXT NOT NULL UNIQUE,      -- HMAC от PIN (сам PIN не хранится)
    plate        TEXT NOT NULL DEFAULT '',  -- машина по умолчанию
    active       INTEGER NOT NULL DEFAULT 1,
    comment      TEXT NOT NULL DEFAULT '',
    last_login   TEXT
);
"""


# Колонки, добавленные после первой версии (старые базы дополняются при запуске)
MIGRATIONS = {
    "trips": {"gas_tare": "REAL", "gas_in": "REAL", "gas_out": "REAL", "driver_id": "INTEGER",
              "trailer": "TEXT NOT NULL DEFAULT ''",
              # топливо в баках по ДУТ, вычтенное из газа при въезде/выезде (л); NULL — не учтено
              "fuel1_l": "REAL", "fuel2_l": "REAL",
              # топливо в баках при взвешивании тары (л): из газа вычитается только разница с ним; NULL — по настройке
              "tare_fuel_l": "REAL"},
    # source: auto / operator / driver;  kind: arrival (приехал) / departure (уехал) / ''
    "weighings": {"source": "TEXT NOT NULL DEFAULT ''", "kind": "TEXT NOT NULL DEFAULT ''",
                  "driver_id": "INTEGER", "plate_seen": "TEXT NOT NULL DEFAULT ''",
                  "trailer": "TEXT NOT NULL DEFAULT ''"},
    # kind: '' — одиночка (в т.ч. с бочками на борту), tractor — тягач (ездит с прицепом), trailer — прицеп/полуприцеп
    "vehicles": {"tank_l": "REAL", "kind": "TEXT NOT NULL DEFAULT ''",
                 # взвешивание, по которому записана тара («Пустой вес»): по нему известно топливо в баках в таре
                 "tare_wid": "INTEGER",
                 # показывать в блоке «Газовозы» на странице «Остатки на базах»
                 "gas_fleet": "INTEGER NOT NULL DEFAULT 0"},
}


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class DB:
    def __init__(self, path: str | Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols.items():
                if col not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        # один раз: в «Газовозы» сразу попадают все машины справочника (кроме тягачей — их газ в прицепе)
        self.conn.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if not self.conn.execute("SELECT 1 FROM kv WHERE key='gas_fleet_init'").fetchone():
            self.conn.execute("UPDATE vehicles SET gas_fleet=1 WHERE blocked=0 AND kind!='tractor'")
            self.conn.execute("INSERT INTO kv(key, value) VALUES('gas_fleet_init', '1')")
        self.conn.commit()
        self.lock = threading.RLock()

    def q(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def x(self, sql: str, args=()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    # ---------------------------------------------------------- взвешивание
    def add_weighing(self, plate: str, conf: float | None, weight: float, side_in: str | None,
                     auto: bool, snapshots: str, trip_hours: int, *, kind: str = "", source: str = "",
                     driver: dict | None = None, plate_seen: str = "", trailer: str = "") -> dict:
        """Сохраняет взвешивание и связывает его с рейсом.
        kind='' — первое/второе определяется само (есть открытый рейс этой машины → закрываем);
        kind='arrival' — «приехал на базу»: всегда новый рейс;
        kind='departure' — «уехал с базы»: закрываем открытый рейс машины."""
        ts = now_iso()
        wid = self.x(
            "INSERT INTO weighings(ts,plate,plate_conf,weight,side_in,auto,snapshots,source,kind,driver_id,"
            "plate_seen,operator,trailer) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, plate, conf, weight, side_in, int(auto), snapshots, source, kind,
             (driver or {}).get("id"), plate_seen, (driver or {}).get("name", ""), trailer))
        if kind == "tare":                    # «пустой вес»: только тара машины, рейс не открывается
            self._weighing_hooks(wid, plate)  # ДУТ в момент взвешивания тары тоже нужен
            return {"weighing_id": wid, "trip": None}
        trip = None
        if plate and kind != "arrival":
            since = (datetime.now() - timedelta(hours=trip_hours)).isoformat(timespec="seconds")
            rows = self.q("SELECT * FROM trips WHERE plate=? AND status='open' AND w1_ts>=? "
                          "ORDER BY id DESC LIMIT 1", (plate, since))
            trip = rows[0] if rows else None
        if trip:
            w1 = trip["w1"]
            gross, tare = max(w1, weight), min(w1, weight)
            self.x("UPDATE trips SET w2_id=?,w2_ts=?,w2=?,gross=?,tare=?,net=?,direction=?,"
                   "status='closed',updated=?,trailer=CASE WHEN trailer='' THEN ? ELSE trailer END WHERE id=?",
                   (wid, ts, weight, gross, tare, gross - tare, "in" if w1 >= weight else "out",
                    now_iso(), trailer, trip["id"]))
            tid = trip["id"]
        else:
            veh = self.vehicle(plate) if plate else None
            drv_name = (driver or {}).get("name") or (veh or {}).get("driver", "")
            comment = "убытие без отметки приезда" if kind == "departure" else ""
            tid = self.x("INSERT INTO trips(plate,trailer,w1_id,w1_ts,w1,counterparty,driver,driver_id,comment,updated) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (plate, trailer, wid, ts, weight, (veh or {}).get("counterparty", ""),
                          drv_name, (driver or {}).get("id"), comment, now_iso()))
        self.x("UPDATE weighings SET trip_id=? WHERE id=?", (tid, wid))
        self.recalc_gas(tid)
        self._weighing_hooks(wid, plate)
        return {"weighing_id": wid, "trip": self.trip(tid)}

    def _weighing_hooks(self, wid: int, plate: str):
        # Подписчики на взвешивание (например, запрос уровня топлива): их сбой не должен мешать весовой
        for hook in getattr(self, "on_weighing", []):
            try:
                hook(wid, plate)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------- газ (газовозы)
    def recalc_gas(self, tid: int, force: bool = False):
        """Газ в машине = вес − тара пустой машины (из справочника ТС).
        Тара запоминается в рейсе при первом расчёте, чтобы история не менялась
        при последующей правке справочника (force=True — пересчитать по текущей таре)."""
        t = self.trip(tid)
        if not t:
            return
        tare, tare_fuel = t.get("gas_tare"), t.get("tare_fuel_l")
        if tare is None or force:
            tare = self.combo_tare(t["plate"], t.get("trailer") or "")
            tare_fuel = self.tare_fuel(t["plate"])
        # на машине контейнер: вес минус тара — это контейнер с газом, а не газ в её цистерне (см. containers)
        from . import containers
        boxes = containers.carried(self).get(t["plate"])
        tank = t.get("trailer") and (self.vehicle(t["trailer"]) or {}).get("tank_l")
        if boxes and not tank and (containers.aboard(boxes, t["w1_ts"]) or containers.aboard(boxes, t["w2_ts"])):
            tare = None
        if not tare:
            self.x("UPDATE trips SET gas_tare=NULL,gas_in=NULL,gas_out=NULL WHERE id=?", (tid,))
            return
        # Топливо в баках по ДУТ (Ставтрэк) тоже весит: убираем его из газа.
        # В таре считается fuel_in_tare_l литров топлива (настройка Ставтрэка, по умолчанию 0).
        f1, f2 = self.fuel_near(t.get("w1_id")), self.fuel_near(t.get("w2_id"))
        # датчик ответил только на одном из двух взвешиваний рейса: берём его для обоих, иначе всё топливо станет «газом»
        if t.get("w1_id") and t.get("w2_id") and (f1 is None) != (f2 is None):
            f1 = f2 = f1 if f1 is not None else f2
        dens, in_tare = self.fuel_settings()
        # тара взвешена «Пустым весом» и тогда же записан ДУТ — вычитаем только топливо сверх того, что было в таре
        if tare_fuel is not None:
            in_tare = tare_fuel
        fix = lambda f: (f - in_tare) * dens if f is not None else 0.0  # noqa: E731
        g_in = round(t["w1"] - tare - fix(f1), 1) if t["w1"] is not None else None
        g_out = round(t["w2"] - tare - fix(f2), 1) if t["w2"] is not None else None
        self.x("UPDATE trips SET gas_tare=?,gas_in=?,gas_out=?,fuel1_l=?,fuel2_l=?,tare_fuel_l=? WHERE id=?",
               (tare, g_in, g_out, f1, f2, tare_fuel, tid))

    def fuel_near(self, weighing_id, hours: float = 3) -> float | None:
        """ДУТ при взвешивании; если его нет (не было связи со Ставтрэком) — ДУТ ближайшего по времени
        взвешивания этой же машины в пределах нескольких часов: топливо за это время меняется на литры."""
        got = self.fuel_at(weighing_id)
        if got is not None or weighing_id is None or not self.q("SELECT 1 FROM sqlite_master WHERE name='weigh_fuel'"):
            return got
        w = self.q("SELECT plate, ts FROM weighings WHERE id=?", (weighing_id,))
        if not w or not w[0]["plate"]:
            return None
        row = self.q("SELECT f.liters FROM weigh_fuel f JOIN weighings w ON w.id=f.weighing_id "
                     "WHERE w.plate=? AND f.liters IS NOT NULL AND w.id<>? "
                     "AND ABS(julianday(w.ts) - julianday(?)) * 24 <= ? "
                     "ORDER BY ABS(julianday(w.ts) - julianday(?)) LIMIT 1",
                     (w[0]["plate"], weighing_id, w[0]["ts"], hours, w[0]["ts"]))
        return row[0]["liters"] if row else None

    def fill_missing_fuel(self, days: float | None = None) -> int:
        """Рейсы, где при взвешивании не было ДУТ, а рядом по времени он есть: досчитать газ с топливом.
        days — только рейсы за последние N дней (после каждого взвешивания), None — все (при запуске)."""
        n = 0
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds") if days else ""
        for t in self.q("SELECT id FROM trips WHERE gas_tare IS NOT NULL AND w1_ts>=? AND "
                        "((w1_id IS NOT NULL AND fuel1_l IS NULL) OR (w2_id IS NOT NULL AND fuel2_l IS NULL))", (since,)):
            before = self.trip(t["id"])
            self.recalc_gas(t["id"])
            after = self.trip(t["id"])
            n += (before["fuel1_l"], before["fuel2_l"]) != (after["fuel1_l"], after["fuel2_l"])
        return n

    def tare_fuel(self, plate: str) -> float | None:
        """Топливо в баках машины (л) в момент взвешивания её тары, если тара записана по взвешиванию с ДУТ."""
        v = self.vehicle(plate) if plate else None
        return self.fuel_at(v.get("tare_wid")) if v and v.get("tare_wid") else None

    def fuel_at(self, weighing_id) -> float | None:
        """Литры топлива в баках по ДУТ в момент взвешивания (если Ставтрэк подключён и показание свежее)."""
        if weighing_id is None or not self.q("SELECT 1 FROM sqlite_master WHERE name='weigh_fuel'"):
            return None
        row = self.q("SELECT liters FROM weigh_fuel WHERE weighing_id=?", (weighing_id,))
        return row[0]["liters"] if row else None

    def fuel_settings(self) -> tuple[float, float]:
        """(плотность топлива кг/л, литров топлива, учтённых в таре)."""
        import json as _json
        if not self.q("SELECT 1 FROM sqlite_master WHERE name='kv'"):
            return 0.84, 0.0
        row = self.q("SELECT value FROM kv WHERE key='stavtrack'")
        st = _json.loads(row[0]["value"]) if row else {}
        return float(st.get("fuel_density") or 0.84), float(st.get("fuel_in_tare_l") or 0)

    def combo_tare(self, plate: str, trailer: str = "") -> float | None:
        """Тара пустой сцепки: машина (тягач) + прицеп. Нет тары хоть одного — газ не считается."""
        veh = self.vehicle(plate) if plate else None
        tare = (veh or {}).get("tare")
        if not tare:
            return None
        if trailer:
            tr = (self.vehicle(trailer) or {}).get("tare")
            if not tr:
                return None
            tare += tr
        return tare

    def tank_volume(self, plate: str, trailer: str = "") -> float | None:
        """Объём цистерны: у прицепа (полуприцеп-цистерна) или у одиночной машины."""
        for p in ([trailer] if trailer else []) + [plate]:
            v = (self.vehicle(p) or {}).get("tank_l") if p else None
            if v:
                return v
        return None

    def undo_weighing(self, wid: int):
        """Убрать взвешивание, записанное по ошибке (пока машина ещё на весах), и откатить рейс."""
        w = self.q("SELECT * FROM weighings WHERE id=?", (wid,))
        if not w:
            return
        tid = w[0]["trip_id"]
        t = self.trip(tid) if tid else None
        if t and t["w2_id"] == wid:
            self.x("UPDATE trips SET w2_id=NULL,w2_ts=NULL,w2=NULL,gross=NULL,tare=NULL,net=NULL,direction='',"
                   "status='open',updated=? WHERE id=?", (now_iso(), tid))
            self.recalc_gas(tid)
        elif t and t["w1_id"] == wid and not t["w2_id"]:
            self.x("DELETE FROM trips WHERE id=?", (tid,))
        self.x("DELETE FROM weighings WHERE id=?", (wid,))

    def fix_weighing(self, wid: int, *, plate: str, trailer: str, driver: dict | None, kind: str, trip_hours: float):
        """Логист исправил взвешивание: номер, прицеп, водителя или «приехал / уехал». Вес не меняется.
        Другой номер или направление — взвешивание вынимается из своего рейса и встаёт в подходящий."""
        with self.lock:
            w = self.q("SELECT * FROM weighings WHERE id=?", (wid,))[0]
            name = (driver or {}).get("name", "")
            did = (driver or {}).get("id")
            moved = w["plate"] != plate or w["kind"] != kind
            self.x("UPDATE weighings SET plate=?, trailer=?, driver_id=?, operator=?, kind=? WHERE id=?",
                   (plate, trailer, did, name or w["operator"], kind, wid))
            if w["plate"] != plate and self.q("SELECT 1 FROM sqlite_master WHERE name='weigh_fuel'"):
                self.x("DELETE FROM weigh_fuel WHERE weighing_id=?", (wid,))     # это показания другой машины
            if kind == "tare":
                return
            tid = w["trip_id"]
            if moved:
                tid = self._attach(wid, self._detach(wid), trip_hours)
            t = self.trip(tid) if tid else None
            if not t:
                return
            if driver and (moved or t["driver_id"] in (None, w["driver_id"])):
                self.x("UPDATE trips SET driver=?, driver_id=? WHERE id=?", (name, did, tid))
            self.x("UPDATE trips SET trailer=?, updated=?, exported_1c=0 WHERE id=?", (trailer, now_iso(), tid))
            self.x("UPDATE weighings SET trailer=? WHERE trip_id=?", (trailer, tid))
            self.recalc_gas(tid, force=True)

    def _detach(self, wid: int) -> dict:
        """Вынуть взвешивание из рейса; второе взвешивание этого рейса остаётся рейсом само по себе."""
        w = self.q("SELECT * FROM weighings WHERE id=?", (wid,))[0]
        t = self.trip(w["trip_id"]) if w["trip_id"] else None
        self.x("UPDATE weighings SET trip_id=NULL WHERE id=?", (wid,))
        if not t:
            return {}
        reset = "w2_id=NULL,w2_ts=NULL,w2=NULL,gross=NULL,tare=NULL,net=NULL,direction='',status='open',exported_1c=0"
        if t["w2_id"] == wid:
            self.x(f"UPDATE trips SET {reset},gas_out=NULL,fuel2_l=NULL,updated=? WHERE id=?", (now_iso(), t["id"]))
            self.recalc_gas(t["id"])
        elif t["w2_id"]:
            self.x(f"UPDATE trips SET w1_id=w2_id,w1_ts=w2_ts,w1=w2,{reset},comment='убытие без отметки приезда',updated=? "
                   "WHERE id=?", (now_iso(), t["id"]))
            self.recalc_gas(t["id"])
        else:
            self.x("DELETE FROM trips WHERE id=?", (t["id"],))
        return t

    def _attach(self, wid: int, was: dict, trip_hours: float) -> int:
        w = self.q("SELECT * FROM weighings WHERE id=?", (wid,))[0]
        at = datetime.fromisoformat(w["ts"])
        early = (at - timedelta(hours=trip_hours)).isoformat(timespec="seconds")
        late = (at + timedelta(hours=trip_hours)).isoformat(timespec="seconds")
        pair = None
        if w["plate"] and w["kind"] != "arrival":         # выезд закрывает открытый приезд этой машины
            pair = self.q("SELECT t.* FROM trips t LEFT JOIN weighings a ON a.id=t.w1_id WHERE t.plate=? AND t.status='open' "
                          "AND COALESCE(a.kind,'')<>'departure' AND t.w1_ts<=? AND t.w1_ts>=? ORDER BY t.w1_ts DESC LIMIT 1",
                          (w["plate"], w["ts"], early))
        elif w["plate"]:                                   # приезд встаёт перед выездом, оставшимся без него
            pair = self.q("SELECT * FROM trips WHERE plate=? AND w1_ts>=? AND w1_ts<=? ORDER BY w1_ts LIMIT 1",
                          (w["plate"], w["ts"], late))
            if pair and (pair[0]["w2_id"] or pair[0]["status"] != "open" or not self.q(
                    "SELECT 1 FROM weighings WHERE id=? AND kind='departure'", (pair[0]["w1_id"],))):
                pair = None
        if not pair:
            veh = self.vehicle(w["plate"]) or {}
            tid = self.x("INSERT INTO trips(plate,trailer,w1_id,w1_ts,w1,counterparty,cargo,driver,driver_id,comment,updated) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (w["plate"], w["trailer"], wid, w["ts"], w["weight"], was.get("counterparty") or veh.get("counterparty", ""),
                          was.get("cargo", ""), w["operator"], w["driver_id"],
                          "убытие без отметки приезда" if w["kind"] == "departure" else "", now_iso()))
        else:
            t = pair[0]
            tid = t["id"]
            mine, other = (wid, w["ts"], w["weight"]), (t["w1_id"], t["w1_ts"], t["w1"])
            one, two = (mine, other) if w["kind"] == "arrival" else (other, mine)
            gross, tare = max(one[2], two[2]), min(one[2], two[2])
            self.x("UPDATE trips SET w1_id=?,w1_ts=?,w1=?,w2_id=?,w2_ts=?,w2=?,gross=?,tare=?,net=?,direction=?,status='closed',"
                   "comment=CASE WHEN comment='убытие без отметки приезда' THEN '' ELSE comment END,updated=?,exported_1c=0 WHERE id=?",
                   (*one, *two, gross, tare, gross - tare, "in" if one[2] >= two[2] else "out", now_iso(), tid))
        self.x("UPDATE weighings SET trip_id=? WHERE id=?", (tid, wid))
        return tid

    def set_tare_from_weighing(self, wid: int) -> dict:
        """«Это пустая машина»: вес взвешивания становится тарой в справочнике.
        Со сцепкой: если известна тара тягача — запоминаем тару прицепа (и наоборот)."""
        w = self.q("SELECT * FROM weighings WHERE id=?", (wid,))
        if not w or not w[0]["plate"]:
            raise ValueError("у взвешивания нет номера ТС")
        w = w[0]
        trailer = w.get("trailer") or (self.trip(w["trip_id"]) or {}).get("trailer", "") if w["trip_id"] else ""
        if trailer:
            truck_tare = (self.vehicle(w["plate"]) or {}).get("tare")
            trailer_tare = (self.vehicle(trailer) or {}).get("tare")
            if truck_tare:
                target, value = trailer, w["weight"] - truck_tare
            elif trailer_tare:
                target, value = w["plate"], w["weight"] - trailer_tare
            else:
                raise ValueError(f"это взвешивание сцепки {w['plate']} + {trailer}: укажите в справочнике тару "
                                 "тягача или прицепа — вторую программа посчитает сама")
            if value <= 0:
                raise ValueError("получается отрицательная тара — проверьте тару в справочнике")
            veh = self.vehicle(target) or {"plate": target, "kind": "trailer" if target == trailer else ""}
            veh["tare"] = round(value, 1)
        else:
            target = w["plate"]
            veh = self.vehicle(target) or {"plate": target}
            veh["tare"] = w["weight"]
            veh["_tare_wid"] = wid            # по этому взвешиванию известен ДУТ в таре
        self.save_vehicle(veh)
        # рейсы без расчёта газа — досчитываем (и тот, по которому нажали)
        for t in self.q("SELECT id FROM trips WHERE (plate=? OR trailer=?) AND (gas_tare IS NULL OR id=?)",
                        (target, target, w["trip_id"])):
            self.recalc_gas(t["id"], force=True)
        return self.vehicle(target)

    def trip(self, tid: int) -> dict | None:
        r = self.q("SELECT * FROM trips WHERE id=?", (tid,))
        return r[0] if r else None

    def update_trip(self, tid: int, fields: dict) -> dict | None:
        allowed = {"plate", "trailer", "cargo", "counterparty", "driver", "comment", "status"}
        f = {k: v for k, v in fields.items() if k in allowed}
        if not f:
            return self.trip(tid)
        f["updated"] = now_iso()
        f["exported_1c"] = 0          # изменённый рейс уйдёт в 1С повторно
        sets = ",".join(f"{k}=?" for k in f)
        self.x(f"UPDATE trips SET {sets} WHERE id=?", (*f.values(), tid))
        if "plate" in f:
            self.x("UPDATE weighings SET plate=? WHERE trip_id=?", (f["plate"], tid))
        if "trailer" in f:
            self.x("UPDATE weighings SET trailer=? WHERE trip_id=?", (f["trailer"], tid))
        if "plate" in f or "trailer" in f:
            self.recalc_gas(tid, force=True)
        return self.trip(tid)

    def close_trip_manually(self, tid: int) -> dict | None:
        """Закрыть рейс с одним взвешиванием, взяв тару из справочника ТС."""
        t = self.trip(tid)
        if not t or t["status"] != "open":
            return t
        veh = self.vehicle(t["plate"]) or {}
        tare = veh.get("tare")
        if tare:
            self.x("UPDATE trips SET gross=?,tare=?,net=?,direction='in',status='closed',updated=? WHERE id=?",
                   (t["w1"], tare, t["w1"] - tare, now_iso(), tid))
            self.recalc_gas(tid)
        return self.trip(tid)

    def trips(self, date_from: str | None = None, date_to: str | None = None,
              plate: str | None = None, status: str | None = None, limit: int = 500) -> list[dict]:
        sql, args = "SELECT * FROM trips WHERE 1=1", []
        if date_from:
            sql += " AND w1_ts>=?"; args.append(date_from)
        if date_to:
            sql += " AND w1_ts<?"; args.append(date_to)
        if plate:
            sql += " AND (plate LIKE ? OR trailer LIKE ?)"; args += [f"%{plate.upper()}%"] * 2
        if status:
            sql += " AND status=?"; args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"; args.append(limit)
        return self.q(sql, args)

    def weighings_of_trip(self, tid: int) -> list[dict]:
        return self.q("SELECT * FROM weighings WHERE trip_id=? ORDER BY id", (tid,))

    # ---------------------------------------------------------- 1С
    def trips_for_1c(self, only_new: bool = True, date_from: str | None = None) -> list[dict]:
        sql = "SELECT * FROM trips WHERE status='closed'"
        args: list = []
        if only_new:
            sql += " AND exported_1c=0"
        if date_from:
            sql += " AND w1_ts>=?"; args.append(date_from)
        return self.q(sql + " ORDER BY id LIMIT 1000", args)

    def ack_1c(self, ids: list[int]) -> int:
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        self.x(f"UPDATE trips SET exported_1c=1 WHERE id IN ({marks})", ids)
        return len(ids)

    # ---------------------------------------------------------- справочник ТС
    def vehicle(self, plate: str) -> dict | None:
        r = self.q("SELECT * FROM vehicles WHERE plate=?", (plate,))
        return r[0] if r else None

    def vehicles(self) -> list[dict]:
        return self.q("SELECT * FROM vehicles ORDER BY plate")

    def save_vehicle(self, v: dict):
        v = {"model": "", "counterparty": "", "driver": "", "tare": None, "tank_l": None, "blocked": 0,
             "comment": "", "kind": "", **v}
        v["kind"] = v.get("kind") if v.get("kind") in ("tractor", "trailer") else ""
        old = self.vehicle(v["plate"])
        self.x("INSERT INTO vehicles(plate,model,counterparty,driver,tare,tank_l,blocked,comment,kind) "
               "VALUES(:plate,:model,:counterparty,:driver,:tare,:tank_l,:blocked,:comment,:kind) "
               "ON CONFLICT(plate) DO UPDATE SET model=excluded.model,counterparty=excluded.counterparty,"
               "driver=excluded.driver,tare=excluded.tare,tank_l=excluded.tank_l,blocked=excluded.blocked,"
               "comment=excluded.comment,kind=excluded.kind",
               {k: v[k] for k in ("plate", "model", "counterparty", "driver", "tare", "tank_l", "blocked", "comment",
                                  "kind")})
        log = getattr(self, "audit", None)
        if log and old:
            show = lambda x: f"{x:g}" if x is not None else "—"      # noqa: E731
            pairs = [(n, show(old.get(k)), show(v[k])) for k, n in (("tare", "тара, кг"), ("tank_l", "цистерна, л"))
                     if old.get(k) != v[k]]
            log(v.get("_who") or "весовая", "Машина", v["plate"], "; ".join(f"{n}: {a}" for n, a, _ in pairs),
                "; ".join(f"{n}: {b}" for n, _, b in pairs))
        # тара по взвешиванию — запоминаем его (ДУТ в таре); тару вписали руками — топливо в ней по настройке
        if v.get("_tare_wid"):
            self.x("UPDATE vehicles SET tare_wid=? WHERE plate=?", (v["_tare_wid"], v["plate"]))
        elif old and old.get("tare") != v["tare"]:
            self.x("UPDATE vehicles SET tare_wid=NULL WHERE plate=?", (v["plate"],))
        # тару указали впервые — досчитываем газ по рейсам с этой машиной или прицепом, где его ещё нет
        if v["tare"] and (not old or not old.get("tare")):
            for t in self.q("SELECT id FROM trips WHERE (plate=? OR trailer=?) AND gas_tare IS NULL",
                            (v["plate"], v["plate"])):
                self.recalc_gas(t["id"])
        # тару исправили — газ по весам пересчитываем в рейсах за последние 14 дней (свежие взвешивания
        # считались по ошибочной таре); более старая история не меняется
        elif old and old.get("tare") != v["tare"]:
            since = (datetime.now() - timedelta(days=14)).isoformat(timespec="seconds")
            for t in self.q("SELECT id FROM trips WHERE (plate=? OR trailer=?) AND w1_ts>=?",
                            (v["plate"], v["plate"], since)):
                self.recalc_gas(t["id"], force=True)

    # ---------------------------------------------------------- водители
    def drivers(self) -> list[dict]:
        rows = self.q("SELECT id,name,phone,plate,active,comment,last_login FROM drivers ORDER BY name")
        return rows

    def driver(self, did: int) -> dict | None:
        r = self.q("SELECT id,name,phone,plate,active,comment,last_login FROM drivers WHERE id=?", (did,))
        return r[0] if r else None

    def driver_by_pin_hash(self, h: str) -> dict | None:
        r = self.q("SELECT id,name,phone,plate,active,comment,last_login FROM drivers WHERE pin_hash=?", (h,))
        return r[0] if r else None

    def save_driver(self, d: dict, pin_hash: str | None) -> int:
        f = {k: d.get(k, "") for k in ("name", "phone", "plate", "comment")}
        f["active"] = 1 if d.get("active", True) else 0
        if d.get("id"):
            sets = ",".join(f"{k}=?" for k in f)
            args = list(f.values())
            if pin_hash:
                sets += ",pin_hash=?"
                args.append(pin_hash)
            self.x(f"UPDATE drivers SET {sets} WHERE id=?", (*args, int(d["id"])))
            return int(d["id"])
        return self.x("INSERT INTO drivers(name,phone,plate,comment,active,pin_hash) VALUES(?,?,?,?,?,?)",
                      (f["name"], f["phone"], f["plate"], f["comment"], f["active"], pin_hash))

    def delete_driver(self, did: int):
        self.x("DELETE FROM drivers WHERE id=?", (did,))

    def driver_login(self, did: int):
        self.x("UPDATE drivers SET last_login=? WHERE id=?", (now_iso(), did))

    def driver_weighings(self, did: int, since: str) -> list[dict]:
        return self.q("SELECT w.*, t.net, t.status AS trip_status FROM weighings w LEFT JOIN trips t ON t.id=w.trip_id "
                      "WHERE w.driver_id=? AND w.ts>=? ORDER BY w.id DESC LIMIT 50", (did, since))

    def open_trip(self, plate: str, trip_hours: int) -> dict | None:
        since = (datetime.now() - timedelta(hours=trip_hours)).isoformat(timespec="seconds")
        r = self.q("SELECT * FROM trips WHERE plate=? AND status='open' AND w1_ts>=? ORDER BY id DESC LIMIT 1",
                   (plate, since))
        return r[0] if r else None

    def delete_vehicle(self, plate: str):
        self.x("DELETE FROM vehicles WHERE plate=?", (plate,))
