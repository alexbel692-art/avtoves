"""АвтоВес 2: выгрузки у клиентов, кабинет логиста, приложение водителя, уведомления.

Эти адреса (/api/app/*, /api/logist/*, /logist) — единственное, что открывается в интернет
через отдельный «внешний» порт. Светофоры, настройки и рабочее место оператора остаются
только на основном порту в локальной сети.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__
from . import settings as st
from .plates import normalize as norm_plate
from .routing import PRECISE, RouteError, Routing, best_order
from . import bases as gas_bases
from . import care, containers, garage, gasflow, parts
from .updates import Updates
from .amocrm import ROLES as AMO_ROLES, AmoCRM, AmoError, clean_domain
from .stavtrack import Stavtrack, StError, lpg_pct
from .weighing import DriverError

STATIC = Path(__file__).parent / "static"
MAX_LITERS = 200_000
DRIVER_DAYS = 365          # водитель входит один раз
LOGIST_DAYS = 14
BACKDATE_DAYS = 60
# Цвета водителей на доске заявок: заметные, различимые, с тёмным текстом на светлом фоне строки
DRIVER_COLORS = ["#1d5fbf", "#e8590c", "#2b8a3e", "#ae3ec9", "#c92a2a", "#0c8599", "#f08c00", "#5f3dc4",
                 "#a61e4d", "#5c940d", "#364fc7", "#862e9c"]


def driver_color(d: dict) -> str:
    c = (d.get("color") or "").strip()
    return c if re.fullmatch(r"#[0-9a-fA-F]{6}", c) else DRIVER_COLORS[(int(d["id"]) - 1) % len(DRIVER_COLORS)]

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL UNIQUE,
    legal     INTEGER NOT NULL DEFAULT 0,     -- юрлицо: после выгрузки нужен счёт
    legal_name TEXT NOT NULL DEFAULT '',
    manager   TEXT NOT NULL DEFAULT '',
    reviewed  INTEGER NOT NULL DEFAULT 1,     -- 0: добавил водитель, логист ещё не проверил
    active    INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS unloads (
    id        TEXT PRIMARY KEY,               -- код с телефона: повторная отправка не задваивает
    driver_id INTEGER NOT NULL,
    driver    TEXT NOT NULL DEFAULT '',
    plate     TEXT NOT NULL DEFAULT '',
    trailer   TEXT NOT NULL DEFAULT '',
    client_id INTEGER NOT NULL,
    liters    REAL NOT NULL,
    ts        TEXT NOT NULL,                  -- когда слили (время сервера)
    comment   TEXT NOT NULL DEFAULT '',
    created   TEXT NOT NULL,
    deleted   TEXT,
    invoice   TEXT NOT NULL DEFAULT '',       -- '' / pending / done
    invoiced_at TEXT,
    invoiced_by TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_unloads_ts ON unloads(ts);
CREATE INDEX IF NOT EXISTS ix_unloads_plate ON unloads(plate, ts);
CREATE TABLE IF NOT EXISTS logists (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    login     TEXT NOT NULL UNIQUE,
    name      TEXT NOT NULL DEFAULT '',
    pass_hash TEXT NOT NULL,
    admin     INTEGER NOT NULL DEFAULT 0,
    active    INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS orders (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER NOT NULL,
    address   TEXT NOT NULL DEFAULT '',
    liters    REAL NOT NULL,                  -- сколько нужно слить
    driver_id INTEGER NOT NULL,
    day       TEXT NOT NULL,
    pos       INTEGER NOT NULL DEFAULT 0,
    note      TEXT NOT NULL DEFAULT '',
    status    TEXT NOT NULL DEFAULT 'new',    -- new / done / failed / cancelled
    reason    TEXT NOT NULL DEFAULT '',
    created   TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    closed    TEXT,
    unload_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_orders_driver ON orders(driver_id, status);
CREATE TABLE IF NOT EXISTS push_tokens (token TEXT PRIMARY KEY, driver_id INTEGER NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notes_done (kind TEXT NOT NULL, ref TEXT NOT NULL, PRIMARY KEY(kind, ref));
-- Дозаправка цистерны газом (СУГ) в пути на точках, которые завёл логист
CREATE TABLE IF NOT EXISTS fuel_stations (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL UNIQUE,
    address   TEXT NOT NULL DEFAULT '',
    active    INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS refuels (
    id         TEXT PRIMARY KEY,              -- код с телефона: повторная отправка не задваивает
    driver_id  INTEGER NOT NULL,
    driver     TEXT NOT NULL DEFAULT '',
    plate      TEXT NOT NULL DEFAULT '',
    station_id INTEGER,
    station    TEXT NOT NULL DEFAULT '',
    liters     REAL NOT NULL,
    ts         TEXT NOT NULL,
    comment    TEXT NOT NULL DEFAULT '',
    created    TEXT NOT NULL,
    deleted    TEXT
);
CREATE INDEX IF NOT EXISTS ix_refuels_ts ON refuels(ts);
CREATE INDEX IF NOT EXISTS ix_refuels_plate ON refuels(plate, ts);
"""


JOURNAL_KINDS = {"receipt": "Приход на базу", "loading": "Загрузка в газовоз", "unload": "Слито клиенту",
                 "refuel": "Дозаправка в пути", "count": "Замер остатка", "adjust": "Поправка"}


