"""Сохранность и порядок: ночная копия базы, журнал изменений, сроки документов машин, проверка взвешиваний.

Копия базы делается раз в сутки ночью в папку data/backups и хранится 14 дней. Она лежит на том же сервере, поэтому
от поломки диска защищает только скачанная копия: администратору показывается, когда копию скачивали последний раз.
Фото (весы, накладные, чеки) в копию не входят — только данные.
"""
from __future__ import annotations

import gzip
import os
import re
import shutil
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    who    TEXT NOT NULL DEFAULT '',
    what   TEXT NOT NULL,                     -- «Выгрузка», «Машина», «Взвешивание»…
    object TEXT NOT NULL DEFAULT '',          -- что именно: водитель, клиент, номер
    was    TEXT NOT NULL DEFAULT '',
    now    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit(ts);
CREATE TABLE IF NOT EXISTS vehicle_docs (
    plate   TEXT NOT NULL,
    kind    TEXT NOT NULL,
    until   TEXT NOT NULL,
    note    TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL,
    by      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plate, kind)
);
-- какие напоминания уже отправлены: одно на случай
CREATE TABLE IF NOT EXISTS reminders (key TEXT PRIMARY KEY, at TEXT NOT NULL);
"""
DOCS = {"osago": "ОСАГО", "inspection": "Техосмотр", "dopog": "ДОПОГ", "tank": "Поверка цистерны"}
WARN_DAYS = 30
KEEP_DAYS = 14
LOW_BASE_PCT = 15          # база: порог по умолчанию, если свой не задан


def init(db):
    with db.lock:
        db.conn.executescript(SCHEMA)
        if "low_t" not in {r[1] for r in db.conn.execute("PRAGMA table_info(bases)")}:
            db.conn.execute("ALTER TABLE bases ADD COLUMN low_t REAL")     # предупредить, когда осталось меньше, т
        db.conn.commit()
    db.audit = lambda who, what, obj, was, now: audit(db, who, what, obj, was, now)


# ---- журнал изменений
def audit(db, who: str, what: str, obj: str, was: str = "", now: str = ""):
    if was == now:
        return
    db.x("INSERT INTO audit(ts, who, what, object, was, now) VALUES(?,?,?,?,?,?)",
         (datetime.now().isoformat(timespec="seconds"), who, what, obj, was, now))


def num(v) -> str:
    return "—" if v is None else f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")


def changes(old: dict, new: dict, names: dict) -> tuple[str, str]:
    """Только то, что поменялось: («литры 4 000», «литры 3 980»)."""
    show = lambda v: num(v) if isinstance(v, (int, float)) else str(v or "—")      # noqa: E731
    diff = [k for k in names if (old.get(k) if old.get(k) != "" else None) != (new.get(k) if new.get(k) != "" else None)]
    return ("; ".join(f"{names[k]} {show(old.get(k))}" for k in diff),
            "; ".join(f"{names[k]} {show(new.get(k))}" for k in diff))


# ---- копия базы
NAME = re.compile(r"avtoves-\d{4}-\d{2}-\d{2}\.db\.gz")


def backup_dir(data_dir) -> Path:
    d = Path(data_dir) / "backups"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def backups(data_dir) -> list[dict]:
    return [{"name": f.name, "size": f.stat().st_size, "at": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds")}
            for f in sorted(backup_dir(data_dir).iterdir(), reverse=True) if NAME.fullmatch(f.name)]


def make_backup(db, data_dir, today: date | None = None) -> Path:
    """Целая копия базы на сейчас (работать не мешает), проверенная и сжатая. Старше 14 дней — удаляются."""
    today = today or date.today()
    folder = backup_dir(data_dir)
    out = folder / f"avtoves-{today.isoformat()}.db.gz"
    raw, packed = folder / "making.db", folder / "making.gz"
    src_path = next(r["file"] for r in db.q("PRAGMA database_list") if r["name"] == "main")
    try:
        for f in (raw, packed):
            f.unlink(missing_ok=True)
        src, dst = sqlite3.connect(src_path), sqlite3.connect(raw)
        try:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("копия базы не прошла проверку")
        finally:
            src.close()
            dst.close()
        with open(raw, "rb") as a, gzip.open(packed, "wb", 6) as b:
            shutil.copyfileobj(a, b)
        os.chmod(packed, 0o600)            # в базе хранятся ключи подключений — читать может только сервер
        packed.replace(out)
    finally:
        for f in (raw, packed):
            f.unlink(missing_ok=True)
    oldest = f"avtoves-{(today - timedelta(days=KEEP_DAYS - 1)).isoformat()}.db.gz"
    for b in backups(data_dir):
        if b["name"] < oldest:
            (folder / b["name"]).unlink(missing_ok=True)
    return out


def nightly_backup(db, data_dir, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    if now.hour < 3 or (backup_dir(data_dir) / f"avtoves-{now.date().isoformat()}.db.gz").exists():
        return False
    make_backup(db, data_dir, now.date())
    return True


# ---- напоминания: каждое один раз
def once(db, key: str) -> bool:
    if db.q("SELECT 1 FROM reminders WHERE key=?", (key,)):
        return False
    db.x("INSERT INTO reminders(key, at) VALUES(?,?)", (key, datetime.now().isoformat(timespec="seconds")))
    return True


# ---- документы машин
def doc_state(until: str, today: date | None = None) -> dict:
    left = (date.fromisoformat(until) - (today or date.today())).days
    return {"left_days": left, "stage": "due" if left < 0 else "soon" if left <= WARN_DAYS else "ok"}


def docs(db, today: date | None = None) -> list[dict]:
    """Все машины и прицепы справочника с их документами."""
    have: dict[str, dict] = {}
    for r in db.q("SELECT * FROM vehicle_docs"):
        have.setdefault(r["plate"], {})[r["kind"]] = {"until": r["until"], "note": r["note"], **doc_state(r["until"], today)}
    return [{"plate": v["plate"], "kind": v.get("kind") or "", "model": v.get("model") or "", "docs": have.get(v["plate"], {})}
            for v in db.vehicles() if not v.get("blocked")]


def doc_text(plate: str, kind: str, d: dict) -> str:
    day = f"{d['until'][8:10]}.{d['until'][5:7]}.{d['until'][:4]}"
    left = d["left_days"]
    return f"{plate}: {DOCS[kind]} — " + (f"закончился {day}" if left < 0 else f"до {day}, " + (
        "сегодня последний день" if left == 0 else f"осталось {left} дн"))


def docs_soon(db, today: date | None = None) -> list[dict]:
    out = [{"plate": v["plate"], "kind": k, "text": doc_text(v["plate"], k, d), **d}
           for v in docs(db, today) for k, d in v["docs"].items() if k in DOCS and d["stage"] != "ok"]
    return sorted(out, key=lambda x: x["left_days"])


def docs_to_remind(db, today: date | None = None) -> list[str]:
    """За 30 дней, за 7 дней и когда срок прошёл — по одному напоминанию на каждый срок."""
    out = []
    for d in docs_soon(db, today):
        step = "over" if d["left_days"] < 0 else "7" if d["left_days"] <= 7 else "30"
        if once(db, f"doc:{d['plate']}:{d['kind']}:{d['until']}:{step}"):
            out.append(d["text"])
    return out


# ---- мало газа на базе
def low_bases(db, bases: list[dict]) -> list[dict]:
    """Базы, где газа меньше заданного. bases — остатки из gas_bases.balances."""
    own = {r["id"]: r["low_t"] for r in db.q("SELECT id, low_t FROM bases")}
    out = []
    for b in bases:
        if not b["count_ts"]:              # замера не было — остаток не известен
            continue
        limit = own.get(b["id"])
        bad = b["t"] < limit if limit is not None else b["pct"] is not None and b["pct"] < LOW_BASE_PCT
        if bad:
            out.append({"id": b["id"], "name": b["name"], "t": b["t"],
                        "text": f"{b['name']}: осталось {num(b['t'])} т" + (f" ({num(b['pct'])} %)" if b["pct"] is not None else "")})
    return out


# ---- взвешивание: похоже ли на правду
def sensor_kg(readings: list[dict], tanks: dict, density: float, pct_of) -> float | None:
    """Масса газа по датчикам цистерны. Датчик массы — как есть, иначе заполнение × объём × плотность.
    Если газ может быть и в машине, и в прицепе, а датчик есть не везде — сравнивать с весами нельзя."""
    total = 0.0
    sources = set(tanks) | {r.get("src") for r in readings if "масс" in str(r.get("name") or "").lower()}
    for src in sources:
        mine = [r for r in readings if r.get("src") == src]
        mass = None
        for r in mine:
            unit, v = str(r.get("unit") or "").lower().strip(". "), r.get("value")
            if "масс" in str(r.get("name") or "").lower() and unit in ("кг", "kg", "т", "t") \
                    and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                mass = v * (1000 if unit in ("т", "t") else 1)
                break
        if mass is None:
            pct = pct_of(mine, tanks) if tanks.get(src) else None
            if pct is None:
                return None
            mass = pct / 100 * tanks[src] * density
        total += mass
    return round(total) if sources else None


def weigh_warning(*, plate: str, trailer: str, vehicle: dict | None, gas_kg: float | None, density: float,
                  fuel_counted: bool, tank_l: float | None, by_sensor: float | None) -> str:
    """Почему взвешиванию нельзя верить; '' — всё в порядке."""
    if not plate:
        return "Номер машины не распознан"
    tractor = (vehicle or {}).get("kind") == "tractor"
    if tractor and not trailer:
        return "Тягач без прицепа: укажите прицеп"
    if gas_kg is None:
        return ""
    fuel = "" if fuel_counted else "; топливо в баках не учтено"
    if gas_kg < -200:
        return "Газа меньше нуля: машина легче своей тары. Проверьте тару" + (" и какой был прицеп" if trailer else "") + fuel
    if tank_l and gas_kg / density > tank_l:
        return "Газа больше, чем объём цистерны. Проверьте тару" + (" и какой был прицеп" if trailer else "") + fuel
    if by_sensor is not None:
        diff = gas_kg - by_sensor
        if abs(diff) > max(500.0, 0.05 * (tank_l or 0) * density):
            return f"Весы и датчик расходятся на {num(abs(round(diff)))} кг. Проверьте тару и датчик" + fuel
    return ""
