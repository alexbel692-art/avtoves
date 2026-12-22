"""Ставтрэк (WiaFleet): уровень топлива по ДУТ в момент взвешивания.

При каждом взвешивании запрашивается последняя позиция машины с рассчитанными значениями датчиков
и сохраняется, сколько литров топлива было в баке. Это убирает из сверки газа ошибку от того,
что машина уехала с полным баком, а вернулась с полупустым.

API (https://wiafleet.online/api): POST /session/token, GET /devices, GET /devices/{id}/sensors, GET /positions.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

log = logging.getLogger("stavtrack")

DEFAULTS = {"enabled": False, "url": "https://wiafleet.online/api", "email": "", "password": "",
            "fuel_density": 0.84, "max_age_min": 15,
            # литров топлива, которые уже есть в таре ТС из справочника (0 — тара без топлива)
            "fuel_in_tare_l": 0,
            # по каким словам в названии датчика узнать показания СУГ в цистерне
            "lpg_words": "СУГ, ППМ, газ, жидк, продукт, уровень, плотн",
            # какие датчики считать топливом в баках (названия через запятую); пусто — программа выбирает сама
            "fuel_names": "",
            # больше этого в баках тягача не бывает: такое «топливо» — литры газа в цистерне
            "fuel_max_l": 1500}
SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS st_links (plate TEXT PRIMARY KEY, device_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS weigh_fuel (
    weighing_id INTEGER PRIMARY KEY,
    plate     TEXT NOT NULL,
    liters    REAL,            -- NULL: показание получить не удалось
    pos_time  TEXT,            -- время данных трекера (UTC)
    age_s     INTEGER,
    note      TEXT NOT NULL DEFAULT '',
    lpg       TEXT NOT NULL DEFAULT ''   -- показания датчиков СУГ (JSON)
);
-- Сколько СУГ осталось в цистерне сразу после выгрузки клиенту (датчик ППМ через Ставтрэк)
CREATE TABLE IF NOT EXISTS unload_lpg (
    unload_id TEXT PRIMARY KEY,
    pct       REAL,                      -- заполнение цистерны, %
    readings  TEXT NOT NULL DEFAULT '[]',
    note      TEXT NOT NULL DEFAULT '',
    taken     TEXT NOT NULL
);
"""
LOOKALIKE = str.maketrans("ABEKMHOPCTYX", "АВЕКМНОРСТУХ")


def plate_key(text) -> str:
    """Госномер без пробелов и региона; латиница и кириллица считаются одинаково."""
    clean = re.sub(r"[\s\-_]+", "", str(text)).upper().translate(LOOKALIKE)
    found = re.search(r"[А-Я]\d{3}[А-Я]{2}|[А-Я]{2}\d{4}", clean)      # машина или прицеп
    return found.group(0) if found else clean


def age_of(when) -> int | None:
    """Сколько секунд назад было время трекера (UTC)."""
    try:
        moment = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int((datetime.now(timezone.utc) - moment).total_seconds())