class Bad(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def fmt_num(v) -> str:
    """Число для текста: 6,4 · 12."""
    if v is None:
        return "—"
    v = round(float(v), 1)
    return (str(int(v)) if v == int(v) else str(v)).replace(".", ",")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def text(value, field: str, max_len: int, required: bool = True) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise Bad(f"{field}: укажите текст")
    value = " ".join(value.split())
    if required and not value:
        raise Bad(f"{field}: заполните поле")
    if len(value) > max_len:
        raise Bad(f"{field}: не больше {max_len} символов")
    return value


def liters_value(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise Bad("Литры: укажите число")
    try:
        amount = float(str(value).replace(",", ".").strip())
    except ValueError as exc:
        raise Bad("Литры: укажите число") from exc
    if not (amount == amount) or amount in (float("inf"), float("-inf")) or amount <= 0:
        raise Bad("Литры: значение должно быть больше нуля")
    if amount > MAX_LITERS:
        raise Bad(f"Литры: не больше {MAX_LITERS} л")
    return round(amount, 2)


def local_ts(value) -> str:
    """Время с телефона (ISO, обычно UTC) → время сервера, как во всей базе АвтоВес."""
    if not value:
        return now_iso()
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise Bad("Некорректное время") from exc
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    now = datetime.now()
    if moment > now + timedelta(minutes=10):
        moment = now
    if moment < now - timedelta(days=BACKDATE_DAYS):
        raise Bad("Выгрузка слишком старая, обратитесь к логисту")
    return moment.isoformat(timespec="seconds")


def safe_cell(value):
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


class Tokens:
    """Подписанные токены входа. В подпись входит отпечаток пароля: смена пароля отзывает все входы."""

    def __init__(self, data_dir: str | Path):
        f = Path(data_dir) / "logist.key"
        if not f.exists():
            f.write_text(secrets.token_hex(32), encoding="ascii")
        self.key = bytes.fromhex(f.read_text(encoding="ascii").strip())
        self.fails: dict[str, list[float]] = {}

    @staticmethod
    def pwver(stored: str) -> str:
        return hashlib.sha256(stored.encode()).hexdigest()[:12]

    def make(self, kind: str, uid: int, stored: str, days: int) -> str:
        body = f"{kind}.{uid}.{int(time.time()) + days * 86400}.{self.pwver(stored)}"
        return body + "." + hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()[:32]

    def parse(self, token: str | None, kind: str) -> tuple[int, str] | None:
        try:
            k, uid, exp, ver, sig = (token or "").split(".")
            body = f"{k}.{uid}.{exp}.{ver}"
            good = hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()[:32]
            if k == kind and hmac.compare_digest(sig, good) and int(exp) > time.time():
                return int(uid), ver
        except ValueError:
            pass
        return None

    # Перебор пароля: 5 ошибок за 5 минут на один логин — блокировка (адрес за прокси у всех общий)
    def blocked(self, key: str) -> bool:
        now = time.time()
        self.fails[key] = [t for t in self.fails.get(key, []) if now - t < 300]
        return len(self.fails[key]) >= 5

    def failed(self, key: str):
        self.fails.setdefault(key, []).append(time.time())
        if len(self.fails) > 5000:
            self.fails.clear()

    def ok(self, key: str):
        self.fails.pop(key, None)


class Pusher:
    """Уведомления водителям через Firebase. Работает, если в папке данных лежит firebase.json
    (ключ сервисного аккаунта) и установлен пакет google-auth; иначе тихо выключен."""

    def __init__(self, data_dir: str | Path):
        self.file = Path(data_dir) / "firebase.json"
        self.creds = None
        self.project = None
        self.log = logging.getLogger("push")

    def ready(self) -> bool:
        return self.file.is_file()

    def project_id(self) -> str:
        try:
            return str(json.loads(self.file.read_text(encoding="utf-8")).get("project_id") or "")
        except (OSError, ValueError):
            return ""

    def check(self):
        """Ключ рабочий, если Google выдаёт по нему доступ к отправке уведомлений."""
        self.creds = None
        self._token()

    def _token(self) -> str:
        from google.auth.transport.requests import Request as GRequest
        from google.oauth2 import service_account
        if self.creds is None:
            self.creds = service_account.Credentials.from_service_account_file(
                str(self.file), scopes=["https://www.googleapis.com/auth/firebase.messaging"])
            self.project = self.creds.project_id
        if not self.creds.valid:
            self.creds.refresh(GRequest())
        return self.creds.token

    def send(self, tokens: list[str], title: str, body: str) -> list[str]:
        """Отправляет уведомление; возвращает токены, которые больше не действуют."""
        if not tokens or not self.ready():
            return []
        import urllib.error
        import urllib.request
        dead = []
        try:
            access = self._token()
        except Exception as ex:  # noqa: BLE001
            self.log.warning("Firebase не настроен или недоступен: %s", ex)
            return []
        for tok in tokens:
            msg = {"message": {"token": tok, "notification": {"title": title, "body": body},
                               "android": {"priority": "HIGH", "notification": {"sound": "default"}}}}
            req = urllib.request.Request(
                f"https://fcm.googleapis.com/v1/projects/{self.project}/messages:send",
                data=json.dumps(msg).encode(), method="POST",
                headers={"Authorization": "Bearer " + access, "Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=10).close()
            except urllib.error.HTTPError as ex:
                if ex.code in (400, 404):
                    dead.append(tok)
                else:
                    self.log.warning("Firebase ответил ошибкой %s", ex.code)
            except OSError as ex:
                self.log.warning("Нет связи с Firebase: %s", ex)
        return dead


def init_db(db):
    with db.lock:
        db.conn.executescript(SCHEMA)
        have = {r[1] for r in db.conn.execute("PRAGMA table_info(drivers)")}
        for col in ("login", "pass_hash"):
            if col not in have:
                db.conn.execute(f"ALTER TABLE drivers ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        for table, cols in (
                ("clients", [("address", "TEXT NOT NULL DEFAULT ''"), ("private", "INTEGER NOT NULL DEFAULT 0"),
                             ("manager_id", "INTEGER"), ("lat", "REAL"), ("lon", "REAL"),
                             ("geo_precision", "TEXT NOT NULL DEFAULT ''"), ("geo_text", "TEXT NOT NULL DEFAULT ''"),
                             ("phone", "TEXT NOT NULL DEFAULT ''"), ("amo_contact_id", "INTEGER")]),
                ("orders", [("lat", "REAL"), ("lon", "REAL"), ("geo_precision", "TEXT NOT NULL DEFAULT ''"),
                            ("phone", "TEXT NOT NULL DEFAULT ''"), ("amo_lead_id", "INTEGER"),
                            ("go_at", "TEXT"), ("here_at", "TEXT"),            # водитель: «Еду к клиенту», «На месте»
                            # водитель передал заказ другому водителю: от кого и что написал
                            ("pass_from", "TEXT NOT NULL DEFAULT ''"), ("pass_note", "TEXT NOT NULL DEFAULT ''")]),
                ("unloads", [("order_id", "INTEGER"), ("paid", "TEXT NOT NULL DEFAULT ''"), ("paid_at", "TEXT"),
                             ("paid_by", "TEXT NOT NULL DEFAULT ''"),
                             ("seal", "TEXT NOT NULL DEFAULT ''"),        # номер пломбы на ёмкости клиента
                             ("warranty", "INTEGER"),                     # гарантийный талон: 1 / 0 / NULL — не указано
                             ("seal_photo", "TEXT NOT NULL DEFAULT ''"),  # фото пломбы: путь в папке данных
                             # цена за литр (₽) и форма оплаты: cash / card / invoice / unpaid
                             ("price", "REAL"), ("pay", "TEXT NOT NULL DEFAULT ''")]),
                ("drivers", [("color", "TEXT NOT NULL DEFAULT ''"),
                             # машина и прицеп, которые назначил логист: приложение водителя переключается на них само
                             ("as_plate", "TEXT NOT NULL DEFAULT ''"), ("as_trailer", "TEXT NOT NULL DEFAULT ''"),
                             ("as_at", "TEXT"), ("as_by", "TEXT NOT NULL DEFAULT ''")]),
                # bases: кладовщику — id его баз через запятую
                ("logists", [("role", "TEXT NOT NULL DEFAULT 'logist'"), ("bases", "TEXT NOT NULL DEFAULT ''")]),
                # дозаправка газом: фото накладной (путь в папке данных); тонны — как ввёл водитель
                ("refuels", [("doc_photo", "TEXT NOT NULL DEFAULT ''"), ("tonnes", "REAL")])):
            have = {r[1] for r in db.conn.execute(f"PRAGMA table_info({table})")}
            for col, ddl in cols:
                if col not in have:
                    db.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        db.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_drivers_login ON drivers(login) WHERE login<>''")
        # история назначений: кто на какой машине ездил, кто назначил, когда и почему снято
        db.conn.execute("CREATE TABLE IF NOT EXISTS assign_log (id INTEGER PRIMARY KEY AUTOINCREMENT, driver_id INTEGER, "
                        "driver TEXT NOT NULL DEFAULT '', plate TEXT NOT NULL, trailer TEXT NOT NULL DEFAULT '', "
                        "by TEXT NOT NULL DEFAULT '', at TEXT NOT NULL, ended_at TEXT, end_by TEXT NOT NULL DEFAULT '', "
                        "end_reason TEXT NOT NULL DEFAULT '')")
        if not db.conn.execute("SELECT 1 FROM assign_log LIMIT 1").fetchone():
            # назначения, сделанные до появления истории, — первыми строками
            db.conn.execute("INSERT INTO assign_log(driver_id, driver, plate, trailer, by, at) "
                            "SELECT id, name, as_plate, as_trailer, as_by, as_at FROM drivers WHERE as_plate<>'' AND as_at IS NOT NULL")
        # тревоги по газовозам для логиста: трекер молчит, мало газа в цистерне
        db.conn.execute("CREATE TABLE IF NOT EXISTS fleet_alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, plate TEXT NOT NULL, "
                        "kind TEXT NOT NULL, since TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', value REAL, "
                        "resolved_at TEXT, seen INTEGER NOT NULL DEFAULT 0)")
        # Права администратора — только у отдельного пользователя-администратора, не у логистов
        db.conn.execute("UPDATE logists SET admin=0 WHERE role<>'admin' AND admin<>0")
        db.conn.commit()


ADMIN_FILE = "admin-password.txt"


def ensure_admin(db, data_dir, reset: bool = False) -> tuple[str, str] | None:
    """Администратор кабинета создаётся сам при первом запуске: логин admin и случайный пароль.
    Пароль записывается в файл admin-password.txt в папке данных (его выводит установщик).
    reset=True — новый пароль для администратора (sudo bash deploy/admin-password.sh)."""
    rows = db.q("SELECT * FROM logists WHERE role='admin' AND active=1 ORDER BY id")
    if rows and not reset:
        return None
    password = secrets.token_urlsafe(9)
    if rows:
        login = rows[0]["login"]
        db.x("UPDATE logists SET pass_hash=? WHERE id=?", (st.hash_password(password), rows[0]["id"]))
    else:
        login, n = "admin", 1
        while db.q("SELECT 1 FROM logists WHERE login=?", (login,)):
            n += 1
            login = f"admin{n}"
        db.x("INSERT INTO logists(login,name,pass_hash,admin,role) VALUES(?,?,?,1,'admin')",
             (login, "Администратор", st.hash_password(password)))
    f = Path(data_dir) / ADMIN_FILE
    f.write_text(f"Кабинет АвтоВес (/logist), администратор\nЛогин: {login}\nПароль: {password}\n"
                 "Смените пароль после первого входа: «Пользователи → Логисты и менеджеры».\n", encoding="utf-8")
    try:
        f.chmod(0o600)
    except OSError:
        pass
    logging.getLogger("logist").warning("Администратор кабинета: логин %s, пароль в файле %s", login, f)
    return login, password


# ---------------------------------------------------------------- сверка с весами
def release_after_trip(db, wid: int, plate: str):
    """Машина вернулась на базу после рейса (взвешивание «приехал» после выезда) — назначение логиста снимается:
    водитель и машина свободны для следующего рейса, кто на чём ездил — остаётся в отчётах."""
    if not plate:
        return
    w = db.q("SELECT id, ts, kind, trip_id FROM weighings WHERE id=?", (wid,))
    if not w or w[0]["kind"] in ("tare", "departure"):
        return
    w = w[0]
    t = db.q("SELECT w1_id FROM trips WHERE id=?", (w["trip_id"],))
    if not t or t[0]["w1_id"] != wid:          # взвешивание закрыло рейс на базе — это выезд, а не возвращение
        return
    for d in db.q("SELECT id, as_at FROM drivers WHERE (as_plate=? OR as_trailer=?) AND as_plate<>'' AND as_at IS NOT NULL",
                  (plate, plate)):
        went = db.q("SELECT 1 FROM weighings WHERE (plate=? OR trailer=?) AND id<? AND ts>=? AND "
                    "(kind='departure' OR id IN (SELECT w2_id FROM trips WHERE w2_id IS NOT NULL)) LIMIT 1",
                    (plate, plate, wid, str(d["as_at"])[:19]))
        if went:
            now = datetime.now().isoformat(timespec="milliseconds")
            db.x("UPDATE drivers SET as_plate='', as_trailer='', as_at=?, as_by='рейс закрыт' WHERE id=?", (now, d["id"]))
            end_assignment(db, d["id"], now, "", "рейс закрыт: машина вернулась на базу")


def end_assignment(db, driver_id: int, when: str, by: str, reason: str):
    """Закрыть открытую запись в истории назначений водителя."""
    db.x("UPDATE assign_log SET ended_at=?, end_by=?, end_reason=? WHERE driver_id=? AND ended_at IS NULL",
         (when, by, reason, driver_id))


def legs(db, density: float, tol_pct: float, tol_l: float, date_from: str | None = None,
         date_to: str | None = None, plate: str | None = None) -> list[dict]:
    """Поездки по клиентам: от взвешивания «уехал с базы» до следующего «приехал».
    По весам отвезено = газ при выезде − газ при возвращении; по водителю — сумма его выгрузок."""
    sql, args = ("SELECT t.*, w.kind AS k1 FROM trips t LEFT JOIN weighings w ON w.id=t.w1_id "
                 "WHERE t.status<>'cancelled' AND t.plate<>'' AND t.w1_ts IS NOT NULL"), []
    if plate:
        sql += " AND t.plate=?"; args.append(plate)
    trips, later = db.q(sql + " ORDER BY t.plate, t.w1_ts, t.id", args), {}
    for t in trips:
        # взвесился только на выезде: в рейсе это первое взвешивание, но по смыслу — выезд
        t["out_only"] = t["w2_ts"] is None and t["k1"] == "departure"
        if t["out_only"]:
            t.update(w2_id=t["w1_id"], w2_ts=t["w1_ts"], w2=t["w1"], gas_out=t["gas_in"], gas_in=None)
        later.setdefault(t["plate"], []).append(t)
    trips = sorted((t for t in trips if t["w2_ts"] is not None), key=lambda t: (t["plate"], t["w2_ts"]))
    hand = {}
    if db.q("SELECT 1 FROM sqlite_master WHERE name='base_moves'"):
        for m in db.q("SELECT * FROM base_moves WHERE deleted IS NULL AND kind IN ('loading','return') AND plate<>''"):
            hand.setdefault(m["plate"], []).append((m["ts"], m["kind"], gasflow.move_kg(m, density) / density))
    out = []
    st = db.q("SELECT value FROM kv WHERE key='stavtrack'") if db.q(
        "SELECT 1 FROM sqlite_master WHERE name='weigh_fuel'") else []
    fuel_density = float(json.loads(st[0]["value"]).get("fuel_density", 0.84)) if st else 0.84

    def fuel_at(weighing_id):
        if weighing_id is None or not st:
            return None
        row = db.q("SELECT liters FROM weigh_fuel WHERE weighing_id=?", (weighing_id,))
        return row[0]["liters"] if row else None

    for t in trips:
        if t.get("gas_out") is None:
            continue
        start = t["w2_ts"]
        if date_from and start < date_from:
            continue
        if date_to and start > date_to:
            continue
        nxt = next((x for x in later[t["plate"]] if x["w1_ts"] > start), None)
        end = nxt["w1_ts"] if nxt else None
        rows = db.q("SELECT u.*, c.name AS client FROM unloads u JOIN clients c ON c.id=u.client_id "
                    "WHERE u.plate=? AND u.deleted IS NULL AND u.ts>=? AND u.ts<? ORDER BY u.ts",
                    (t["plate"], start, end or "9999"))
        by_driver = round(sum(r["liters"] for r in rows), 2)
        refuel_l = sum(r["liters"] for r in db.q(
            "SELECT liters FROM refuels WHERE plate=? AND deleted IS NULL AND ts>=? AND ts<?",
            (t["plate"], start, end or "9999"))) if db.q("SELECT 1 FROM sqlite_master WHERE name='refuels'") else 0
        # загрузка и слив на базе, записанные водителем или логистом, пока машина была в пути
        by_hand = [(k, v) for ts, k, v in hand.get(t["plate"], []) if start <= ts < (end or "9999")]
        refuel_l += sum(v for k, v in by_hand if k == "loading")
        return_l = sum(v for k, v in by_hand if k == "return")
        out_l = round(t["gas_out"] / density)
        leg = {"id": t["id"], "plate": t["plate"], "trailer": t.get("trailer") or "", "driver": t.get("driver") or "",
               "start": start, "end": end, "out_l": out_l, "in_l": None, "scale_l": None,
               "driver_l": by_driver, "unloads": len(rows), "diff_l": None, "diff_pct": None,
               "status": "open", "left_l": round(out_l + refuel_l - by_driver - return_l), "return_l": round(return_l),
               "fuel_out": fuel_at(t.get("w2_id")), "fuel_in": None, "fuel_fix_l": None,
               "refuel_l": round(refuel_l, 1)}
        if nxt:
            same = (nxt.get("trailer") or "") == leg["trailer"]
            if nxt.get("gas_in") is None or not same:
                leg["status"] = "unknown"      # нет тары, не взвесился при возвращении или вернулся с другим прицепом — сравнить нельзя
            else:
                leg["in_l"] = round(nxt["gas_in"] / density)
                # отвезено по весам = было при выезде + долито газа в пути − осталось при возврате
                leg["scale_l"] = round(leg["out_l"] + refuel_l - return_l - leg["in_l"])
                leg["fuel_in"] = fuel_at(nxt.get("w1_id"))
                if leg["fuel_out"] is not None and leg["fuel_in"] is not None:
                    # Топливо уже вычтено из газа при каждом взвешивании (db.recalc_gas);
                    # здесь — сколько литров газа «съело» бы сожжённое топливо без этой поправки
                    burned_kg = (leg["fuel_out"] - leg["fuel_in"]) * fuel_density
                    leg["fuel_fix_l"] = round(burned_kg / density)
                leg["diff_l"] = round(leg["scale_l"] - by_driver)
                leg["diff_pct"] = round(leg["diff_l"] / leg["scale_l"] * 100, 1) if leg["scale_l"] > 0 else None
                limit = max(tol_l, abs(leg["scale_l"]) * tol_pct / 100)
                leg["status"] = "bad" if abs(leg["diff_l"]) > limit else "ok"
        out.append(leg)
    out.sort(key=lambda x: x["start"], reverse=True)
    return out


def build_routes(ctx, public: bool) -> list[Route]:
    db = ctx.db
    init_db(db)
    gas_bases.init(db)
    containers.init(db)
    garage.init(db)
    parts.init(db)
    care.init(db)
    upd = getattr(ctx, "updates", None) or Updates(ctx.cfg["data_dir"], (ctx.cfg.get("app_update") or {}).get("repo", ""))
    ctx.updates = upd
    # передачи заказов между водителями — для логиста: кто, кому, почему
    db.x("CREATE TABLE IF NOT EXISTS order_passes (id INTEGER PRIMARY KEY, op_id TEXT UNIQUE, order_id INTEGER NOT NULL, "
         "from_id INTEGER, from_name TEXT NOT NULL, to_id INTEGER, to_name TEXT NOT NULL, comment TEXT NOT NULL DEFAULT '', "
         "at TEXT NOT NULL)")
    # плотность газа сейчас 0,55 кг/л (со слов заказчика): старое значение 0,54 в настройках меняем один раз
    if getattr(ctx, "config_path", "") and not db.q("SELECT 1 FROM kv WHERE key='density_055'"):
        try:
            raw = st.load_raw(ctx.config_path)
            gas = raw.setdefault("gas", {})
            if gas.get("density") in (None, 0.54):
                gas["density"] = 0.55
                st.save_raw(ctx.config_path, raw)
                ctx.cfg.setdefault("gas", {})["density"] = 0.55
            db.x("INSERT INTO kv(key, value) VALUES('density_055', '1')")
        except Exception:  # noqa: BLE001 — настройки не прочитались: плотность поменяют в программе оператора
            logging.getLogger("logist").warning("не удалось поставить плотность 0,55", exc_info=True)
    # уведомления на телефоны кладовщиков и механиков (их вход — в том же приложении, что и у водителей)
    db.x("CREATE TABLE IF NOT EXISTS staff_push (token TEXT PRIMARY KEY, logist_id INTEGER NOT NULL, updated TEXT NOT NULL)")
    ensure_admin(db, ctx.cfg["data_dir"])
    admin_file = Path(ctx.cfg["data_dir"]) / ADMIN_FILE
    tokens = Tokens(ctx.cfg["data_dir"])
    snap_dir = Path(ctx.cfg["data_dir"]) / "snapshots"
    tile_dir = Path(ctx.cfg["data_dir"]) / "tiles"
    pusher = getattr(ctx, "pusher", None) or Pusher(ctx.cfg["data_dir"])
    if getattr(ctx, "stavtrack", None) is None:
        ctx.stavtrack = Stavtrack(db)
        db.on_weighing = getattr(db, "on_weighing", []) + [ctx.stavtrack.on_weighing]
        threading.Thread(target=ctx.stavtrack.repair_old_fuel_quietly, name="stavtrack-repair", daemon=True).start()
    stv = ctx.stavtrack
    release = lambda wid, plate: release_after_trip(db, wid, plate)      # noqa: E731
    if not any(getattr(h, "__name__", "") == "release" for h in getattr(db, "on_weighing", [])):
        release.__name__ = "release"
        db.on_weighing = getattr(db, "on_weighing", []) + [release]
    if getattr(ctx, "routing", None) is None:
        ctx.routing = Routing(db)
    routing = ctx.routing
    if getattr(ctx, "amocrm", None) is None:
        ctx.amocrm = AmoCRM(db)
    amo = ctx.amocrm

    def parse_coords(value: str) -> tuple[float, float]:
        try:
            lat, lon = (float(x) for x in value.replace(";", ",").replace(" ", ",").split(",") if x)
        except ValueError as exc:
            raise Bad("Координаты: укажите широту и долготу через запятую, например 45.0428, 41.9734") from exc
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise Bad("Координаты: широта от −90 до 90, долгота от −180 до 180")
        return lat, lon

    def locate(coords: str, address: str, old: dict | None):
        """Координаты адреса: (lat, lon, точность, найденный адрес) или None, если менять не нужно."""
        if coords:
            return (*parse_coords(coords), "manual", "")
        if not address:
            return (None, None, "", "")
        if old and old.get("address") == address and old.get("lat") is not None and old.get("geo_precision") != "manual":
            return None
        try:
            g = routing.geocode(address)
            return (g["lat"], g["lon"], g["precision"], g["text"])
        except RouteError as ex:
            return (None, None, "error", str(ex))

    def push(driver_id: int, title: str, body_: str):
        toks = [r["token"] for r in db.q("SELECT token FROM push_tokens WHERE driver_id=?", (driver_id,))]
        if not toks or not pusher.ready():
            return

        def work():
            for dead in pusher.send(toks, title, body_):
                db.x("DELETE FROM push_tokens WHERE token=?", (dead,))
        threading.Thread(target=work, name="push", daemon=True).start()

    def push_staff(role: str, title: str, body_: str, base: int | None = None):
        toks = [r["token"] for r in db.q("SELECT p.token, l.bases FROM staff_push p JOIN logists l ON l.id=p.logist_id "
                                          "WHERE l.role=? AND l.active=1", (role,))
                if base is None or str(base) in [x.strip() for x in (r["bases"] or "").split(",")]]
        if not toks or not pusher.ready():
            return

        def work():
            for dead in pusher.send(toks, title, body_):
                db.x("DELETE FROM staff_push WHERE token=?", (dead,))
        threading.Thread(target=work, name="push-staff", daemon=True).start()

    def log_change(u: dict, what: str, obj: str, was: str = "", now: str = ""):
        care.audit(db, u.get("name") or u.get("login") or "", what, obj, was, now)

    def lcfg() -> dict:
        c = ctx.cfg.get("logist") or {}
        return {"tolerance_pct": float(c.get("tolerance_pct", 2)), "tolerance_l": float(c.get("tolerance_l", 100))}

    def density() -> float:
        return float((ctx.cfg.get("gas") or {}).get("density") or 0.55)

    def max_pct() -> float:
        """До скольких процентов можно заливать цистерну (сжиженный газ расширяется от тепла)."""
        r = db.q("SELECT value FROM kv WHERE key='gas_max_pct'")
        return float(r[0]["value"]) if r else 85.0

    def handler(fn):
        async def wrapped(request: Request):
            try:
                return await fn(request)
            except Bad as ex:
                return JSONResponse({"error": ex.message}, ex.status)
        return wrapped

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError as exc:
            raise Bad("Ожидается JSON") from exc
        if not isinstance(data, dict):
            raise Bad("Ожидается JSON-объект")
        return data

    def bearer(request: Request) -> str:
        h = request.headers.get("authorization", "")
        return h[7:] if h.startswith("Bearer ") else ""

    # ------------------------------------------------------------ входы
    async def login_common(request: Request, kind: str, table: str, days: int):
        b = await body(request)
        login = text(b.get("login"), "Логин", 60).casefold()
        password = b.get("password") if isinstance(b.get("password"), str) else ""
        key = f"{kind}:{login}"
        if tokens.blocked(key):
            raise Bad("Слишком много попыток. Повторите через 5 минут.", 429)
        rows = db.q(f"SELECT * FROM {table} WHERE login=? AND active=1", (login,))
        row = rows[0] if rows else None
        loop = asyncio.get_running_loop()
        stored = row["pass_hash"] if row and row["pass_hash"] else "pbkdf2$00$00"
        good = await loop.run_in_executor(None, st.check_password, password, stored)
        if not row or not good:
            tokens.failed(key)
            raise Bad("Неверный логин или пароль", 401)
        tokens.ok(key)
        return row, tokens.make(kind, row["id"], row["pass_hash"], days)

    def current(request: Request, kind: str, table: str, token: str | None = None) -> dict:
        parsed = tokens.parse(token if token is not None else bearer(request), kind)
        if parsed:
            rows = db.q(f"SELECT * FROM {table} WHERE id=? AND active=1", (parsed[0],))
            if rows and rows[0]["pass_hash"] and tokens.pwver(rows[0]["pass_hash"]) == parsed[1]:
                return rows[0]
        raise Bad("Войдите заново", 401)

    def driver_of(request: Request, token: str | None = None) -> dict:
        return current(request, "d", "drivers", token)

    def staff(request: Request, token: str | None = None) -> dict:
        """Логист или менеджер. Менеджер видит только своих клиентов: оплаты и счета."""
        return current(request, "l", "logists", token)

    def worker(request: Request, token: str | None = None) -> dict:
        """Логист или менеджер — рабочие данные. Администратору они не нужны: у него пользователи и подключения."""
        u = staff(request, token)
        if u["role"] == "admin":
            raise Bad("Администратор не работает с заявками и выгрузками: войдите как логист", 403)
        if u["role"] == "stock":
            raise Bad("В кабинете остатков и движения этого раздела нет", 403)
        if u["role"] in ("storekeeper", "mechanic"):
            raise Bad("Этот раздел доступен логисту", 403)
        return u

    def own_bases(u: dict) -> set | None:
        """Кладовщик видит и пополняет только свои базы; остальные — все."""
        if u["role"] != "storekeeper":
            return None
        return {int(x) for x in str(u.get("bases") or "").split(",") if x.strip().isdigit()}

    def bases_viewer(request: Request, token: str | None = None) -> dict:
        """Остатки на базах: логист, кабинет остатков, кладовщик (свои базы)."""
        u = staff(request, token)
        if u["role"] not in ("logist", "stock", "storekeeper"):
            raise Bad("Доступно логисту, кладовщику и кабинету остатков", 403)
        return u

    def mech_of(request: Request, token: str | None = None, logist_too: bool = False) -> dict:
        u = staff(request, token)
        if u["role"] != "mechanic" and not (logist_too and u["role"] in ("logist", "stock")):
            raise Bad("Доступно механику", 403)
        return u

    def stock_of(request: Request) -> dict:
        """Остатки газа и его движение: логист и кабинет остатков и движения (только просмотр)."""
        u = staff(request)
        if u["role"] not in ("logist", "stock"):
            raise Bad("Доступно логисту и кабинету остатков", 403)
        return u

    def logist_of(request: Request) -> dict:
        u = staff(request)
        if u["role"] != "logist":
            raise Bad("Доступно только логисту", 403)
        return u

    def own(u: dict) -> int | None:
        return u["id"] if u["role"] == "manager" else None

    # ------------------------------------------------------------ приложение водителя
    @handler
    async def app_login(request: Request):
        # кладовщик и механик входят в то же приложение своим логином и видят свои экраны
        raw = await request.body()
        try:
            login_ = str((json.loads(raw or b"{}") or {}).get("login") or "").strip().casefold()
        except ValueError:
            login_ = ""
        if login_ and not db.q("SELECT 1 FROM drivers WHERE login=? AND active=1", (login_,)) and \
                db.q("SELECT 1 FROM logists WHERE login=? AND active=1 AND role IN ('storekeeper','mechanic')", (login_,)):
            row, token = await login_common(request, "l", "logists", LOGIST_DAYS)
            if row["role"] not in ("storekeeper", "mechanic"):
                raise Bad("Неверный логин или пароль", 401)
            ctx.ctrl.event(f"{'Кладовщик' if row['role'] == 'storekeeper' else 'Механик'} {row['name'] or row['login']} "
                           f"вошёл в приложение")
            return JSONResponse({"token": token, "staff": {"id": row["id"], "name": row["name"] or row["login"],
                                                           "role": row["role"]}})
        row, token = await login_common(request, "d", "drivers", DRIVER_DAYS)
        db.driver_login(row["id"])
        ctx.ctrl.event(f"Водитель {row['name']} вошёл в приложение")
        return JSONResponse({"token": token, "driver": {"id": row["id"], "name": row["name"]}})

    def photo_url(snaps: str, token: str) -> str | None:
        files = [x for x in (snaps or "").split(";") if x]
        cam = [x for x in files if not x.endswith("_plate.jpg")]
        pick = (cam or files or [None])[0]
        return f"/api/app/photo/{pick}?t={token}" if pick else None

    def unload_json(r: dict) -> dict:
        return {"id": r["id"], "client_id": r["client_id"], "client": r["client"], "liters": r["liters"],
                "ts": r["ts"], "plate": r["plate"], "trailer": r["trailer"], "comment": r["comment"],
                "driver": r["driver"], "driver_id": r["driver_id"], "invoice": r["invoice"],
                "paid": r.get("paid") or "", "order_id": r.get("order_id"),
                "seal": r.get("seal") or "", "warranty": r.get("warranty"),
                "lpg_pct": r.get("lpg_pct"), "lpg_note": r.get("lpg_note") or "",
                "seal_photo": bool(r.get("seal_photo")), "price": r.get("price"), "pay": r.get("pay") or "",
                "sum": round(r["price"] * r["liters"], 2) if r.get("price") else None}

    def combo_of(driver: dict) -> tuple[str, str]:
        """На какой машине водитель: назначенная логистом, пока водитель после назначения не ездил на другой;
        иначе — по последнему взвешиванию или выгрузке."""
        w = db.q("SELECT plate, trailer, ts FROM weighings WHERE driver_id=? AND plate<>'' ORDER BY id DESC LIMIT 1", (driver["id"],))
        u = db.q("SELECT plate, trailer, ts FROM unloads WHERE driver_id=? AND deleted IS NULL ORDER BY ts DESC LIMIT 1",
                 (driver["id"],))
        last = max(w + u, key=lambda r: r["ts"]) if w or u else None
        if driver.get("as_plate") and driver.get("as_at") and (not last or last["ts"] <= driver["as_at"]):
            return driver["as_plate"], driver.get("as_trailer") or ""
        if not driver.get("as_plate") and driver.get("as_at"):
            # назначение снято (рейс закрыт или логист снял): машина водителя — только если он сам поехал на ней после
            if last and last["ts"] > str(driver["as_at"])[:19]:
                return last["plate"], last.get("trailer") or ""
            return "", ""
        if last:
            return last["plate"], last.get("trailer") or ""
        return driver.get("plate") or "", ""

    def assigned_of(driver: dict) -> dict | None:
        if not driver.get("as_plate") or not driver.get("as_at"):
            return None
        return {"plate": driver["as_plate"], "trailer": driver.get("as_trailer") or "", "at": driver["as_at"],
                "by": driver.get("as_by") or ""}

    def road_info(plate: str) -> dict | None:
        """Сколько газа в машине по весам с учётом выгрузок после выезда с базы."""
        if not plate:
            return None
        c = lcfg()
        found = legs(db, density(), c["tolerance_pct"], c["tolerance_l"], plate=plate)
        leg = found[0] if found else None
        if not leg or leg["status"] != "open":
            return None
        return {"start": leg["start"], "out_l": leg["out_l"], "driver_l": leg["driver_l"], "left_l": leg["left_l"],
                "refuel_l": leg["refuel_l"]}

    def road_now(plate: str, now: datetime | None = None) -> dict | None:
        """То же для экранов логиста, но только пока смена идёт. Водитель закрыл день — остаток по весам больше не показываем.
        Забыл закрыть — он пропадает на следующий день (если с выезда прошло больше 12 часов: ночной рейс не теряем)."""
        road = road_info(plate)
        if not road:
            return None
        now, start = now or datetime.now(), road["start"]
        if start[:10] < now.strftime("%Y-%m-%d") and start < (now - timedelta(hours=12)).isoformat(timespec="seconds"):
            return None
        closed = db.q("SELECT 1 FROM assign_log WHERE plate=? AND end_reason='водитель закрыл день' AND ended_at>=? LIMIT 1", (plate, start)) \
            or db.q("SELECT 1 FROM trips t JOIN weighings w ON w.id=COALESCE(t.w2_id, t.w1_id) JOIN drivers d ON d.id=w.driver_id "
                    "WHERE t.plate=? AND COALESCE(t.w2_ts, t.w1_ts)=? AND d.as_by='день закрыт' AND d.as_at>=? LIMIT 1", (plate, start, start))
        return None if closed else road
    ctx.road_now = road_now

    tank_cache: dict[tuple, tuple[float, dict | None]] = {}

    def local_time(when) -> str | None:
        """Время трекера (UTC) по часам сервера."""
        try:
            moment = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return (moment.astimezone() if moment.tzinfo else moment).replace(tzinfo=None).isoformat(timespec="seconds")

    async def tank_state(plate: str, trailer: str) -> dict:
        """Газ в цистерне по датчику СУГ (Ставтрэк) сейчас: процент, литры, время показания трекера и почему нет данных.
        Ставтрэк спрашиваем не чаще раза в 30 секунд на машину."""
        if not plate:
            return {"pct": None, "why": ""}
        if not stv.ready():
            return {"pct": None, "why": "Ставтрэк не подключён"}
        key = (plate, trailer)
        hit = tank_cache.get(key)
        if hit and time.time() - hit[0] < 30:
            return hit[1]

        def work():
            try:
                readings = stv.lpg_readings(plate, trailer)
            except Exception:  # noqa: BLE001 — нет связи со Ставтрэком: просто не показываем
                return {"pct": None, "why": "нет связи со Ставтрэком"}
            info = stv.lpg_info.get(key) or {}
            tanks = stv.tanks(plate, trailer)
            pct = lpg_pct(readings, tanks)
            tank = tanks.get("прицеп") or tanks.get("машина")
            why = "" if pct is not None else (info.get("why") or ("датчик СУГ не прислал показание" if readings else "нет датчика СУГ"))
            return {"pct": pct, "liters": round(tank * pct / 100) if tank and pct is not None else None, "tank_l": tank,
                    "at": local_time(info.get("pos_time")) or now_iso(), "age_s": info.get("age_s"),
                    "device": info.get("device") or "", "why": why}
        try:
            val = await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, work), 8)
        except asyncio.TimeoutError:
            val = {"pct": None, "why": "Ставтрэк не ответил за 8 секунд"}
        tank_cache[key] = (time.time(), val)
        if len(tank_cache) > 500:
            tank_cache.clear()
        return val

    async def tank_live(plate: str, trailer: str) -> dict | None:
        """Сколько газа в цистерне сейчас по датчику СУГ; None — нет данных."""
        val = await tank_state(plate, trailer)
        return val if val.get("pct") is not None else None

    def base_point() -> dict | None:
        """Где база с весами: приложение по GPS само предлагает взвеситься."""
        s_ = routing.settings()
        if s_.get("base_lat") is None or s_.get("base_lon") is None:
            return None
        return {"lat": s_["base_lat"], "lon": s_["base_lon"], "radius_m": 400}

    def base_ops(driver_id: int, since: str, kind: str) -> list[dict]:
        return [{"id": m["op_id"], "plate": m["plate"], "tonnes": round(m["kg_x"] / 1000, 3), "ts": m["ts"], "base": m["base"]}
                for m in reversed(gas_bases.manual_moves(db, since, "9999", density()))
                if m["kind"] == kind and m["driver_id"] == driver_id]

    @handler
    async def app_me(request: Request):
        d = driver_of(request)
        sc, c = ctx.scale.snapshot(), ctx.ctrl.snapshot()
        token = bearer(request)
        vs = db.vehicles()
        plate, trailer = combo_of(d)
        # машину и прицеп водитель выбирает в приложении — по ним остаток и датчик цистерны
        q = request.query_params
        if q.get("plate") and len(norm_plate(q["plate"])[0]) >= 6:
            plate = norm_plate(q["plate"])[0]
            trailer = norm_plate(q["trailer"])[0] if q.get("trailer") else ""
        since = (datetime.now() - timedelta(days=8)).isoformat(timespec="seconds")
        today = datetime.now().strftime("%Y-%m-%dT00:00:00")
        mine = db.q("SELECT u.*, c.name AS client, ul.pct AS lpg_pct, ul.note AS lpg_note FROM unloads u "
                    "JOIN clients c ON c.id=u.client_id LEFT JOIN unload_lpg ul ON ul.unload_id=u.id "
                    "WHERE u.driver_id=? AND u.deleted IS NULL AND u.ts>=? ORDER BY u.ts DESC", (d["id"], since))
        return JSONResponse({
            "version": __version__,
            "driver": {"id": d["id"], "name": d["name"]},
            "plates": sorted({v["plate"] for v in vs if v.get("kind") != "trailer" and not v.get("blocked")}
                             | ({d["plate"]} if d["plate"] else set())),
            "trailers": sorted(v["plate"] for v in vs if v.get("kind") == "trailer"),
            "kinds": {v["plate"]: v.get("kind") or "" for v in vs},
            "tanks": {v["plate"]: v.get("tank_l") for v in vs if v.get("tank_l")},
            "plate": plate, "trailer": trailer, "assigned": assigned_of(d),
            "scale": {"connected": sc["connected"], "weight": sc["weight"], "stable": sc["stable"]},
            "state_text": c["state_text"], "warning": c["warning"],
            "clients": db.q("SELECT id, name, private FROM clients WHERE active=1 ORDER BY name"),
            "orders": db.q("SELECT o.id, o.client_id, c.name AS client, c.private, o.address, o.liters, o.day, o.note, o.phone, "
                           "o.go_at, o.here_at, o.pass_from, o.pass_note, "
                           "COALESCE(o.lat, c.lat) AS lat, COALESCE(o.lon, c.lon) AS lon "
                           "FROM orders o JOIN clients c ON c.id=o.client_id "
                           "WHERE o.driver_id=? AND o.status='new' ORDER BY o.day, o.pos, o.id", (d["id"],)),
            "push": pusher.ready(),
            # кому можно передать заказ
            "colleagues": db.q("SELECT id, name FROM drivers WHERE active=1 AND login<>'' AND id<>? ORDER BY name", (d["id"],)),
            "unloads": [unload_json(r) for r in mine],
            "stations": db.q("SELECT id, name, address FROM fuel_stations WHERE active=1 ORDER BY name"),
            "refuels": db.q("SELECT id, plate, station, liters, tonnes, ts, comment FROM refuels WHERE driver_id=? "
                            "AND deleted IS NULL AND ts>=? ORDER BY ts DESC", (d["id"], since)),
            "fuels": db.q("SELECT id, plate, liters, sum_rub, ts, comment FROM fuel_fills WHERE driver_id=? "
                          "AND deleted IS NULL AND ts>=? ORDER BY ts DESC", (d["id"], since)),
            "density": density(),
            "issues": [{**i, "parts": "" if i["done_at"] else parts.issue_text(db, i["id"])} for i in db.q(
                "SELECT id, plate, text, created, done_at, done_by, done_note FROM issues "
                "WHERE driver_id=? AND (done_at IS NULL OR created>=?) ORDER BY created DESC, rowid DESC", (d["id"], since))],
            "bases": db.q("SELECT id, name, scale FROM bases WHERE active=1 ORDER BY id"),
            "base_loads": base_ops(d["id"], since, "loading"),
            "base_returns": base_ops(d["id"], since, "return"),          # поле есть — сервер умеет «Слил на базу»
            "max_pct": max_pct(),
            "containers": containers.state(db),                          # поле есть — сервер знает контейнеры
            "container_moves": containers.moves(db, "m.ts>=?", ((datetime.now() - timedelta(days=30)).isoformat(timespec="seconds"),), 100),
            "road": road_info(plate),
            "tank_live": await tank_live(plate, trailer),
            "base": base_point(),
            "weighings": [{"id": w["id"], "ts": w["ts"], "plate": w["plate"], "trailer": w.get("trailer", ""),
                           "weight": w["weight"], "kind": w["kind"], "photo": photo_url(w["snapshots"], token)}
                          for w in db.driver_weighings(d["id"], today)],
        })

    @handler
    async def app_weigh(request: Request):
        d = driver_of(request)
        b = await body(request)
        plate, _ = norm_plate(str(b.get("plate", "")))
        direction = b.get("direction")
        if direction not in ("arrival", "departure", "tare"):
            raise Bad("Выберите: приехал, уехал или пустой вес")
        if len(plate) < 6:
            raise Bad("Выберите номер вашей машины")
        trailer = norm_plate(str(b.get("trailer") or ""))[0] if b.get("trailer") else ""
        if trailer and trailer == plate:
            raise Bad("Прицеп не может совпадать с машиной")
        veh = db.vehicle(plate)
        if veh and veh.get("blocked"):
            raise Bad("Машина в стоп-листе — обратитесь к весовщику", 403)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None, lambda: ctx.ctrl.fix_by_driver(dict(d), plate, direction, trailer=trailer))
        except DriverError as ex:
            raise Bad(str(ex), 409) from ex
        t = db.trip(res["trip"]["id"]) if res.get("trip") else {}
        containers.settle(db, density(), plate)
        gas = None
        if t.get("gas_in") is not None and not b.get("container"):          # с контейнером вес минус тара — не газ в цистерне
            kg = t["gas_out"] if t.get("gas_out") is not None else t["gas_in"]
            gas = {"kg": kg, "liters": round(kg / density())}
            # объём: у машины с цистерной и прицепом — обе цистерны вместе
            tank = sum((db.vehicle(p) or {}).get("tank_l") or 0 for p in (plate, trailer) if p)
            if tank and direction == "departure":
                pct, top = round(gas["liters"] / tank * 100, 1), max_pct()
                gas.update(pct=pct, max_pct=top, over_l=round(gas["liters"] - tank * top / 100) if pct > top else 0)
                if pct > top:
                    ctx.ctrl.event(f"ВНИМАНИЕ: {plate} уехала с цистерной на {fmt_num(pct)} %, можно не больше {fmt_num(top)} %")
        return JSONResponse({"ok": True, "weight": res["weight"], "ts": res["ts"], "plate": res["plate"],
                             "trailer": trailer, "direction": direction, "gas": gas,
                             "photo": photo_url(";".join(res.get("snapshots") or []), bearer(request))})

    @handler
    async def app_photo(request: Request):
        driver_of(request, request.query_params.get("t", ""))
        rel = request.path_params["path"]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}/[\w.\-]+\.jpg", rel):
            raise Bad("Не найдено", 404)
        f = snap_dir / rel
        if not f.is_file():
            raise Bad("Не найдено", 404)
        return FileResponse(f)

    def client_id_for(op: dict) -> int:
        if op.get("client_id") is not None:
            rows = db.q("SELECT id FROM clients WHERE id=?", (op["client_id"],))
            if not rows:
                raise Bad("Клиент не найден")
            return rows[0]["id"]
        name = text(op.get("client_name"), "Клиент", 120)
        for row in db.q("SELECT id, name FROM clients"):
            if row["name"].casefold() == name.casefold():
                return row["id"]
        return db.x("INSERT INTO clients(name, reviewed) VALUES(?, 0)", (name,))

    def refresh_invoice(uid: str):
        rows = db.q("SELECT u.invoice, u.deleted, c.legal FROM unloads u JOIN clients c ON c.id=u.client_id "
                    "WHERE u.id=?", (uid,))
        if not rows:
            return
        r = rows[0]
        need = bool(r["legal"]) and not r["deleted"]
        if r["invoice"] == "" and need:
            db.x("UPDATE unloads SET invoice='pending' WHERE id=?", (uid,))
        elif r["invoice"] == "pending" and not need:
            db.x("UPDATE unloads SET invoice='' WHERE id=?", (uid,))

    def apply_unload(d: dict, op: dict):
        uid = text(op.get("id"), "Код выгрузки", 64)
        have = db.q("SELECT driver_id FROM unloads WHERE id=?", (uid,))
        if have:
            if have[0]["driver_id"] != d["id"]:
                raise Bad("Код выгрузки уже занят")
            return
        plate = norm_plate(str(op.get("plate") or ""))[0]
        if len(plate) < 6:
            raise Bad("Не выбрана машина")
        trailer = norm_plate(str(op.get("trailer") or ""))[0] if op.get("trailer") else ""
        amount = liters_value(op.get("liters"))
        ts = local_ts(op.get("at"))
        comment = text(op.get("comment"), "Комментарий", 200, required=False)
        seal = text(op.get("seal"), "Номер пломбы", 40, required=False)
        seal_jpg = photo_bytes(op.get("seal_photo"))
        warranty = int(op["warranty"]) if isinstance(op.get("warranty"), bool) else None
        order = None
        if op.get("order_id") is not None:
            found = db.q("SELECT * FROM orders WHERE id=?", (op["order_id"],))
            if not found or found[0]["driver_id"] != d["id"]:
                raise Bad("Заказ не найден")
            order = found[0]
            if order["status"] == "cancelled":
                raise Bad("Заказ отменён логистом")
            if order["status"] == "done":
                raise Bad("Заказ уже выполнен")
        cid = order["client_id"] if order else client_id_for(op)
        client = db.q("SELECT * FROM clients WHERE id=?", (cid,))[0]
        pay = str(op.get("pay") or "")
        if pay and pay not in UNLOAD_PAY:
            raise Bad("Неизвестная форма оплаты")
        price = price_value(op.get("price"))
        if pay in ("cash", "card") and price is None:
            raise Bad("Укажите цену за литр: клиент заплатил на месте")
        paid = ""
        if isinstance(op.get("paid"), bool):
            paid = "yes" if op["paid"] else "no"
        if pay in ("cash", "card"):
            paid = "yes"
        elif pay == "unpaid":
            paid = "no"
        if client["private"] and not paid:
            raise Bad("Укажите, оплатил ли клиент")
        if client["legal"] or (client["reviewed"] and not client["private"]):
            paid = ""          # юрлицу выставляют счёт, на своих объектах оплаты нет
        db.x("INSERT INTO unloads(id,driver_id,driver,plate,trailer,client_id,liters,ts,comment,created,order_id,paid,"
             "seal,warranty,price,pay) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (uid, d["id"], d["name"], plate, trailer, cid, amount, ts, comment, now_iso(),
              order["id"] if order else None, paid, seal, warranty, price, pay))
        if order:
            db.x("UPDATE orders SET status='done', closed=?, unload_id=?, reason='' WHERE id=?", (ts, uid, order["id"]))
        refresh_invoice(uid)
        stv.on_unload(uid, plate, trailer, ts)           # сколько СУГ осталось в цистерне после выгрузки
        if seal_jpg:
            rel = f"seals/{ts[:7]}/{re.sub(r'[^0-9A-Za-z_-]', '', uid)[:64]}.jpg"
            f = Path(ctx.cfg["data_dir"]) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(seal_jpg)
            db.x("UPDATE unloads SET seal_photo=? WHERE id=?", (rel, uid))

    def photo_bytes(value, what: str = "пломбы") -> bytes | None:
        """Фото с телефона (data:image/jpeg;base64,…): только JPEG, не больше 3 МБ."""
        if not value:
            return None
        if not isinstance(value, str) or not value.startswith("data:image/jpeg;base64,") or len(value) > 4_200_000:
            raise Bad(f"Фото {what}: нужен снимок JPEG не больше 3 МБ")
        import base64
        try:
            raw = base64.b64decode(value.split(",", 1)[1], validate=True)
        except ValueError as exc:
            raise Bad(f"Фото {what} повреждено") from exc
        if raw[:3] != b"\xff\xd8\xff":
            raise Bad(f"Фото {what}: нужен снимок JPEG")
        return raw

    UNLOAD_PAY = {"cash": "Наличные", "card": "Карта / перевод", "invoice": "По счёту (безнал)", "unpaid": "Не оплатил"}

    def price_value(v) -> float | None:
        if v in (None, ""):
            return None
        try:
            price = round(float(str(v).replace(",", ".")), 2)
        except ValueError as exc:
            raise Bad("Цена за литр: укажите число") from exc
        if not 0 < price <= 1000:
            raise Bad("Цена за литр: от 0 до 1000 ₽")
        return price

    def apply_order_status(d: dict, op: dict):
        """Водитель: «Еду к клиенту» (go) или «На месте» (here) — логист видит сразу."""
        found = db.q("SELECT * FROM orders WHERE id=?", (op.get("order_id"),))
        if not found or found[0]["driver_id"] != d["id"]:
            raise Bad("Заказ не найден")
        stage = op.get("stage")
        if stage not in ("go", "here"):
            raise Bad("Неизвестное состояние заказа")
        if found[0]["status"] != "new":
            return
        db.x(f"UPDATE orders SET {stage}_at=? WHERE id=?", (local_ts(op.get("at")), found[0]["id"]))

    def apply_refuel(d: dict, op: dict):
        """Водитель долил газ (СУГ) в цистерну на точке заправки в пути."""
        rid = text(op.get("id"), "Код заправки", 64)
        have = db.q("SELECT driver_id FROM refuels WHERE id=?", (rid,))
        if have:
            if have[0]["driver_id"] != d["id"]:
                raise Bad("Код заправки уже занят")
            return
        plate = norm_plate(str(op.get("plate") or ""))[0]
        if len(plate) < 6:
            raise Bad("Не выбрана машина")
        # точка заправки — по желанию; главное — литры и фото накладной
        st_ = db.q("SELECT * FROM fuel_stations WHERE id=?", (op.get("station_id"),)) if op.get("station_id") else []
        if op.get("station_id") and not st_:
            raise Bad("Точка заправки не найдена")
        # с версии 2.5 водитель вводит тонны; литры считаем по плотности газа
        tonnes = None
        if op.get("tonnes") is not None:
            try:
                tonnes = float(str(op["tonnes"]).replace(",", ".").replace(" ", ""))
            except ValueError as exc:
                raise Bad("Тонны: укажите число") from exc
            if not 0 < tonnes <= 100:
                raise Bad("Тонны: от 0 до 100")
            amount = round(tonnes * 1000 / density(), 1)
        else:
            amount = liters_value(op.get("liters"))
        doc_jpg = photo_bytes(op.get("doc_photo"), "накладной")
        ts = local_ts(op.get("at"))
        db.x("INSERT INTO refuels(id,driver_id,driver,plate,station_id,station,liters,ts,comment,created,tonnes) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             (rid, d["id"], d["name"], plate, st_[0]["id"] if st_ else None, st_[0]["name"] if st_ else "", amount, ts,
              text(op.get("comment"), "Комментарий", 200, False), now_iso(), tonnes))
        if doc_jpg:
            rel = f"waybills/{ts[:7]}/{re.sub(r'[^0-9A-Za-z_-]', '', rid)[:64]}.jpg"
            f = Path(ctx.cfg["data_dir"]) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(doc_jpg)
            db.x("UPDATE refuels SET doc_photo=? WHERE id=?", (rel, rid))

    def apply_base_return(d: dict, op: dict):
        """Водитель слил газ из цистерны обратно на базу: это не продажа, остаток базы увеличивается."""
        apply_base_load(d, op, "return")

    def apply_base_load(d: dict, op: dict, kind: str = "loading"):
        """Водитель залил газ в цистерну на базе без весов АвтоВес: остаток базы уменьшается, газ числится за машиной."""
        oid = text(op.get("id"), "Код загрузки", 64)
        have = db.q("SELECT driver_id FROM base_moves WHERE op_id=?", (oid,))
        if have:
            if have[0]["driver_id"] != d["id"]:
                raise Bad("Код загрузки уже занят")
            return
        plate = norm_plate(str(op.get("plate") or ""))[0]
        if len(plate) < 6:
            raise Bad("Не выбрана машина")
        trailer = norm_plate(str(op.get("trailer") or ""))[0] if op.get("trailer") else ""
        base = db.q("SELECT * FROM bases WHERE id=? AND active=1", (op.get("base_id"),))
        if not base:
            raise Bad("Выберите базу")
        if base[0]["scale"] and kind == "loading":       # слив записываем и там: весы вычтут его из загрузки сами
            raise Bad(f"На базе {base[0]['name']} весы АвтоВес: взвесьтесь при въезде и выезде — загрузка запишется сама")
        # с версии 2.5 — тонны; kg принимаем от первых сборок
        try:
            kg = float(str(op.get("tonnes")).replace(",", ".").replace(" ", "")) * 1000 if op.get("tonnes") is not None \
                else float(str(op.get("kg")).replace(",", ".").replace(" ", ""))
        except ValueError as exc:
            raise Bad("Тонны: укажите число") from exc
        if not 0 < kg <= 60000:
            raise Bad(("Загрузка" if kind == "loading" else "Слив на базу") + ": от 0 до 60 т")
        ts = local_ts(op.get("at"))
        note = text(op.get("comment"), "Комментарий", 200, False)
        db.x("INSERT INTO base_moves(base_id,kind,liters,ts,plate,doc,comment,created,created_by,amount,unit,driver_id,op_id,kg) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (base[0]["id"], kind, round(kg / density(), 1), ts, plate, "",
              "; ".join(x for x in ((f"прицеп {trailer}" if trailer else ""), note) if x), now_iso(),
              "водитель " + d["name"], round(kg / 1000, 3), "t", d["id"], oid, round(kg, 1)))
        if kind == "return":
            ctx.ctrl.event(f"Водитель {d['name']}: слил на базу {base[0]['name']} {fmt_num(round(kg / 1000, 3))} т, {plate}")

    # ---- танк-контейнеры: кто привёз, кто увёз
    def container_for(b: dict, by: str) -> dict:
        """Контейнер из списка или новый: водитель может вписать номер, которого ещё нет."""
        if b.get("container_id"):
            rows = db.q("SELECT * FROM containers WHERE id=?", (b["container_id"],))
            if not rows:
                raise Bad("Контейнер не найден")
            return rows[0]
        number = containers.norm(b.get("number"))
        if not 4 <= len(number) <= 15 or not re.search(r"\d", number):
            raise Bad("Номер контейнера: от 4 до 15 букв и цифр, например TCNU1234567")
        db.x("INSERT INTO containers(number, created, created_by) VALUES(?,?,?) ON CONFLICT(number) DO UPDATE SET active=1",
             (number, now_iso(), by))
        return db.q("SELECT * FROM containers WHERE number=?", (number,))[0]

    def tonnes_kg(value) -> float | None:
        if value in (None, ""):
            return None
        t = num_or_none(value, "Газ в контейнере, тонн", 40)
        return None if t is None else round(t * 1000, 1)

    def container_move(b: dict, by: str, by_driver: dict | None = None, op_id: str | None = None) -> int:
        kind = b.get("kind")
        if kind not in containers.KINDS:
            raise Bad("Выберите: привёз или увёз")
        base = db.q("SELECT * FROM bases WHERE id=? AND active=1", (b.get("base_id"),))
        if not base:
            raise Bad("Выберите базу")
        who = db.q("SELECT * FROM drivers WHERE id=? AND active=1", (b.get("driver_id"),))
        if not who:
            raise Bad("Выберите, кто привёз" if kind == "in" else "Выберите, кто увёз")
        who = who[0]
        ts, kg = local_ts(b.get("ts") or b.get("at")), tonnes_kg(b.get("tonnes"))
        if ts[:16] == now_iso()[:16] and ts[17:] == "00":        # в кабинете время до минуты: «сейчас» — это после уже записанного
            ts = now_iso()
        plate = norm_plate(str(b.get("plate") or ""))[0] or combo_of(who)[0]
        note = text(b.get("comment"), "Комментарий", 200, False)
        c = container_for(b, by)
        same = containers.twin(db, c["id"], kind, base[0]["id"], ts)
        if same:
            raise Bad(f"Уже записано: {c['number']} {containers.KINDS[kind]} {same['driver']}, {parts.ru(same['ts'])} {same['ts'][11:16]}, база {same['base']}")
        mid = db.x("INSERT INTO container_moves(op_id,container_id,kind,base_id,driver_id,driver,by_driver_id,by_name,plate,ts,kg,src,comment,created) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (op_id, c["id"], kind, base[0]["id"], who["id"], who["name"], by_driver and by_driver["id"], by, plate, ts, kg,
                    "" if kg is None else "hand", note, now_iso()))
        containers.touched(db, plate, ts)
        containers.sync_base(db, mid, density())
        containers.settle(db, density(), mid=mid)
        what = f"контейнер {c['number']} {containers.KINDS[kind]} {who['name']}, база {base[0]['name']}"
        ctx.ctrl.event(f"{by}: {what}")
        if by_driver and by_driver["id"] != who["id"] or not by_driver:
            push(who["id"], "Контейнер записан на вас", f"{by}: вы {'привезли' if kind == 'in' else 'увезли'} {c['number']}, база {base[0]['name']}. "
                 "Если это не так, позвоните логисту.")
        return mid

    def container_drop(m: dict):
        db.x("UPDATE container_moves SET deleted=? WHERE id=?", (now_iso(), m["id"]))
        containers.sync_base(db, m["id"], density())
        containers.touched(db, m["plate"], m["ts"])

    def apply_container(d: dict, op: dict):
        oid = text(op.get("id"), "Код записи", 64)
        have = db.q("SELECT by_driver_id FROM container_moves WHERE op_id=?", (oid,))
        if have:
            if have[0]["by_driver_id"] != d["id"]:
                raise Bad("Код записи уже занят")
            return
        container_move(op, "водитель " + d["name"], d, oid)

    def apply_container_delete(d: dict, op: dict):
        rows = db.q("SELECT * FROM container_moves WHERE op_id=? AND by_driver_id=?", (text(op.get("id"), "Код записи", 64), d["id"]))
        if not rows or rows[0]["deleted"]:
            return
        if rows[0]["created"][:10] != now_iso()[:10]:
            raise Bad("Запись о контейнере можно удалить только в тот же день, дальше через логиста")
        container_drop(rows[0])

    def apply_fuel(d: dict, op: dict):
        """Водитель заправил машину топливом (дизель): литры, сумма, фото чека. Пробег — по трекеру."""
        fid = text(op.get("id"), "Код заправки", 64)
        have = db.q("SELECT driver_id FROM fuel_fills WHERE id=?", (fid,))
        if have:
            if have[0]["driver_id"] != d["id"]:
                raise Bad("Код заправки уже занят")
            return
        plate = norm_plate(str(op.get("plate") or ""))[0]
        if len(plate) < 6:
            raise Bad("Не выбрана машина")
        try:
            liters = float(str(op.get("liters")).replace(",", ".").replace(" ", ""))
        except ValueError as exc:
            raise Bad("Литры: укажите число") from exc
        if not 0 < liters <= 2000:
            raise Bad("Топливо: от 0 до 2000 литров")
        rub = None
        if op.get("sum") not in (None, ""):
            try:
                rub = round(float(str(op["sum"]).replace(",", ".").replace(" ", "")), 2)
            except ValueError as exc:
                raise Bad("Сумма по чеку: укажите число") from exc
            if not 0 < rub <= 1_000_000:
                raise Bad("Сумма по чеку: от 0 до 1 000 000 ₽")
        jpg = photo_bytes(op.get("photo"), "чека")
        if not jpg:
            raise Bad("Сфотографируйте чек")
        ts = local_ts(op.get("at"))
        km = garage.km_of(db, plate)["km"]
        rel = f"fuel/{ts[:7]}/{re.sub(r'[^0-9A-Za-z_-]', '', fid)[:64]}.jpg"
        f = Path(ctx.cfg["data_dir"]) / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(jpg)
        db.x("INSERT INTO fuel_fills(id,driver_id,driver,plate,liters,sum_rub,ts,km,photo,comment,created) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
             (fid, d["id"], d["name"], plate, round(liters, 2), rub, ts, km, rel,
              text(op.get("comment"), "Комментарий", 200, False), now_iso()))

    def apply_issue(d: dict, op: dict):
        """Водитель пишет механику, что не так с машиной; фото — по желанию. Механику приходит уведомление."""
        iid = text(op.get("id"), "Код заявки", 64)
        have = db.q("SELECT driver_id FROM issues WHERE id=?", (iid,))
        if have:
            if have[0]["driver_id"] != d["id"]:
                raise Bad("Код заявки уже занят")
            return
        plate = norm_plate(str(op.get("plate") or ""))[0]
        if len(plate) < 6:
            raise Bad("Не выбрана машина")
        what = text(op.get("text"), "Что случилось", 500)
        rel = ""
        jpg = photo_bytes(op.get("photo"), "поломки")
        if jpg:
            rel = f"issues/{now_iso()[:7]}/{re.sub(r'[^0-9A-Za-z_-]', '', iid)[:64]}.jpg"
            f = Path(ctx.cfg["data_dir"]) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(jpg)
        db.x("INSERT INTO issues(id,driver_id,driver,plate,text,photo,created) VALUES(?,?,?,?,?,?,?)",
             (iid, d["id"], d["name"], plate, what, rel, local_ts(op.get("at"))))
        push_staff("mechanic", f"Водитель: {plate}", f"{d['name']}: {what}")

    def apply_day_close(d: dict, op: dict):
        """Водитель закрыл день: он снимается с машины и прицепа, машина свободна для другого водителя."""
        at = local_ts(op.get("at"))
        cur = db.q("SELECT as_plate, as_at FROM drivers WHERE id=?", (d["id"],))[0]
        # запись дошла поздно (не было связи), а логист уже назначил машину заново — новое назначение не трогаем
        if cur["as_at"] and str(cur["as_at"])[:19] > at:
            return
        db.x("UPDATE drivers SET as_plate='', as_trailer='', as_at=?, as_by='день закрыт' WHERE id=?", (at, d["id"]))
        end_assignment(db, d["id"], at, d["name"], "водитель закрыл день")
        ctx.ctrl.event(f"Водитель {d['name']} закрыл день" + (f", машина {cur['as_plate']} свободна" if cur["as_plate"] else ""))

    def apply_order_fail(d: dict, op: dict):
        found = db.q("SELECT * FROM orders WHERE id=?", (op.get("order_id"),))
        if not found or found[0]["driver_id"] != d["id"]:
            raise Bad("Заказ не найден")
        if found[0]["status"] != "new":
            return
        db.x("UPDATE orders SET status='failed', reason=?, closed=? WHERE id=?",
             (text(op.get("reason"), "Причина", 200), local_ts(op.get("at")), found[0]["id"]))

    def apply_order_pass(d: dict, op: dict):
        """Водитель передаёт свой заказ другому водителю с комментарием: заказ уходит тому в приложение,
        логист видит это в «Уведомлениях», в заявках amoCRM водитель меняется сам."""
        pid = text(op.get("id"), "Код передачи", 64)
        if db.q("SELECT 1 FROM order_passes WHERE op_id=?", (pid,)):
            return
        found = db.q("SELECT o.*, c.name AS client FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.id=?",
                     (op.get("order_id"),))
        if not found or found[0]["driver_id"] != d["id"]:
            raise Bad("Заказ уже не ваш: его забрал логист или другой водитель")
        o = found[0]
        if o["status"] != "new":
            raise Bad("Заказ уже закрыт")
        to = db.q("SELECT id, name FROM drivers WHERE id=? AND active=1 AND login<>''", (op.get("to_driver_id"),))
        if not to or to[0]["id"] == d["id"]:
            raise Bad("Выберите водителя, которому передать заказ")
        to = to[0]
        note = text(op.get("comment"), "Комментарий", 300, False)
        pos = db.q("SELECT COALESCE(MAX(pos),0)+1 AS p FROM orders WHERE driver_id=? AND day=?", (to["id"], o["day"]))[0]["p"]
        db.x("UPDATE orders SET driver_id=?, pos=?, go_at=NULL, here_at=NULL, pass_from=?, pass_note=? WHERE id=?",
             (to["id"], pos, d["name"], note, o["id"]))
        db.x("INSERT INTO order_passes(op_id,order_id,from_id,from_name,to_id,to_name,comment,at) VALUES(?,?,?,?,?,?,?,?)",
             (pid, o["id"], d["id"], d["name"], to["id"], to["name"], note, local_ts(op.get("at"))))
        push(to["id"], f"Заказ от {d['name']}", f"{o['client']}: {o['liters']:g} л" + (f". {note}" if note else ""))
        ctx.ctrl.event(f"{d['name']} передал заказ «{o['client']}» водителю {to['name']}" + (f": {note}" if note else ""))

    def unload_name(r: dict) -> str:
        c = db.q("SELECT name FROM clients WHERE id=?", (r["client_id"],))
        return f"{r['ts'][8:10]}.{r['ts'][5:7]} {r['ts'][11:16]}, {r['driver']}, {c[0]['name'] if c else ''}"

    def apply_delete(d: dict, op: dict):
        rows = db.q("SELECT * FROM unloads WHERE id=?", (str(op.get("unload_id")),))
        if not rows or rows[0]["deleted"]:
            return
        r = rows[0]
        if r["driver_id"] != d["id"]:
            raise Bad("Это выгрузка другого водителя")
        if r["created"] < (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds"):
            raise Bad("Выгрузка старше суток: удалить может только логист")
        if r["invoice"] == "done":
            raise Bad("По выгрузке уже выставлен счёт: обратитесь к логисту")
        db.x("UPDATE unloads SET deleted=? WHERE id=?", (now_iso(), r["id"]))
        care.audit(db, "водитель " + d["name"], "Выгрузка", unload_name(r), f"{care.num(r['liters'])} л", "удалена")
        if r.get("order_id"):
            db.x("UPDATE orders SET status='new', closed=NULL, unload_id=NULL WHERE id=? AND status='done'",
                 (r["order_id"],))
        refresh_invoice(r["id"])

    @handler
    async def app_update(request: Request):
        """Последняя версия приложения: телефон сравнивает со своей сборкой и предлагает «Обновить»."""
        info = upd.latest()
        if not upd.apk():
            return JSONResponse({"build": 0})
        return JSONResponse({"build": info["build"], "version": info["version"], "size": info["size"],
                             "url": "/api/app/update.apk"}, headers={"Cache-Control": "no-store"})

    @handler
    async def app_update_apk(request: Request):
        f = upd.apk()
        if not f:
            raise Bad("Обновления нет", 404)
        return FileResponse(f, media_type="application/vnd.android.package-archive", filename="AvtoVes.apk")

    @handler
    async def app_push_token(request: Request):
        d = driver_of(request)
        tok = text((await body(request)).get("token"), "Токен", 4096)
        db.x("INSERT INTO push_tokens(token, driver_id, updated) VALUES(?,?,?) "
             "ON CONFLICT(token) DO UPDATE SET driver_id=excluded.driver_id, updated=excluded.updated",
             (tok, d["id"], now_iso()))
        return JSONResponse({"ok": True})

    @handler
    async def staff_push_token(request: Request):
        u = staff(request)
        if u["role"] not in ("storekeeper", "mechanic"):
            raise Bad("Уведомления на телефон — для кладовщика и механика", 403)
        tok = text((await body(request)).get("token"), "Токен", 4096)
        db.x("INSERT INTO staff_push(token, logist_id, updated) VALUES(?,?,?) "
             "ON CONFLICT(token) DO UPDATE SET logist_id=excluded.logist_id, updated=excluded.updated",
             (tok, u["id"], now_iso()))
        return JSONResponse({"ok": True})

    @handler
    async def app_sync(request: Request):
        d = driver_of(request)
        ops = (await body(request)).get("ops")
        if not isinstance(ops, list) or len(ops) > 500:
            raise Bad("Некорректный список записей")
        results = []
        for op in ops:
            key = op.get("op_id") if isinstance(op, dict) else None
            try:
                kinds = {"unload": apply_unload, "delete": apply_delete, "order_fail": apply_order_fail,
                         "refuel": apply_refuel, "order_status": apply_order_status, "fuel": apply_fuel,
                         "base_load": apply_base_load, "base_return": apply_base_return, "issue": apply_issue, "order_pass": apply_order_pass,
                         "day_close": apply_day_close, "container": apply_container, "container_delete": apply_container_delete}
                if not isinstance(op, dict) or op.get("type") not in kinds:
                    raise Bad("Неизвестный тип записи")
                kinds[op["type"]](d, op)
                results.append({"op_id": key, "ok": True})
            except Bad as ex:
                results.append({"op_id": key, "ok": False, "error": ex.message})
        return JSONResponse({"results": results})

    # ------------------------------------------------------------ кабинет логиста
    async def logist_page(_):
        return FileResponse(STATIC / "logist.html", headers={"Cache-Control": "no-cache"})

    # ---- приложение водителя в Google Play: сведения о компании и политика конфиденциальности
    def app_info() -> dict:
        db.x("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        rows = db.q("SELECT value FROM kv WHERE key='app_info'")
        out = {"company": "", "contact": ""}
        if rows:
            out.update(json.loads(rows[0]["value"]))
        return out

    async def privacy_page(_):
        """Политика конфиденциальности для страницы приложения в Google Play (ссылка /privacy)."""
        from html import escape
        info = app_info()
        company = escape(info["company"] or "Компания — владелец сервера АвтоВес")
        contact = escape(info["contact"] or "через своего логиста или руководителя")
        html = PRIVACY.replace("{company}", company).replace("{contact}", contact)
        return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    @handler
    async def appinfo_api(request: Request):
        admin_of(request)
        if request.method == "POST":
            b = await body(request)
            new = {"company": text(b.get("company"), "Название компании", 200, False),
                   "contact": text(b.get("contact"), "Контакт", 200, False)}
            app_info()
            db.x("INSERT INTO kv(key, value) VALUES('app_info', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (json.dumps(new, ensure_ascii=False),))
        if request.method == "GET":
            app_info()
        drivers = db.q("SELECT COUNT(*) AS n FROM drivers WHERE active=1 AND COALESCE(login,'')<>''")[0]["n"]
        return JSONResponse({**app_info(), "push": pusher.ready(), "drivers": drivers,
                             "project": pusher.project_id() if hasattr(pusher, "project_id") else "",
                             "push_list": db.q("SELECT d.id, d.name, COUNT(p.token) AS phones FROM drivers d "
                                               "LEFT JOIN push_tokens p ON p.driver_id=d.id WHERE d.active=1 AND "
                                               "COALESCE(d.login,'')<>'' GROUP BY d.id ORDER BY d.name"),
                             "push_drivers": db.q("SELECT COUNT(DISTINCT driver_id) AS n FROM push_tokens")[0]["n"],
                             "host": request.headers.get("host", "")})

    @handler
    async def firebase_key(request: Request):
        """Ключ сервисного аккаунта Firebase для уведомлений водителям: загружается из кабинета администратора."""
        admin_of(request)
        f = Path(ctx.cfg["data_dir"]) / "firebase.json"
        if request.method == "DELETE":
            f.unlink(missing_ok=True)
            if hasattr(pusher, "creds"):
                pusher.creds = None
            return JSONResponse({"ok": True})
        b = await body(request)
        need = ("type", "project_id", "private_key", "client_email")
        if b.get("type") != "service_account" or not all(isinstance(b.get(k), str) and b[k] for k in need) \
                or "PRIVATE KEY" not in b["private_key"]:
            raise Bad("Это не ключ сервисного аккаунта Firebase. Нужен файл из «Настройки проекта → "
                      "Сервисные аккаунты → Создать закрытый ключ», а не google-services.json")
        old = f.read_bytes() if f.is_file() else None
        f.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
        try:
            f.chmod(0o600)
        except OSError:
            pass
        if hasattr(pusher, "check"):
            try:
                await asyncio.get_running_loop().run_in_executor(None, pusher.check)
            except Exception as ex:  # noqa: BLE001 — нет пакета, нет связи или ключ отозван
                if old is None:
                    f.unlink(missing_ok=True)
                else:
                    f.write_bytes(old)
                pusher.creds = None
                raise Bad(f"Google не принял ключ: {str(ex)[:200]}") from ex
        return JSONResponse({"ok": True, "project": b["project_id"]})

    @handler
    async def test_push(request: Request):
        """Проверка: уведомление на телефоны выбранного водителя прямо сейчас."""
        admin_of(request)
        b = await body(request)
        rows = db.q("SELECT id, name FROM drivers WHERE id=?", (b.get("driver_id"),))
        if not rows:
            raise Bad("Выберите водителя")
        if not pusher.ready():
            raise Bad("Сначала загрузите ключ Firebase")
        toks = [r["token"] for r in db.q("SELECT token FROM push_tokens WHERE driver_id=?", (rows[0]["id"],))]
        if not toks:
            raise Bad(f"{rows[0]['name']} ещё не включил уведомления: пусть войдёт в новую версию приложения "
                      "из Google Play и разрешит уведомления")
        dead = await asyncio.get_running_loop().run_in_executor(
            None, pusher.send, toks, "Проверка уведомлений", "АвтоВес: уведомления о заказах работают")
        for t in dead:
            db.x("DELETE FROM push_tokens WHERE token=?", (t,))
        return JSONResponse({"ok": True, "phones": len(toks) - len(dead), "dead": len(dead)})

    @handler
    async def logist_status(_):
        # Где взять пароль администратора — подсказка только в локальной сети весовой
        hint = str(admin_file) if not public and admin_file.is_file() else ""
        return JSONResponse({"setup": False, "empty": False, "admin_file": hint, "version": __version__})

    def new_password(value) -> str:
        if not isinstance(value, str) or len(value) < 8:
            raise Bad("Пароль: не короче 8 символов")
        return st.hash_password(value)

    @handler
    async def logist_setup(request: Request):
        raise Bad("Администратор создаётся автоматически; пользователей добавляет он", 403)

    @handler
    async def logist_login(request: Request):
        row, token = await login_common(request, "l", "logists", LOGIST_DAYS)
        return JSONResponse({"token": token})

    @handler
    async def logist_me(request: Request):
        u = staff(request)
        return JSONResponse({"login": u["login"], "name": u["name"], "admin": u["role"] == "admin", "role": u["role"],
                             "notices": notice_count(own(u)) if u["role"] in ("logist", "manager") else 0,
                             "bases": sorted(own_bases(u) or []), "density": density(),
                             "all_bases": db.q("SELECT id, name FROM bases WHERE active=1 ORDER BY id") if u["role"] == "admin" else [], "tolerance": lcfg(), "push": pusher.ready(),
                             "map": map_settings() if u["role"] == "logist" else None})

    def map_settings() -> dict:
        s_ = routing.settings()
        if s_["map_provider"] == "stavtrack" and s_.get("map_url"):
            return {"provider": "stavtrack", "url": s_["map_url"]}
        yandex = s_["map_provider"] == "yandex" and bool(s_["map_key"])
        # Ключ JavaScript API Яндекс Карт по своей природе виден в браузере; его ограничивают по адресу сайта
        return {"provider": "yandex" if yandex else "osm", "key": s_["map_key"] if yandex else ""}

    @handler
    async def dashboard(request: Request):
        """Сводка: продажи (литры) по дням выбранного месяца и по месяцам за год, сравнение с прошлым месяцем,
        клиенты, водители, менеджеры, типы клиентов. Менеджер видит только своих клиентов."""
        u = worker(request)
        owner = own(u)
        mine, margs = ("", ()) if owner is None else (" AND c.manager_id=?", (owner,))
        now = datetime.now()
        month = request.query_params.get("month") or now.strftime("%Y-%m")
        if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
            raise Bad("Некорректный месяц")
        y, m = int(month[:4]), int(month[5:])

        def shift(y_, m_, k):
            i = y_ * 12 + m_ - 1 + k
            return i // 12, i % 12 + 1

        def ym(y_, m_):
            return f"{y_:04d}-{m_:02d}"
        ny, nm = shift(y, m, 1)
        py, pm = shift(y, m, -1)
        days_in = (datetime(ny, nm, 1) - datetime(y, m, 1)).days
        current = month == now.strftime("%Y-%m")
        upto = now.day if current else days_in          # для сравнения берём столько же дней прошлого месяца
        base = "FROM unloads u JOIN clients c ON c.id=u.client_id WHERE u.deleted IS NULL"

        def total(start, end):
            r = db.q(f"SELECT COALESCE(SUM(u.liters),0) AS l, COUNT(*) AS n, COUNT(DISTINCT u.client_id) AS k "
                     f"{base} AND u.ts>=? AND u.ts<?" + mine, (start, end, *margs))[0]
            return {"liters": round(r["l"], 2), "count": r["n"], "clients": r["k"]}
        start, end = ym(y, m) + "-01", ym(ny, nm) + "-01"
        per_day = {r["d"]: r for r in db.q(
            f"SELECT substr(u.ts,1,10) AS d, SUM(u.liters) AS l, COUNT(*) AS n {base} AND u.ts>=? AND u.ts<?{mine} GROUP BY d",
            (start, end, *margs))}
        days = []
        for d in range(1, days_in + 1):
            key = f"{month}-{d:02d}"
            r = per_day.get(key)
            days.append({"day": key, "liters": round(r["l"], 2) if r else 0, "count": r["n"] if r else 0,
                         "future": current and d > now.day})
        prev_end = ym(py, pm) + f"-{min(upto, (datetime(y, m, 1) - datetime(py, pm, 1)).days):02d}T23:59:59"
        # 12 месяцев, заканчивая выбранным
        my, mm = shift(y, m, -11)
        per_month = {r["mo"]: r for r in db.q(
            f"SELECT substr(u.ts,1,7) AS mo, SUM(u.liters) AS l, COUNT(*) AS n {base} AND u.ts>=? AND u.ts<?{mine} GROUP BY mo",
            (ym(my, mm) + "-01", end, *margs))}
        months = []
        for k in range(12):
            yy, mo = shift(my, mm, k)
            r = per_month.get(ym(yy, mo))
            months.append({"month": ym(yy, mo), "liters": round(r["l"], 2) if r else 0, "count": r["n"] if r else 0})

        def top(col, limit=8, none="Не указан"):
            return [{"name": r["label"] or none, "liters": round(r["l"], 2), "count": r["n"]} for r in db.q(
                f"SELECT {col} AS label, SUM(u.liters) AS l, COUNT(*) AS n {base} AND u.ts>=? AND u.ts<?{mine} "
                f"GROUP BY {col} ORDER BY l DESC LIMIT {limit}", (start, end, *margs))]
        kinds = {r["k"]: r for r in db.q(
            f"SELECT CASE WHEN c.private=1 THEN 'private' WHEN c.legal=1 THEN 'legal' ELSE 'own' END AS k, "
            f"SUM(u.liters) AS l, COUNT(*) AS n {base} AND u.ts>=? AND u.ts<?{mine} GROUP BY k", (start, end, *margs))}
        split = [{"name": name, "liters": round(kinds[k]["l"], 2) if k in kinds else 0, "count": kinds[k]["n"] if k in kinds else 0}
                 for k, name in (("legal", "Юрлица"), ("private", "Частные лица"), ("own", "Свои точки"))]
        today = now.strftime("%Y-%m-%d")
        tday = total(today, (now + timedelta(days=1)).strftime("%Y-%m-%d"))
        out = {"month": month, "current": current, "days_in": days_in, "upto": upto,
               "days": days, "months": months, "total": total(start, end),
               "prev": {**total(ym(py, pm) + "-01", prev_end), "month": ym(py, pm)},
               "today": {**tday, "day": today}, "split": split,
               "clients": top("c.name"), "drivers": top("u.driver"), "managers": None,
               "pay": None, "invoices": db.q(f"SELECT COUNT(*) AS n {base} AND u.invoice='pending'" + mine, margs)[0]["n"],
               "unpaid": db.q(f"SELECT COUNT(*) AS n {base} AND u.paid='no'" + mine, margs)[0]["n"],
               "orders": None, "on_road": None, "driver_stats": None}
        # оплата частных лиц за месяц: сколько выгрузок оплачено и нет
        pay = {r["p"]: r["n"] for r in db.q(
            f"SELECT COALESCE(u.paid,'') AS p, COUNT(*) AS n {base} AND c.private=1 AND u.ts>=? AND u.ts<?{mine} GROUP BY p",
            (start, end, *margs))}
        out["pay"] = {"yes": pay.get("yes", 0), "no": pay.get("no", 0)}
        # клиенты: всего, новые (первая выгрузка в этом месяце), активные (брали газ в месяце), неактивные (больше 30 дней без газа)
        firsts = db.q(f"SELECT u.client_id, MIN(u.ts) AS f, MAX(u.ts) AS l {base}{mine} GROUP BY u.client_id", margs)
        prev_start = ym(py, pm) + "-01"
        quiet = (now - timedelta(days=30)).isoformat(timespec="seconds")
        out["client_stats"] = {
            "total": db.q("SELECT COUNT(*) AS n FROM clients c WHERE c.active=1" + mine, margs)[0]["n"],
            "new": sum(1 for r in firsts if start <= r["f"] < end),
            "new_prev": sum(1 for r in firsts if prev_start <= r["f"] < start),
            "active": out["total"]["clients"],
            "inactive": sum(1 for r in firsts if r["l"] < quiet)}
        if owner is None:
            worked = {r["d"] for r in db.q(f"SELECT DISTINCT u.driver AS d {base} AND u.ts>=? AND u.ts<? AND u.driver<>''",
                                           (start, end))}
            names = {r["name"] for r in db.q("SELECT name FROM drivers WHERE active=1")}
            out["driver_stats"] = {"total": len(names | worked), "worked": len(worked), "idle": len(names - worked)}
            out["managers"] = top("(SELECT name FROM logists WHERE id=c.manager_id)", none="Без менеджера")
            st_ = {r["status"]: r["n"] for r in db.q(
                "SELECT status, COUNT(*) AS n FROM orders WHERE day=? GROUP BY status", (today,))}
            out["orders"] = {"new": st_.get("new", 0), "done": st_.get("done", 0), "failed": st_.get("failed", 0)}
            c = lcfg()
            since = (now - timedelta(days=3)).isoformat(timespec="seconds")
            out["on_road"] = sum(1 for g in legs(db, density(), c["tolerance_pct"], c["tolerance_l"], since)
                                 if g["status"] == "open")
        return JSONResponse(out)

    def period(request: Request) -> tuple[str, str]:
        q = request.query_params
        today = datetime.now().strftime("%Y-%m-%d")
        start, end = q.get("from") or today, q.get("to") or today
        for v in (start, end):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                raise Bad("Некорректная дата")
        if start > end:
            raise Bad("Начало периода позже конца")
        return start, end

    def report(request: Request, owner: int | None = None) -> dict:
        start, end = period(request)
        sql = ("SELECT u.*, c.name AS client, ul.pct AS lpg_pct, ul.note AS lpg_note FROM unloads u "
               "JOIN clients c ON c.id=u.client_id LEFT JOIN unload_lpg ul ON ul.unload_id=u.id "
               "WHERE u.deleted IS NULL AND u.ts>=? AND u.ts<=?")
        args: list = [start, end + "T23:59:59"]
        if owner is not None:
            sql += " AND c.manager_id=?"; args.append(owner)
        q = request.query_params
        for name, col in (("driver_id", "u.driver_id"), ("client_id", "u.client_id")):
            if q.get(name):
                if not q[name].isdigit():
                    raise Bad("Некорректный фильтр")
                sql += f" AND {col}=?"; args.append(int(q[name]))
        if q.get("plate"):
            sql += " AND (u.plate=? OR u.trailer=?)"; args += [q["plate"]] * 2
        rows = db.q(sql + " ORDER BY u.ts DESC", args)

        def group(key):
            totals: dict[str, list] = {}
            for r in rows:
                e = totals.setdefault(r[key] or "Не указан", [0.0, 0])
                e[0] += r["liters"]; e[1] += 1
            return [{"name": k, "liters": round(v[0], 2), "count": v[1]}
                    for k, v in sorted(totals.items(), key=lambda kv: -kv[1][0])]

        return {"from": start, "to": end, "total": round(sum(r["liters"] for r in rows), 2), "count": len(rows),
                "money": round(sum((r.get("price") or 0) * r["liters"] for r in rows), 2),
                "by_client": group("client"), "by_driver": group("driver"), "by_plate": group("plate"),
                "by_trailer": group("trailer"), "unloads": [unload_json(r) for r in rows]}

    @handler
    async def logist_report(request: Request):
        return JSONResponse(report(request, own(worker(request))))

    @handler
    async def logist_refs(request: Request):
        u = staff(request)
        vs = db.vehicles()
        managers = db.q("SELECT id, name, login FROM logists WHERE role='manager' AND active=1 ORDER BY name")
        if u["role"] in ("stock", "storekeeper", "mechanic"):   # клиенты и водители им не нужны
            return JSONResponse({"drivers": [], "clients": [], "managers": [],
                                 "vehicles": [{"plate": v["plate"], "kind": v.get("kind") or ""} for v in vs]})
        if u["role"] == "manager":
            return JSONResponse({
                "drivers": db.q("SELECT id, name FROM drivers ORDER BY name"),
                "clients": db.q("SELECT * FROM clients WHERE manager_id=? ORDER BY name", (u["id"],)),
                "vehicles": [{"plate": v["plate"]} for v in vs], "managers": []})
        in_repair = parts.standing(db)
        return JSONResponse({
            "managers": managers,
            "drivers": [r | {"color": driver_color(r)} for r in db.q(
                "SELECT id,name,login,active,plate,color,(pass_hash<>'') AS has_password FROM drivers ORDER BY name")],
            "clients": db.q("SELECT * FROM clients ORDER BY active DESC, name"),
            "vehicles": [{"plate": v["plate"], "kind": v.get("kind") or "", "tank_l": v.get("tank_l"),
                          "tare": v.get("tare"), "repair": in_repair.get(v["plate"], "")} for v in vs],
        })

    @handler
    async def logist_xlsx(request: Request):
        owner = own(worker(request))
        from openpyxl import Workbook
        from openpyxl.styles import Font
        data = report(request, owner)
        wb = Workbook()
        ws = wb.active
        ws.title = "Итого"
        bold = Font(bold=True)
        ws.append([f"Период: {data['from']} — {data['to']}"])
        ws.append(["Всего, л", data["total"]])
        ws.append(["Выгрузок", data["count"]])
        for title, key in (("Клиент", "by_client"), ("Водитель", "by_driver"), ("Машина", "by_plate"),
                           ("Прицеп", "by_trailer")):
            ws.append([])
            ws.append([title, "Литры", "Выгрузок"])
            for c in ws[ws.max_row]:
                c.font = bold
            for item in data[key]:
                ws.append([safe_cell(item["name"]), item["liters"], item["count"]])
        ws.column_dimensions["A"].width = 34
        sh = wb.create_sheet("Выгрузки")
        sh.append(["Дата и время", "Водитель", "Машина", "Прицеп", "Клиент", "Литры", "Цена за литр, ₽", "Сумма, ₽",
                   "Форма оплаты", "Счёт", "Комментарий", "Оплата", "Номер пломбы", "Гарантийный талон",
                   "СУГ в цистерне после выгрузки, %"])
        for c in sh[1]:
            c.font = bold
        for u in data["unloads"]:
            sh.append([u["ts"].replace("T", " "), safe_cell(u["driver"]), u["plate"], u["trailer"], safe_cell(u["client"]),
                       u["liters"], u.get("price"), u.get("sum"), UNLOAD_PAY.get(u.get("pay") or "", ""),
                       {"pending": "нужно выставить", "done": "выставлен"}.get(u["invoice"], ""),
                       safe_cell(u["comment"]), {"yes": "оплачено", "no": "не оплачено"}.get(u["paid"], ""),
                       safe_cell(u["seal"]), {1: "выдан", 0: "не выдан"}.get(u["warranty"], ""), u["lpg_pct"]])
        for col, w in zip("ABCDEFGHIJKLMNO", (20, 26, 14, 14, 30, 12, 14, 14, 20, 18, 40, 14, 16, 18, 20)):
            sh.column_dimensions[col].width = w
        lg = wb.create_sheet("Сверка с весами")
        lg.append(["Выезд", "Возврат", "Машина", "Прицеп", "Водитель", "При выезде, л", "При возврате, л",
                   "Долито в пути, л", "По весам, л", "По водителю, л", "Разница, л", "Разница, %", "Итог", "Поправка на топливо, л"])
        for c in lg[1]:
            c.font = bold
        cfg_ = lcfg()
        names = {"ok": "сходится", "bad": "расхождение", "open": "в рейсе", "unknown": "нельзя сравнить"}
        for leg in [] if owner else legs(db, density(), cfg_["tolerance_pct"], cfg_["tolerance_l"], data["from"],
                                          data["to"] + "T23:59:59"):
            lg.append([leg["start"].replace("T", " "), (leg["end"] or "").replace("T", " "), leg["plate"],
                       leg["trailer"], safe_cell(leg["driver"]), leg["out_l"], leg["in_l"], leg["refuel_l"], leg["scale_l"],
                       leg["driver_l"], leg["diff_l"], leg["diff_pct"], names[leg["status"]], leg["fuel_fix_l"]])
        for col in "ABCDEFGHIJKLMN":
            lg.column_dimensions[col].width = 17
        if not owner:
            rf = wb.create_sheet("Дозаправки газом")
            rf.append(["Дата и время", "Водитель", "Машина", "Точка заправки", "Газа, л", "Накладная", "Комментарий"])
            for c in rf[1]:
                c.font = bold
            for r in refuel_rows(data["from"], data["to"]):
                rf.append([r["ts"].replace("T", " "), safe_cell(r["driver"]), r["plate"], safe_cell(r["station"]),
                           r["liters"], "есть фото" if r.get("doc_photo") else "", safe_cell(r["comment"])])
            for col, w in zip("ABCDEFG", (20, 26, 14, 30, 12, 14, 40)):
                rf.column_dimensions[col].width = w
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="vygruzki_{data["from"]}_{data["to"]}.xlsx"'})

    @handler
    async def logist_legs(request: Request):
        logist_of(request)
        start, end = period(request)
        c = lcfg()
        return JSONResponse(legs(db, density(), c["tolerance_pct"], c["tolerance_l"], start, end + "T23:59:59"))

    @handler
    async def unload_edit(request: Request):
        u = logist_of(request)
        uid = request.path_params["uid"]
        old = db.q("SELECT u.*, c.name AS client FROM unloads u LEFT JOIN clients c ON c.id=u.client_id "
                   "WHERE u.id=? AND u.deleted IS NULL", (uid,))
        if not old:
            raise Bad("Выгрузка не найдена", 404)
        title = unload_name(old[0])
        if request.method == "DELETE":
            db.x("UPDATE unloads SET deleted=? WHERE id=?", (now_iso(), uid))
        else:
            b = await body(request)
            if "liters" in b:
                db.x("UPDATE unloads SET liters=? WHERE id=?", (liters_value(b["liters"]), uid))
            if "comment" in b:
                db.x("UPDATE unloads SET comment=? WHERE id=?", (text(b["comment"], "Комментарий", 200, False), uid))
            if b.get("client_id") is not None:
                db.x("UPDATE unloads SET client_id=? WHERE id=?", (client_id_for(b), uid))
            if "seal" in b:
                db.x("UPDATE unloads SET seal=? WHERE id=?", (text(b["seal"], "Номер пломбы", 40, False), uid))
            if "warranty" in b:
                w = b["warranty"]
                db.x("UPDATE unloads SET warranty=? WHERE id=?", (int(w) if isinstance(w, bool) else None, uid))
        if request.method == "DELETE":
            log_change(u, "Выгрузка", title, f"{care.num(old[0]['liters'])} л", "удалена")
        else:
            new = db.q("SELECT u.*, c.name AS client FROM unloads u LEFT JOIN clients c ON c.id=u.client_id WHERE u.id=?", (uid,))[0]
            word = {1: "выдан", 0: "не выдан", None: None}
            log_change(u, "Выгрузка", title, *care.changes(
                *(x | {"warranty": word.get(x["warranty"])} for x in (old[0], new)),
                {"liters": "литры", "client": "клиент", "seal": "пломба", "warranty": "талон", "comment": "комментарий"}))
        refresh_invoice(uid)
        ctx.ctrl.event(f"Логист {u['login']}: выгрузка {'удалена' if request.method == 'DELETE' else 'исправлена'}")
        return JSONResponse({"ok": True})

    # ---- клиенты
    @handler
    async def client_save(request: Request):
        logist_of(request)
        b = await body(request)
        kind = b.get("kind") or ("legal" if b.get("legal") else "private" if b.get("private") else "own")
        if kind not in ("legal", "private", "own"):
            raise Bad("Некорректный тип клиента")
        manager_id = b.get("manager_id") or None
        if manager_id is not None and not db.q("SELECT 1 FROM logists WHERE id=? AND role='manager'", (manager_id,)):
            raise Bad("Менеджер не найден")
        f = {"name": text(b.get("name"), "Название", 120), "legal": int(kind == "legal"),
             "legal_name": text(b.get("legal_name"), "Юрлицо", 200, False),
             "manager": text(b.get("manager"), "Менеджер", 120, False), "active": int(b.get("active", True) is not False),
             "address": text(b.get("address"), "Адрес", 300, False), "private": int(kind == "private"),
             "manager_id": manager_id}
        other = [r for r in db.q("SELECT id, name FROM clients") if r["name"].casefold() == f["name"].casefold()]
        cid = b.get("id")
        if other and other[0]["id"] != cid:
            raise Bad("Такой клиент уже есть", 409)
        if cid:
            old = db.q("SELECT * FROM clients WHERE id=?", (cid,))
            if not old:
                raise Bad("Клиент не найден", 404)
            db.x("UPDATE clients SET name=?,legal=?,legal_name=?,manager=?,active=?,address=?,private=?,manager_id=?,"
                 "reviewed=1 WHERE id=?",
                 (*f.values(), cid))
            # Клиента добавил водитель: счёт нужен и по выгрузкам, записанным до проверки.
            if f["legal"] and not old[0]["reviewed"]:
                stale = db.q("SELECT id FROM unloads WHERE client_id=? AND invoice='' AND deleted IS NULL", (cid,))
            else:
                stale = db.q("SELECT id FROM unloads WHERE client_id=? AND invoice='pending'", (cid,))
            for r in stale:
                refresh_invoice(r["id"])
        else:
            cid = db.x("INSERT INTO clients(name,legal,legal_name,manager,active,address,private,manager_id) "
                       "VALUES(?,?,?,?,?,?,?,?)", tuple(f.values()))
            old = []
        loop = asyncio.get_running_loop()
        geo = await loop.run_in_executor(None, locate, text(b.get("coords"), "Координаты", 60, False),
                                         f["address"], old[0] if old else None)
        if geo is not None:
            db.x("UPDATE clients SET lat=?, lon=?, geo_precision=?, geo_text=? WHERE id=?", (*geo, cid))
        return JSONResponse({"ok": True, "id": cid})

    # ---- водители: логин и пароль для приложения
    @handler
    async def driver_save(request: Request):
        admin_of(request)
        b = await body(request)
        name = text(b.get("name"), "ФИО", 120)
        login = text(b.get("login"), "Логин", 60).casefold()
        did = b.get("id")
        clash = db.q("SELECT id FROM drivers WHERE login=?", (login,))
        if clash and clash[0]["id"] != did:
            raise Bad("Такой логин уже есть", 409)
        active = int(b.get("active", True) is not False)
        color = str(b.get("color") or "").strip()
        if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise Bad("Цвет: выберите цвет из палитры")
        if did:
            if not db.driver(int(did)):
                raise Bad("Водитель не найден", 404)
            db.x("UPDATE drivers SET name=?, login=?, active=? WHERE id=?", (name, login, active, did))
            if color:
                db.x("UPDATE drivers SET color=? WHERE id=?", (color.lower(), did))
            if b.get("password"):
                db.x("UPDATE drivers SET pass_hash=? WHERE id=?", (new_password(b["password"]), did))
        else:
            # PIN для страницы в сети весовой не задан: вместо него случайная заглушка
            did = db.x("INSERT INTO drivers(name,login,pass_hash,active,pin_hash) VALUES(?,?,?,?,?)",
                       (name, login, new_password(b.get("password")), active, "nopin:" + secrets.token_hex(16)))
            # Свой цвет на доске заявок: первый, которого ещё нет у работающих водителей
            busy = {driver_color(r) for r in db.q("SELECT id, color FROM drivers WHERE active=1 AND id<>?", (did,))}
            free = [c for c in DRIVER_COLORS if c not in busy]
            db.x("UPDATE drivers SET color=? WHERE id=?", ((color or (free or DRIVER_COLORS)[0]).lower(), did))
        return JSONResponse({"ok": True, "id": did})

    # ---- логисты
    @handler
    async def logists_api(request: Request):
        u = staff(request)
        is_admin = u["role"] == "admin"
        if request.method == "GET":
            if not is_admin:
                return JSONResponse(db.q("SELECT id,login,name,admin,active,role,bases FROM logists WHERE id=?", (u["id"],)))
            return JSONResponse(db.q("SELECT id,login,name,admin,active,role,bases FROM logists "
                                     "ORDER BY CASE role WHEN 'admin' THEN 0 WHEN 'logist' THEN 1 ELSE 2 END, login"))
        b = await body(request)
        lid = b.get("id")
        if not is_admin and lid != u["id"]:
            raise Bad("Пользователей добавляет и меняет только администратор", 403)
        if lid:
            if not db.q("SELECT 1 FROM logists WHERE id=?", (lid,)):
                raise Bad("Логист не найден", 404)
            if "name" in b:
                db.x("UPDATE logists SET name=? WHERE id=?", (text(b["name"], "Имя", 120, False), lid))
            if b.get("password"):
                db.x("UPDATE logists SET pass_hash=? WHERE id=?", (new_password(b["password"]), lid))
            if "bases" in b and is_admin:
                db.x("UPDATE logists SET bases=? WHERE id=?", (base_ids(b["bases"]), lid))
            if "active" in b and is_admin and lid != u["id"]:
                db.x("UPDATE logists SET active=? WHERE id=?", (int(bool(b["active"])), lid))
            out = {"ok": True}
            if b.get("password") and admin_file.is_file() and \
                    db.q("SELECT 1 FROM logists WHERE id=? AND role='admin'", (lid,)):
                admin_file.unlink(missing_ok=True)     # пароль сменили — старый файл больше не нужен
            if lid == u["id"] and b.get("password"):
                row = db.q("SELECT * FROM logists WHERE id=?", (lid,))[0]
                out["token"] = tokens.make("l", lid, row["pass_hash"], LOGIST_DAYS)
            return JSONResponse(out)
        login = text(b.get("login"), "Логин", 60).casefold()
        if db.q("SELECT 1 FROM logists WHERE login=?", (login,)):
            raise Bad("Такой логин уже есть", 409)
        role = b.get("role") if b.get("role") in ("manager", "admin", "stock", "storekeeper", "mechanic") else "logist"
        bases_ = base_ids(b.get("bases")) if role == "storekeeper" else ""
        if role == "storekeeper" and not bases_:
            raise Bad("Отметьте базы, на которые кладовщик вносит приход газа")
        db.x("INSERT INTO logists(login,name,pass_hash,admin,role,bases) VALUES(?,?,?,?,?,?)",
             (login, text(b.get("name"), "Имя", 120, False), new_password(b.get("password")), int(role == "admin"), role,
              bases_))
        return JSONResponse({"ok": True})

    def base_ids(value) -> str:
        items = value if isinstance(value, list) else str(value or "").split(",")
        have = {r["id"] for r in db.q("SELECT id FROM bases")}
        ids = sorted({int(x) for x in items if str(x).strip().isdigit() and int(x) in have})
        return ",".join(str(x) for x in ids)

    # ---- уведомления
    def bad_legs() -> list[dict]:
        c = lcfg()
        since = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
        done = {r["ref"] for r in db.q("SELECT ref FROM notes_done WHERE kind='leg'")}
        return [leg for leg in legs(db, density(), c["tolerance_pct"], c["tolerance_l"], since)
                if leg["status"] == "bad" and str(leg["id"]) not in done]

    def failed_orders() -> list[dict]:
        since = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
        return db.q("SELECT o.id, o.day, o.liters, o.address, o.reason, c.name AS client, d.name AS driver "
                    "FROM orders o JOIN clients c ON c.id=o.client_id JOIN drivers d ON d.id=o.driver_id "
                    "WHERE o.status='failed' AND o.day>=? AND CAST(o.id AS TEXT) NOT IN "
                    "(SELECT ref FROM notes_done WHERE kind='order') ORDER BY o.closed DESC", (since,))

    def passed_orders() -> list[dict]:
        since = (datetime.now() - timedelta(days=14)).isoformat(timespec="seconds")
        return db.q("SELECT p.id, p.at, p.from_name, p.to_name, p.comment, o.day, o.liters, c.name AS client "
                    "FROM order_passes p JOIN orders o ON o.id=p.order_id JOIN clients c ON c.id=o.client_id "
                    "WHERE p.at>=? AND CAST(p.id AS TEXT) NOT IN (SELECT ref FROM notes_done WHERE kind='pass') "
                    "ORDER BY p.at DESC", (since,))

    def notice_count(owner: int | None = None) -> int:
        mine, args = ("", ()) if owner is None else (" AND c.manager_id=?", (owner,))
        n = db.q("SELECT COUNT(*) AS n FROM unloads u JOIN clients c ON c.id=u.client_id WHERE u.deleted IS NULL "
                 "AND (u.invoice='pending' OR u.paid='no')" + mine, args)[0]["n"]
        if owner is not None:
            return n
        n += db.q("SELECT COUNT(*) AS n FROM clients WHERE reviewed=0 AND active=1")[0]["n"]
        return n + len(bad_legs()) + len(failed_orders()) + len(passed_orders()) + len(fleet_alert_list()) \
            + len(overdue_orders())

    @handler
    async def notices(request: Request):
        u = worker(request)
        owner = own(u)
        mine, margs = ("", ()) if owner is None else (" AND c.manager_id=?", (owner,))
        status = "done" if request.query_params.get("invoices") == "done" else "pending"
        order = "u.invoiced_at DESC" if status == "done" else "u.ts"
        base = ("SELECT u.*, c.name AS client, c.legal_name, COALESCE(NULLIF(m.name,''), m.login, c.manager) AS manager "
                "FROM unloads u JOIN clients c ON c.id=u.client_id LEFT JOIN logists m ON m.id=c.manager_id "
                "WHERE u.deleted IS NULL")
        inv = db.q(f"{base} AND u.invoice=?{mine} ORDER BY {order} LIMIT 500", (status, *margs))
        unpaid = db.q(f"{base} AND u.paid='no'{mine} ORDER BY u.ts LIMIT 500", margs)

        def row(r):
            return {"id": r["id"], "ts": r["ts"], "client": r["legal_name"] or r["client"], "point": r["client"],
                    "manager": r["manager"] or "", "liters": r["liters"], "driver": r["driver"], "plate": r["plate"],
                    "invoiced_at": r["invoiced_at"], "invoiced_by": r["invoiced_by"]}
        return JSONResponse({
            "invoices": [row(r) for r in inv],
            "unpaid": [row(r) for r in unpaid],
            "legs": [] if owner else bad_legs(),
            "failed_orders": [] if owner else failed_orders(),
            "overdue_orders": [] if owner else [{**o, "plate": rig_on(o["driver_id"], o["day"])[0]} for o in overdue_orders()],
            "passed_orders": [] if owner else passed_orders(),
            "fleet_alerts": [] if owner else fleet_alert_list(),
            "new_clients": [] if owner else db.q("SELECT id, name FROM clients WHERE reviewed=0 AND active=1 ORDER BY name"),
            "count": notice_count(owner),
            "invoice_counts": {k: db.q(f"SELECT COUNT(*) AS n FROM unloads u JOIN clients c ON c.id=u.client_id "
                                       f"WHERE u.deleted IS NULL AND u.invoice=?{mine}", (k, *margs))[0]["n"]
                               for k in ("pending", "done")},
        })

    def manager_owns(u: dict, uid: str):
        if u["role"] == "manager" and not db.q(
                "SELECT 1 FROM unloads u JOIN clients c ON c.id=u.client_id WHERE u.id=? AND c.manager_id=?",
                (uid, u["id"])):
            raise Bad("Это клиент другого менеджера", 403)

    @handler
    async def paid_mark(request: Request):
        u = worker(request)
        uid = request.path_params["uid"]
        manager_owns(u, uid)
        with db.lock:
            changed = db.conn.execute(
                "UPDATE unloads SET paid='yes', paid_at=?, paid_by=? WHERE id=? AND paid='no' AND deleted IS NULL",
                (now_iso(), u["name"] or u["login"], uid)).rowcount
            db.conn.commit()
        if not changed:
            raise Bad("Оплата уже отмечена", 409)
        log_change(u, "Оплата", unload_name(db.q("SELECT * FROM unloads WHERE id=?", (uid,))[0]), "не оплачено", "оплачено")
        return JSONResponse({"ok": True})

    @handler
    async def order_note_done(request: Request):
        logist_of(request)
        db.x("INSERT OR IGNORE INTO notes_done(kind, ref) VALUES('order', ?)", (str(int(request.path_params["oid"])),))
        return JSONResponse({"ok": True})

    @handler
    async def pass_note_done(request: Request):
        logist_of(request)
        db.x("INSERT OR IGNORE INTO notes_done(kind, ref) VALUES('pass', ?)", (str(int(request.path_params["pid"])),))
        return JSONResponse({"ok": True})

    # ---- заказы водителям
    @handler
    async def orders_api(request: Request):
        u = logist_of(request)
        if request.method == "GET":
            start, end = period(request)
            return JSONResponse(db.q(
                "SELECT o.*, c.name AS client, d.name AS driver, un.liters AS fact, un.paid FROM orders o "
                "JOIN clients c ON c.id=o.client_id JOIN drivers d ON d.id=o.driver_id "
                "LEFT JOIN unloads un ON un.id=o.unload_id WHERE o.day BETWEEN ? AND ? "
                "ORDER BY o.day, d.name, o.pos, o.id", (start, end)))
        b = await body(request)
        client = db.q("SELECT * FROM clients WHERE id=?", (b.get("client_id"),))
        driver = db.q("SELECT * FROM drivers WHERE id=? AND active=1", (b.get("driver_id"),))
        if not client:
            raise Bad("Выберите клиента")
        if not driver:
            raise Bad("Выберите водителя")
        day = str(b.get("day") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise Bad("Укажите дату")
        args = (client[0], text(b.get("address"), "Адрес", 300, False), liters_value(b.get("liters")),
                driver[0]["id"], day, text(b.get("note"), "Примечание", 300, False), b.get("id"), u["login"])
        look = ("SELECT o.*, c.name AS client, d.name AS driver FROM orders o LEFT JOIN clients c ON c.id=o.client_id "
                "LEFT JOIN drivers d ON d.id=o.driver_id WHERE o.id=?")
        old = db.q(look, (b.get("id"),)) if b.get("id") else []
        oid = await asyncio.get_running_loop().run_in_executor(None, lambda: save_order(*args))
        if old:
            new = db.q(look, (oid,))[0]
            log_change(u, "Заказ", f"{old[0]['client']}, {care.num(old[0]['liters'])} л на {parts.ru(old[0]['day'])}", *care.changes(
                old[0], new, {"liters": "литры", "day": "дата", "driver": "водитель", "client": "клиент", "address": "адрес",
                              "note": "примечание"}))
        return JSONResponse({"ok": True, "id": oid})

    def geo_for_order(client: dict, address: str):
        """Свой адрес заказа ищем отдельно; если адрес как у клиента — берутся координаты клиента."""
        if address and address != client["address"]:
            return locate("", address, None)[:3]
        return (None, None, "")

    def save_order(client: dict, address: str, liters: float, driver_id: int, day: str, note: str,
                         oid, login: str, phone: str = "", amo_lead_id: int | None = None,
                         quiet: bool = False) -> int:
        """Новый заказ или изменение заказа водителю; водитель получает уведомление.
        Ищет координаты адреса, поэтому из обработчиков запросов вызывается в отдельном потоке."""
        f = (client["id"], address or client["address"], liters, driver_id, day, note)
        if oid:
            old = db.q("SELECT * FROM orders WHERE id=?", (oid,))
            if not old:
                raise Bad("Заказ не найден", 404)
            if old[0]["status"] == "done":
                raise Bad("Заказ уже выполнен")
            changed = any(old[0][k] != v for k, v in zip(("client_id", "address", "liters", "driver_id", "day", "note"), f)) \
                or old[0]["status"] != "new" or (old[0]["phone"] or "") != phone
            db.x("UPDATE orders SET client_id=?,address=?,liters=?,driver_id=?,day=?,note=?,status='new',reason='',"
                 "closed=NULL, phone=? WHERE id=?", (*f, phone, oid))
            if old[0]["driver_id"] != f[3]:
                db.x("UPDATE orders SET pass_from='', pass_note='' WHERE id=?", (oid,))
            if old[0]["driver_id"] != f[3] and old[0]["status"] == "new":
                push(old[0]["driver_id"], "Заказ снят", f"{client['name']}: заказ передан другому водителю")
            if changed or not quiet:
                push(f[3], "Заказ изменён" if old[0]["driver_id"] == f[3] and old[0]["status"] == "new" else "Новый заказ",
                     f"{client['name']}: {f[2]:g} л. {f[1]}".strip())
            moved = old[0]["address"] != f[1]
        else:
            pos = db.q("SELECT COALESCE(MAX(pos),0)+1 AS p FROM orders WHERE driver_id=? AND day=?", (f[3], day))[0]["p"]
            oid = db.x("INSERT INTO orders(client_id,address,liters,driver_id,day,note,pos,created,created_by,phone,amo_lead_id) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (*f, pos, now_iso(), login, phone, amo_lead_id))
            push(f[3], "Новый заказ", f"{client['name']}: {f[2]:g} л. {f[1]}".strip())
            moved = True
        if moved:
            own_geo = geo_for_order(client, f[1])
            db.x("UPDATE orders SET lat=?, lon=?, geo_precision=? WHERE id=?", (*own_geo, oid))
        return oid

    @handler
    async def orders_route(request: Request):
        """Лучший порядок объезда заказов водителя за день: с базы и обратно, по времени в пути с пробками."""
        logist_of(request)
        b = await body(request)
        day = str(b.get("day") or "")
        rows = db.q("SELECT o.id, o.driver_id, c.name AS client, COALESCE(o.lat, c.lat) AS lat, "
                    "COALESCE(o.lon, c.lon) AS lon FROM orders o JOIN clients c ON c.id=o.client_id "
                    "WHERE o.driver_id=? AND o.day=? AND o.status='new' ORDER BY o.pos, o.id", (b.get("driver_id"), day))
        if not rows:
            raise Bad("У этого водителя нет невыполненных заказов на эту дату")
        missing = [r["client"] for r in rows if r["lat"] is None]
        if missing:
            raise Bad("Нет координат адреса: " + ", ".join(missing) + ". Исправьте адрес клиента или укажите координаты.")
        s_ = routing.settings()
        if s_["base_lat"] is None:
            raise Bad("Укажите адрес базы на вкладке «Маршруты»")
        points = [(s_["base_lat"], s_["base_lon"])] + [(r["lat"], r["lon"]) for r in rows]
        loop = asyncio.get_running_loop()
        try:
            dur, dist = await loop.run_in_executor(None, routing.matrix, points)
        except RouteError as ex:
            raise Bad(str(ex), 502) from ex
        order = best_order(dur)
        path = [0] + order + [0]
        before = [0] + list(range(1, len(points))) + [0]
        total = lambda p, m: sum(m[a][c] for a, c in zip(p, p[1:]))      # noqa: E731
        for pos, idx in enumerate(order, 1):
            db.x("UPDATE orders SET pos=? WHERE id=?", (pos, rows[idx - 1]["id"]))
        if order != list(range(1, len(points))):
            push(rows[0]["driver_id"], "Маршрут изменён", "Порядок заказов обновлён: " +
                 " → ".join(rows[i - 1]["client"] for i in order))
        return JSONResponse({"ok": True, "order": [rows[i - 1]["client"] for i in order],
                             "km": round(total(path, dist) / 1000, 1), "minutes": round(total(path, dur) / 60),
                             "saved_minutes": round((total(before, dur) - total(path, dur)) / 60)})

    def fill_coords(limit: int = 300) -> int:
        """Ключ Геокодера появился: находим координаты клиентам и открытым заказам, у которых их нет, —
        тогда маршрут у водителя в Яндекс Картах строится до точки, а не по тексту адреса."""
        if not routing.settings().get("geocoder_key"):
            return 0
        n = 0
        for c in db.q("SELECT id, address FROM clients WHERE active=1 AND address<>'' AND lat IS NULL "
                      "AND geo_precision<>'manual' LIMIT ?", (limit,)):
            g = locate("", c["address"], None)
            if g[2] == "error":
                db.x("UPDATE clients SET geo_precision='error', geo_text=? WHERE id=?", (g[3][:200], c["id"]))
                continue
            db.x("UPDATE clients SET lat=?, lon=?, geo_precision=?, geo_text=? WHERE id=?", (*g, c["id"]))
            n += 1
        for o in db.q("SELECT o.id, o.address FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.status='new' "
                      "AND o.lat IS NULL AND c.lat IS NULL AND o.address<>'' LIMIT ?", (limit,)):
            g = locate("", o["address"], None)
            if g[2] != "error":
                db.x("UPDATE orders SET lat=?, lon=?, geo_precision=? WHERE id=?", (g[0], g[1], g[2], o["id"]))
                n += 1
        if n:
            logging.getLogger("logist").info("Найдены координаты: %s адресов", n)
        return n

    @handler
    async def routing_api(request: Request):
        admin_of(request)
        if request.method == "POST":
            b = await body(request)
            new = {"mode": "driving" if b.get("mode") == "driving" else "truck", "has_trailer": bool(b.get("has_trailer")),
                   "map_provider": b.get("map_provider") if b.get("map_provider") in ("yandex", "stavtrack") else "osm"}
            if "map_url" in b:
                url = text(b.get("map_url"), "Ссылка на карту Ставтрэка", 500, False)
                if url and not re.fullmatch(r"https?://[^\s<>\"']+", url):
                    raise Bad("Ссылка на карту Ставтрэка должна начинаться с https://")
                new["map_url"] = url
            if new["map_provider"] == "stavtrack" and not (new.get("map_url") or routing.settings().get("map_url")):
                raise Bad("Вставьте гео-ссылку из Ставтрэка")
            for key in ("geocoder_key", "router_key", "map_key"):
                if b.get(key):
                    new[key] = text(b[key], "Ключ", 200)
            routing.save(new)
            if b.get("geocoder_key"):            # новый ключ — ищем координаты всем, у кого их нет
                threading.Thread(target=fill_coords, name="geocode-fill", daemon=True).start()
            address = text(b.get("base_address"), "Адрес базы", 300, False)
            coords = text(b.get("base_coords"), "Координаты базы", 60, False)
            loop = asyncio.get_running_loop()
            old = routing.settings()
            geo = await loop.run_in_executor(None, locate, coords, address,
                                             {"address": old["base_address"], "lat": old["base_lat"],
                                              "geo_precision": old.get("base_precision", "")})
            new = {"base_address": address}
            if geo is not None:
                if geo[2] == "error":
                    raise Bad("Адрес базы: " + geo[3])
                new.update({"base_lat": geo[0], "base_lon": geo[1]})
                routing.db.x("INSERT INTO kv(key, value) VALUES('yandex_base', ?) ON CONFLICT(key) DO UPDATE SET "
                             "value=excluded.value", (json.dumps({"precision": geo[2], "text": geo[3]}),))
            routing.save(new)
        s_ = routing.settings()
        base = db.q("SELECT value FROM kv WHERE key='yandex_base'")
        base = json.loads(base[0]["value"]) if base else {"precision": "", "text": ""}
        return JSONResponse({"geocoder_key_set": bool(s_["geocoder_key"]), "router_key_set": bool(s_["router_key"]),
                             "base_address": s_["base_address"], "base_lat": s_["base_lat"], "base_lon": s_["base_lon"],
                             "base_precision": base["precision"], "base_text": base["text"],
                             "mode": s_["mode"], "has_trailer": s_["has_trailer"],
                             "map_provider": s_["map_provider"], "map_key_set": bool(s_["map_key"]),
                             "map_url": s_.get("map_url") or ""})

    @handler
    async def order_cancel(request: Request):
        u = logist_of(request)
        rows = db.q("SELECT o.*, c.name AS client FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.id=?",
                    (request.path_params["oid"],))
        if not rows:
            raise Bad("Заказ не найден", 404)
        if rows[0]["status"] == "done":
            raise Bad("Заказ уже выполнен")
        db.x("UPDATE orders SET status='cancelled', closed=? WHERE id=?", (now_iso(), rows[0]["id"]))
        log_change(u, "Заказ", f"{rows[0]['client']}, {care.num(rows[0]['liters'])} л на {parts.ru(rows[0]['day'])}", "в работе", "отменён")
        if rows[0]["status"] == "new":
            push(rows[0]["driver_id"], "Заказ отменён", f"{rows[0]['client']}: {rows[0]['liters']:g} л")
        return JSONResponse({"ok": True})

    @handler
    async def order_today(request: Request):
        """Просроченный заказ переносится на сегодня; водитель получает уведомление."""
        u = logist_of(request)
        rows = db.q("SELECT o.*, c.name AS client FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.id=? AND o.status='new'",
                    (request.path_params["oid"],))
        if not rows:
            raise Bad("Заказ уже закрыт", 409)
        o, day = rows[0], datetime.now().strftime("%Y-%m-%d")
        if o["amo_lead_id"]:
            raise Bad("Это заявка из amoCRM: поменяйте дату доставки в сделке, заказ у водителя перенесётся сам")
        if o["day"] >= day:
            raise Bad("Заказ не просрочен", 409)
        pos = db.q("SELECT COALESCE(MAX(pos),0)+1 AS p FROM orders WHERE driver_id=? AND day=?", (o["driver_id"], day))[0]["p"]
        db.x("UPDATE orders SET day=?, pos=?, go_at=NULL, here_at=NULL WHERE id=?", (day, pos, o["id"]))
        log_change(u, "Заказ", f"{o['client']}, {care.num(o['liters'])} л", f"дата {parts.ru(o['day'])}", f"дата {parts.ru(day)}")
        push(o["driver_id"], "Заказ перенесён на сегодня", f"{o['client']}: {o['liters']:g} л")
        return JSONResponse({"ok": True})

    def overdue_orders() -> list[dict]:
        """Заказы прошлых дней, которые водитель не закрыл. Срок тот же, за который ещё можно записать выгрузку."""
        now = datetime.now()
        return db.q("SELECT o.id, o.day, o.liters, o.address, (o.amo_lead_id IS NOT NULL) AS amo, c.name AS client, d.name AS driver, "
                    "o.driver_id, c.private "
                    "FROM orders o JOIN clients c ON c.id=o.client_id JOIN drivers d ON d.id=o.driver_id "
                    "WHERE o.status='new' AND o.day<? AND o.day>=? ORDER BY o.day, o.id",
                    (now.strftime("%Y-%m-%d"), (now - timedelta(days=BACKDATE_DAYS)).strftime("%Y-%m-%d")))

    def rig_on(driver_id: int, day: str) -> tuple[str, str]:
        """На какой машине водитель был в этот день: выгрузки и взвешивания, иначе назначение логиста."""
        a, z = day, day + "T23:59:59.999"
        rows = db.q("SELECT plate, trailer, ts FROM unloads WHERE driver_id=? AND deleted IS NULL AND ts>=? AND ts<=? "
                    "UNION ALL SELECT plate, trailer, ts FROM weighings WHERE driver_id=? AND plate<>'' AND ts>=? AND ts<=? ORDER BY 3 DESC LIMIT 1",
                    (driver_id, a, z, driver_id, a, z)) or \
            db.q("SELECT plate, trailer FROM assign_log WHERE driver_id=? AND at<=? AND (ended_at IS NULL OR ended_at>=?) ORDER BY at DESC LIMIT 1",
                 (driver_id, z, a))
        return (rows[0]["plate"], rows[0]["trailer"] or "") if rows else ("", "")

    @handler
    async def order_done(request: Request):
        """Водитель отвёз газ, но не закрыл заказ: логист закрывает его за тот день, когда слили."""
        u = logist_of(request)
        rows = db.q("SELECT o.*, c.name AS client FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.id=?", (request.path_params["oid"],))
        if not rows or rows[0]["status"] != "new":
            raise Bad("Заказ уже закрыт", 409)
        o, b = rows[0], await body(request)
        try:
            at = datetime.fromisoformat(str(b.get("ts") or "")[:16])
        except ValueError as exc:
            raise Bad("Укажите, когда слили газ") from exc
        if at > datetime.now() + timedelta(minutes=10):
            raise Bad("Это время ещё не наступило")
        plate = norm_plate(str(b.get("plate") or ""))[0]
        rig = rig_on(o["driver_id"], at.strftime("%Y-%m-%d"))
        d = db.q("SELECT * FROM drivers WHERE id=?", (o["driver_id"],))[0]
        apply_unload(d, {"id": secrets.token_hex(16), "order_id": o["id"], "plate": plate, "trailer": rig[1] if rig[0] == plate else "",
                         "liters": b.get("liters"), "at": at.isoformat(timespec="seconds"), "pay": b.get("pay") or "", "price": b.get("price"),
                         "comment": "закрыл логист " + (u.get("name") or u["login"])})
        log_change(u, "Заказ", f"{o['client']}, {care.num(o['liters'])} л на {parts.ru(o['day'])}", "не закрыт",
                   f"выполнен {parts.ru(at.strftime('%Y-%m-%d'))}, {care.num(liters_value(b.get('liters')))} л")
        push(o["driver_id"], "Логист закрыл заказ", f"{o['client']}: {care.num(liters_value(b.get('liters')))} л")
        return JSONResponse({"ok": True})

    # ---- фото пломбы к выгрузке
    @handler
    async def seal_photo(request: Request):
        worker(request, request.query_params.get("t", ""))
        rows = db.q("SELECT seal_photo FROM unloads WHERE id=?", (request.path_params["uid"],))
        rel = rows[0]["seal_photo"] if rows else ""
        f = Path(ctx.cfg["data_dir"]) / rel
        if not rel or not re.fullmatch(r"seals/\d{4}-\d{2}/[\w-]+\.jpg", rel) or not f.is_file():
            raise Bad("Не найдено", 404)
        return FileResponse(f)

    # ---- фото накладной к дозаправке
    @handler
    async def waybill_photo(request: Request):
        worker(request, request.query_params.get("t", ""))
        rows = db.q("SELECT doc_photo FROM refuels WHERE id=?", (request.path_params["rid"],))
        rel = rows[0]["doc_photo"] if rows else ""
        f = Path(ctx.cfg["data_dir"]) / rel
        if not rel or not re.fullmatch(r"waybills/\d{4}-\d{2}/[\w-]+\.jpg", rel) or not f.is_file():
            raise Bad("Не найдено", 404)
        return FileResponse(f)

    # ---- кабинет в реальном времени: что произошло с прошлого опроса
    @handler
    async def live_api(request: Request):
        logist_of(request)
        since = request.query_params.get("since") or (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
        ev = []
        for u in db.q("SELECT u.created, u.driver, u.liters, c.name AS client FROM unloads u JOIN clients c ON c.id=u.client_id "
                      "WHERE u.created>=? AND u.deleted IS NULL ORDER BY u.created", (since,)):
            ev.append({"ts": u["created"], "kind": "unload", "text": f"{u['driver']} слил {u['liters']:g} л: {u['client']}"})
        for o in db.q("SELECT o.*, c.name AS client, d.name AS driver FROM orders o JOIN clients c ON c.id=o.client_id "
                      "JOIN drivers d ON d.id=o.driver_id WHERE (o.go_at>=? OR o.here_at>=? OR (o.status='failed' AND o.closed>=?))",
                      (since, since, since)):
            if o["status"] == "failed" and (o["closed"] or "") >= since:
                ev.append({"ts": o["closed"], "kind": "failed", "text": f"{o['driver']}: не получилось у {o['client']} — {o['reason']}"})
            if (o["here_at"] or "") >= since:
                ev.append({"ts": o["here_at"], "kind": "here", "text": f"{o['driver']} на месте: {o['client']}"})
            elif (o["go_at"] or "") >= since:
                ev.append({"ts": o["go_at"], "kind": "go", "text": f"{o['driver']} едет к клиенту: {o['client']}"})
        for a in db.q("SELECT client, liters, day, first_seen FROM amo_leads WHERE first_seen>=? AND lost=0", (since,)):
            ev.append({"ts": a["first_seen"], "kind": "lead",
                       "text": f"Новая заявка из amoCRM: {a['client']}, {(a['liters'] or 0):g} л на {a['day'][8:10]}.{a['day'][5:7]}"})
        for r in db.q("SELECT driver, liters, station, created FROM refuels WHERE created>=? AND deleted IS NULL", (since,)):
            ev.append({"ts": r["created"], "kind": "refuel", "text": f"{r['driver']} долил {r['liters']:g} л газа: {r['station']}"})
        ev.sort(key=lambda e: e["ts"])
        return JSONResponse({"now": now_iso(), "events": ev[-30:]})

    # ---- поиск по всему кабинету
    @handler
    async def search_api(request: Request):
        logist_of(request)
        q = " ".join(str(request.query_params.get("q") or "").split())[:60]
        if len(q) < 2:
            return JSONResponse({"q": q, "results": []})
        digits = re.sub(r"\D", "", q)
        out = []
        for c in db.q("SELECT id, name, phone, address FROM clients WHERE active=1"):
            if q.casefold() in c["name"].casefold() or (len(digits) >= 4 and digits in re.sub(r"\D", "", c["phone"] or "")):
                out.append({"kind": "Клиент", "title": c["name"], "sub": " · ".join(x for x in (c["phone"], c["address"]) if x),
                            "tab": "report", "client_id": c["id"]})
        for a in db.q("SELECT lead_id, client, phone, district, day, liters FROM amo_leads WHERE lost=0 ORDER BY day DESC LIMIT 2000"):
            hay = f"{a['client']} {a['district']}".casefold()
            if q.casefold() in hay or (len(digits) >= 4 and digits in re.sub(r"\D", "", a["phone"] or "")):
                out.append({"kind": "Заявка", "title": a["client"], "sub": f"{a['day'][8:10]}.{a['day'][5:7]} · {a['district']} · "
                            f"{(a['liters'] or 0):g} л", "tab": "requests", "day": a["day"], "lead_id": a["lead_id"]})
        plate_q = norm_plate(q)[0] if re.search(r"\d", q) else ""
        for v in db.vehicles():
            if plate_q and plate_q[:6] in v["plate"]:
                out.append({"kind": "Машина", "title": v["plate"], "sub": v.get("model") or "", "tab": "weighings"})
        for d in db.q("SELECT id, name FROM drivers WHERE active=1"):
            if q.casefold() in d["name"].casefold():
                out.append({"kind": "Водитель", "title": d["name"], "sub": "день водителя", "tab": "timeline", "driver_id": d["id"]})
        return JSONResponse({"q": q, "results": out[:40]})

    # ---- день водителя по времени: взвешивания, заказы, выгрузки, дозаправки
    @handler
    async def driver_day_api(request: Request):
        logist_of(request)
        try:
            did = int(request.query_params.get("driver_id") or 0)
        except ValueError as exc:
            raise Bad("Выберите водителя") from exc
        day = request.query_params.get("day") or datetime.now().strftime("%Y-%m-%d")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise Bad("Некорректная дата")
        a, b = day, day + "T23:59:59"
        ev = []
        for w in db.q("SELECT ts, plate, trailer, weight, kind FROM weighings WHERE driver_id=? AND ts>=? AND ts<=?", (did, a, b)):
            ev.append({"ts": w["ts"], "kind": "weigh", "title": {"arrival": "Приехал на базу", "departure": "Уехал с базы"}.get(
                w["kind"], "Взвешивание"), "text": f"{w['plate']}{' + ' + w['trailer'] if w.get('trailer') else ''}, {w['weight']:g} кг"})
        for o in db.q("SELECT o.*, c.name AS client FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.driver_id=? "
                      "AND (o.go_at BETWEEN ? AND ? OR o.here_at BETWEEN ? AND ? OR (o.status='failed' AND o.closed BETWEEN ? AND ?))",
                      (did, a, b, a, b, a, b)):
            if o["go_at"] and a <= o["go_at"] <= b:
                ev.append({"ts": o["go_at"], "kind": "go", "title": "Едет к клиенту", "text": o["client"]})
            if o["here_at"] and a <= o["here_at"] <= b:
                ev.append({"ts": o["here_at"], "kind": "here", "title": "На месте", "text": o["client"]})
            if o["status"] == "failed" and o["closed"] and a <= o["closed"] <= b:
                ev.append({"ts": o["closed"], "kind": "failed", "title": "Не получилось", "text": f"{o['client']}: {o['reason']}"})
        for u in db.q("SELECT u.ts, u.liters, c.name AS client FROM unloads u JOIN clients c ON c.id=u.client_id "
                      "WHERE u.driver_id=? AND u.deleted IS NULL AND u.ts>=? AND u.ts<=?", (did, a, b)):
            ev.append({"ts": u["ts"], "kind": "unload", "title": "Слил газ", "text": u["client"], "liters": u["liters"]})
        for r in db.q("SELECT ts, liters, station FROM refuels WHERE driver_id=? AND deleted IS NULL AND ts>=? AND ts<=?", (did, a, b)):
            ev.append({"ts": r["ts"], "kind": "refuel", "title": "Долил газ", "text": r["station"], "liters": r["liters"]})
        ev.sort(key=lambda e: e["ts"])
        return JSONResponse({"day": day, "events": ev,
                             "unloaded": round(sum(e.get("liters", 0) for e in ev if e["kind"] == "unload"), 2),
                             "refueled": round(sum(e.get("liters", 0) for e in ev if e["kind"] == "refuel"), 2)})

    # ---- газовозы: сколько газа в каждой цистерне сейчас (датчик СУГ × объём цистерны) и по весам
    async def fleet_rows() -> tuple[list[dict], list[dict]]:
        """Газовозы для блока «Газовозы»: газ по датчику СУГ сейчас, кто едет; и машины, которые можно добавить."""
        every = [v for v in db.vehicles() if not v.get("blocked")]
        tanks = [v for v in every if v.get("gas_fleet") or v.get("tank_l")]
        shown = {v["plate"] for v in tanks}
        # для «Добавить газовоз»: машины и прицепы справочника, которых в блоке ещё нет (тягачи — нет, газ у них в прицепе)
        choice = [{"plate": v["plate"], "kind": v.get("kind") or "", "model": v.get("model") or "", "tank_l": v.get("tank_l")}
                  for v in every if v["plate"] not in shown and v.get("kind") != "tractor"]

        def last_use(trailer: str) -> dict:
            """С каким тягачом и водителем прицеп был последний раз (назначение логиста, взвешивание, выгрузка)."""
            rows = db.q("SELECT name AS driver, as_plate AS plate, as_at AS ts FROM drivers WHERE as_trailer=? AND as_at IS NOT NULL "
                        "UNION ALL SELECT d.name, w.plate, w.ts FROM weighings w LEFT JOIN drivers d ON d.id=w.driver_id WHERE w.trailer=? "
                        "UNION ALL SELECT driver, plate, ts FROM unloads WHERE trailer=? AND deleted IS NULL "
                        "ORDER BY 3 DESC LIMIT 1", (trailer, trailer, trailer))
            return rows[0] if rows else {}

        # кто на какой машине сейчас: у водителя одна машина (назначенная или та, на которой он поехал сам)
        on_car: dict[str, list[str]] = {}
        for d in db.q("SELECT * FROM drivers WHERE active=1 ORDER BY name"):
            p_, t_ = combo_of(d)
            for x in {p_, t_} - {""}:
                on_car.setdefault(x, []).append(d["name"])

        async def one(v: dict) -> dict:
            if v.get("kind") == "trailer":
                use = last_use(v["plate"])
                tractor = use.get("plate") or ""
                live = await tank_state(tractor, v["plate"]) if tractor else await tank_state(v["plate"], "")
            else:
                use = {}
                tractor = ""
                live = await tank_state(v["plate"], "")
            road = road_now(tractor or v["plate"])
            known = live.get("pct") is not None
            return {"plate": v["plate"], "kind": v.get("kind") or "", "model": v.get("model") or "", "tank_l": v.get("tank_l"),
                    "tractor": tractor, "driver": ", ".join(on_car.get(v["plate"], [])),
                    "pct": live.get("pct"), "liters": live.get("liters") if known else None,
                    "at": live.get("at") if known else None, "age_s": live.get("age_s"), "why": live.get("why") or "",
                    "scale_l": road["left_l"] if road else None}
        rows = list(await asyncio.gather(*(one(v) for v in tanks)))
        flow, top = gasflow.Flow(db, density()), max_pct()
        for r in rows:                      # нет датчика — остаток по последнему взвешиванию и записям после него
            calc = flow.truck_now(r["plate"], r["kind"])
            r.update(calc_l=calc["liters"] if calc else None, calc_at=calc["at"] if calc else None, calc_wid=calc["wid"] if calc else None,
                     both=bool(calc and calc["with"] and r["kind"] != "trailer"))
            # заполнение для предела: датчик, а без него — по весам, пока машина в рейсе
            r["fill_pct"] = r["pct"] if r["pct"] is not None else \
                round(r["scale_l"] / r["tank_l"] * 100, 1) if r["scale_l"] is not None and r["tank_l"] and not r["both"] else None
            r["over"] = r["fill_pct"] is not None and r["fill_pct"] > top
        rows.sort(key=lambda r: r["plate"])
        return rows, choice

    # ---- тревоги по газовозам для логиста: трекер молчит больше часа, газа в цистерне меньше 10 %
    SILENT_S, LOW_PCT, LOW_OK_PCT = 3600, 10.0, 15.0

    async def check_fleet_alerts() -> int:
        """Открывает тревогу один раз на случай и сама закрывает, когда всё пришло в норму. Возвращает число открытых."""
        rows, _ = await fleet_rows()
        top = max_pct()
        now = now_iso()
        opened = {(r["plate"], r["kind"]): r for r in db.q("SELECT * FROM fleet_alerts WHERE resolved_at IS NULL")}
        for t in rows:
            age, pct = t.get("age_s"), t.get("pct")
            silent = age is not None and age > SILENT_S
            mins = round(age / 60) if age is not None else 0
            checks = {
                "silent": (silent, age is not None and age < 900,
                           f"Трекер не выходит на связь {mins // 60} ч {mins % 60} мин", age),
                "low": (pct is not None and not silent and pct < LOW_PCT, pct is not None and pct >= LOW_OK_PCT,
                        f"В цистерне {fmt_num(pct)} % газа" + (f" (~{t['liters']} л)" if t.get("liters") is not None else ""), pct),
                "full": (t["over"] and not silent, not t["over"] and not silent,
                         f"Перелив: цистерна заполнена на {fmt_num(t['fill_pct'])} %, можно не больше {fmt_num(top)} %"
                         + ("" if pct is not None else " (по весам)"), t["fill_pct"]),
            }
            for kind, (bad, ok, text, value) in checks.items():
                cur = opened.get((t["plate"], kind))
                if bad and not cur:
                    db.x("INSERT INTO fleet_alerts(plate, kind, since, text, value) VALUES(?,?,?,?,?)",
                         (t["plate"], kind, now, text, value))
                    if kind == "full":               # водителю этой машины — сразу на телефон
                        for d in db.q("SELECT * FROM drivers WHERE active=1"):
                            if t["plate"] in combo_of(d):
                                push(d["id"], "Цистерна переполнена", f"{t['plate']}: {fmt_num(t['fill_pct'])} %, можно не больше "
                                     f"{fmt_num(top)} %. Срочно свяжитесь с логистом")
                elif bad and cur:
                    db.x("UPDATE fleet_alerts SET text=?, value=? WHERE id=?", (text, value, cur["id"]))
                elif cur and ok:
                    db.x("UPDATE fleet_alerts SET resolved_at=? WHERE id=?", (now, cur["id"]))
        # газовоз убрали из блока — его тревоги больше не нужны
        plates = {t["plate"] for t in rows}
        for (plate, _k), cur in opened.items():
            if plate not in plates:
                db.x("UPDATE fleet_alerts SET resolved_at=? WHERE id=?", (now, cur["id"]))
        return db.q("SELECT COUNT(*) AS n FROM fleet_alerts WHERE resolved_at IS NULL")[0]["n"]

    def fleet_alert_list() -> list[dict]:
        return db.q("SELECT id, plate, kind, since, text, value FROM fleet_alerts WHERE resolved_at IS NULL AND seen=0 "
                    "ORDER BY since DESC")

    def alerts_loop():
        while True:
            time.sleep(300)
            try:
                asyncio.run(check_fleet_alerts())
            except Exception:  # noqa: BLE001 — нет связи со Ставтрэком: проверим в следующий раз
                logging.getLogger("logist").warning("проверка газовозов не удалась", exc_info=True)

    if not getattr(ctx, "fleet_alerts_started", False):
        ctx.fleet_alerts_started = True
        threading.Thread(target=alerts_loop, name="fleet-alerts", daemon=True).start()
    ctx.check_fleet_alerts, ctx.tank_cache = check_fleet_alerts, tank_cache

    @handler
    async def gas_limit_api(request: Request):
        u = logist_of(request)
        pct = num_or_none((await body(request)).get("pct"), "Предел заполнения, %", 100)
        if pct is None or pct < 50:
            raise Bad("Предел заполнения: от 50 до 100 %")
        was = max_pct()
        db.x("INSERT INTO kv(key, value) VALUES('gas_max_pct', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(pct),))
        if pct != was:
            log_change(u, "Настройки", "Предел заполнения цистерн", f"{fmt_num(was)} %", f"{fmt_num(pct)} %")
        return JSONResponse({"ok": True})

    # ---- баланс газа: базы и машины за месяц, т; что не сходится и почему
    @handler
    async def gas_balance_api(request: Request):
        stock_of(request)
        month, dens = report_month(request), density()
        start, end = month + "-01", gas_bases.next_month(month) + "-01"
        flow = gasflow.Flow(db, dens)
        base = gas_bases.period_report(db, dens, start, end, None, flow)
        t_ = lambda kg: None if kg is None else round(kg / 1000, 3)      # noqa: E731
        last = (datetime.fromisoformat(end) - timedelta(seconds=1)).isoformat(timespec="seconds")
        trucks = []
        for plate in sorted(set(flow.weighs) | set(flow.ops)):
            x = flow.truck_period(plate, start, last)
            if plate not in flow.gas_plates and not x["trailers"] and not flow.ops.get(plate):
                continue                      # обычная машина на весах, не газовоз
            if x["active"] or x["end"]:
                trucks.append({"plate": plate, "trailers": x["trailers"], "start_t": t_(x["start"]), "loaded_t": t_(x["loaded"]),
                               "refuel_t": t_(x["refuel"]), "sold_t": t_(x["unload"]), "returned_t": t_(x["return"]),
                               "diff_t": t_(x["diff"]), "end_t": t_(x["end"]), "weighed": x["weighed"], "checks": x["checks"]})
        keys = ("start_t", "loaded_t", "refuel_t", "sold_t", "returned_t", "diff_t", "end_t")
        total = {k: round(sum(x[k] or 0 for x in trucks), 3) for k in keys}
        loads, gaps = flow.loads()
        est = [{"ts": x["ts"], "plate": x["plate"], "trailer": x["trailer"], "t": t_(x["kg"]), "text": x["comment"]}
               for x in reversed(loads) if x["est"] and start <= x["ts"] < end]
        # слив на базу, записанный как продажа: клиента назвали именем базы
        names = {b["name"].casefold(): b for b in db.q("SELECT id, name FROM bases WHERE active=1")}
        wrong = []
        for r in db.q("SELECT u.id, u.ts, u.liters, u.plate, u.driver, c.name AS client FROM unloads u JOIN clients c ON c.id=u.client_id "
                      "WHERE u.deleted IS NULL AND u.ts>=? AND u.ts<? ORDER BY u.ts DESC", (start, end)):
            hit = next((b for n, b in names.items() if n in r["client"].casefold()), None)
            if hit:
                wrong.append({**r, "t": t_(r["liters"] * dens), "base_id": hit["id"], "base": hit["name"]})
        return JSONResponse({"month": month, "density": dens, "bases": base["bases"], "base_total": base["total"], "counts": base["counts"],
                             "trucks": trucks, "truck_total": total, "est": est,
                             "gaps": [g for g in gaps if start <= g["ts"] < end], "wrong": wrong,
                             "scale_base": next((b["name"] for b in db.q("SELECT name FROM bases WHERE scale=1 AND active=1")), "")})

    @handler
    async def unload_to_base(request: Request):
        """Водитель записал слив на базу как продажу клиенту: переносим запись в движение базы."""
        u = logist_of(request)
        rows = db.q("SELECT * FROM unloads WHERE id=? AND deleted IS NULL", (request.path_params["uid"],))
        if not rows:
            raise Bad("Выгрузка не найдена", 404)
        r = rows[0]
        base = db.q("SELECT * FROM bases WHERE id=? AND active=1", ((await body(request)).get("base_id"),))
        if not base:
            raise Bad("Выберите базу")
        if r["order_id"]:
            raise Bad("Эта выгрузка закрыла заказ клиента — это не слив на базу")
        if r["invoice"] == "done":
            raise Bad("По выгрузке уже выставлен счёт")
        kg = r["liters"] * density()
        title = unload_name(r)
        db.x("INSERT INTO base_moves(base_id,kind,liters,ts,plate,doc,comment,created,created_by,amount,unit,driver_id,op_id,kg) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (base[0]["id"], "return", r["liters"], r["ts"], r["plate"], "", "было записано как выгрузка", now_iso(),
              "водитель " + r["driver"], r["liters"], "l", r["driver_id"], "u:" + r["id"], round(kg, 1)))
        db.x("UPDATE unloads SET deleted=? WHERE id=?", (now_iso(), r["id"]))
        log_change(u, "Выгрузка", title, f"{care.num(r['liters'])} л, продажа", f"слив на базу {base[0]['name']}")
        return JSONResponse({"ok": True})

    @handler
    async def fleet_alert_seen(request: Request):
        logist_of(request)
        db.x("UPDATE fleet_alerts SET seen=1 WHERE id=?", (int(request.path_params["aid"]),))
        return JSONResponse({"ok": True})

    # ---- история назначений: кто на какой машине ездил, кто назначил, сколько рейсов и выгрузок за это время
    @handler
    async def assignments_api(request: Request):
        logist_of(request)
        start, end = period(request)
        did = request.query_params.get("driver")
        args: list = [end + "T23:59:59.999", start]
        sql = "SELECT * FROM assign_log WHERE at<=? AND (ended_at IS NULL OR ended_at>=?)"
        if did:
            sql += " AND driver_id=?"
            args.append(int(did))
        out = []
        now = datetime.now().isoformat(timespec="milliseconds")
        for r in db.q(sql + " ORDER BY at DESC LIMIT 2000", tuple(args)):
            upto = r["ended_at"] or now
            a_, b_ = str(r["at"])[:19], str(upto)[:19]
            trips = db.q("SELECT COUNT(*) AS n FROM weighings WHERE plate=? AND ts>=? AND ts<=? AND "
                         "(kind='departure' OR id IN (SELECT w2_id FROM trips WHERE w2_id IS NOT NULL))",
                         (r["plate"], a_, b_))[0]["n"]
            un = db.q("SELECT COUNT(*) AS n, COALESCE(SUM(liters), 0) AS l FROM unloads WHERE deleted IS NULL AND driver_id=? "
                      "AND plate=? AND ts>=? AND ts<=?", (r["driver_id"], r["plate"], a_, b_))[0]
            out.append({**r, "trips": trips, "unloads": un["n"], "liters": round(un["l"] or 0), "open": r["ended_at"] is None})
        drivers = db.q("SELECT DISTINCT driver_id AS id, driver AS name FROM assign_log ORDER BY driver")
        return JSONResponse({"rows": out, "drivers": drivers})

    @handler
    async def fleet_gas_api(request: Request):
        fleet_user = stock_of(request)
        if request.method == "POST":
            b = await body(request)
            plate = norm_plate(str(b.get("plate") or ""))[0]
            if len(plate) < 6:
                raise Bad("Укажите госномер")
            kind = b.get("kind") if b.get("kind") in ("", "trailer") else None   # None — как в справочнике
            raw = str("" if b.get("tank_l") is None else b.get("tank_l")).replace(",", ".").replace(" ", "").replace("\xa0", "")
            tank = None
            if raw and not b.get("remove"):
                try:
                    tank = float(raw)
                except ValueError as exc:
                    raise Bad("Объём цистерны: укажите литры") from exc
                if not 100 <= tank <= 100000:
                    raise Bad("Объём цистерны: от 100 до 100 000 л")
            veh = db.vehicle(plate) or {"plate": plate}
            if b.get("remove"):
                db.x("UPDATE vehicles SET gas_fleet=0 WHERE plate=?", (plate,))
                return JSONResponse({"ok": True, "plate": plate})
            if kind is None:
                kind = veh.get("kind") or ""
            if kind == "tractor" or (veh.get("kind") == "tractor" and kind == ""):
                raise Bad("Это тягач: газ у него в прицепе — добавьте прицеп-цистерну")
            veh.update({"kind": kind, "tank_l": round(tank) if tank else veh.get("tank_l"),
                        "model": text(b.get("model"), "Марка", 80, False) or veh.get("model") or ""})
            db.save_vehicle(veh | {"_who": fleet_user["name"] or fleet_user["login"]})
            db.x("UPDATE vehicles SET gas_fleet=1 WHERE plate=?", (plate,))
            return JSONResponse({"ok": True, "plate": plate})
        rows, choice = await fleet_rows()
        total = sum(r["liters"] for r in rows if r["liters"] is not None)
        # без датчика — расчётный остаток; машину с прицепом взвешивают вместе, её газ считаем один раз
        for wid in {r["calc_wid"] for r in rows if r["liters"] is None and r["calc_l"] is not None}:
            same = [r for r in rows if r["calc_wid"] == wid]
            total += max(0, same[0]["calc_l"] - sum(r["liters"] or 0 for r in same))
        return JSONResponse({"trucks": rows, "sensor": stv.ready(), "choice": choice,
                             "total_l": round(total), "max_pct": max_pct(),
                             "capacity_l": round(sum(r["tank_l"] or 0 for r in rows))})

    # ---- логист назначает водителю машину и прицеп: приложение водителя переключается на них само
    @handler
    async def driver_vehicle_api(request: Request):
        u = logist_of(request)
        if u["role"] == "manager":
            raise Bad("Машины назначает логист", 403)
        did = int(request.path_params["did"])
        d = db.q("SELECT * FROM drivers WHERE id=? AND active=1", (did,))
        if not d:
            raise Bad("Водитель не найден", 404)
        b = await body(request)
        plate = norm_plate(str(b.get("plate") or ""))[0]
        trailer = norm_plate(str(b.get("trailer") or ""))[0] if b.get("trailer") else ""
        if plate:
            veh = db.vehicle(plate)
            if not veh:
                raise Bad("Такой машины нет в справочнике")
            if veh.get("kind") == "trailer":
                raise Bad("Это прицеп — выберите машину")
            if veh.get("blocked"):
                raise Bad("Машина в стоп-листе")
            if trailer:
                tv = db.vehicle(trailer)
                if not tv or tv.get("kind") != "trailer":
                    raise Bad("Такого прицепа нет в справочнике")
                if trailer == plate:
                    raise Bad("Прицеп не может совпадать с машиной")
            # машину и прицеп не даём двум водителям сразу
            other = db.q("SELECT name FROM drivers WHERE id<>? AND active=1 AND as_plate=? AND as_at IS NOT NULL", (did, plate))
            if other:
                raise Bad(f"Машина {plate} уже назначена: {other[0]['name']}", 409)
            other = db.q("SELECT name FROM drivers WHERE id<>? AND active=1 AND as_trailer=? AND as_plate<>'' "
                         "AND as_at IS NOT NULL", (did, trailer)) if trailer else []
            if other:
                raise Bad(f"Прицеп {trailer} уже назначен: {other[0]['name']}", 409)
        else:
            trailer = ""
        now = datetime.now().isoformat(timespec="milliseconds")      # повторное назначение в ту же секунду — тоже новое
        who = u.get("name") or u["login"]
        db.x("UPDATE drivers SET as_plate=?, as_trailer=?, as_at=?, as_by=? WHERE id=?",
             (plate, trailer, now, who, did))      # без машины — снято сейчас
        end_assignment(db, did, now, who, "назначена другая машина" if plate else "снято логистом")
        if plate:
            db.x("INSERT INTO assign_log(driver_id, driver, plate, trailer, by, at) VALUES(?,?,?,?,?,?)",
                 (did, d[0]["name"], plate, trailer, who, now))
        if plate:
            push(did, "Вам назначена машина", plate + (f" + прицеп {trailer}" if trailer else ""))
        return JSONResponse({"ok": True, "plate": plate, "trailer": trailer})

    # ---- газ по машине: все операции с газом за период и остаток в цистерне после каждой
    @handler
    async def vehicle_gas_api(request: Request):
        stock_of(request)
        start, end = period(request)
        cars = [v["plate"] for v in db.vehicles() if v.get("kind") != "trailer"]
        plate = norm_plate(request.query_params.get("plate") or "")[0] or (cars[0] if cars else "")
        if not plate:
            return JSONResponse({"vehicles": cars, "plate": "", "rows": [], "totals": None})
        dens = density()
        # остаток на начало периода считаем от последних взвешиваний до него (до 3 суток назад)
        look = (datetime.fromisoformat(start) - timedelta(days=3)).strftime("%Y-%m-%d")
        b = end + "T23:59:59"
        ev = []
        for w in db.q("SELECT w.id, w.ts, w.kind, w.weight, w.trailer, w.trip_id, d.name AS driver, t.w1_id, t.w2_id, "
                      "t.gas_in, t.gas_out FROM weighings w LEFT JOIN trips t ON t.id=w.trip_id "
                      "LEFT JOIN drivers d ON d.id=w.driver_id WHERE w.plate=? AND w.ts>=? AND w.ts<=?", (plate, look, b)):
            if w["kind"] == "tare":
                continue
            kg = w["gas_in"] if w["w1_id"] == w["id"] else w["gas_out"] if w["w2_id"] == w["id"] else None
            ev.append({"ts": w["ts"], "type": w["kind"] or "weigh", "trailer": w.get("trailer") or "", "driver": w.get("driver") or "",
                       "title": {"arrival": "Приехал на базу", "departure": "Уехал с базы"}.get(w["kind"], "Взвешивание"),
                       "text": f"{w['weight']:g} кг на весах", "scale_l": round(kg / dens) if kg is not None else None,
                       "scale_kg": kg})
        lpg = {}
        if db.q("SELECT 1 FROM sqlite_master WHERE name='unload_lpg'"):
            lpg = {r["unload_id"]: r["pct"] for r in db.q("SELECT unload_id, pct FROM unload_lpg WHERE pct IS NOT NULL")}
        for u in db.q("SELECT u.id, u.ts, u.liters, u.trailer, u.driver, c.name AS client FROM unloads u "
                      "JOIN clients c ON c.id=u.client_id WHERE u.plate=? AND u.deleted IS NULL AND u.ts>=? AND u.ts<=?",
                      (plate, look, b)):
            ev.append({"ts": u["ts"], "type": "unload", "title": "Слил клиенту", "text": u["client"], "delta_l": -u["liters"],
                       "trailer": u["trailer"], "driver": u["driver"], "lpg_pct": lpg.get(u["id"])})
        for r in db.q("SELECT ts, liters, station, driver FROM refuels WHERE plate=? AND deleted IS NULL AND ts>=? AND ts<=?",
                      (plate, look, b)):
            ev.append({"ts": r["ts"], "type": "refuel", "title": "Долил газ", "text": r["station"], "delta_l": r["liters"],
                       "driver": r["driver"], "trailer": ""})
        for m in gas_bases.manual_moves(db, look, b, dens):
            if m["plate"] != plate or m["kind"] not in ("loading", "return"):
                continue
            by, back = m["created_by"] or "", m["kind"] == "return"
            ev.append({"ts": m["ts"], "type": m["kind"], "title": "Слил на базу" if back else "Залили на базе",
                       "text": m["base"] + (" (записал водитель)" if m["driver_id"] else " (записано вручную)"),
                       "delta_l": -m["liters"] if back else m["liters"], "driver": by[len("водитель "):] if m["driver_id"] else "", "trailer": ""})
        ev.sort(key=lambda e: e["ts"])
        bal, rows, opening, last_scale, started = None, [], None, None, False
        tot = {"loaded": 0.0, "refueled": 0.0, "unloaded": 0.0, "returned": 0.0, "diff": 0.0}
        for e in ev:
            shown = e["ts"] >= start
            if shown and not started:
                opening, started = bal, True
            if e.get("scale_l") is not None:
                if e["type"] == "departure" and last_scale is not None and shown:
                    e["delta_l"] = e["scale_l"] - last_scale           # залили на базе = по весам при выезде − при въезде
                    tot["loaded"] += max(0, e["delta_l"])
                if bal is not None and e["type"] != "departure":
                    e["diff_l"] = round(e["scale_l"] - bal)            # весы против расчёта по отметкам водителя
                    if shown:
                        tot["diff"] += e["diff_l"]
                bal = last_scale = e["scale_l"]
            elif e.get("delta_l") is not None:
                if bal is not None:
                    bal += e["delta_l"]
                if shown:
                    key = {"unload": "unloaded", "refuel": "refueled", "loading": "loaded", "return": "returned"}[e["type"]]
                    tot[key] += abs(e["delta_l"])
            e["balance_l"] = round(bal) if bal is not None else None
            if shown:
                rows.append(e)
        if not started:
            opening = bal
        totals = {"opening_l": round(opening) if opening is not None else None,
                  "closing_l": round(bal) if bal is not None else None,
                  "loaded_l": round(tot["loaded"]), "refueled_l": round(tot["refueled"]),
                  "unloaded_l": round(tot["unloaded"]), "returned_l": round(tot["returned"]), "through_l": round(tot["loaded"] + tot["refueled"]),
                  "diff_l": round(tot["diff"])}
        return JSONResponse({"vehicles": cars, "plate": plate, "from": start, "to": end, "rows": rows, "totals": totals})

    # ---- «Сегодня»: всё главное на одном экране
    def tomorrow_gas(bal: dict) -> dict:
        """Хватит ли газа на завтра: заявки amoCRM и заказы на завтра против остатка на базах."""
        day = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        leads = db.q("SELECT a.liters FROM amo_leads a LEFT JOIN orders o ON o.id=a.order_id WHERE a.day=? AND a.lost=0 "
                     "AND COALESCE(o.status,'') NOT IN ('done','failed')", (day,))
        own_ = db.q("SELECT liters FROM orders WHERE day=? AND status='new' AND amo_lead_id IS NULL", (day,))
        need = round(sum(x["liters"] or 0 for x in leads + own_))
        known = [b for b in bal["bases"] if b["count_ts"]]            # база без замера — остаток не известен
        have = round(sum(max(0, b["liters"]) for b in known))
        return {"day": day, "count": len(leads) + len(own_), "need_l": need, "have_l": have if known else None,
                "unknown": [b["name"] for b in bal["bases"] if not b["count_ts"]],
                "no_liters": sum(1 for x in leads + own_ if not x["liters"]),
                "short_l": max(0, need - have) if known else None}

    def attention(bal: dict) -> list[dict]:
        """«Требует внимания» на странице «Сегодня»: что случилось и в какой раздел идти."""
        out = []
        add = lambda tab, text_, bad=True: out.append({"tab": tab, "text": text_, "bad": bad})      # noqa: E731
        for o in overdue_orders()[:5]:
            add("notices", f"Не закрыт заказ за {parts.ru(o['day'])}: {o['client']}, {o['driver']}")
        for b in care.low_bases(db, bal["bases"]):
            add("bases", "Мало газа. " + b["text"])
        week = datetime.now() - timedelta(days=2)
        odd = [w for w in weighing_rows(week.strftime("%Y-%m-%d"), datetime.now().strftime("%Y-%m-%d")) if w["warn"]]
        for w in odd[:3]:
            add("weighings", f"Взвешивание {w['ts'][8:10]}.{w['ts'][5:7]} {w['ts'][11:16]}{', ' + w['plate'] if w['plate'] else ''}: {w['warn']}")
        if len(odd) > 3:
            add("weighings", f"Ещё подозрительных взвешиваний за 3 дня: {len(odd) - 3}")
        for a in fleet_alert_list()[:5]:
            add("notices", f"{a['plate']}: {a['text']}")
        for car in garage.vehicles(db):
            for x in car["repairs"]:
                if x["stands"]:
                    add("parts", f"{car['plate']} в ремонте" + (f" до {parts.ru(x['eta'])}" if x["eta"] else "") + f": {x['title']}", bool(x["late_days"]))
        for d in care.docs_soon(db)[:5]:
            add("docs", d["text"], d["left_days"] <= 7)
        n = lambda sql: db.q(sql)[0]["n"]      # noqa: E731
        for cnt, title in ((n("SELECT COUNT(*) AS n FROM unloads WHERE deleted IS NULL AND paid='no'"), "Не оплачено выгрузок"),
                           (n("SELECT COUNT(*) AS n FROM unloads WHERE deleted IS NULL AND invoice='pending'"), "Ждут счёта"),
                           (len(bad_legs()), "Расхождений с весами"), (len(failed_orders()), "Не выполнено заказов")):
            if cnt:
                add("notices", f"{title}: {cnt}")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        today_ = {d["id"] for d in open_days(datetime.now().strftime("%Y-%m-%d"))}
        for d in open_days(yesterday):
            if d["id"] not in today_:
                add("dispatch", f"{d['name']} не закрыл день вчера, {d['as_plate']} занята", False)
        return out

    @handler
    async def today_api(request: Request):
        logist_of(request)
        day = datetime.now().strftime("%Y-%m-%d")
        leads = db.q("SELECT a.lead_id, a.liters, o.status, o.go_at, o.here_at FROM amo_leads a "
                     "LEFT JOIN orders o ON o.id=a.order_id WHERE a.day=? AND a.lost=0", (day,))
        cnt = {"total": len(leads), "free": 0, "assigned": 0, "go": 0, "here": 0, "done": 0, "failed": 0}
        for x in leads:
            st_ = x["status"]
            if st_ in (None, "cancelled"):
                cnt["free"] += 1
            elif st_ == "done":
                cnt["done"] += 1
            elif st_ == "failed":
                cnt["failed"] += 1
            elif x["here_at"]:
                cnt["here"] += 1
            elif x["go_at"]:
                cnt["go"] += 1
            else:
                cnt["assigned"] += 1
        liters = {"plan": round(sum(x["liters"] or 0 for x in leads)),
                  "done": round(db.q("SELECT COALESCE(SUM(liters),0) AS s FROM unloads WHERE deleted IS NULL AND ts>=?",
                                     (day,))[0]["s"])}
        on_road = db.q("SELECT d.name, d.color, d.id, o.go_at, o.here_at, c.name AS client FROM orders o "
                       "JOIN drivers d ON d.id=o.driver_id JOIN clients c ON c.id=o.client_id "
                       "WHERE o.status='new' AND (o.go_at IS NOT NULL OR o.here_at IS NOT NULL) ORDER BY o.go_at")
        # мини-графики: заявки и слито по дням за 10 дней
        days10 = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(9, -1, -1)]
        by_leads = {r["day"]: r["n"] for r in db.q("SELECT day, COUNT(*) AS n FROM amo_leads WHERE lost=0 AND day>=? "
                                                     "GROUP BY day", (days10[0],))}
        by_l = {r["d"]: r["l"] for r in db.q("SELECT substr(ts,1,10) AS d, SUM(liters) AS l FROM unloads WHERE deleted IS NULL "
                                             "AND ts>=? GROUP BY d", (days10[0],))}
        series = {"days": days10, "leads": [by_leads.get(d, 0) for d in days10],
                  "liters": [round(by_l.get(d, 0) or 0) for d in days10]}
        bal = gas_bases.balances(db, density())
        return JSONResponse({"day": day, "leads": cnt, "liters": liters, "series": series,
                             "bases": bal, "attention": attention(bal), "tomorrow": tomorrow_gas(bal),
                             "on_road": [r | {"color": driver_color(r)} for r in on_road],
                             "notices": notice_count(None)})

    # ---- остатки газа на базах и движение газа через базы
    @handler
    async def bases_api(request: Request):
        if request.method == "POST":
            logist_of(request)
            b = await body(request)
            name = text(b.get("name"), "Название базы", 60)
            bid = b.get("id")
            clash = [r for r in db.q("SELECT id, name FROM bases") if r["name"].casefold() == name.casefold()]
            if clash and clash[0]["id"] != bid:
                raise Bad("Такая база уже есть", 409)
            if bid:
                if not db.q("SELECT 1 FROM bases WHERE id=?", (bid,)):
                    raise Bad("База не найдена", 404)
                db.x("UPDATE bases SET name=?, active=? WHERE id=?", (name, int(b.get("active", True) is not False), bid))
            else:
                bid = db.x("INSERT INTO bases(name) VALUES(?)", (name,))
            if "tanks" in b:
                try:
                    tanks = gas_bases.tank_list(b.get("tanks"))
                except ValueError as exc:
                    raise Bad("Ёмкости: укажите объёмы в литрах через запятую, например 30000, 85000") from exc
                if any(not 100 <= t <= 10_000_000 for t in tanks) or len(tanks) > 20:
                    raise Bad("Ёмкости: укажите объёмы в литрах через запятую, например 30000, 85000")
                db.x("UPDATE bases SET tanks=?, capacity_l=? WHERE id=?",
                     (", ".join(str(round(t)) for t in tanks), sum(tanks) or None, bid))
            elif "capacity_l" in b:
                cap = b.get("capacity_l")
                db.x("UPDATE bases SET tanks='' WHERE id=?", (bid,))
                try:
                    cap = float(str(cap).replace(",", ".").replace(" ", "")) if cap not in (None, "") else None
                except ValueError as exc:
                    raise Bad("Объём ёмкостей: укажите число литров") from exc
                if cap is not None and not 0 < cap <= 100_000_000:
                    raise Bad("Объём ёмкостей: укажите число литров")
                db.x("UPDATE bases SET capacity_l=? WHERE id=?", (cap, bid))
            if "low_t" in b:                         # предупредить, когда газа меньше, т (пусто — 15 % объёма)
                low = num_or_none(b.get("low_t"), "Предупредить, если осталось меньше, т", 100_000)
                db.x("UPDATE bases SET low_t=? WHERE id=?", (low, bid))
            if b.get("scale"):                       # весы АвтоВес — только на одной базе
                db.x("UPDATE bases SET scale=CASE WHEN id=? THEN 1 ELSE 0 END", (bid,))
            elif "scale" in b:
                db.x("UPDATE bases SET scale=0 WHERE id=?", (bid,))
            return JSONResponse({"ok": True, "id": bid})
        u = bases_viewer(request)
        only = own_bases(u)
        month = request.query_params.get("month") or datetime.now().strftime("%Y-%m")
        if month != "all" and not re.fullmatch(r"\d{4}-\d{2}", month):
            raise Bad("Некорректный месяц")
        dens = density()
        a, z = ("", "9999") if month == "all" else (month + "-01", month + "-31T23:59:59")
        names = {b["id"]: b["name"] for b in db.q("SELECT id, name FROM bases")}
        moves = gas_bases.manual_moves(db, a, z, dens) + \
            [x | {"base": names.get(x["base_id"], "")} for x in gas_bases.scale_loadings(db, dens, a, z)]
        if only is not None:
            moves = [m for m in moves if m["base_id"] in only]
        moves.sort(key=lambda m: m["ts"], reverse=True)
        moves = moves[:3000]
        for m in moves:                     # приход и отгрузка в газовозы — в тоннах (kg — для точности по весам)
            m["t"] = round(m.get("kg_x", m["kg"]) / 1000, 3)
            m.pop("kg_x", None)
            m["photo"] = bool(m.get("photo"))
            m["mine"] = m.get("created_by") == u["login"] and m["source"] == "manual"
        stats = gas_bases.month_stats(db, dens, month)
        if only is not None:
            stats["bases"] = [x for x in stats["bases"] if x["id"] in only]
            stats["total"] = {k: sum(x[k] for x in stats["bases"]) for k in ("received", "loaded", "delivered")}
        all_ = db.q("SELECT * FROM bases ORDER BY id")
        return JSONResponse({"now": gas_bases.balances(db, dens, only), "stats": stats,
                             "moves": moves, "kinds": gas_bases.KINDS, "density": dens,
                             "all": [b for b in all_ if only is None or b["id"] in only]})

    @handler
    async def base_move_api(request: Request):
        u = bases_viewer(request)
        if u["role"] == "stock":
            raise Bad("В кабинете остатков и движения только просмотр", 403)
        b = await body(request)
        kind = b.get("kind")
        if kind not in gas_bases.KINDS:
            raise Bad("Выберите, что записать")
        if u["role"] == "storekeeper" and kind != "receipt":
            raise Bad("Кладовщик вносит только приход газа", 403)
        base = db.q("SELECT * FROM bases WHERE id=? AND active=1", (b.get("base_id"),))
        if not base:
            raise Bad("Выберите базу")
        if own_bases(u) is not None and base[0]["id"] not in own_bases(u):
            raise Bad("Это не ваша база", 403)
        doc_jpg = photo_bytes(b.get("photo"), "накладной")
        unit = b.get("unit") or "l"
        try:
            amount = float(str(b.get("amount")).replace(",", ".").replace(" ", ""))
        except ValueError as exc:
            raise Bad("Количество: укажите число") from exc
        if amount != amount or abs(amount) > 10_000_000:
            raise Bad("Количество: укажите число")
        if kind != "adjust" and amount < 0 or (kind in ("receipt", "loading", "return") and amount == 0):
            raise Bad("Количество должно быть больше нуля")
        liters = {"l": amount, "kg": amount / density(), "t": amount * 1000 / density()}.get(unit)
        if liters is None:
            raise Bad("Единицы: литры, килограммы или тонны")
        ts = str(b.get("ts") or "")[:16]
        try:
            moment = datetime.fromisoformat(ts) if ts else datetime.now()
        except ValueError as exc:
            raise Bad("Некорректные дата и время") from exc
        plate = norm_plate(str(b.get("plate") or ""))[0] if b.get("plate") else ""
        if kind in ("loading", "return") and len(plate) < 6:
            raise Bad(("Отгрузка" if kind == "loading" else "Слив на базу") + ": укажите машину")
        if u["role"] == "storekeeper" and moment > datetime.now() + timedelta(minutes=10):
            raise Bad("Дата прихода ещё не наступила")
        mid = db.x("INSERT INTO base_moves(base_id,kind,liters,ts,plate,doc,comment,created,created_by,amount,unit,kg) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (base[0]["id"], kind, round(liters, 1), moment.isoformat(timespec="seconds"), plate,
                    text(b.get("doc"), "Документ", 60, False), text(b.get("comment"), "Комментарий", 200, False),
                    now_iso(), u["login"], amount, unit, round(liters * density(), 1)))
        if doc_jpg:
            rel = f"base_docs/{moment.strftime('%Y-%m')}/{mid}.jpg"
            f = Path(ctx.cfg["data_dir"]) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(doc_jpg)
            db.x("UPDATE base_moves SET photo=? WHERE id=?", (rel, mid))
        t_ = f"{care.num(round(liters * density() / 1000, 3))} т"
        log_change(u, "База", f"{base[0]['name']}: {gas_bases.KINDS[kind].lower()}", "", t_)
        if u["role"] == "storekeeper":
            ctx.ctrl.event(f"Кладовщик {u['name'] or u['login']}: приход на базу {base[0]['name']} "
                           f"{fmt_num(round(liters * density() / 1000, 3))} т")
        return JSONResponse({"ok": True, "id": mid, "liters": round(liters, 1)})

    @handler
    async def base_doc_photo(request: Request):
        u = bases_viewer(request, request.query_params.get("t", ""))
        rows = db.q("SELECT base_id, photo FROM base_moves WHERE id=?", (request.path_params["mid"],))
        rel = rows[0]["photo"] if rows else ""
        if rows and own_bases(u) is not None and rows[0]["base_id"] not in own_bases(u):
            raise Bad("Не найдено", 404)
        f = Path(ctx.cfg["data_dir"]) / rel
        if not rel or not re.fullmatch(r"base_docs/\d{4}-\d{2}/\d+\.jpg", rel) or not f.is_file():
            raise Bad("Не найдено", 404)
        return FileResponse(f)

    @handler
    async def base_move_delete(request: Request):
        u = bases_viewer(request)
        mid = request.path_params["mid"]
        row = db.q("SELECT * FROM base_moves WHERE id=? AND deleted IS NULL", (mid,))
        if not row:
            raise Bad("Запись не найдена", 404)
        if str(row[0].get("op_id") or "").startswith("cont:"):
            raise Bad("Это газ контейнера: измените или удалите запись в разделе «Контейнеры»")
        if u["role"] == "stock":
            raise Bad("В кабинете остатков и движения только просмотр", 403)
        if u["role"] == "storekeeper" and (row[0]["created_by"] != u["login"] or
                                           row[0]["created"] < (datetime.now() - timedelta(days=1)).isoformat()):
            raise Bad("Кладовщик удаляет только свои записи за последние сутки — остальное через логиста", 403)
        db.x("UPDATE base_moves SET deleted=? WHERE id=?", (now_iso(), mid))
        bn = db.q("SELECT name FROM bases WHERE id=?", (row[0]["base_id"],))
        log_change(u, "База", f"{bn[0]['name'] if bn else ''}: {gas_bases.KINDS[row[0]['kind']].lower()} за {parts.ru(row[0]['ts'])}",
                   f"{care.num(round(row[0]['liters'] * density() / 1000, 3))} т", "удалено")
        ctx.ctrl.event(f"Логист {u['login']}: удалена запись движения газа на базе")
        return JSONResponse({"ok": True})

    # ---- раздел «Контейнеры»
    @handler
    async def containers_api(request: Request):
        """Где контейнеры и вся их история; POST — добавить или изменить контейнер."""
        u = logist_of(request) if request.method == "POST" else stock_of(request)
        if request.method == "GET":
            containers.settle(db, density())
            return JSONResponse({"containers": containers.state(db), "moves": containers.moves(db),
                                 "bases": db.q("SELECT id, name, scale FROM bases WHERE active=1 ORDER BY id"),
                                 "drivers": db.q("SELECT id, name FROM drivers WHERE active=1 ORDER BY name")})
        b = await body(request)
        tare, tank = num_or_none(b.get("tare"), "Вес пустого, кг", 20000), num_or_none(b.get("tank_l"), "Объём, л", 60000)
        note = text(b.get("note"), "Примечание", 200, False)
        if b.get("id"):
            number = containers.norm(b.get("number"))
            other = db.q("SELECT id FROM containers WHERE number=? AND id<>?", (number, b["id"]))
            if other:
                raise Bad(f"Контейнер {number} уже есть в списке")
            if not 4 <= len(number) <= 15 or not re.search(r"\d", number):
                raise Bad("Номер контейнера: от 4 до 15 букв и цифр, например TCNU1234567")
            db.x("UPDATE containers SET number=? WHERE id=?", (number, b["id"]))
            cid = b["id"]
            for m in db.q("SELECT id FROM container_moves WHERE container_id=? AND deleted IS NULL", (cid,)):
                containers.sync_base(db, m["id"], density())
        else:
            cid = container_for({"number": b.get("number")}, u["login"])["id"]
        db.x("UPDATE containers SET tare=?, tank_l=?, note=? WHERE id=?", (tare, tank, note, cid))
        containers.settle(db, density())
        log_change(u, "Контейнер", containers.norm(b.get("number")), "", f"пустой {fmt_num(tare)} кг" if tare else "без веса пустого")
        return JSONResponse({"ok": True, "id": cid})

    @handler
    async def container_hide(request: Request):
        u = logist_of(request)
        rows = db.q("SELECT number FROM containers WHERE id=? AND active=1", (request.path_params["cid"],))
        if not rows:
            raise Bad("Контейнер не найден", 404)
        db.x("UPDATE containers SET active=0 WHERE id=?", (request.path_params["cid"],))
        log_change(u, "Контейнер", rows[0]["number"], "", "убран из списка")
        return JSONResponse({"ok": True})

    @handler
    async def container_move_api(request: Request):
        """Логист: записать перевозку, поправить газ и водителя, удалить."""
        u = logist_of(request)
        mid = request.path_params.get("mid")
        if not mid:
            return JSONResponse({"ok": True, "id": container_move(await body(request), "логист " + (u["name"] or u["login"]))})
        rows = db.q("SELECT m.*, c.number FROM container_moves m JOIN containers c ON c.id=m.container_id WHERE m.id=? AND m.deleted IS NULL", (mid,))
        if not rows:
            raise Bad("Запись не найдена", 404)
        m = rows[0]
        obj = f"{m['number']}: {containers.KINDS[m['kind']]} {m['driver']}, {parts.ru(m['ts'])}"
        show = lambda kg: "газ не указан" if kg is None else f"{care.num(round(kg / 1000, 3))} т"      # noqa: E731
        if request.method == "DELETE":
            container_drop(m)
            log_change(u, "Контейнер", obj, show(m["kg"]), "удалено")
            return JSONResponse({"ok": True})
        b = await body(request)
        who = db.q("SELECT id, name FROM drivers WHERE id=?", (b.get("driver_id"),))
        if not who:
            raise Bad("Выберите водителя")
        kg = tonnes_kg(b.get("tonnes"))
        # не меняли посчитанное по весам — пусть и дальше считается само
        hand = kg is not None and not (m["src"] == "scale" and kg == m["kg"])
        db.x("UPDATE container_moves SET driver_id=?, driver=?, kg=?, src=? WHERE id=?",
             (who[0]["id"], who[0]["name"], kg, "hand" if hand else "scale" if kg is not None else "", mid))
        containers.sync_base(db, mid, density())
        containers.settle(db, density(), mid=mid)
        log_change(u, "Контейнер", obj, f"{m['driver']}, {show(m['kg'])}", f"{who[0]['name']}, {show(kg)}")
        return JSONResponse({"ok": True})

    # ---- дозаправки цистерн газом: точки заправки и учёт по дням
    def refuel_rows(start: str, end: str) -> list[dict]:
        rows = db.q("SELECT * FROM refuels WHERE deleted IS NULL AND ts>=? AND ts<=? ORDER BY ts DESC",
                    (start, end + "T23:59:59"))
        for r in rows:
            r["doc_photo"] = bool(r.get("doc_photo"))
        return rows

    @handler
    async def stations_api(request: Request):
        logist_of(request)
        if request.method == "POST":
            b = await body(request)
            name = text(b.get("name"), "Название точки", 120)
            f = (name, text(b.get("address"), "Адрес", 300, False), int(b.get("active", True) is not False))
            clash = [r for r in db.q("SELECT id, name FROM fuel_stations") if r["name"].casefold() == name.casefold()]
            sid = b.get("id")
            if clash and clash[0]["id"] != sid:
                raise Bad("Такая точка уже есть", 409)
            if sid:
                if not db.q("SELECT 1 FROM fuel_stations WHERE id=?", (sid,)):
                    raise Bad("Точка не найдена", 404)
                db.x("UPDATE fuel_stations SET name=?, address=?, active=? WHERE id=?", (*f, sid))
            else:
                sid = db.x("INSERT INTO fuel_stations(name, address, active) VALUES(?,?,?)", f)
            return JSONResponse({"ok": True, "id": sid})
        return JSONResponse(db.q("SELECT * FROM fuel_stations ORDER BY active DESC, name"))

    @handler
    async def refuels_api(request: Request):
        u = logist_of(request)
        if request.method == "POST":
            # водитель забыл записать дозаправку — логист вносит её за него задним числом
            b = await body(request)
            drv = db.q("SELECT * FROM drivers WHERE id=?", (b.get("driver_id"),))
            if not drv:
                raise Bad("Выберите водителя")
            if not b.get("ts"):
                raise Bad("Укажите, когда была дозаправка")
            note = text(b.get("comment"), "Комментарий", 160, False)
            rid = "l" + secrets.token_hex(8)
            unit_t = b.get("unit", "t") == "t"
            apply_refuel(drv[0], {"id": rid, "plate": b.get("plate"), "station_id": b.get("station_id") or None,
                                  "at": b.get("ts"), "comment": "внёс логист " + u["login"] + (": " + note if note else ""),
                                  **({"tonnes": b.get("amount")} if unit_t else {"liters": b.get("amount")})})
            ctx.ctrl.event(f"Логист {u['login']}: дозаправка за водителя {drv[0]['name']}")
            r_ = db.q("SELECT * FROM refuels WHERE id=?", (rid,))[0]
            log_change(u, "Дозаправка", f"{r_['plate']}, {drv[0]['name']}, {parts.ru(r_['ts'])}", "", f"{care.num(r_['liters'])} л")
            return JSONResponse({"ok": True, "id": rid})
        start, end = period(request)
        rows = refuel_rows(start, end)
        by_day: dict[str, dict] = {}
        for r in rows:
            e = by_day.setdefault(r["ts"][:10], {"day": r["ts"][:10], "liters": 0.0, "count": 0, "drivers": {}})
            e["liters"] += r["liters"]
            e["count"] += 1
            e["drivers"][r["driver"]] = round(e["drivers"].get(r["driver"], 0) + r["liters"], 2)
        days = [{**e, "liters": round(e["liters"], 2)} for e in sorted(by_day.values(), key=lambda x: x["day"], reverse=True)]
        return JSONResponse({"refuels": rows, "days": days, "total": round(sum(r["liters"] for r in rows), 2)})

    @handler
    async def refuel_delete(request: Request):
        u = logist_of(request)
        rid = request.path_params["rid"]
        r_ = db.q("SELECT * FROM refuels WHERE id=? AND deleted IS NULL", (rid,))
        if not r_:
            raise Bad("Заправка не найдена", 404)
        db.x("UPDATE refuels SET deleted=? WHERE id=?", (now_iso(), rid))
        log_change(u, "Дозаправка", f"{r_[0]['plate']}, {r_[0]['driver']}, {parts.ru(r_[0]['ts'])}", f"{care.num(r_[0]['liters'])} л", "удалена")
        ctx.ctrl.event(f"Логист {u['login']}: заправка удалена")
        return JSONResponse({"ok": True})

    # ---- заявки из amoCRM: логист выбирает водителя, заявка уходит заказом в приложение
    def amo_client(lead: dict) -> dict:
        """Клиент заявки: по контакту amoCRM, иначе по имени; новый клиент — частное лицо."""
        name = (lead["client"] or lead["name"] or f"Сделка {lead['lead_id']}")[:120]
        rows = db.q("SELECT * FROM clients WHERE amo_contact_id=?", (lead["contact_id"],)) if lead["contact_id"] else []
        if not rows:
            rows = [r for r in db.q("SELECT * FROM clients") if r["name"].casefold() == name.casefold()]
        mgr = db.q("SELECT id FROM logists WHERE role='manager' AND active=1 AND name=?",
                   (lead["manager"],)) if lead["manager"] else []
        mgr_id = mgr[0]["id"] if mgr else None
        if rows:
            cid = rows[0]["id"]
            db.x("UPDATE clients SET amo_contact_id=COALESCE(?, amo_contact_id), phone=CASE WHEN ?<>'' THEN ? ELSE phone END, "
                 "active=1, manager_id=COALESCE(manager_id, ?) WHERE id=?",
                 (lead["contact_id"], lead["phone"], lead["phone"], mgr_id, cid))
        else:
            cid = db.x("INSERT INTO clients(name, private, reviewed, manager, manager_id, phone, amo_contact_id) "
                       "VALUES(?,1,1,?,?,?,?)", (name, lead["manager"][:120], mgr_id, lead["phone"], lead["contact_id"]))
        return db.q("SELECT * FROM clients WHERE id=?", (cid,))[0]

    def amo_note(lead: dict) -> str:
        parts = (["Тел.: " + lead["phone"]] if lead["phone"] else []) + \
                ([lead["conditions"]] if lead["conditions"] else []) + \
                (["Менеджер: " + lead["manager"]] if lead["manager"] else [])
        note = ""
        for p in parts:
            p = p.strip().rstrip(".")
            note += ("" if not note else " " if note[-1] in "!?" else ". ") + p
        return note if len(note) <= 300 else note[:299] + "…"

    def amo_address(lead: dict) -> str:
        return lead["address"] or ", ".join(x for x in (lead["district"], lead["highway"]) if x)[:300]

    def amo_order(lead: dict) -> dict | None:
        rows = db.q("SELECT o.*, c.name AS client FROM orders o JOIN clients c ON c.id=o.client_id WHERE o.id=?",
                    (lead["order_id"],)) if lead["order_id"] else []
        return rows[0] if rows else None

    def amo_cancel(order: dict, why: str):
        db.x("UPDATE orders SET status='cancelled', closed=? WHERE id=?", (now_iso(), order["id"]))
        push(order["driver_id"], "Заказ отменён", f"{order['client']}: {why}")

    def amo_assign(lead_id: int, driver_id, login: str):
        rows = db.q("SELECT * FROM amo_leads WHERE lead_id=?", (lead_id,))
        if not rows:
            raise Bad("Заявка не найдена", 404)
        lead, order = rows[0], amo_order(rows[0])
        if order and order["status"] == "done":
            raise Bad("Заявка уже выполнена")
        if not driver_id:
            if order and order["status"] == "new":
                amo_cancel(order, "заказ снят логистом")
            return None
        if lead["lost"] or not lead["day"]:
            raise Bad("Сделка закрыта в amoCRM или в ней нет даты доставки")
        driver = db.q("SELECT * FROM drivers WHERE id=? AND active=1", (driver_id,))
        if not driver:
            raise Bad("Выберите водителя")
        if not driver[0]["login"]:
            raise Bad("У водителя нет входа в приложение: задайте логин и пароль во вкладке «Водители»")
        if not lead["liters"]:
            raise Bad("В сделке amoCRM не указаны литры")
        oid = save_order(amo_client(lead), amo_address(lead), liters_value(lead["liters"]), driver[0]["id"], lead["day"],
                         amo_note(lead), order["id"] if order else None, login, lead["phone"], lead_id)
        db.x("UPDATE amo_leads SET order_id=? WHERE lead_id=?", (oid, lead_id))
        return oid

    def amo_lead_changed(lead_id: int):
        """Сделку изменили в amoCRM: заказ у водителя обновляется, закрытая сделка снимает заказ."""
        rows = db.q("SELECT * FROM amo_leads WHERE lead_id=?", (lead_id,))
        order = amo_order(rows[0]) if rows else None
        if not order or order["status"] != "new":
            return
        lead = rows[0]
        if lead["lost"] or not lead["day"] or not lead["liters"]:
            amo_cancel(order, "сделка закрыта в amoCRM")
            return
        save_order(amo_client(lead), amo_address(lead), liters_value(lead["liters"]), order["driver_id"], lead["day"],
                   amo_note(lead), order["id"], "amoCRM", lead["phone"], lead_id, quiet=True)

    amo.on_lead = amo_lead_changed
    amo.start()

    @handler
    async def amo_leads(request: Request):
        logist_of(request)
        day = request.query_params.get("day") or datetime.now().strftime("%Y-%m-%d")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise Bad("Некорректная дата")
        rows = db.q("SELECT a.*, o.status AS order_status, o.driver_id, o.reason, o.go_at, o.here_at, d.name AS driver, "
                    "d.color AS dcolor, un.liters AS fact, un.id AS unload_id, (un.seal_photo<>'') AS seal_photo, "
                    "un.paid, un.seal, un.warranty, un.plate AS fact_plate, ul.pct AS lpg_pct FROM amo_leads a LEFT JOIN orders o ON o.id=a.order_id LEFT JOIN drivers d ON d.id=o.driver_id "
                    "LEFT JOIN unloads un ON un.id=o.unload_id LEFT JOIN unload_lpg ul ON ul.unload_id=un.id WHERE a.day=? AND a.lost=0 "
                    "ORDER BY a.base, a.district='', a.district, a.highway, a.lead_id", (day,))
        drivers = []
        for d in db.q("SELECT * FROM drivers WHERE active=1 AND login<>'' ORDER BY name"):
            plate, trailer = combo_of(d)
            tank = stv.tanks(plate, trailer)
            road = road_now(plate)
            drivers.append({"id": d["id"], "name": d["name"], "plate": plate, "trailer": trailer, "color": driver_color(d),
                            "assigned": assigned_of(d),
                            "tank_l": tank.get("прицеп") or tank.get("машина"),
                            "left_l": road["left_l"] if road else None})
        plates = {d["id"]: d["plate"] for d in drivers}
        s_ = amo.public()
        for r in rows:
            r["plate"] = (r.pop("fact_plate") or plates.get(r["driver_id"], "")) if r["order_status"] == "done" \
                else plates.get(r["driver_id"], "") if r["order_status"] == "new" else ""
            r.pop("fact_plate", None)
            dcolor = r.pop("dcolor", None)
            r["color"] = driver_color({"id": r["driver_id"], "color": dcolor}) \
                if r["driver_id"] and r["order_status"] in ("new", "done") else ""
            r["url"] = f"https://{s_['domain']}/leads/detail/{r['lead_id']}" if s_["domain"] else ""
        days = db.q("SELECT day, COUNT(*) AS n, SUM(CASE WHEN order_id IS NULL THEN 1 ELSE 0 END) AS free FROM amo_leads "
                    "WHERE lost=0 AND day BETWEEN date(?, '-7 day') AND date(?, '+14 day') GROUP BY day ORDER BY day",
                    (day, day))
        return JSONResponse({"day": day, "leads": rows, "drivers": drivers, "days": days,
                             "amo": {k: s_[k] for k in ("enabled", "ready", "domain", "last_sync", "last_error", "last_count")}})

    @handler
    async def amo_assign_api(request: Request):
        u = logist_of(request)
        b = await body(request)
        try:
            lead_id = int(b.get("lead_id"))
            driver_id = int(b["driver_id"]) if b.get("driver_id") not in (None, "", 0) else None
        except (TypeError, ValueError) as exc:
            raise Bad("Некорректная заявка или водитель") from exc
        oid = await asyncio.get_running_loop().run_in_executor(None, amo_assign, lead_id, driver_id, u["login"])
        return JSONResponse({"ok": True, "order_id": oid})

    @handler
    async def amo_sync_api(request: Request):
        logist_of(request)
        if not amo.ready():
            raise Bad("amoCRM не подключён: попросите администратора открыть «Подключения → amoCRM»")
        try:
            res = await asyncio.get_running_loop().run_in_executor(None, amo.sync)
        except AmoError as ex:
            raise Bad(str(ex), 502) from ex
        return JSONResponse({"ok": True, "count": res["count"], "changed": res["changed"]})

    @handler
    async def amo_settings_api(request: Request):
        admin_of(request)
        if request.method == "POST":
            b = await body(request)
            cur = amo.settings()
            try:
                new = {"enabled": bool(b.get("enabled")), "domain": clean_domain(b.get("domain"))}
            except AmoError as ex:
                raise Bad(str(ex)) from ex
            if b.get("token"):
                new["token"] = text(b["token"], "Ключ доступа", 4000).replace(" ", "")
            for key, lo, hi in (("interval_min", 1, 120), ("days_back", 1, 365)):
                if b.get(key) not in (None, ""):
                    try:
                        val = int(str(b[key]).strip())
                    except ValueError as exc:
                        raise Bad("Укажите целое число") from exc
                    if not lo <= val <= hi:
                        raise Bad(f"Значение должно быть от {lo} до {hi}")
                    new[key] = val
            if "pipeline_id" in b:
                try:
                    new["pipeline_id"] = int(b.get("pipeline_id") or 0)
                except (TypeError, ValueError) as exc:
                    raise Bad("Некорректная воронка") from exc
            if isinstance(b.get("fields"), dict):
                fields = {}
                for role, _ in AMO_ROLES:
                    v = b["fields"].get(role)
                    if v not in (None, "", 0):
                        try:
                            fields[role] = int(v)
                        except (TypeError, ValueError) as exc:
                            raise Bad("Некорректное поле amoCRM") from exc
                if new["enabled"] and not fields.get("day"):
                    raise Bad("Выберите поле «Дата доставки»: без него заявки не разложить по дням")
                new["fields"] = fields
            amo.save(new)
            # Первое подключение: поля угадываются по названиям, их можно поправить
            if not amo.settings()["fields"] and amo.settings()["token"] and amo.settings()["domain"]:
                try:
                    meta = await asyncio.get_running_loop().run_in_executor(None, amo.meta)
                    amo.save({"fields": meta["guess"]})
                except AmoError:
                    pass
            if cur.get("token") != amo.settings()["token"] or cur.get("domain") != amo.settings()["domain"]:
                amo.save({"last_error": ""})
            if b.get("new_hook_secret"):
                amo.save({"hook_secret": ""})      # старый адрес вебхука перестанет работать
        return JSONResponse(amo.public() | {"hook_url": hook_url(request)})

    def hook_url(request: Request) -> str:
        """Адрес вебхука для amoCRM: тот же сайт, через который администратор открыл кабинет."""
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        return f"{proto}://{host}/api/amocrm/hook/{amo.hook_secret()}"

    @handler
    async def amo_hook(request: Request):
        """Вебхук amoCRM: сделка добавлена, изменена, сменила этап или удалена."""
        if not amo.check_secret(request.path_params["secret"]):
            logging.getLogger("amocrm").warning(
                "amoCRM вебхук отклонён: неверный адрес (секрет). Скопируйте адрес заново из «Подключения → amoCRM»")
            raise Bad("Не найдено", 404)
        raw = await request.body()
        if len(raw) > 5_000_000:
            raise Bad("Слишком большой запрос", 413)
        try:
            n = amo.hook(raw)
        except AmoError as ex:
            logging.getLogger("amocrm").warning("amoCRM вебхук отклонён: %s", ex)
            raise Bad(str(ex), 403) from ex
        return JSONResponse({"ok": True, "leads": n})

    @handler
    async def amo_meta_api(request: Request):
        admin_of(request)
        try:
            meta = await asyncio.get_running_loop().run_in_executor(None, amo.meta)
        except AmoError as ex:
            raise Bad(str(ex), 502) from ex
        return JSONResponse(meta)

    # ---- Ставтрэк: топливо по ДУТ
    def admin_of(request: Request) -> dict:
        u = staff(request)
        if u["role"] != "admin":
            raise Bad("Доступно только администратору", 403)
        return u

    @handler
    async def stavtrack_api(request: Request):
        admin_of(request)
        if request.method == "POST":
            b = await body(request)
            new = {"enabled": bool(b.get("enabled")), "email": text(b.get("email"), "Логин", 200, False)}
            url = text(b.get("url"), "Адрес API", 300)
            if not re.match(r"^https?://[^\s/]+", url):
                raise Bad("Адрес API: укажите полный адрес, например https://wiafleet.online/api")
            new["url"] = url
            if b.get("password"):
                new["password"] = text(b["password"], "Пароль", 200)
            for key, lo, hi in (("fuel_density", 0.6, 1.0), ("max_age_min", 1, 1440), ("fuel_in_tare_l", 0, 3000)):
                if key == "fuel_in_tare_l" and b.get(key) in (None, ""):
                    continue
                try:
                    val = float(str(b.get(key)).replace(",", "."))
                except ValueError as exc:
                    raise Bad("Укажите число") from exc
                if not lo <= val <= hi:
                    raise Bad(f"Значение должно быть от {lo} до {hi}")
                new[key] = val
            if "lpg_words" in b:
                new["lpg_words"] = text(b.get("lpg_words"), "Слова датчиков СУГ", 300, False)
            if "fuel_names" in b:
                new["fuel_names"] = text(b.get("fuel_names"), "Датчики топлива", 300, False)
            stv.save(new)
            threading.Thread(target=stv.repair_old_fuel_quietly, name="stavtrack-repair", daemon=True).start()
            if "fuel_in_tare_l" in new:            # пересчитать газ в рейсах с учтённым топливом
                for t in db.q("SELECT id FROM trips WHERE fuel1_l IS NOT NULL OR fuel2_l IS NOT NULL"):
                    db.recalc_gas(t["id"])
        s_ = stv.settings()
        return JSONResponse({k: v for k, v in s_.items() if k != "password"} | {"password_set": bool(s_["password"])})

    @handler
    async def stavtrack_check(request: Request):
        """Проверка связи: какие машины привязаны и что сейчас показывает ДУТ."""
        admin_of(request)
        loop = asyncio.get_running_loop()

        def work():
            devs = stv.devices()
            all_pos = stv.positions()
            rows = []
            for v in db.vehicles():
                f = stv.fuel(v["plate"])
                dev = stv.device_for(v["plate"])
                if v.get("kind") == "trailer" and not dev:
                    continue                 # бочки без своего трекера в проверке не показываем
                note = "" if v.get("kind") == "trailer" and "топливного" in f["note"] else f["note"]
                rows.append({"plate": v["plate"], "kind": v.get("kind") or "", "device": f.get("device") or "",
                             "device_id": dev["id"] if dev else None, "liters": f["liters"],
                             "age_s": f["age_s"], "note": note,
                             "parts": [{"name": p["name"], "value": p["value"], "use": p["use"], "why": p["why"]}
                                       for p in f.get("parts") or []],
                             "readings": stv.readings(dev["id"], all_pos.get(dev["id"])) if dev else [],
                             "sensors": sorted(str(k) for k in (f.get("raw") or {}))[:30],
                             "linked": bool(db.q("SELECT 1 FROM st_links WHERE plate=?", (v["plate"],)))})
            return {"devices": devs, "vehicles": rows}
        try:
            return JSONResponse(await loop.run_in_executor(None, work))
        except StError as ex:
            raise Bad(str(ex), 502) from ex

    def plate_guess(name: str) -> str:
        clean = re.sub(r"[\s\-_]+", "", name).upper().translate(str.maketrans("ABEKMHOPCTYX", "АВЕКМНОРСТУХ"))
        found = re.search(r"[А-Я]\d{3}[А-Я]{2}\d{2,3}|[А-Я]{2}\d{6,7}", clean)
        return norm_plate(found.group(0))[0] if found else ""

    @handler
    async def stavtrack_import(request: Request):
        """Загрузка машин из Ставтрэка в справочник ТС."""
        admin_of(request)
        loop = asyncio.get_running_loop()
        try:
            devs = await loop.run_in_executor(None, stv.devices)
        except StError as ex:
            raise Bad(str(ex), 502) from ex
        if request.method == "GET":
            # машину удалили из справочника, а привязка осталась — устройство снова предлагаем загрузить
            linked = {r["device_id"] for r in db.q("SELECT device_id FROM st_links WHERE plate IN (SELECT plate FROM vehicles)")}
            auto = set()
            for v in db.vehicles():
                d = stv.device_for(v["plate"])
                if d:
                    auto.add(d["id"])
            return JSONResponse([{"device_id": d["id"], "name": d["name"], "plate": plate_guess(d["name"])}
                                 for d in devs if d["id"] not in linked and d["id"] not in auto])
        items = (await body(request)).get("items")
        if not isinstance(items, list) or not items:
            raise Bad("Отметьте хотя бы одну машину")
        known = {d["id"] for d in devs}
        added = 0
        for it in items:
            plate = norm_plate(str(it.get("plate") or ""))[0]
            if len(plate) < 6:
                raise Bad(f"Укажите госномер для «{it.get('name') or it.get('device_id')}»")
            if it.get("device_id") not in known:
                raise Bad("Устройство не найдено в Ставтрэке")
            if not db.vehicle(plate):        # существующую машину не трогаем, только привязываем
                db.save_vehicle({"plate": plate, "kind": it.get("kind") if it.get("kind") in ("tractor", "trailer") else "",
                                 "model": " ".join(str(it.get("name") or "").split())[:60]})
                added += 1
            db.x("INSERT INTO st_links(plate, device_id) VALUES(?,?) "
                 "ON CONFLICT(plate) DO UPDATE SET device_id=excluded.device_id", (plate, it["device_id"]))
        # машины, которые уже были в справочнике и совпали с устройством по госномеру, привязываем насовсем
        linked = len(items)
        for v in db.vehicles():
            if not db.q("SELECT 1 FROM st_links WHERE plate=?", (v["plate"],)):
                d = stv.device_for(v["plate"])
                if d:
                    db.x("INSERT INTO st_links(plate, device_id) VALUES(?,?)", (v["plate"], d["id"]))
                    linked += 1
        return JSONResponse({"ok": True, "added": added, "linked": linked})

    @handler
    async def stavtrack_link(request: Request):
        admin_of(request)
        b = await body(request)
        plate = text(b.get("plate"), "Машина", 20)
        if b.get("device_id"):
            db.x("INSERT INTO st_links(plate, device_id) VALUES(?,?) "
                 "ON CONFLICT(plate) DO UPDATE SET device_id=excluded.device_id", (plate, int(b["device_id"])))
        else:
            db.x("DELETE FROM st_links WHERE plate=?", (plate,))
        return JSONResponse({"ok": True})

    # ---- карта: где сейчас машины
    def places():
        s_ = routing.settings()
        return {"clients": db.q("SELECT name, address, lat, lon, geo_precision FROM clients "
                                "WHERE active=1 AND lat IS NOT NULL"),
                "base": {"lat": s_["base_lat"], "lon": s_["base_lon"]} if s_["base_lat"] is not None else None}

    @handler
    async def map_api(request: Request):
        logist_of(request)
        loop = asyncio.get_running_loop()
        today = datetime.now().strftime("%Y-%m-%dT00:00:00")

        def work():
            all_pos = stv.positions()
            vehicles, unlinked = [], []
            for v in db.vehicles():
                if v.get("kind") == "trailer":
                    continue
                dev = stv.device_for(v["plate"])
                pos = all_pos.get(dev["id"]) if dev else None
                if not dev or not pos or pos.get("latitude") is None:
                    unlinked.append(v["plate"])
                    continue
                f = stv.fuel_of(dev, pos)
                # Кто на машине: водитель последнего взвешивания или последней выгрузки
                last = db.q("SELECT driver_id, trailer, ts FROM (SELECT driver_id, trailer, ts FROM weighings WHERE plate=? "
                            "AND driver_id IS NOT NULL UNION ALL SELECT driver_id, trailer, ts FROM unloads WHERE plate=? "
                            "AND deleted IS NULL) ORDER BY ts DESC LIMIT 1", (v["plate"], v["plate"]))
                driver = db.driver(last[0]["driver_id"]) if last else None
                done = db.q("SELECT COALESCE(SUM(liters),0) AS l, COUNT(*) AS n FROM unloads WHERE plate=? "
                            "AND deleted IS NULL AND ts>=?", (v["plate"], today))[0]
                orders = db.q("SELECT c.name AS client, o.address, o.liters FROM orders o JOIN clients c ON c.id=o.client_id "
                              "WHERE o.driver_id=? AND o.status='new' ORDER BY o.day, o.pos, o.id",
                              (driver["id"],)) if driver else []
                trailer = (last[0]["trailer"] or "") if last else ""
                trailer_sensors = []
                if trailer:                  # у бочки может быть свой трекер с датчиком уровня
                    tdev = stv.device_for(trailer)
                    if tdev and tdev["id"] != dev["id"]:
                        trailer_sensors = stv.readings(tdev["id"], all_pos.get(tdev["id"]))
                road = road_now(v["plate"])
                vehicles.append({
                    "plate": v["plate"], "device": dev["name"], "device_id": dev["id"],
                    "lat": pos["latitude"], "lon": pos["longitude"], "gps_valid": pos.get("valid"),
                    "sensors": stv.readings(dev["id"], pos), "trailer_sensors": trailer_sensors,
                    "speed": round(pos.get("speed") or 0), "course": pos.get("course"), "address": pos.get("address") or "",
                    "time": pos.get("deviceTime"), "age_s": f["age_s"],
                    "stale": f["age_s"] is None or f["age_s"] > 30 * 60, "fuel": f["liters"],
                    "driver": driver["name"] if driver else "", "trailer": trailer,
                    "today_l": round(done["l"], 2), "today_n": done["n"], "orders": orders,
                    "gas_left_l": road["left_l"] if road else None})
            return {"configured": True, "vehicles": vehicles, "unlinked": unlinked, "error": None}

        if not stv.ready():
            return JSONResponse({"configured": False, "vehicles": [], "unlinked": [], "error": None, **places()})
        try:
            return JSONResponse({**(await loop.run_in_executor(None, work)), **places()})
        except StError as ex:
            return JSONResponse({"configured": True, "vehicles": [], "unlinked": [], "error": str(ex), **places()})

    # ---- взвешивания с фото
    def weighing_rows(start: str, end: str, limit: int = 500) -> list[dict]:
        rows = db.q("SELECT w.*, d.name AS driver, f.liters AS fuel, f.note AS fuel_note, f.lpg AS lpg, "
                    "t.w1_id, t.w2_id, t.gas_in, t.gas_out, t.fuel1_l, t.fuel2_l FROM weighings w "
                    "LEFT JOIN drivers d ON d.id=w.driver_id LEFT JOIN weigh_fuel f ON f.weighing_id=w.id "
                    "LEFT JOIN trips t ON t.id=w.trip_id "
                    "WHERE w.ts>=? AND w.ts<=? ORDER BY w.ts DESC, w.id DESC LIMIT ?", (start, end + "T23:59:59", limit))
        dens = density()
        cars = {v["plate"]: v for v in db.vehicles()}
        out = []
        for w in rows:
            plate, trailer = w["plate"], w.get("trailer") or ""
            side = "in" if w.get("w1_id") == w["id"] else "out" if w.get("w2_id") == w["id"] else None
            kg = w.get("gas_" + side) if side else None              # газ по весам: за вычетом тары и топлива по ДУТ
            # топливо, вычтенное из газа: при взвешивании или (нет связи со Ставтрэком) с соседнего взвешивания
            used = w.get("fuel1_l" if side == "in" else "fuel2_l") if side else None
            lpg = json.loads(w["lpg"]) if w.get("lpg") else []
            tanks = stv.tanks(plate, trailer) if plate else {}
            by_sensor = care.sensor_kg(lpg, tanks, dens, lpg_pct) if lpg and kg is not None else None
            warn = "" if w.get("kind") == "tare" and plate else care.weigh_warning(
                plate=plate, trailer=trailer, vehicle=cars.get(plate), gas_kg=kg, density=dens, fuel_counted=used is not None,
                tank_l=sum(tanks.values()) or None, by_sensor=by_sensor)
            out.append({
                # кому из сцепки не записана тара (пустой вес) — без неё газ по весам не посчитать
                "no_tare": [p for p in (plate, trailer) if p and not (cars.get(p) or {}).get("tare")] if plate else [],
                "id": w["id"], "ts": w["ts"], "plate": plate, "trailer": trailer, "weight": w["weight"],
                "kind": w.get("kind") or "", "source": w.get("source") or "", "driver": w.get("driver") or "",
                "driver_id": w.get("driver_id"), "fuel": w.get("fuel"), "fuel_note": w.get("fuel_note") or "", "fuel_used": used,
                "gas": None if kg is None else {"kg": kg, "l": round(kg / dens), "fuel_counted": used is not None},
                "sensor_kg": by_sensor, "sensor_diff": None if by_sensor is None else round(kg - by_sensor), "warn": warn,
                "lpg": lpg, "lpg_pct": lpg_pct(lpg, tanks) if lpg else None, "snapshots": w["snapshots"] or ""})
        return out

    @handler
    async def weighings_api(request: Request):
        logist_of(request)
        start, end = period(request)
        tok = bearer(request)
        rows = weighing_rows(start, end)
        for w in rows:
            w["photos"] = [f"/api/logist/photo/{x}?t={tok}" for x in w.pop("snapshots").split(";") if x]
        return JSONResponse(rows)

    @handler
    async def weighing_fix(request: Request):
        """Логист исправляет взвешивание: номер, прицеп, водителя, «приехал / уехал». Сам вес не меняется."""
        u = logist_of(request)
        wid = request.path_params["wid"]
        rows = db.q("SELECT w.*, d.name AS driver FROM weighings w LEFT JOIN drivers d ON d.id=w.driver_id WHERE w.id=?", (wid,))
        if not rows:
            raise Bad("Взвешивание не найдено", 404)
        old = rows[0]
        b = await body(request)
        plate = norm_plate(str(b.get("plate") or ""))[0]
        trailer = norm_plate(str(b.get("trailer") or ""))[0] if b.get("trailer") else ""
        kind = b.get("kind", old["kind"])
        if len(plate) < 6:
            raise Bad("Укажите номер машины")
        if (db.vehicle(plate) or {}).get("kind") == "trailer":
            raise Bad("Это прицеп — выберите машину")
        if trailer == plate:
            raise Bad("Прицеп не может совпадать с машиной")
        if trailer and (db.vehicle(trailer) or {}).get("kind") != "trailer":
            raise Bad("Такого прицепа нет в справочнике")
        if old["kind"] == "tare" and (plate, trailer, kind) != (old["plate"], old["trailer"] or "", "tare"):
            raise Bad("По этому взвешиванию записан пустой вес. Тару исправьте в «Справочнике ТС»")
        if kind not in (("tare",) if old["kind"] == "tare" else ("arrival", "departure", old["kind"])):
            raise Bad("Выберите: приехал или уехал")
        drv = db.q("SELECT id, name FROM drivers WHERE id=?", (b.get("driver_id"),)) if b.get("driver_id") else []
        if b.get("driver_id") and not drv:
            raise Bad("Водитель не найден")
        db.fix_weighing(wid, plate=plate, trailer=trailer, driver=drv[0] if drv else None, kind=kind,
                        trip_hours=float((ctx.cfg.get("weighing") or {}).get("trip_max_hours", 24)))
        # взвесились только что — топливо и датчики новой машины ещё можно спросить у Ставтрэка
        if plate != old["plate"] and old["ts"] > (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds"):
            db._weighing_hooks(wid, plate)
        ways = {"arrival": "приехал", "departure": "уехал", "tare": "пустой вес", "": "—"}
        log_change(u, "Взвешивание", f"{old['ts'][8:10]}.{old['ts'][5:7]} {old['ts'][11:16]}, {care.num(old['weight'])} кг", *care.changes(
            {**old, "kind": ways.get(old["kind"], "—")},
            {"plate": plate, "trailer": trailer, "driver": drv[0]["name"] if drv else None, "kind": ways.get(kind, "—")},
            {"plate": "машина", "trailer": "прицеп", "driver": "водитель", "kind": "направление"}))
        return JSONResponse({"ok": True})

    # ---- журнал изменений: кто, когда и что поправил
    @handler
    async def audit_api(request: Request):
        u = staff(request)
        if u["role"] not in ("logist", "admin"):
            raise Bad("Доступно логисту и администратору", 403)
        start, end = period(request)
        return JSONResponse(db.q("SELECT * FROM audit WHERE ts>=? AND ts<=? ORDER BY id DESC LIMIT 1000", (start, end + "T23:59:59")))

    # ---- копии базы: только администратор
    def backup_state() -> dict:
        seen = db.q("SELECT value FROM kv WHERE key='backup_downloaded'")
        return {"backups": care.backups(ctx.cfg["data_dir"]), "downloaded": seen[0]["value"] if seen else None, "keep": care.KEEP_DAYS}

    @handler
    async def backups_api(request: Request):
        u = admin_of(request)
        if request.method == "POST":
            await asyncio.get_running_loop().run_in_executor(None, lambda: care.make_backup(db, ctx.cfg["data_dir"]))
            ctx.ctrl.event(f"{u['login']}: сделана копия базы")
        return JSONResponse(backup_state())

    @handler
    async def backup_file(request: Request):
        u = admin_of(request)
        name = request.path_params["name"]
        f = care.backup_dir(ctx.cfg["data_dir"]) / name
        if not care.NAME.fullmatch(name) or not f.is_file():
            raise Bad("Копия не найдена", 404)
        db.x("INSERT INTO kv(key, value) VALUES('backup_downloaded', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now_iso(),))
        log_change(u, "Копия базы", name, "", "скачана")
        return FileResponse(f, media_type="application/gzip", filename=name)

    # ---- документы машин: сроки ведут механик и логист
    def docs_user(request: Request) -> dict:
        u = staff(request)
        if u["role"] not in ("logist", "mechanic"):
            raise Bad("Доступно логисту и механику", 403)
        return u

    @handler
    async def docs_api(request: Request):
        u = docs_user(request)
        if request.method == "GET":
            return JSONResponse({"vehicles": care.docs(db), "kinds": care.DOCS, "soon": care.docs_soon(db), "warn_days": care.WARN_DAYS})
        b = await body(request)
        plate, kind = norm_plate(str(b.get("plate") or ""))[0], b.get("kind")
        if not db.vehicle(plate):
            raise Bad("Машина не найдена")
        if not isinstance(kind, str) or kind not in care.DOCS:
            raise Bad("Выберите документ")
        until = day_or_none(b.get("until"), "Действует до")
        old = db.q("SELECT until FROM vehicle_docs WHERE plate=? AND kind=?", (plate, kind))
        if until:
            db.x("INSERT INTO vehicle_docs(plate, kind, until, note, updated, by) VALUES(?,?,?,?,?,?) ON CONFLICT(plate, kind) DO UPDATE "
                 "SET until=excluded.until, note=excluded.note, updated=excluded.updated, by=excluded.by",
                 (plate, kind, until, text(b.get("note"), "Номер или комментарий", 120, False), now_iso(), u["login"]))
        else:
            db.x("DELETE FROM vehicle_docs WHERE plate=? AND kind=?", (plate, kind))
        long = lambda d: f"{d[8:10]}.{d[5:7]}.{d[:4]}" if d else ""      # noqa: E731
        log_change(u, "Документ", f"{plate}: {care.DOCS[kind]}", long(old[0]["until"]) if old else "", long(until) or "убран")
        return JSONResponse({"ok": True})

    # ---- карта OpenStreetMap через сервер: плитка скачивается один раз и раздаётся из кэша.
    # Браузеры пользователей к OpenStreetMap не ходят, поэтому их блокировки (старый Chrome, общий адрес) не мешают.
    tile_locks: dict[str, asyncio.Lock] = {}

    @handler
    async def map_tile(request: Request):
        staff(request, request.query_params.get("t", ""))
        try:
            z, x, y = (int(request.path_params[k]) for k in ("z", "x", "y"))
        except ValueError as exc:
            raise Bad("Не найдено", 404) from exc
        if not (0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
            raise Bad("Не найдено", 404)
        f = tile_dir / str(z) / str(x) / f"{y}.png"
        fresh = 14 * 86400                              # OpenStreetMap просит хранить плитки хотя бы неделю
        headers = {"Cache-Control": "private, max-age=604800"}
        if f.is_file() and time.time() - f.stat().st_mtime < fresh:
            return FileResponse(f, media_type="image/png", headers=headers)
        key = f"{z}/{x}/{y}"
        lock = tile_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not (f.is_file() and time.time() - f.stat().st_mtime < fresh):
                url = getattr(ctx, "tile_url", "https://tile.openstreetmap.org/{z}/{x}/{y}.png").format(z=z, x=x, y=y)
                host = request.headers.get("host", "")
                req = urllib.request.Request(url, headers={
                    "User-Agent": f"AvtoVes/{__version__} (+https://{host}/privacy)",
                    "Referer": f"https://{host}/"})

                def fetch():
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        return resp.read()
                try:
                    png = await asyncio.get_running_loop().run_in_executor(None, fetch)
                except (urllib.error.URLError, TimeoutError, OSError):
                    if f.is_file():                      # нет связи — отдаём старую плитку
                        return FileResponse(f, media_type="image/png", headers=headers)
                    raise Bad("Карта сейчас недоступна", 502)
                f.parent.mkdir(parents=True, exist_ok=True)
                tmp = f.with_suffix(".tmp")
                tmp.write_bytes(png)
                tmp.replace(f)
        tile_locks.pop(key, None)
        return FileResponse(f, media_type="image/png", headers=headers)

    @handler
    async def logist_photo(request: Request):
        u = worker(request, request.query_params.get("t", ""))
        if u["role"] != "logist":
            raise Bad("Доступно только логисту", 403)
        rel = request.path_params["path"]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}/[\w.\-]+\.jpg", rel) or not (snap_dir / rel).is_file():
            raise Bad("Не найдено", 404)
        return FileResponse(snap_dir / rel)

    def invoice_mark_as(action: str):
        @handler
        async def mark(request: Request):
            return await invoice_mark(request, action)
        return mark

    async def invoice_mark(request: Request, action: str):
        u = worker(request)
        uid = request.path_params["uid"]
        manager_owns(u, uid)
        if action == "done":
            sql = ("UPDATE unloads SET invoice='done', invoiced_at=?, invoiced_by=? "
                   "WHERE id=? AND invoice='pending' AND deleted IS NULL")
            args = (now_iso(), u["name"] or u["login"], uid)
        else:
            sql = ("UPDATE unloads SET invoice='pending', invoiced_at=NULL, invoiced_by='' "
                   "WHERE id=? AND invoice='done' AND deleted IS NULL")
            args = (uid,)
        with db.lock:
            changed = db.conn.execute(sql, args).rowcount
            db.conn.commit()
        if not changed:
            raise Bad("Статус счёта уже изменён", 409)
        return JSONResponse({"ok": True})

    # ---- отчёты в тоннах: за день (логист) и по базам за месяц
    def xlsx_out(wb, filename: str):
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    def day_report(day: str) -> dict:
        dens = density()
        t_ = lambda l: gas_bases.tonnes(l, dens)  # noqa: E731
        a, z = day, day + "T23:59:59.999"
        drivers: dict = {}
        for u in db.q("SELECT driver_id, driver, plate, trailer, liters FROM unloads WHERE deleted IS NULL AND ts>=? AND ts<=?",
                      (a, z)):
            r = drivers.setdefault(u["driver_id"], {"driver": u["driver"], "plates": set(), "n": 0, "liters": 0.0})
            r["plates"].add(u["plate"] + (f" + {u['trailer']}" if u["trailer"] else ""))
            r["n"] += 1
            r["liters"] += u["liters"]
        rows = [{"driver": r["driver"], "plates": ", ".join(sorted(r["plates"])), "n": r["n"],
                 "liters": round(r["liters"], 1), "kg": round(r["liters"] * dens), "t": t_(r["liters"])}
                for r in drivers.values()]
        rows.sort(key=lambda r: -r["liters"])
        ref: dict = {}
        for r in db.q("SELECT driver, plate, liters FROM refuels WHERE deleted IS NULL AND ts>=? AND ts<=?", (a, z)):
            x = ref.setdefault((r["driver"], r["plate"]), 0.0)
            ref[(r["driver"], r["plate"])] = x + r["liters"]
        refuels = [{"driver": k[0], "plate": k[1], "liters": round(v, 1), "t": t_(v)} for k, v in sorted(ref.items())]
        loads = gas_bases.scale_loadings(db, dens)
        bases = []
        for b in db.q("SELECT * FROM bases WHERE active=1 ORDER BY id"):
            mv = gas_bases.manual_moves(db, a, z, dens, b["id"])
            rec = sum(m["liters"] for m in mv if m["kind"] == "receipt")
            back = sum(m["liters"] for m in mv if m["kind"] == "return")
            load_kg = round(sum(m["kg_x"] for m in mv if m["kind"] == "loading"))
            if b["scale"]:
                day_loads = [x for x in loads if a <= x["ts"] <= z and x["base_id"] == b["id"]]
                load_kg += sum(x["kg"] for x in day_loads)
            end = gas_bases.base_state(db, b, dens, z, loads)["liters"]
            bases.append({"name": b["name"], "received_t": t_(rec), "returned_t": t_(back), "loaded_kg": load_kg, "loaded_t": round(load_kg / 1000, 3),
                          "end_l": end, "end_t": t_(end)})
        fuel = db.q("SELECT plate, SUM(liters) AS liters, SUM(COALESCE(sum_rub,0)) AS rub, COUNT(*) AS n FROM fuel_fills "
                    "WHERE deleted IS NULL AND ts>=? AND ts<=? GROUP BY plate ORDER BY plate", (a, z))
        total_l = round(sum(r["liters"] for r in rows), 1)
        return {"journal": gas_journal(a, z), "day": day, "density": dens, "drivers": rows, "total_l": total_l, "total_kg": round(total_l * dens),
                "total_t": t_(total_l), "unloads": sum(r["n"] for r in rows), "refuels": refuels,
                "refuel_t": round(sum(r["t"] for r in refuels), 3), "bases": bases,
                "fuel": [{**f, "liters": round(f["liters"], 1), "rub": round(f["rub"], 2)} for f in fuel]}

    def gas_journal(a: str, z: str) -> list[dict]:
        """Весь путь газа за период по порядку: пришло на базу → залили в газовоз → слили клиенту; дозаправки в пути.
        Кто, где, сколько, на какой машине; у выгрузки — с какой базы газ."""
        dens = density()
        out = []
        names = {b["id"]: b["name"] for b in db.q("SELECT id, name FROM bases")}
        for m in gas_bases.manual_moves(db, a, z, dens):
            kind = {"receipt": "receipt", "loading": "loading", "count": "count", "return": "return", "adjust": "adjust"}[m["kind"]]
            out.append({"ts": m["ts"], "kind": kind, "base": m["base"], "plate": m["plate"],
                        "who": m["created_by"] or "", "liters": m["liters"], "kg": m["kg"], "t": round(m["kg_x"] / 1000, 3),
                        "what": m["doc"] and f"накладная {m['doc']}" or "", "comment": m["comment"],
                        "src": "driver" if m.get("driver_id") else "manual"})
        for x in gas_bases.scale_loadings(db, dens, a, z):
            out.append({"ts": x["ts"], "kind": "loading", "base": names.get(x["base_id"], ""), "plate": x["plate"] +
                        (f" + {x['trailer']}" if x["trailer"] else ""), "who": "весы АвтоВес", "liters": x["liters"],
                        "kg": x["kg"], "t": round(x["kg"] / 1000, 3), "what": "расчётно" if x["est"] else "по взвешиванию", "comment": x["comment"] if x["est"] else "", "src": "scale"})
        events = gas_bases.loading_events(db, dens)
        for u in db.q("SELECT u.*, c.name AS client, o.address FROM unloads u JOIN clients c ON c.id=u.client_id "
                      "LEFT JOIN orders o ON o.id=u.order_id WHERE u.deleted IS NULL AND u.ts>=? AND u.ts<=?", (a, z)):
            src = [e for e in events if e["plate"] == u["plate"] and e["ts"] <= u["ts"]]
            out.append({"ts": u["ts"], "kind": "unload", "base": names.get(src[-1]["base_id"], "") if src else "",
                        "plate": u["plate"] + (f" + {u['trailer']}" if u["trailer"] else ""), "who": u["driver"],
                        "liters": u["liters"], "kg": round(u["liters"] * dens), "t": gas_bases.tonnes(u["liters"], dens),
                        "what": u["client"] + (f", {u['address']}" if u.get("address") else ""),
                        "comment": u["comment"], "src": "driver"})
        for r in db.q("SELECT * FROM refuels WHERE deleted IS NULL AND ts>=? AND ts<=?", (a, z)):
            out.append({"ts": r["ts"], "kind": "refuel", "base": "", "plate": r["plate"], "who": r["driver"],
                        "liters": r["liters"], "kg": round(r["liters"] * dens), "t": r["tonnes"] or gas_bases.tonnes(r["liters"], dens),
                        "what": r["station"] or "АГЗС в пути", "comment": r["comment"], "src": "driver"})
        out.sort(key=lambda e: e["ts"])
        return out

    def report_day(request: Request) -> str:
        day = request.query_params.get("day") or datetime.now().strftime("%Y-%m-%d")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise Bad("Некорректная дата")
        return day

    @handler
    async def day_report_api(request: Request):
        stock_of(request)
        return JSONResponse(day_report(report_day(request)))

    @handler
    async def day_report_xlsx(request: Request):
        stock_of(request)
        from openpyxl import Workbook
        from openpyxl.styles import Font
        r = day_report(report_day(request))
        wb = Workbook()
        ws = wb.active
        ws.title = "Отчёт за день"
        bold = Font(bold=True)

        def head(*cols):
            ws.append(list(cols))
            for c in ws[ws.max_row]:
                c.font = bold
        ws.append([f"Отчёт за {r['day'][8:10]}.{r['day'][5:7]}.{r['day'][:4]}", "", f"плотность газа {r['density']} кг/л"])
        ws[1][0].font = Font(bold=True, size=14)
        ws.append(["Слито клиентам, л", r["total_l"], "т", r["total_t"], "выгрузок", r["unloads"]])
        ws.append([])
        head("Водитель", "Машина", "Выгрузок", "Литры", "Килограммы", "Тонны")
        for x in r["drivers"]:
            ws.append([safe_cell(x["driver"]), x["plates"], x["n"], x["liters"], x["kg"], x["t"]])
        ws.append([])
        head("База", "Приход, т", "Вернули с машин, т", "Отгружено в газовозы, т", "Остаток на конец дня, т", "Остаток, л")
        for x in r["bases"]:
            ws.append([safe_cell(x["name"]), x["received_t"], x["returned_t"], x["loaded_t"], x["end_t"], x["end_l"]])
        if r["refuels"]:
            ws.append([])
            head("Дозаправка газом: водитель", "Машина", "Тонны", "Литры")
            for x in r["refuels"]:
                ws.append([safe_cell(x["driver"]), x["plate"], x["t"], x["liters"]])
        if r["fuel"]:
            ws.append([])
            head("Топливо (дизель): машина", "Заправок", "Литры")
            for x in r["fuel"]:
                ws.append([x["plate"], x["n"], x["liters"]])
        for col, w in zip("ABCDEF", (30, 26, 22, 14, 22, 14)):
            ws.column_dimensions[col].width = w
        jr = wb.create_sheet("Движение газа")
        jr.append(["Время", "Что", "База", "Машина", "Кто", "Кому / откуда", "Кг", "Литры", "Тонны", "Комментарий"])
        for c in jr[1]:
            c.font = bold
        for e in r["journal"]:
            jr.append([e["ts"].replace("T", " ")[:16], JOURNAL_KINDS[e["kind"]], safe_cell(e["base"]), e["plate"],
                       safe_cell(e["who"]), safe_cell(e["what"]), e["kg"], e["liters"], e["t"], safe_cell(e["comment"])])
        for col, w in zip("ABCDEFGHIJ", (17, 22, 16, 22, 24, 40, 10, 10, 10, 30)):
            jr.column_dimensions[col].width = w
        return xlsx_out(wb, f"otchet_{r['day']}.xlsx")

    def report_month(request: Request) -> str:
        month = request.query_params.get("month") or datetime.now().strftime("%Y-%m")
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            raise Bad("Некорректный месяц")
        return month

    @handler
    async def month_report_api(request: Request):
        u = bases_viewer(request)
        return JSONResponse(gas_bases.month_report(db, density(), report_month(request), own_bases(u)))

    @handler
    async def month_report_xlsx(request: Request):
        u = bases_viewer(request)
        from openpyxl import Workbook
        from openpyxl.styles import Font
        r = gas_bases.month_report(db, density(), report_month(request), own_bases(u))
        wb = Workbook()
        ws = wb.active
        ws.title = "Остатки за месяц"
        ws.append([f"Газ на базах за {r['month'][5:7]}.{r['month'][:4]}, тонны", "", "", "", "",
                   f"плотность {r['density']} кг/л"])
        ws[1][0].font = Font(bold=True, size=14)
        ws.append(["База", "Остаток на начало, т", "Приход, т", "Вернули с машин, т", "Отгружено в газовозы, т", "Поправки и замеры, т",
                   "Остаток на конец, т"])
        for c in ws[2]:
            c.font = Font(bold=True)
        for x in r["bases"]:
            ws.append([safe_cell(x["name"]), x["start_t"], x["received_t"], x["returned_t"], x["loaded_t"], x["other_t"], x["end_t"]])
        t = r["total"]
        ws.append(["Всего", t["start_t"], t["received_t"], t["returned_t"], t["loaded_t"], t["other_t"], t["end_t"]])
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
        for col, w in zip("ABCDEFG", (28, 20, 14, 20, 24, 22, 20)):
            ws.column_dimensions[col].width = w
        return xlsx_out(wb, f"ostatki_{r['month']}.xlsx")

    # ---- механик: пробег, ТО, топливо
    def num_or_none(v, what: str, top: float):
        if v in (None, ""):
            return None
        try:
            x = float(str(v).replace(",", ".").replace(" ", "").replace("\xa0", ""))
        except ValueError as exc:
            raise Bad(f"{what}: укажите число") from exc
        if not 0 <= x <= top:
            raise Bad(f"{what}: от 0 до {fmt_num(top)}")
        return x

    def check_service() -> list[str]:
        """Обновляет пробег из Ставтрэка и шлёт механику уведомления «скоро ТО» и «пора ТО» — по одному на работу."""
        now = now_iso()
        if stv.ready():
            for v in db.vehicles():
                if v.get("kind") == "trailer" or v.get("blocked"):
                    continue
                try:
                    km = stv.mileage_km(v["plate"])
                except Exception:  # noqa: BLE001 — нет связи со Ставтрэком: пробег возьмём в следующий раз
                    km = None
                if km is not None:
                    garage.save_tracker_km(db, v["plate"], km, now)
        sent = []
        for car in garage.vehicles(db):
            for p in car["plans"]:
                if p["stage"] not in ("soon", "due"):
                    continue
                if db.q("SELECT 1 FROM service_alerts WHERE plan_id=? AND stage=?", (p["id"], p["stage"])):
                    continue
                db.x("INSERT INTO service_alerts(plan_id, stage, at) VALUES(?,?,?)", (p["id"], p["stage"], now))
                sent.append(p["text"])
                push_staff("mechanic", "Пора ТО" if p["stage"] == "due" else "Скоро ТО", p["text"])
        return sent

    def check_late_parts() -> list[tuple[str, str]]:
        """Запчасть не пришла в срок или ремонт затянулся — механику одно уведомление на каждый срок."""
        late = parts.check_late(db)
        for title, what in late:
            push_staff("mechanic", title, what)
        return late

    def check_reminders(now: datetime | None = None) -> list[tuple[str, str]]:
        """Раз в 15 минут: документы машин — механику, мало газа на базе — её кладовщику, вечером незакрытый день — водителю."""
        now = now or datetime.now()
        if not 8 <= now.hour < 23:
            return []
        sent = []
        containers.settle(db, density())             # ДУТ мог прийти позже взвешивания
        for what in care.docs_to_remind(db, now.date()):
            push_staff("mechanic", "Документы машины", what)
            sent.append(("mechanic", what))
        # база: одно уведомление на случай; снова — после того, как газ привезли
        low = {b["id"]: b for b in care.low_bases(db, gas_bases.balances(db, density())["bases"])}
        for r in db.q("SELECT key FROM reminders WHERE key LIKE 'base:%'"):
            if int(r["key"].split(":")[1]) not in low:
                db.x("DELETE FROM reminders WHERE key=?", (r["key"],))
        for bid, b in low.items():
            if care.once(db, f"base:{bid}"):
                push_staff("storekeeper", "Мало газа на базе", b["text"], base=bid)
                sent.append(("storekeeper", b["text"]))
        if now.hour >= 19:                       # заказ остался открытым: либо не отметил, либо не отвёз
            day = now.strftime("%Y-%m-%d")
            for d in db.q("SELECT driver_id AS id, COUNT(*) AS n FROM orders WHERE status='new' AND day<=? AND day>=? GROUP BY driver_id",
                          (day, (now - timedelta(days=BACKDATE_DAYS)).strftime("%Y-%m-%d"))):
                if care.once(db, f"orders:{d['id']}:{day}"):
                    what = f"Не закрыто заказов: {d['n']}. Отвезли — нажмите «Слил газ», не получилось — «Не могу»"
                    push(d["id"], "Закройте заказы", what)
                    sent.append(("driver", what))
        if now.hour >= 20:
            day = now.strftime("%Y-%m-%d")
            for d in open_days(day):
                if care.once(db, f"day:{d['id']}:{day}"):
                    what = f"Машина {d['as_plate']} ещё за вами. Закончили — нажмите «Закрыть день»"
                    push(d["id"], "День не закрыт", what)
                    sent.append(("driver", what))
        return sent

    def open_days(day: str) -> list[dict]:
        """Водители, которые в этот день работали, но не закрыли его: машина ещё за ними."""
        return db.q("SELECT id, name, as_plate FROM drivers d WHERE active=1 AND as_plate<>'' AND ("
                    "EXISTS(SELECT 1 FROM weighings w WHERE w.driver_id=d.id AND substr(w.ts,1,10)=?) OR "
                    "EXISTS(SELECT 1 FROM unloads u WHERE u.driver_id=d.id AND u.deleted IS NULL AND substr(u.ts,1,10)=?)) ORDER BY name",
                    (day, day))

    def service_loop():
        while True:
            time.sleep(900)
            try:
                care.nightly_backup(db, ctx.cfg["data_dir"])
            except Exception:  # noqa: BLE001
                logging.getLogger("logist").error("копия базы не сделана", exc_info=True)
            try:
                check_reminders()
            except Exception:  # noqa: BLE001
                logging.getLogger("logist").warning("напоминания не отправлены", exc_info=True)
            try:
                check_service()
                if 8 <= datetime.now().hour < 21:          # о сроках — днём, а не сразу после полуночи
                    check_late_parts()
            except Exception:  # noqa: BLE001
                logging.getLogger("logist").warning("проверка ТО не удалась", exc_info=True)

    if not getattr(ctx, "service_started", False):
        ctx.service_started = True
        threading.Thread(target=service_loop, name="service", daemon=True).start()
    ctx.check_service, ctx.check_late_parts, ctx.check_reminders = check_service, check_late_parts, check_reminders

    def service_alerts() -> list[dict]:
        by_id = {p["id"]: p for car in garage.vehicles(db) for p in car["plans"]}
        out = []
        for a in db.q("SELECT * FROM service_alerts WHERE seen=0 ORDER BY at DESC"):
            p = by_id.pop(a["plan_id"], None)          # по работе — одна строка, с её состоянием сейчас
            if p and p["stage"] in ("soon", "due"):
                out.append({"plan_id": a["plan_id"], "stage": p["stage"], "at": a["at"], "plate": p["plate"],
                            "name": p["name"], "parts": p["parts"], "text": p["text"]})
        return out

    @handler
    async def mech_vehicles(request: Request):
        mech_of(request, logist_too=True)
        return JSONResponse({"vehicles": garage.vehicles(db), "alerts": service_alerts(), "tracker": stv.ready(),
                             "doc_kinds": care.DOCS, "docs_soon": care.docs_soon(db)})

    @handler
    async def mech_refresh(request: Request):
        mech_of(request)
        sent = await asyncio.get_running_loop().run_in_executor(None, check_service)
        return JSONResponse({"ok": True, "sent": sent})

    @handler
    async def mech_mileage(request: Request):
        u = mech_of(request)
        b = await body(request)
        plate = norm_plate(str(b.get("plate") or ""))[0]
        if not db.vehicle(plate):
            raise Bad("Машина не найдена")
        km = num_or_none(b.get("km"), "Пробег", 5_000_000)
        if km is None:
            raise Bad("Укажите пробег по одометру, км")
        garage.set_odometer(db, plate, km, now_iso())
        ctx.ctrl.event(f"Механик {u['login']}: пробег {plate} — {fmt_num(km)} км")
        return JSONResponse({"ok": True, "km": garage.km_of(db, plate)})

    @handler
    async def mech_plans(request: Request):
        u = mech_of(request)
        b = await body(request)
        pid = b.get("id")
        plate = norm_plate(str(b.get("plate") or ""))[0]
        if not pid and not db.vehicle(plate):
            raise Bad("Машина не найдена")
        name = text(b.get("name"), "Что сделать", 120)
        every_km = num_or_none(b.get("every_km"), "Каждые, км", 1_000_000)
        every_days = num_or_none(b.get("every_days"), "Каждые, дней", 3650)
        if not every_km and not every_days:
            raise Bad("Укажите, через сколько километров или дней делать")
        warn_km = num_or_none(b.get("warn_km"), "Предупредить за, км", 100_000)
        warn_days = num_or_none(b.get("warn_days"), "Предупредить за, дней", 365)
        last_km = num_or_none(b.get("last_km"), "Пробег при последнем ТО", 5_000_000)
        last_date = str(b.get("last_date") or "")[:10]
        if last_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", last_date):
            raise Bad("Дата последнего ТО: некорректная дата")
        vals = dict(name=name, every_km=every_km, every_days=int(every_days) if every_days else None,
                    parts=text(b.get("parts"), "Что закупить", 500, False),
                    warn_km=2000 if warn_km is None else warn_km, warn_days=7 if warn_days is None else int(warn_days))
        if pid:
            old = db.q("SELECT * FROM service_plans WHERE id=? AND active=1", (pid,))
            if not old:
                raise Bad("Работа не найдена", 404)
            vals.update(last_km=last_km if last_km is not None else old[0]["last_km"],
                        last_date=last_date or old[0]["last_date"])
            db.x("UPDATE service_plans SET name=:name, every_km=:every_km, every_days=:every_days, parts=:parts, "
                 "warn_km=:warn_km, warn_days=:warn_days, last_km=:last_km, last_date=:last_date WHERE id=:id",
                 {**vals, "id": pid})
            db.x("DELETE FROM service_alerts WHERE plan_id=?", (pid,))      # срок изменили — предупредим заново
        else:
            # не знаем, когда делали последний раз, — считаем от сегодняшнего пробега
            vals.update(plate=plate, last_km=last_km if last_km is not None else garage.km_of(db, plate)["km"],
                        last_date=last_date or datetime.now().strftime("%Y-%m-%d"), created=now_iso(),
                        created_by=u["login"])
            pid = db.x("INSERT INTO service_plans(plate, name, every_km, every_days, parts, warn_km, warn_days, last_km, "
                       "last_date, created, created_by) VALUES(:plate, :name, :every_km, :every_days, :parts, :warn_km, "
                       ":warn_days, :last_km, :last_date, :created, :created_by)", vals)
        return JSONResponse({"ok": True, "id": pid})

    @handler
    async def mech_plan_delete(request: Request):
        mech_of(request)
        db.x("UPDATE service_plans SET active=0 WHERE id=?", (request.path_params["pid"],))
        db.x("DELETE FROM service_alerts WHERE plan_id=?", (request.path_params["pid"],))
        return JSONResponse({"ok": True})

    @handler
    async def mech_plan_done(request: Request):
        u = mech_of(request)
        pid = request.path_params["pid"]
        p = db.q("SELECT * FROM service_plans WHERE id=? AND active=1", (pid,))
        if not p:
            raise Bad("Работа не найдена", 404)
        p = p[0]
        b = await body(request)
        km = num_or_none(b.get("km"), "Пробег", 5_000_000)
        if km is None:
            km = garage.km_of(db, p["plate"])["km"]
        day = str(b.get("day") or datetime.now().strftime("%Y-%m-%d"))[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise Bad("Некорректная дата")
        db.x("INSERT INTO service_log(plan_id, plate, name, km, day, comment, created, created_by) VALUES(?,?,?,?,?,?,?,?)",
             (pid, p["plate"], p["name"], km, day, text(b.get("comment"), "Комментарий", 300, False), now_iso(), u["login"]))
        db.x("UPDATE service_plans SET last_km=?, last_date=? WHERE id=?", (km, day, pid))
        db.x("DELETE FROM service_alerts WHERE plan_id=?", (pid,))
        ctx.ctrl.event(f"Механик {u['login']}: {p['plate']} — {p['name']} выполнено")
        return JSONResponse({"ok": True})

    @handler
    async def mech_alert_seen(request: Request):
        mech_of(request)
        db.x("UPDATE service_alerts SET seen=1 WHERE plan_id=?", (request.path_params["pid"],))
        return JSONResponse({"ok": True})

    @handler
    async def mech_log(request: Request):
        mech_of(request, logist_too=True)
        plate = norm_plate(request.query_params.get("plate") or "")[0]
        return JSONResponse(db.q("SELECT * FROM service_log WHERE plate=? ORDER BY day DESC, id DESC LIMIT 200", (plate,)))

    @handler
    async def mech_fuel(request: Request):
        mech_of(request, logist_too=True)
        return JSONResponse(garage.fuel_month(db, report_month(request)))

    @handler
    async def mech_issue_done(request: Request):
        """Механик ставит ✅: сделано. Водителю приходит уведомление. Повторно — снимает отметку (ошибся)."""
        u = mech_of(request)
        b = await body(request)
        iid = request.path_params["iid"]
        rows = db.q("SELECT * FROM issues WHERE id=?", (iid,))
        if not rows:
            raise Bad("Заявка не найдена", 404)
        i = rows[0]
        if b.get("undo"):
            db.x("UPDATE issues SET done_at=NULL, done_by='', done_note='' WHERE id=?", (iid,))
            return JSONResponse({"ok": True})
        note = text(b.get("note"), "Комментарий", 300, False)
        db.x("UPDATE issues SET done_at=?, done_by=?, done_note=? WHERE id=?", (now_iso(), u["name"], note, iid))
        ctx.ctrl.event(f"Механик {u['login']}: {i['plate']} — сделано «{i['text'][:60]}»")
        push(i["driver_id"], "Механик: сделано ✅", f"{i['plate']}: {i['text']}" + (f". {note}" if note else ""))
        return JSONResponse({"ok": True})

    @handler
    async def mech_issues(request: Request):
        """Все заявки водителей по машине — история."""
        mech_of(request, logist_too=True)
        plate = norm_plate(request.query_params.get("plate", ""))[0]
        rows = db.q("SELECT id, plate, driver, text, photo<>'' AS photo, created, done_at, done_by, done_note FROM issues "
                    "WHERE plate=? ORDER BY created DESC LIMIT 200", (plate,))
        return JSONResponse([{**r, "photo": bool(r["photo"])} for r in rows])

    @handler
    async def mech_issue_photo(request: Request):
        mech_of(request, request.query_params.get("t", ""), logist_too=True)
        rows = db.q("SELECT photo FROM issues WHERE id=?", (request.path_params["iid"],))
        rel = rows[0]["photo"] if rows else ""
        f = Path(ctx.cfg["data_dir"]) / rel
        if not rel or not re.fullmatch(r"issues/\d{4}-\d{2}/[\w-]+\.jpg", rel) or not f.is_file():
            raise Bad("Не найдено", 404)
        return FileResponse(f)

    @handler
    async def mech_fuel_photo(request: Request):
        mech_of(request, request.query_params.get("t", ""), logist_too=True)
        rows = db.q("SELECT photo FROM fuel_fills WHERE id=?", (request.path_params["fid"],))
        rel = rows[0]["photo"] if rows else ""
        f = Path(ctx.cfg["data_dir"]) / rel
        if not rel or not re.fullmatch(r"fuel/\d{4}-\d{2}/[\w-]+\.jpg", rel) or not f.is_file():
            raise Bad("Не найдено", 404)
        return FileResponse(f)

    # ---- механик: запчасти и ремонты по машинам
    def day_or_none(v, what: str) -> str | None:
        v = str(v or "")[:10]
        if not v:
            return None
        try:
            return datetime.strptime(v, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError as exc:
            raise Bad(f"{what}: некорректная дата") from exc

    def part_of(request: Request) -> dict:
        rows = db.q("SELECT * FROM parts WHERE id=? AND deleted IS NULL", (request.path_params["pid"],))
        if not rows:
            raise Bad("Запчасть не найдена", 404)
        return rows[0]

    def repair_of(request: Request) -> dict:
        rows = db.q("SELECT * FROM repairs WHERE id=? AND deleted IS NULL", (request.path_params["rid"],))
        if not rows:
            raise Bad("Ремонт не найден", 404)
        return rows[0]

    @handler
    async def mech_parts(request: Request):
        if request.method == "GET":          # учёт по машине: все запчасти и ремонты
            mech_of(request, logist_too=True)
            return JSONResponse(parts.history(db, norm_plate(request.query_params.get("plate") or "")[0]))
        u = mech_of(request)
        b = await body(request)
        vals = {"name": text(b.get("name"), "Запчасть", 160), "article": text(b.get("article"), "Номер детали", 80, False),
                "qty": text(b.get("qty"), "Количество", 40, False), "supplier": text(b.get("supplier"), "Поставщик", 120, False),
                "price": num_or_none(b.get("price"), "Цена, ₽", 50_000_000), "note": text(b.get("note"), "Комментарий", 300, False),
                "eta": day_or_none(b.get("eta"), "Срок доставки")}
        if b.get("id"):
            if not db.q("SELECT 1 FROM parts WHERE id=? AND deleted IS NULL", (b["id"],)):
                raise Bad("Запчасть не найдена", 404)
            db.x("UPDATE parts SET name=:name, article=:article, qty=:qty, supplier=:supplier, price=:price, note=:note, "
                 "eta=:eta WHERE id=:id", {**vals, "id": b["id"]})
            return JSONResponse({"ok": True, "id": b["id"]})
        plate = norm_plate(str(b.get("plate") or ""))[0]
        if not db.vehicle(plate):
            raise Bad("Выберите машину")
        issue = str(b.get("issue_id") or "")
        if issue and not db.q("SELECT 1 FROM issues WHERE id=? AND plate=?", (issue, plate)):
            raise Bad("Заявка водителя не найдена")
        now = now_iso()
        ordered = b.get("status") == "ordered"
        pid = db.x("INSERT INTO parts(plate, name, article, qty, supplier, price, note, eta, issue_id, status, ordered_at, created, "
                   "created_by) VALUES(:plate, :name, :article, :qty, :supplier, :price, :note, :eta, :issue_id, :status, "
                   ":ordered_at, :created, :created_by)",
                   {**vals, "plate": plate, "issue_id": issue, "status": "ordered" if ordered else "need",
                    "ordered_at": now if ordered else None, "created": now, "created_by": u["name"] or u["login"]})
        return JSONResponse({"ok": True, "id": pid})

    @handler
    async def mech_part_status(request: Request):
        """Следующий шаг запчасти: заказана (срок, поставщик, цена) → пришла → установлена (пробег). Можно и вернуть назад."""
        u = mech_of(request)
        p = part_of(request)
        b = await body(request)
        status = b.get("status")
        if status not in parts.STEPS:
            raise Bad("Неизвестное состояние запчасти")
        km = num_or_none(b.get("km"), "Пробег", 5_000_000)
        if status == "installed" and km is None:
            km = garage.km_of(db, p["plate"])["km"]
        eta = day_or_none(b.get("eta"), "Срок доставки") if "eta" in b else p["eta"]
        supplier = text(b.get("supplier"), "Поставщик", 120, False) if "supplier" in b else p["supplier"]
        price = num_or_none(b.get("price"), "Цена, ₽", 50_000_000) if "price" in b else p["price"]
        parts.set_status(db, p, status, now_iso(), km)
        db.x("UPDATE parts SET eta=?, supplier=?, price=? WHERE id=?", (eta, supplier, price, p["id"]))
        what = {"need": "снова нужна", "ordered": "заказана", "arrived": "пришла", "installed": "установлена"}[status]
        ctx.ctrl.event(f"Механик {u['login']}: {p['plate']} — «{p['name'][:60]}» {what}")
        return JSONResponse({"ok": True})

    @handler
    async def mech_part_delete(request: Request):
        mech_of(request)
        db.x("UPDATE parts SET deleted=? WHERE id=?", (now_iso(), part_of(request)["id"]))
        return JSONResponse({"ok": True})

    @handler
    async def mech_repairs(request: Request):
        u = mech_of(request)
        b = await body(request)
        started = day_or_none(b.get("started"), "Начало ремонта") or datetime.now().strftime("%Y-%m-%d")
        vals = {"title": text(b.get("title"), "Что ремонтируем", 200), "note": text(b.get("note"), "Комментарий", 300, False),
                "eta": day_or_none(b.get("eta"), "Срок ремонта"), "started": started,
                "stands": 0 if str(b.get("stands", "1")) in ("0", "False", "false") else 1}
        if vals["eta"] and vals["eta"] < started:
            raise Bad("Срок ремонта раньше его начала")
        if b.get("id"):
            if not db.q("SELECT 1 FROM repairs WHERE id=? AND deleted IS NULL", (b["id"],)):
                raise Bad("Ремонт не найден", 404)
            db.x("UPDATE repairs SET title=:title, note=:note, eta=:eta, started=:started, stands=:stands WHERE id=:id",
                 {**vals, "id": b["id"]})
            return JSONResponse({"ok": True, "id": b["id"]})
        plate = norm_plate(str(b.get("plate") or ""))[0]
        if not db.vehicle(plate):
            raise Bad("Выберите машину")
        rid = db.x("INSERT INTO repairs(plate, title, note, eta, started, stands, created, created_by) "
                   "VALUES(:plate, :title, :note, :eta, :started, :stands, :created, :created_by)",
                   {**vals, "plate": plate, "created": now_iso(), "created_by": u["name"] or u["login"]})
        ctx.ctrl.event(f"Механик {u['login']}: {plate} — ремонт «{vals['title'][:60]}»"
                       + (f", готовность {parts.ru(vals['eta'])}" if vals["eta"] else ""))
        return JSONResponse({"ok": True, "id": rid})

    @handler
    async def mech_repair_done(request: Request):
        u = mech_of(request)
        r = repair_of(request)
        b = await body(request)
        if b.get("undo"):
            db.x("UPDATE repairs SET done_at=NULL, done_by='', done_note='', done_km=NULL WHERE id=?", (r["id"],))
            return JSONResponse({"ok": True})
        km = num_or_none(b.get("km"), "Пробег", 5_000_000)
        db.x("UPDATE repairs SET done_at=?, done_by=?, done_note=?, done_km=? WHERE id=?",
             (now_iso(), u["name"] or u["login"], text(b.get("note"), "Что сделали", 300, False),
              km if km is not None else garage.km_of(db, r["plate"])["km"], r["id"]))
        ctx.ctrl.event(f"Механик {u['login']}: {r['plate']} — ремонт «{r['title'][:60]}» закончен")
        return JSONResponse({"ok": True})

    @handler
    async def mech_repair_delete(request: Request):
        mech_of(request)
        db.x("UPDATE repairs SET deleted=? WHERE id=?", (now_iso(), repair_of(request)["id"]))
        return JSONResponse({"ok": True})

    @handler
    async def mech_parts_xlsx(request: Request):
        """Учёт в Excel: запчасти и ремонты за год по всем машинам или по одной."""
        mech_of(request, logist_too=True)
        from openpyxl import Workbook
        from openpyxl.styles import Font
        year = request.query_params.get("year") or str(datetime.now().year)
        if not re.fullmatch(r"\d{4}", year):
            raise Bad("Некорректный год")
        plate = norm_plate(request.query_params.get("plate") or "")[0]
        cond, args = (" AND plate=?", (year, plate)) if plate else ("", (year,))
        names = {"need": "Нужна", "ordered": "Заказана", "arrived": "Пришла", "installed": "Установлена"}
        day = lambda v: ".".join(reversed(v[:10].split("-"))) if v else ""  # noqa: E731
        wb = Workbook()

        def sheet(ws, title, head, rows, widths):
            ws.title = title
            ws.append(head)
            for c in ws[1]:
                c.font = Font(bold=True)
            for r in rows:
                ws.append([safe_cell(x) for x in r])
            for i, w in enumerate(widths):
                ws.column_dimensions["ABCDEFGHIJKLM"[i]].width = w
        rows = db.q("SELECT * FROM parts WHERE deleted IS NULL AND substr(COALESCE(installed_at, created), 1, 4)=?" + cond
                    + " ORDER BY plate, id", args)
        sheet(wb.active, "Запчасти", ["Машина", "Запчасть", "Номер детали", "Кол-во", "Поставщик", "Цена, ₽", "Состояние", "Заказана",
                                      "Срок доставки", "Пришла", "Установлена", "Пробег, км", "Комментарий"],
              [[p["plate"], p["name"], p["article"], p["qty"], p["supplier"], p["price"], names[p["status"]], day(p["ordered_at"]),
                day(p["eta"]), day(p["arrived_at"]), day(p["installed_at"]), p["installed_km"], p["note"]] for p in rows],
              (13, 32, 18, 10, 20, 12, 13, 12, 14, 12, 13, 12, 30))
        rep = db.q("SELECT * FROM repairs WHERE deleted IS NULL AND substr(started, 1, 4)=?" + cond + " ORDER BY plate, id", args)
        sheet(wb.create_sheet(), "Ремонты", ["Машина", "Что ремонтировали", "Начало", "Срок", "Закончен", "Дней", "Машина стояла",
                                             "Пробег, км", "Что сделали"],
              [[r["plate"], r["title"], day(r["started"]), day(r["eta"]), day(r["done_at"]), parts.repair_days(r),
                "да" if r["stands"] else "нет", r["done_km"], r["done_note"]] for r in rep], (13, 36, 12, 12, 12, 8, 14, 12, 36))
        total: dict[str, float] = {}
        for p in rows:
            if p["status"] == "installed":
                total[p["plate"]] = total.get(p["plate"], 0) + (p["price"] or 0)
        sheet(wb.create_sheet(), "Затраты", ["Машина", "Установлено запчастей на, ₽"], sorted(total.items(), key=lambda x: -x[1]), (13, 28))
        return xlsx_out(wb, f"zapchasti_{year}.xlsx")

    @handler
    async def leg_done(request: Request):
        logist_of(request)
        db.x("INSERT OR IGNORE INTO notes_done(kind, ref) VALUES('leg', ?)", (str(int(request.path_params["tid"])),))
        return JSONResponse({"ok": True})

    return [
        Route("/api/app/login", app_login, methods=["POST"]),
        Route("/api/app/me", app_me),
        Route("/api/app/weigh", app_weigh, methods=["POST"]),
        Route("/api/app/sync", app_sync, methods=["POST"]),
        Route("/api/app/push-token", app_push_token, methods=["POST"]),
        Route("/api/app/update", app_update),
        Route("/api/app/update.apk", app_update_apk),
        Route("/api/app/photo/{path:path}", app_photo),
        Route("/logist", logist_page),
        Route("/privacy", privacy_page),
        Route("/api/logist/appinfo", appinfo_api, methods=["GET", "POST"]),
        Route("/api/logist/appinfo/firebase", firebase_key, methods=["POST", "DELETE"]),
        Route("/api/logist/appinfo/test-push", test_push, methods=["POST"]),
        Route("/api/logist/status", logist_status),
        Route("/api/logist/setup", logist_setup, methods=["POST"]),
        Route("/api/logist/login", logist_login, methods=["POST"]),
        Route("/api/logist/me", logist_me),
        Route("/api/logist/refs", logist_refs),
        Route("/api/logist/report", logist_report),
        Route("/api/logist/report.xlsx", logist_xlsx),
        Route("/api/logist/legs", logist_legs),
        Route("/api/logist/unloads/{uid}", unload_edit, methods=["PATCH", "DELETE"]),
        Route("/api/logist/clients", client_save, methods=["POST"]),
        Route("/api/logist/drivers", driver_save, methods=["POST"]),
        Route("/api/logist/logists", logists_api, methods=["GET", "POST"]),
        Route("/api/logist/notices", notices),
        Route("/api/logist/unloads/{uid}/paid", paid_mark, methods=["POST"]),
        Route("/api/logist/orders", orders_api, methods=["GET", "POST"]),
        Route("/api/logist/orders/{oid:int}/today", order_today, methods=["POST"]),
        Route("/api/logist/orders/{oid:int}/done", order_done, methods=["POST"]),
        Route("/api/logist/gas-balance", gas_balance_api),
        Route("/api/logist/gas-limit", gas_limit_api, methods=["POST"]),
        Route("/api/logist/unloads/{uid}/to-base", unload_to_base, methods=["POST"]),
        Route("/api/logist/orders/{oid:int}/cancel", order_cancel, methods=["POST"]),
        Route("/api/logist/orders/route", orders_route, methods=["POST"]),
        Route("/api/logist/routing", routing_api, methods=["GET", "POST"]),
        Route("/api/logist/orders/{oid:int}/seen", order_note_done, methods=["POST"]),
        Route("/api/logist/passes/{pid:int}/seen", pass_note_done, methods=["POST"]),
        Route("/api/logist/amo/leads", amo_leads),
        Route("/api/logist/stations", stations_api, methods=["GET", "POST"]),
        Route("/api/logist/bases", bases_api, methods=["GET", "POST"]),
        Route("/api/logist/vehicle-gas", vehicle_gas_api),
        Route("/api/logist/fleet-gas", fleet_gas_api, methods=["GET", "POST"]),
        Route("/api/logist/drivers/{did:int}/vehicle", driver_vehicle_api, methods=["POST"]),
        Route("/api/logist/seal/{uid}", seal_photo),
        Route("/api/logist/waybill/{rid}", waybill_photo),
        Route("/api/logist/live", live_api),
        Route("/api/logist/search", search_api),
        Route("/api/logist/driver-day", driver_day_api),
        Route("/api/logist/today", today_api),
        Route("/api/logist/containers", containers_api, methods=["GET", "POST"]),
        Route("/api/logist/containers/{cid:int}", container_hide, methods=["DELETE"]),
        Route("/api/logist/container-moves", container_move_api, methods=["POST"]),
        Route("/api/logist/container-moves/{mid:int}", container_move_api, methods=["PATCH", "DELETE"]),
        Route("/api/logist/bases/moves", base_move_api, methods=["POST"]),
        Route("/api/logist/bases/moves/{mid:int}", base_move_delete, methods=["DELETE"]),
        Route("/api/logist/refuels", refuels_api, methods=["GET", "POST"]),
        Route("/api/logist/refuels/{rid}", refuel_delete, methods=["DELETE"]),
        Route("/api/logist/amo/assign", amo_assign_api, methods=["POST"]),
        Route("/api/logist/amo/sync", amo_sync_api, methods=["POST"]),
        Route("/api/logist/amocrm", amo_settings_api, methods=["GET", "POST"]),
        Route("/api/logist/amocrm/meta", amo_meta_api),
        Route("/api/amocrm/hook/{secret}", amo_hook, methods=["POST"]),
        Route("/api/logist/weighings", weighings_api),
        Route("/api/logist/weighings/{wid:int}", weighing_fix, methods=["POST"]),
        Route("/api/logist/audit", audit_api),
        Route("/api/logist/backups", backups_api, methods=["GET", "POST"]),
        Route("/api/logist/backups/{name}", backup_file),
        Route("/api/logist/docs", docs_api, methods=["GET", "POST"]),
        Route("/api/logist/map", map_api),
        Route("/api/logist/stavtrack", stavtrack_api, methods=["GET", "POST"]),
        Route("/api/logist/stavtrack/check", stavtrack_check),
        Route("/api/logist/stavtrack/import", stavtrack_import, methods=["GET", "POST"]),
        Route("/api/logist/dashboard", dashboard),
        Route("/api/logist/tiles/{z}/{x}/{y}.png", map_tile),
        Route("/api/logist/stavtrack/link", stavtrack_link, methods=["POST"]),
        Route("/api/logist/photo/{path:path}", logist_photo),
        Route("/api/logist/invoices/{uid}/done", invoice_mark_as("done"), methods=["POST"]),
        Route("/api/logist/invoices/{uid}/undo", invoice_mark_as("undo"), methods=["POST"]),
        Route("/api/logist/legs/{tid:int}/done", leg_done, methods=["POST"]),
        Route("/api/logist/fleet-alerts/{aid:int}/seen", fleet_alert_seen, methods=["POST"]),
        Route("/api/logist/assignments", assignments_api, methods=["GET"]),
        Route("/api/logist/push-token", staff_push_token, methods=["POST"]),
        Route("/api/logist/base-doc/{mid:int}", base_doc_photo),
        Route("/api/logist/day-report", day_report_api),
        Route("/api/logist/day-report.xlsx", day_report_xlsx),
        Route("/api/logist/bases/month-report", month_report_api),
        Route("/api/logist/bases/month-report.xlsx", month_report_xlsx),
        Route("/api/mech/vehicles", mech_vehicles),
        Route("/api/mech/refresh", mech_refresh, methods=["POST"]),
        Route("/api/mech/mileage", mech_mileage, methods=["POST"]),
        Route("/api/mech/plans", mech_plans, methods=["POST"]),
        Route("/api/mech/plans/{pid:int}", mech_plan_delete, methods=["DELETE"]),
        Route("/api/mech/plans/{pid:int}/done", mech_plan_done, methods=["POST"]),
        Route("/api/mech/alerts/{pid:int}/seen", mech_alert_seen, methods=["POST"]),
        Route("/api/mech/log", mech_log),
        Route("/api/mech/fuel", mech_fuel),
        Route("/api/mech/fuel/{fid}/photo", mech_fuel_photo),
        Route("/api/mech/parts", mech_parts, methods=["GET", "POST"]),
        Route("/api/mech/parts.xlsx", mech_parts_xlsx),
        Route("/api/mech/parts/{pid:int}", mech_part_delete, methods=["DELETE"]),
        Route("/api/mech/parts/{pid:int}/status", mech_part_status, methods=["POST"]),
        Route("/api/mech/repairs", mech_repairs, methods=["POST"]),
        Route("/api/mech/repairs/{rid:int}", mech_repair_delete, methods=["DELETE"]),
        Route("/api/mech/repairs/{rid:int}/done", mech_repair_done, methods=["POST"]),
        Route("/api/mech/issues", mech_issues),
        Route("/api/mech/issues/{iid}/done", mech_issue_done, methods=["POST"]),
        Route("/api/mech/issues/{iid}/photo", mech_issue_photo),
    ]


PRIVACY = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>АвтоВес Водитель — политика конфиденциальности</title>
<style>body{margin:0;background:#f4f6f8;color:#15202b;font:16px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:720px;margin:0 auto;padding:28px 18px 60px}h1{font-size:26px;line-height:1.25}h2{font-size:18px;margin-top:28px}
li{margin:4px 0}</style></head><body><main>
<h1>Политика конфиденциальности приложения «АвтоВес Водитель»</h1>
<p>Приложение «АвтоВес Водитель» — рабочий инструмент водителей компании {company}. Оно работает только с сервером
этой компании; учётную запись водителю выдаёт логист, самостоятельная регистрация не предусмотрена.</p>
<h2>Какие данные обрабатываются</h2>
<ul>
<li>логин и имя водителя, которые завёл логист; пароль хранится на сервере только в зашифрованном (хешированном) виде;</li>
<li>госномера тягача и полуприцепа, результаты взвешиваний на весах компании и фото машины с камер весовой;</li>
<li>сведения о выгрузках: клиент, адрес, объём, время, отметка об оплате, номер пломбы и её фото, отметка о гарантийном талоне, комментарий водителя;</li>
<li>отметки водителя по заказу: «Еду к клиенту», «На месте», записи о загрузке газа на базе, дозаправке цистерны газом
и заправке машины топливом (литры, сумма, фото чека);</li>
<li>у кладовщика и механика, которые входят в то же приложение: приход газа на базу и фото накладной, пробег машин и отметки о ТО;</li>
<li>заказы, которые логист назначил водителю;</li>
<li>технический идентификатор устройства для уведомлений (токен Firebase Cloud Messaging).</li>
</ul>
<p>Камера и галерея используются только по нажатию «Сфотографировать пломбу»: снимок уходит на сервер компании
вместе с выгрузкой. Местоположение используется только на телефоне — чтобы подсказать водителю, что машина на базе
и можно взвеситься; координаты телефона на сервер не передаются. Доступ к контактам, микрофону и другим файлам
приложение не запрашивает.</p>
<h2>Зачем</h2>
<p>Для учёта рейсов, взвешиваний и выгрузок газа, расчёта сверки с весами, выставления счетов клиентам
и отправки водителю уведомлений о новых заказах.</p>
<h2>Где хранятся и кому передаются</h2>
<p>Данные передаются по защищённому соединению (HTTPS) и хранятся на сервере компании {company}.
Третьим лицам не продаются и не передаются, кроме сервиса Google Firebase Cloud Messaging, через который
доставляются уведомления (передаётся только текст уведомления и токен устройства).
При открытии маршрута приложение передаёт координаты точек доставки в приложение или на сайт Яндекс Карт.</p>
<h2>Сколько хранятся</h2>
<p>Записи о взвешиваниях и выгрузках хранятся, пока они нужны компании для учёта и отчётности.
После выхода из приложения данные входа на телефоне удаляются.</p>
<h2>Удаление данных и вопросы</h2>
<p>Чтобы удалить учётную запись и связанные с ней данные или задать вопрос, обратитесь: {contact}.</p>
</main></body></html>
"""