def clean(v):
    """Число из датчика: округляем; явная ошибка расчёта (датчик отключён, значения 10^27) — «нет данных»."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        if v != v or abs(v) > 1e9:
            return None
        return round(v, 2) if isinstance(v, float) else v
    text = str(v).strip()
    return text[:40] if text else None


def lpg_pct(readings: list[dict], tanks: dict) -> float | None:
    """Заполнение цистерны в процентах по показаниям датчиков СУГ.
    Датчик в % — берётся как есть; в литрах — делится на объём цистерны из справочника ТС.
    Бочка (прицеп) важнее машины: газ везут в ней."""
    order = sorted(readings, key=lambda r: r.get("src") != "прицеп")
    nums = [r for r in order if isinstance(r.get("value"), (int, float)) and not isinstance(r.get("value"), bool)]
    is_pct = lambda r: "%" in str(r.get("unit") or "") or ("%" in str(r.get("name") or "") and not r.get("unit")) \
        or "процент" in str(r.get("name") or "").lower()          # noqa: E731
    # процент СУГ — главный: объём жидкости в расчёт идёт, только если датчика процента нет вовсе
    pct = [r for r in nums if is_pct(r)]
    for r in pct:
        if 0 <= r["value"] <= 110:
            return round(float(r["value"]), 1)
    if pct:
        return None
    for r in nums:
        unit, name = str(r.get("unit") or "").lower(), str(r.get("name") or "").lower()
        if unit in ("л", "l", "литр", "литры", "литров") or "объ" in name:
            tank = tanks.get(r.get("src"))
            if tank and r["value"] >= 0:
                return round(float(r["value"]) / float(tank) * 100, 1)
    return None


class StError(Exception):
    pass


class Stavtrack:
    def __init__(self, db):
        self.db = db
        self.lpg_info: dict = {}
        with db.lock:
            db.conn.executescript(SCHEMA)
            cols = {r[1] for r in db.conn.execute("PRAGMA table_info(weigh_fuel)")}
            if "lpg" not in cols:
                db.conn.execute("ALTER TABLE weigh_fuel ADD COLUMN lpg TEXT NOT NULL DEFAULT ''")
            # взвешивания до этой версии могли записать ДУТ вместе с датчиком цистерны — их пересчитаем (repair_old_fuel)
            if not db.conn.execute("SELECT 1 FROM kv WHERE key='fuel_fix_upto'").fetchone():
                top = db.conn.execute("SELECT MAX(weighing_id) FROM weigh_fuel").fetchone()[0] or 0
                db.conn.execute("INSERT INTO kv(key, value) VALUES('fuel_fix_upto', ?)", (str(top),))
            db.conn.commit()
        self.lock = threading.Lock()
        self.token = None
        self.token_for = None
        self.devices_cache: tuple[float, list] = (0.0, [])
        self.sensors_cache: dict[int, tuple[float, list]] = {}
        self.positions_cache: tuple[float, dict] = (0.0, {})

    # ---- настройки (хранятся в базе; пароль наружу не отдаётся)
    def settings(self) -> dict:
        rows = self.db.q("SELECT value FROM kv WHERE key='stavtrack'")
        out = dict(DEFAULTS)
        if rows:
            out.update(json.loads(rows[0]["value"]))
        return out

    def save(self, new: dict):
        cur = self.settings()
        cur.update({k: v for k, v in new.items() if k in DEFAULTS})
        self.db.x("INSERT INTO kv(key, value) VALUES('stavtrack', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (json.dumps(cur, ensure_ascii=False),))
        with self.lock:
            self.token = None
            self.devices_cache = (0.0, [])
            self.sensors_cache = {}

    def ready(self) -> bool:
        s = self.settings()
        return bool(s["enabled"] and s["email"] and s["password"])

    # ---- запросы
    def _http(self, method: str, url: str, body=None, token: str | None = None):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as ex:
            raise StError(f"Ставтрэк ответил ошибкой {ex.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise StError("Нет связи со Ставтрэком") from None

    def _login(self, s: dict) -> str:
        try:
            res = self._http("POST", s["url"].rstrip("/") + "/session/token",
                             {"email": s["email"], "password": s["password"]})
        except StError as ex:
            if "ошибкой 4" in str(ex):
                raise StError("Ставтрэк не принял логин или пароль") from None
            raise
        tok = ((res or {}).get("token") or {}).get("token")
        if not tok:
            raise StError("Ставтрэк не выдал токен")
        return tok

    def call(self, path: str, params: dict | None = None):
        s = self.settings()
        if not (s["email"] and s["password"]):
            raise StError("Не заданы логин и пароль Ставтрэка")
        url = s["url"].rstrip("/") + path + ("?" + urllib.parse.urlencode(params) if params else "")
        who = (s["url"], s["email"], s["password"])
        for attempt in (1, 2):
            with self.lock:
                if self.token is None or self.token_for != who:
                    self.token, self.token_for = self._login(s), who
                tok = self.token
            try:
                return self._http("GET", url, token=tok)
            except StError as ex:
                if "ошибкой 401" in str(ex) and attempt == 1:
                    with self.lock:
                        self.token = None       # токен истёк: входим заново
                    continue
                raise
        raise StError("Не удалось войти в Ставтрэк")

    def devices(self) -> list[dict]:
        ts, cached = self.devices_cache
        if time.time() - ts < 600 and cached:
            return cached
        got = [{"id": d["id"], "name": str(d.get("name") or "")} for d in (self.call("/devices") or [])]
        self.devices_cache = (time.time(), got)
        return got

    def sensors(self, device_id: int) -> list[dict]:
        """Все датчики устройства, как они настроены в Ставтрэке (ДУТ, уровень в бочке, зажигание и т. д.)."""
        ts, cached = self.sensors_cache.get(device_id, (0.0, None))
        if cached is not None and time.time() - ts < 600:
            return cached
        got = list(self.call(f"/devices/{device_id}/sensors") or [])
        self.sensors_cache[device_id] = (time.time(), got)
        return got

    def fuel_sensors(self, device_id: int) -> list[dict]:
        """Датчики топлива машины (ДУТ). В Ставтрэке тип «топливо» бывает и у датчиков цистерны
        («Объем жидкости, м3», уровень СУГ) — их в топливо не считаем, иначе ДУТ = бак + газ в цистерне."""
        return [s for s in self.sensors(device_id) if s.get("type") == "fuel" and not self.is_lpg(s)]

    def is_lpg(self, sensor: dict) -> bool:
        """Датчик цистерны СУГ (процент, объём жидкости), а не топливо в баке."""
        words = [w.strip().lower() for w in str(self.settings().get("lpg_words") or "").split(",") if w.strip()]
        name = str(sensor.get("name") or "").lower()
        if "топл" in name or "дут" in name:
            return False
        return any(w in name for w in words) or str(sensor.get("unit") or "").lower().replace("³", "3") in ("м3", "m3")

    @staticmethod
    def _value(values: dict, sensor: dict):
        # значение датчика лежит под его названием; на случай другого формата пробуем id и параметр
        for key in (sensor.get("name"), str(sensor.get("id")), sensor.get("param")):
            v = values.get(key) if key is not None else None
            if isinstance(v, dict):
                v = v.get("value")
            if v is not None and not isinstance(v, (dict, list)):
                return key, v
        return None, None

    def readings(self, device_id: int, pos: dict | None) -> list[dict]:
        """Показания всех видимых датчиков устройства для карты: [{name, type, value, unit}]."""
        values = (pos or {}).get("sensorsAttributes") or {}
        out, used = [], set()
        for sensor in sorted(self.sensors(device_id), key=lambda x: (x.get("orderId") is None, x.get("orderId") or 0)):
            if sensor.get("visible") is False or sensor.get("type") == "driver_assignment":
                continue
            key, v = self._value(values, sensor)
            if key is not None:
                used.add(key)
            out.append({"name": str(sensor.get("name") or sensor.get("param") or "Датчик"), "type": sensor.get("type") or "",
                        "value": clean(v), "unit": sensor.get("unit") or ""})
        # датчики в Ставтрэке не описаны — показываем то, что прислал трекер
        if not used:
            for key, v in values.items():
                if not isinstance(v, (dict, list)) and v is not None:
                    out.append({"name": str(key), "type": "", "value": clean(v), "unit": ""})
        return out[:40]

    def positions(self) -> dict[int, dict]:
        """Последние позиции всех устройств учётной записи (для карты), не чаще раза в 30 секунд."""
        ts, cached = self.positions_cache
        if time.time() - ts < 30 and cached:
            return cached
        got = {p["deviceId"]: p for p in (self.call("/positions") or []) if p.get("deviceId") is not None}
        self.positions_cache = (time.time(), got)
        return got

    # ---- привязка машины к устройству
    def device_for(self, plate: str) -> dict | None:
        devs = self.devices()
        link = self.db.q("SELECT device_id FROM st_links WHERE plate=?", (plate,))
        if link:
            return next((d for d in devs if d["id"] == link[0]["device_id"]), None)
        taken = {r["device_id"] for r in self.db.q("SELECT device_id FROM st_links")}
        key = plate_key(plate)
        same = [d for d in devs if plate_key(d["name"]) == key and d["id"] not in taken]
        return same[0] if len(same) == 1 else None      # только однозначное совпадение по госномеру

    # ---- пробег для механика
    def mileage_km(self, plate: str) -> float | None:
        """Пробег машины по трекеру, км: датчик «одометр» в Ставтрэке, иначе пробег, который считает сам трекер.
        Он может не совпадать с одометром на панели — механик сверяет его один раз, дальше идёт поправка."""
        dev = self.device_for(plate)
        if not dev:
            return None
        pos = self.positions().get(dev["id"])
        if not pos:
            return None
        for r in self.readings(dev["id"], pos):
            if r["type"] == "odometer" and isinstance(r["value"], (int, float)) and r["value"] > 0:
                unit = str(r.get("unit") or "").lower()
                # подписано «км», а число в метрах (153 582 000 «км» с CAN-шины): столько машина не проедет
                metres = r["value"] > 3_000_000 or (unit and "км" not in unit and "km" not in unit)
                return round(float(r["value"]) / (1000 if metres else 1), 1)
        attrs = pos.get("attributes") or {}
        for key in ("odometer", "totalDistance"):          # метры
            v = attrs.get(key)
            if isinstance(v, (int, float)) and v > 0:
                return round(float(v) / 1000, 1)
        return None

    # ---- показание ДУТ
    def fuel(self, plate: str) -> dict:
        """{'liters': float|None, 'pos_time': str|None, 'age_s': int|None, 'note': str, 'raw': dict}"""
        s = self.settings()
        dev = self.device_for(plate)
        if not dev:
            return {"liters": None, "pos_time": None, "age_s": None, "raw": {},
                    "note": "машина не привязана к устройству Ставтрэка"}
        pos = self.call("/positions", {"deviceIds": dev["id"]}) or []
        pos = next((p for p in pos if p.get("deviceId") == dev["id"]), pos[0] if pos else None)
        return self.fuel_of(dev, pos)

    def fuel_parts(self, dev: dict, pos: dict | None) -> list[dict]:
        """Все датчики устройства с типом «топливо» и решение, считать ли их топливом в баках.
        В Ставтрэке тип «топливо» часто стоит и у датчиков цистерны (уровень/объём СУГ): такие не считаем —
        по названию (настройка «Слова датчиков СУГ»), по единице м³ и если значение повторяет датчик цистерны.
        Если в настройках перечислены названия датчиков топлива — берутся ровно они."""
        values = (pos or {}).get("sensorsAttributes") or {}
        sensors = self.sensors(dev["id"])
        names = [n.strip().lower() for n in str(self.settings().get("fuel_names") or "").split(",") if n.strip()]
        allowed = {s_["id"] for s_ in self.fuel_sensors(dev["id"])}
        # числовые показания НЕ топливных датчиков: если «топливный» датчик повторяет одно из них — это цистерна
        others = []
        pct = None
        too_big = float(self.settings().get("fuel_max_l") or 1500)
        for s_ in sensors:
            _, v = self._value(values, s_)
            v = clean(v)
            num = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            nm, unit = str(s_.get("name") or ""), str(s_.get("unit") or "")
            if num is not None and ("%" in unit or "процент" in nm.lower()) and 0 < num <= 100:
                pct = num                      # заполнение цистерны, %: чтобы объяснить, что «ДУТ» — это газ
            if s_.get("type") == "fuel" or self._tank_like(s_, names):
                continue
            if num is not None and abs(num) > 1:
                others.append((nm, num))
        # есть датчик с понятным названием («ДУТ», «Топливо») — безымянный «user_param4_4» с типом «топливо»
        # баком не считаем: в Ставтрэке так остаётся объём газа в цистерне
        named = any(self._fuel_word(s_) and (s_["id"] in allowed or self._tank_like(s_, names)) for s_ in sensors)
        out = []
        for s_ in sensors:
            if s_.get("type") != "fuel" and not self._tank_like(s_, names):
                continue
            name = str(s_.get("name") or s_.get("param") or "ДУТ")
            _, v = self._value(values, s_)
            v = clean(v)
            num = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            twin = next((n for n, ov in others if num is not None and abs(num) > 1 and abs(num - ov) <= max(0.5, abs(ov) * 0.002)), None)
            if names:
                use, why = name.lower() in names, "" if name.lower() in names else "не в списке датчиков топлива"
            elif s_.get("type") == "fuel" and s_["id"] not in allowed:
                use, why = False, "датчик цистерны (по названию)"
            elif twin:
                use, why = False, f"повторяет «{twin}» — это цистерна"
            elif num is not None and num > too_big:
                # датчик назван «топливо», но в баках тягача столько не бывает: это литры СУГ в цистерне
                use = False
                why = f"{num:g} л — больше, чем помещается в баки ({too_big:g} л): это цистерна" + (
                    f" ({pct:g} % от ≈{num / pct * 100:,.0f} л)".replace(",", " ") if pct else "")
            elif named and self._raw_name(name):
                use, why = False, "служебный параметр трекера, а не бак: топливо берётся с датчика с названием"
            else:
                use, why = True, ""
            out.append({"name": name, "value": num, "use": use, "why": why, "twin": twin})
        return out

    @staticmethod
    def _fuel_word(sensor: dict) -> bool:
        name = str(sensor.get("name") or "").lower()
        return "топл" in name or "дут" in name or "бак" in name

    @staticmethod
    def _raw_name(name: str) -> bool:
        """Название — имя параметра трекера (user_param4_4, io_270), а не то, что вписал человек."""
        return bool(re.fullmatch(r"[a-z]+[a-z_]*\d+(_\d+)*", name.strip().lower()))

    @staticmethod
    def _tank_like(sensor: dict, names: list[str]) -> bool:
        """Датчик бака без типа «топливо» в Ставтрэке (например, «Уровень топлива в баке» с типом «произвольный»)."""
        name = str(sensor.get("name") or "").lower()
        if names:
            return name in names
        if sensor.get("type") in ("ignition", "voltage", "odometer", "driver_assignment", "engine_hours"):
            return False
        unit = str(sensor.get("unit") or "").lower()
        if "%" in unit or "м3" in unit.replace("³", "3") or "/" in unit:
            return False
        if any(w in name for w in ("расход", "заправ", "слив", "температ", "давлен", "сут", "час")):
            return False
        return "топл" in name or "дут" in name or "бак" in name

    def fuel_of(self, dev: dict, pos: dict | None) -> dict:
        s = self.settings()
        if not pos:
            return {"liters": None, "pos_time": None, "age_s": None, "raw": {}, "note": "нет данных от трекера", "parts": []}
        values = pos.get("sensorsAttributes") or {}
        when = pos.get("deviceTime") or pos.get("satTime")
        age = None
        if when:
            try:
                moment = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                age = int((datetime.now(timezone.utc) - moment).total_seconds())
            except ValueError:
                pass
        parts = self.fuel_parts(dev, pos)
        out = {"liters": None, "pos_time": when, "age_s": age, "raw": values, "device": dev["name"], "note": "", "parts": parts}
        used = [p for p in parts if p["use"]]
        if not used:
            out["note"] = "у устройства нет топливного датчика" if not parts else "нет датчика топлива в баках (только датчики цистерны)"
            return out
        found = [p for p in used if p["value"] is not None]
        if not found:
            out["note"] = "в данных трекера нет показания ДУТ"
            return out
        if len(found) < len(used):
            out["note"] = f"показания есть только у {len(found)} из {len(used)} ДУТ"
            return out
        out["liters"] = round(sum(p["value"] for p in found), 1)
        if age is None or age > float(s["max_age_min"]) * 60:
            out["note"] = "данные трекера устарели" if age is not None else "неизвестно время данных трекера"
        return out

    def repair_big_fuel(self) -> int:
        """Взвешивания, у которых «ДУТ» больше, чем помещается в баки (это были литры газа в цистерне):
        топливо не считаем и пересчитываем газ по весам. Повторно не трогает — у таких liters уже NULL."""
        top = float(self.settings().get("fuel_max_l") or 1500)
        rows = self.db.q("SELECT w.weighing_id, w.liters, w.note, g.trip_id FROM weigh_fuel w "
                         "LEFT JOIN weighings g ON g.id=w.weighing_id WHERE w.liters>?", (top,))
        for r in rows:
            note = (r["note"] + "; " if r["note"] else "") + f"нет ДУТ бака (датчик {r['liters']:g} л — цистерна)"
            self.db.x("UPDATE weigh_fuel SET liters=NULL, note=? WHERE weighing_id=?", (note, r["weighing_id"]))
        # рейсы с таким показанием — и в самом рейсе, и в таре (тару взвешивали с «ДУТ» цистерны)
        trips = {r["trip_id"] for r in rows if r["trip_id"]} | {t["id"] for t in self.db.q(
            "SELECT id FROM trips WHERE fuel1_l>? OR fuel2_l>? OR tare_fuel_l>?", (top, top, top))}
        for tid in trips:
            self.db.recalc_gas(tid, force=True)
        if rows:
            log.info("ДУТ убран у %s взвешиваний: это был датчик цистерны", len(rows))
        return len(rows)

    def repair_old_fuel_quietly(self):
        """Для фонового запуска: Ставтрэк недоступен или неверный пароль — просто попробуем в следующий раз."""
        try:
            self.repair_big_fuel()
        except Exception:  # noqa: BLE001
            log.exception("Не удалось убрать ДУТ цистерны у старых взвешиваний")
        try:
            self.db.fill_missing_fuel()          # взвешивания без связи со Ставтрэком — ДУТ соседнего взвешивания
        except Exception:  # noqa: BLE001
            log.exception("Не удалось досчитать топливо по соседним взвешиваниям")
        try:
            self.repair_old_fuel()
        except StError as ex:
            log.warning("ДУТ старых взвешиваний не пересчитан: %s", ex)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось пересчитать ДУТ старых взвешиваний")

    def repair_old_fuel(self) -> int:
        """Взвешивания, записанные до исправления: ДУТ мог включать датчик цистерны («топливо» в Ставтрэке,
        но повторяет объём СУГ). Вычитаем из них показание этого датчика цистерны, сохранённое при взвешивании,
        и пересчитываем газ по весам. Каждое взвешивание правится один раз. Возвращает, сколько исправлено."""
        if not self.ready():
            return 0
        upto = int((self.db.q("SELECT value FROM kv WHERE key='fuel_fix_upto'") or [{"value": "0"}])[0]["value"])
        fixed, trips = 0, set()
        positions = self.positions()
        for link in self.db.q("SELECT DISTINCT plate FROM weigh_fuel WHERE weighing_id<=? AND liters IS NOT NULL "
                              "AND note NOT LIKE '%пересчитано%'", (upto,)):
            dev = self.device_for(link["plate"])
            if not dev:
                continue
            twins = {p["twin"] for p in self.fuel_parts(dev, positions.get(dev["id"])) if not p["use"] and p["twin"]}
            if not twins:
                continue
            for r in self.db.q("SELECT * FROM weigh_fuel WHERE plate=? AND weighing_id<=? AND liters IS NOT NULL "
                               "AND note NOT LIKE '%пересчитано%'", (link["plate"], upto)):
                try:
                    lpg = json.loads(r["lpg"] or "[]")
                except ValueError:
                    continue
                sub = sum(float(x["value"]) for x in lpg if x.get("name") in twins
                          and isinstance(x.get("value"), (int, float)) and not isinstance(x.get("value"), bool))
                if sub <= 0 or r["liters"] - sub < 0:
                    continue
                note = (r["note"] + "; " if r["note"] else "") + f"пересчитано: без датчика цистерны ({', '.join(sorted(twins))})"
                self.db.x("UPDATE weigh_fuel SET liters=?, note=? WHERE weighing_id=?",
                          (round(r["liters"] - sub, 1), note, r["weighing_id"]))
                fixed += 1
                w = self.db.q("SELECT trip_id FROM weighings WHERE id=?", (r["weighing_id"],))
                if w and w[0]["trip_id"]:
                    trips.add(w[0]["trip_id"])
        for tid in trips:
            self.db.recalc_gas(tid)
        if fixed:
            log.info("ДУТ пересчитан у %s взвешиваний (без датчиков цистерны)", fixed)
        return fixed

    # ---- показания датчиков СУГ (уровень, объём, масса в цистерне) машины и её бочки
    def lpg_readings(self, plate: str, trailer: str = "") -> list[dict]:
        words = [w.strip().lower() for w in str(self.settings().get("lpg_words") or "").split(",") if w.strip()]
        out = []
        # почему нет данных и от какого момента показание — для карточки газовоза (lpg_info)
        info = {"why": "", "pos_time": None, "age_s": None, "device": ""}
        for who, number in (("машина", plate), ("прицеп", trailer)):
            if not number:
                continue
            dev = self.device_for(number)
            if not dev:
                key = plate_key(number)
                same = [d["name"] for d in self.devices() if plate_key(d["name"]) == key]
                info["why"] = info["why"] or (
                    f"в Ставтрэке несколько устройств с номером {number}: привяжите нужное в настройках Ставтрэка" if len(same) > 1
                    else f"{number} не найден в Ставтрэке")
                continue
            pos = self.call("/positions", {"deviceIds": dev["id"]}) or []
            pos = next((p for p in pos if p.get("deviceId") == dev["id"]), None)
            when = (pos or {}).get("deviceTime") or (pos or {}).get("satTime")
            if when and (not info["pos_time"] or str(when) > str(info["pos_time"])):
                info.update(pos_time=when, age_s=age_of(when), device=dev["name"])
            if not pos:
                info["why"] = info["why"] or f"трекер {dev['name']} не присылает данных"
            for r in self.readings(dev["id"], pos):
                if r["type"] in ("ignition", "voltage", "odometer", "driver_assignment"):
                    continue
                # в Ставтрэке датчики СУГ часто заведены с типом «топливо»: берём их, а ДУТ бака — нет
                if r["type"] == "fuel" and not self.is_lpg(r):
                    continue
                if r["type"] == "fuel" or any(w in r["name"].lower() for w in words):
                    out.append({**r, "src": who})
        if not out and not info["why"]:
            info["why"] = "у машины в Ставтрэке нет датчика СУГ"
        self.lpg_info[(plate, trailer)] = info
        return out

    def tanks(self, plate: str, trailer: str = "") -> dict:
        out = {}
        for who, number in (("машина", plate), ("прицеп", trailer)):
            v = self.db.vehicle(number) if number else None
            if v and v.get("tank_l"):
                out[who] = v["tank_l"]
        return out

    # ---- вызывается после каждой выгрузки клиенту: сколько СУГ осталось в цистерне
    def on_unload(self, unload_id: str, plate: str, trailer: str, ts: str):
        if not plate or not self.ready():
            return

        def work():
            now = datetime.now()
            note, readings, pct = "", [], None
            try:
                moment = datetime.fromisoformat(ts)
            except ValueError:
                moment = now
            # Выгрузку отправили без связи и позже: нынешнее показание к ней уже не относится
            if (now - moment).total_seconds() > float(self.settings()["max_age_min"]) * 60:
                note = "выгрузка пришла позже — показание датчика не взято"
            else:
                try:
                    readings = self.lpg_readings(plate, trailer)
                    pct = lpg_pct(readings, self.tanks(plate, trailer))
                    if not readings:
                        note = "нет показаний датчиков СУГ"
                    elif pct is None:
                        note = "датчик не в % и не указан объём цистерны"
                except StError as ex:
                    note = str(ex)
                except Exception:  # noqa: BLE001 — выгрузка не должна зависеть от Ставтрэка
                    log.exception("Ошибка запроса датчиков СУГ при выгрузке")
                    note = "ошибка запроса к Ставтрэку"
            self.db.x("INSERT OR REPLACE INTO unload_lpg(unload_id, pct, readings, note, taken) VALUES(?,?,?,?,?)",
                      (unload_id, pct, json.dumps(readings, ensure_ascii=False), note,
                       now.isoformat(timespec="seconds")))
        threading.Thread(target=work, name="stavtrack-lpg", daemon=True).start()

    # ---- вызывается после каждого взвешивания
    def on_weighing(self, weighing_id: int, plate: str):
        if not plate or not self.ready():
            return

        def work():
            try:
                f = self.fuel(plate)
            except StError as ex:
                f = {"liters": None, "pos_time": None, "age_s": None, "note": str(ex)}
            except Exception:  # noqa: BLE001 — весовая не должна зависеть от Ставтрэка
                log.exception("Ошибка запроса ДУТ")
                return
            w = self.db.q("SELECT trailer, trip_id FROM weighings WHERE id=?", (weighing_id,))
            trailer, trip_id = (w[0]["trailer"] or "", w[0]["trip_id"]) if w else ("", None)
            try:
                lpg = self.lpg_readings(plate, trailer)
            except Exception:  # noqa: BLE001
                log.exception("Ошибка запроса датчиков СУГ")
                lpg = []
            usable = f["liters"] if not f["note"] else None      # устаревшее показание в расчёт не идёт
            note = f["note"] + (f" ({f['liters']} л)" if f["note"] and f["liters"] is not None else "")
            self.db.x("INSERT OR REPLACE INTO weigh_fuel(weighing_id, plate, liters, pos_time, age_s, note, lpg) "
                      "VALUES(?,?,?,?,?,?,?)", (weighing_id, plate, usable, f["pos_time"], f["age_s"], note,
                                                json.dumps(lpg, ensure_ascii=False)))
            if trip_id and usable is not None:
                self.db.recalc_gas(trip_id)          # газ по весам — за вычетом топлива в баках
            if usable is not None:
                self.db.fill_missing_fuel(days=2)    # соседние взвешивания без ДУТ возьмут это показание
            if usable is not None and self.db.q("SELECT 1 FROM vehicles WHERE plate=? AND tare_wid=?", (plate, weighing_id)):
                # пришёл ДУТ «пустого веса»: рейсы с этой тарой пересчитываем с учётом топлива в таре
                for t in self.db.q("SELECT id, trailer, gas_tare FROM trips WHERE plate=? AND gas_tare IS NOT NULL "
                                   "AND tare_fuel_l IS NULL", (plate,)):
                    if t["gas_tare"] == self.db.combo_tare(plate, t["trailer"] or ""):     # только рейсы с этой тарой
                        self.db.recalc_gas(t["id"], force=True)
        threading.Thread(target=work, name="stavtrack", daemon=True).start()
