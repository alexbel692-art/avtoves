"""amoCRM: заявки на доставку газа для кабинета логиста.

Сервер забирает из amoCRM сделки с датой доставки — как лист «Сделки» в Google-таблице логиста —
и раскладывает их по дням и базам. Логист выбирает водителя, заявка становится заказом в приложении водителя.

Данные приходят двумя путями, как в личном кабинете клиента (gaslk):
- вебхук: amoCRM сама присылает POST (form-urlencoded: leads[update][0][id]=…, leads[delete][0][id]=…)
  на адрес /api/amocrm/hook/<секрет> при каждом изменении сделки — заявка обновляется сразу;
- обмен по расписанию (раз в несколько минут) — страховка, если вебхук не дошёл.
По id из вебхука сделка перечитывается через API целиком: в самом вебхуке нет контакта и телефона,
а даты приходят строкой.

Доступ — «долгосрочный токен» интеграции amoCRM (amoМаркет → Создать интеграцию → Ключи и доступы).
API v4: GET /api/v4/leads, /leads/custom_fields, /leads/pipelines, /contacts, /users.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

log = logging.getLogger("amocrm")

LOST = 143        # «Закрыто и не реализовано» — такие сделки в заявки не попадают
ROLES = [
    ("day", "Дата доставки"),
    ("district", "Район"),
    ("highway", "Направление (шоссе)"),
    ("base", "База"),
    ("liters", "Литры план"),
    ("conditions", "Особые условия"),
    ("address", "Адрес"),
]
# По каким словам в названии поля amoCRM узнать его роль (первое совпадение)
GUESS = {
    "day": ["дата доставки", "дата заправки", "дата отгрузки", "дата заказа", "дата"],
    "district": ["район"],
    "highway": ["направлен", "шоссе"],
    "base": ["база", "базы"],
    "liters": ["литры план", "литры, план", "литров", "литры", "объём", "объем"],
    "conditions": ["особые услов", "услови", "комментарий логист", "примечан"],
    "address": ["адрес"],
}
# Поля сделки в amoCRM компании (их же использует личный кабинет клиента gaslk): берутся первыми, если есть
KNOWN_FIELDS = {"day": 825487, "address": 825393, "liters": 828019}
# База по району, если в сделке она не указана (таблица «Лист2» логиста)
BASE_BY_DISTRICT = {
    "Балашиха г.о.": "Мотяково", "Богородский г.о.": "Мотяково", "Бронницы г.о.": "Мотяково",
    "Владимирская область": "Мотяково", "Волоколамский": "Онуфриево", "Воскресенский": "Мотяково",
    "Домодедовский": "Мотяково", "Егорьевский": "Мотяково", "Зарайский": "Мотяково", "Истринский": "Онуфриево",
    "Калужская область": "Онуфриево", "Каширский": "Мотяково", "Клинский": "Онуфриево", "Коломенский": "Мотяково",
    "Красногорский": "Онуфриево", "Ленинский": "Мотяково", "Лотошинский": "Онуфриево", "Луховицкий": "Мотяково",
    "Люберецкий": "Мотяково", "Можайский": "Онуфриево", "Мытищинский": "Мотяково", "Наро-Фоминский": "Онуфриево",
    "Ногинский": "Мотяково", "Одинцовский": "Онуфриево", "Озерский": "Мотяково", "Орехово-Зуевский": "Мотяково",
    "Павлово-Посадский": "Мотяково", "Подольский": "Мотяково", "Пушкинский": "Мотяково", "Раменский": "Мотяково",
    "Рузский": "Онуфриево", "Рязанская область": "Мотяково", "Сергиево-Посадский": "Мотяково",
    "Серебряно-Прудский": "Мотяково", "Серпуховский": "Мотяково", "Смоленская область": "Онуфриево",
    "Солнечногорский": "Онуфриево", "Ступинский": "Мотяково", "Талдомский": "Онуфриево",
    "Тульская область": "Мотяково", "Чеховский": "Мотяково", "Шатурский": "Мотяково", "Шаховской": "Онуфриево",
    "Щелковский": "Мотяково", "Ярославская область": "Мотяково",
}
DEFAULTS = {"enabled": False, "domain": "", "token": "", "pipeline_id": 0, "interval_min": 5, "days_back": 45,
            "fields": {}, "cursor": 0, "last_sync": "", "last_error": "", "last_count": 0,
            "hook_secret": "", "last_hook": "", "hook_count": 0}
SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS amo_leads (
    lead_id    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    pipeline_id INTEGER,
    status_id  INTEGER,
    status     TEXT NOT NULL DEFAULT '',
    lost       INTEGER NOT NULL DEFAULT 0,
    day        TEXT,                       -- дата доставки (ГГГГ-ММ-ДД); без даты сделка — ещё не заявка
    district   TEXT NOT NULL DEFAULT '',
    highway    TEXT NOT NULL DEFAULT '',
    base       TEXT NOT NULL DEFAULT '',
    liters     REAL,
    client     TEXT NOT NULL DEFAULT '',
    contact_id INTEGER,
    phone      TEXT NOT NULL DEFAULT '',
    manager    TEXT NOT NULL DEFAULT '',
    conditions TEXT NOT NULL DEFAULT '',
    address    TEXT NOT NULL DEFAULT '',
    updated    INTEGER NOT NULL DEFAULT 0, -- updated_at в amoCRM
    synced     TEXT NOT NULL,
    first_seen TEXT,                       -- когда заявка впервые пришла (для уведомлений в кабинете)
    order_id   INTEGER
);
CREATE INDEX IF NOT EXISTS ix_amo_leads_day ON amo_leads(day);
"""
LEAD_COLS = ("name", "pipeline_id", "status_id", "status", "lost", "day", "district", "highway", "base", "liters",
             "client", "contact_id", "phone", "manager", "conditions", "address", "updated")


class AmoError(Exception):
    pass


def clean_domain(value: str) -> str:
    """«https://company.amocrm.ru/leads/...» или «company» → «company.amocrm.ru»."""
    v = str(value or "").strip().lower()
    v = re.sub(r"^https?://", "", v).split("/")[0]
    if v and "." not in v:
        v += ".amocrm.ru"
    if v and not re.fullmatch(r"[a-z0-9-]+\.(amocrm\.(ru|com)|kommo\.com)", v):
        raise AmoError("Адрес amoCRM: укажите адрес вида company.amocrm.ru")
    return v


def as_day(value) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        return datetime.fromtimestamp(int(value)).date().isoformat()
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(s[:10], fmt).date().isoformat()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return None


def as_liters(value) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if value > 0 else None
    found = re.search(r"\d[\d\s]*(?:[.,]\d+)?", str(value))
    if not found:
        return None
    num = float(re.sub(r"\s", "", found.group(0)).replace(",", "."))
    return num if num > 0 else None


def field_text(cf: dict | None) -> str:
    if not cf:
        return ""
    vals = [v.get("value") for v in cf.get("values") or [] if v.get("value") not in (None, "")]
    return ", ".join(" ".join(str(v).split()) for v in vals)


def parse_form(raw: bytes) -> dict:
    """Тело вебхука amoCRM (как formDataToObject в gaslk): «leads[update][0][id]=5» → {"leads": {"update": [{"id": "5"}]}}."""
    result: dict = {}
    for key, value in urllib.parse.parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True):
        keys = [k for k in re.split(r"\]\[|\[|\]", key) if k != ""]
        cur = result
        for i, k in enumerate(keys):
            if isinstance(cur, list):
                idx = int(k) if k.isdigit() else len(cur)
                while len(cur) <= idx:
                    cur.append(None)
                if i == len(keys) - 1:
                    cur[idx] = value
                else:
                    if cur[idx] is None:
                        cur[idx] = [] if keys[i + 1].isdigit() else {}
                    cur = cur[idx]
            else:
                if i == len(keys) - 1:
                    cur[k] = value
                else:
                    if not isinstance(cur.get(k), (dict, list)):
                        cur[k] = [] if keys[i + 1].isdigit() else {}
                    cur = cur[k]
    return result


def hook_leads(payload: dict) -> tuple[set[int], set[int]]:
    """Какие сделки изменились и какие удалены (события add, update, status, responsible, restore, delete)."""
    changed, deleted = set(), set()
    leads = payload.get("leads") if isinstance(payload.get("leads"), dict) else {}
    for event, items in leads.items():
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and str(item.get("id", "")).isdigit():
                (deleted if event == "delete" else changed).add(int(item["id"]))
    return changed - deleted, deleted


def guess_fields(fields: list[dict]) -> dict:
    out, used = {}, set()
    ids = {f["id"] for f in fields}
    for role, fid in KNOWN_FIELDS.items():
        if fid in ids:
            out[role] = fid
            used.add(fid)
    for role, words in GUESS.items():
        if role in out:
            continue
        for w in words:
            hit = next((f for f in fields if f["id"] not in used and w in f["name"].casefold()
                        and (role != "day" or f["type"] in ("date", "date_time", "birthday"))), None)
            if hit:
                out[role] = hit["id"]
                used.add(hit["id"])
                break
    return out


class AmoCRM:
    def __init__(self, db, opener=None):
        self.db = db
        self.opener = opener or urllib.request.urlopen
        with db.lock:
            db.conn.executescript(SCHEMA)
            if "first_seen" not in {r[1] for r in db.conn.execute("PRAGMA table_info(amo_leads)")}:
                db.conn.execute("ALTER TABLE amo_leads ADD COLUMN first_seen TEXT")
            db.conn.commit()
        self.lock = threading.Lock()          # одна синхронизация за раз
        self.on_lead = None                   # вызывается для каждой изменившейся заявки с заказом
        self.thread = None
        self.wake = threading.Event()
        self.hook_thread = None
        self.hook_wake = threading.Event()
        self.hook_queue: dict[int, bool] = {}   # id сделки → удалена
        self.hook_lock = threading.Lock()
        self.cache: dict[str, tuple[float, dict]] = {}

    # ---- настройки (ключ доступа наружу не отдаётся)
    def settings(self) -> dict:
        rows = self.db.q("SELECT value FROM kv WHERE key='amocrm'")
        out = json.loads(json.dumps(DEFAULTS))
        if rows:
            out.update(json.loads(rows[0]["value"]))
        return out

    def save(self, new: dict):
        cur = self.settings()
        resync = any(k in new and new[k] != cur.get(k) for k in ("domain", "pipeline_id", "fields", "days_back"))
        cur.update({k: v for k, v in new.items() if k in DEFAULTS})
        if resync:
            cur["cursor"] = 0                 # поля или воронка другие — сделки перечитываются заново
        self.db.x("INSERT INTO kv(key, value) VALUES('amocrm', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (json.dumps(cur, ensure_ascii=False),))
        self.wake.set()

    def hook_secret(self) -> str:
        s = self.settings()
        if not s["hook_secret"]:
            s["hook_secret"] = secrets.token_urlsafe(18)
            self._mark(hook_secret=s["hook_secret"])
        return s["hook_secret"]

    def public(self) -> dict:
        s = self.settings()
        return ({k: v for k, v in s.items() if k not in ("token", "cursor", "hook_secret")}
                | {"token_set": bool(s["token"]), "ready": self.ready(), "roles": ROLES})

    def ready(self) -> bool:
        s = self.settings()
        return bool(s["enabled"] and s["domain"] and s["token"] and s["fields"].get("day"))

    # ---- запросы
    def _get(self, path: str, params: list | None = None, s: dict | None = None):
        s = s or self.settings()
        if not s["domain"] or not s["token"]:
            raise AmoError("amoCRM не подключён: укажите адрес и ключ доступа")
        url = f"https://{s['domain']}/api/v4/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + s["token"],
                                                   "Accept": "application/json", "User-Agent": "AvtoVes"})
        for attempt in range(3):
            try:
                with self.opener(req, timeout=20) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as ex:
                if ex.code == 204:
                    return None
                if ex.code == 429 and attempt < 2:
                    time.sleep(1.5)
                    continue
                if ex.code in (401, 403):
                    raise AmoError("amoCRM не принял ключ доступа: проверьте долгосрочный токен и адрес") from None
                raise AmoError(f"amoCRM ответил ошибкой {ex.code}") from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                raise AmoError("Нет связи с amoCRM") from None
        raise AmoError("amoCRM ограничил число запросов, повторите позже")

    def _pages(self, path: str, key: str, params: list, s: dict, limit_pages: int = 200):
        page = 1
        while page <= limit_pages:
            data = self._get(path, params + [("limit", 250), ("page", page)], s)
            items = ((data or {}).get("_embedded") or {}).get(key) or []
            yield from items
            if not items or not ((data or {}).get("_links") or {}).get("next"):
                return
            page += 1

    def meta(self, s: dict | None = None) -> dict:
        """Поля сделок и воронки — для настройки, какое поле что значит."""
        s = s or self.settings()
        fields = [{"id": f["id"], "name": f.get("name") or "", "type": f.get("type") or ""}
                  for f in self._pages("leads/custom_fields", "custom_fields", [], s)]
        pipelines = [{"id": p["id"], "name": p.get("name") or "",
                      "statuses": {st["id"]: st.get("name") or "" for st in (p.get("_embedded") or {}).get("statuses") or []}}
                     for p in self._pages("leads/pipelines", "pipelines", [], s, 5)]
        return {"fields": fields, "pipelines": pipelines, "guess": guess_fields(fields)}

    # ---- синхронизация
    def sync(self, full: bool = False) -> dict:
        with self.lock:
            s = self.settings()
            started = int(time.time())
            try:
                res = self._sync(s, full)
            except AmoError as ex:
                self._mark(last_error=str(ex), last_sync=datetime.now().isoformat(timespec="seconds"))
                log.warning("amoCRM обмен: %s", ex)
                raise
            self._mark(last_error="", last_sync=datetime.now().isoformat(timespec="seconds"),
                       last_count=res["count"], cursor=max(res["cursor"], 0) or started - 60)
            if res["count"] or full:
                log.info("amoCRM обмен: получено сделок %s, изменилось заявок %s", res["count"], res["changed"])
            return res

    def _mark(self, **kw):
        cur = self.settings()
        cur.update(kw)
        self.db.x("INSERT INTO kv(key, value) VALUES('amocrm', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (json.dumps(cur, ensure_ascii=False),))

    def _sync(self, s: dict, full: bool) -> dict:
        fmap = {k: int(v) for k, v in (s.get("fields") or {}).items() if v}
        if not fmap.get("day"):
            raise AmoError("Не выбрано поле «Дата доставки» в настройках amoCRM")
        since = 0 if full else int(s.get("cursor") or 0)
        if not since:
            since = int(time.time()) - int(s.get("days_back") or 45) * 86400
        params = [("with", "contacts"), ("filter[updated_at][from]", since), ("order[updated_at]", "asc")]
        if s.get("pipeline_id"):
            params.append(("filter[pipeline_id]", int(s["pipeline_id"])))
        leads = list(self._pages("leads", "leads", params, s))
        if not leads:
            return {"count": 0, "changed": 0, "cursor": since}
        changed, cursor = self._process(leads, s, fmap)
        return {"count": len(leads), "changed": changed, "cursor": max(cursor, since)}

    def _cached(self, name: str, load, ttl: float = 600) -> dict:
        hit = self.cache.get(name)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        val = load()
        self.cache[name] = (time.time(), val)
        return val

    def _process(self, leads: list[dict], s: dict, fmap: dict) -> tuple[int, int]:
        """Сделки из API → заявки: подтягивает контакты (имя, телефоны), ответственных и этапы."""
        def load_statuses():
            out = {}
            for p in self._pages("leads/pipelines", "pipelines", [], s, 5):
                for st_ in (p.get("_embedded") or {}).get("statuses") or []:
                    out[st_["id"]] = st_.get("name") or ""
            return out
        statuses = self._cached("statuses", load_statuses)
        users = self._cached("users", lambda: {u["id"]: u.get("name") or "" for u in self._pages("users", "users", [], s, 20)})
        contact_ids = []
        for lead in leads:
            cs = (lead.get("_embedded") or {}).get("contacts") or []
            main = next((c for c in cs if c.get("is_main")), cs[0] if cs else None)
            lead["_contact"] = main["id"] if main else None
            if main and main["id"] not in contact_ids:
                contact_ids.append(main["id"])
        contacts = {}
        for i in range(0, len(contact_ids), 50):
            chunk = contact_ids[i:i + 50]
            for c in self._pages("contacts", "contacts", [("filter[id][]", x) for x in chunk], s, 5):
                phones = []
                for cf in c.get("custom_fields_values") or []:
                    if cf.get("field_code") == "PHONE":
                        phones += [" ".join(str(v.get("value")).split()) for v in cf.get("values") or [] if v.get("value")]
                contacts[c["id"]] = {"name": " ".join(str(c.get("name") or "").split()), "phone": ", ".join(phones)}
        changed = cursor = 0
        for lead in leads:
            cursor = max(cursor, int(lead.get("updated_at") or 0))
            if s.get("pipeline_id") and lead.get("pipeline_id") != int(s["pipeline_id"]):
                lead = {**lead, "is_deleted": True}      # сделку увели в другую воронку — это больше не заявка
            if self._store(lead, fmap, statuses, users, contacts):
                changed += 1
        return changed, cursor

    # ---- вебхук: amoCRM сообщает об изменении сделки сразу
    def check_secret(self, secret: str) -> bool:
        good = self.settings()["hook_secret"]
        return bool(good) and hmac.compare_digest(str(secret).encode(), good.encode())

    def hook(self, raw: bytes) -> int:
        """Принимает вебхук и сразу отвечает: сделки перечитываются в отдельном потоке
        (amoCRM ждёт ответа пару секунд и отключает вебхук, если он часто не отвечает)."""
        payload = parse_form(raw)
        sub = str((payload.get("account") or {}).get("subdomain") or "") if isinstance(payload.get("account"), dict) else ""
        domain = self.settings()["domain"]
        if sub and domain and not domain.startswith(sub + "."):
            raise AmoError("Вебхук от другого аккаунта amoCRM")
        changed, deleted = hook_leads(payload)
        events = sorted(k for k in (payload.get("leads") or {}) if isinstance(payload.get("leads"), dict))
        log.info("amoCRM вебхук принят: события %s, изменены сделки %s, удалены %s", ", ".join(events) or "—",
                 ", ".join(map(str, sorted(changed))) or "—", ", ".join(map(str, sorted(deleted))) or "—")
        with self.hook_lock:
            for lid in changed:
                self.hook_queue.setdefault(lid, False)
            for lid in deleted:
                self.hook_queue[lid] = True
        self._mark(last_hook=datetime.now().isoformat(timespec="seconds"),
                   hook_count=int(self.settings().get("hook_count") or 0) + 1)
        if changed or deleted:
            self.hook_wake.set()
        return len(changed) + len(deleted)

    def process_hooks(self) -> int:
        """Перечитывает сделки из очереди вебхука. Возвращает, сколько заявок изменилось."""
        with self.hook_lock:
            queue, self.hook_queue = self.hook_queue, {}
        if not queue:
            return 0
        if not self.ready():
            log.warning("amoCRM вебхук: обмен не настроен (адрес, ключ или поле «Дата доставки») — сделки %s пропущены",
                        ", ".join(map(str, sorted(queue))))
            return 0
        with self.lock:
            s = self.settings()
            fmap = {k: int(v) for k, v in (s.get("fields") or {}).items() if v}
            changed = 0
            for lid in [k for k, gone in queue.items() if gone]:
                if self._forget(lid):
                    changed += 1
            ids = [k for k, gone in queue.items() if not gone]
            try:
                for i in range(0, len(ids), 50):
                    chunk = ids[i:i + 50]
                    leads = list(self._pages("leads", "leads", [("with", "contacts")] + [("filter[id][]", x) for x in chunk], s, 5))
                    found = {lead["id"] for lead in leads}
                    changed += self._process(leads, s, fmap)[0]
                    for lid in set(chunk) - found:       # сделки нет (удалена или недоступна)
                        if self._forget(lid):
                            changed += 1
            except AmoError as ex:
                with self.hook_lock:                     # не потерять: повторим при следующей попытке
                    for lid in ids:
                        self.hook_queue.setdefault(lid, False)
                self._mark(last_error=str(ex))
                log.warning("amoCRM вебхук: не удалось перечитать сделки %s — %s; повтор позже",
                            ", ".join(map(str, ids)), ex)
                raise
            log.info("amoCRM вебхук обработан: сделок %s, изменилось заявок %s", len(queue), changed)
            return changed

    def _forget(self, lead_id: int) -> bool:
        old = self.db.q("SELECT * FROM amo_leads WHERE lead_id=?", (lead_id,))
        if not old or old[0]["lost"]:
            return False
        self.db.x("UPDATE amo_leads SET lost=1, synced=? WHERE lead_id=?",
                  (datetime.now().isoformat(timespec="seconds"), lead_id))
        if old[0]["order_id"] and self.on_lead:
            try:
                self.on_lead(lead_id)
            except Exception:  # noqa: BLE001
                log.exception("Не удалось снять заказ по удалённой сделке %s", lead_id)
        return True

    def _store(self, lead: dict, fmap: dict, statuses: dict, users: dict, contacts: dict) -> bool:
        by_id = {cf.get("field_id"): cf for cf in lead.get("custom_fields_values") or []}

        def val(role):
            return field_text(by_id.get(fmap.get(role)))

        day_cf = by_id.get(fmap["day"])
        day = as_day((day_cf.get("values") or [{}])[0].get("value")) if day_cf else None
        contact = contacts.get(lead.get("_contact")) or {}
        district = val("district")
        row = {
            "name": " ".join(str(lead.get("name") or "").split()),
            "pipeline_id": lead.get("pipeline_id"), "status_id": lead.get("status_id"),
            "status": statuses.get(lead.get("status_id"), ""),
            "lost": int(lead.get("status_id") == LOST or bool(lead.get("is_deleted"))),
            "day": day, "district": district, "highway": val("highway"),
            "base": val("base") or BASE_BY_DISTRICT.get(district, ""),
            "liters": as_liters(val("liters")),
            "client": contact.get("name") or " ".join(str(lead.get("name") or "").split()),
            "contact_id": lead.get("_contact"), "phone": contact.get("phone", ""),
            "manager": users.get(lead.get("responsible_user_id"), ""),
            "conditions": val("conditions")[:500], "address": val("address")[:300],
            "updated": int(lead.get("updated_at") or 0),
        }
        old = self.db.q("SELECT * FROM amo_leads WHERE lead_id=?", (lead["id"],))
        if not old and (row["day"] is None or row["lost"]):
            return False                       # не заявка и не была ею
        now = datetime.now().isoformat(timespec="seconds")
        if old:
            same = all(old[0][k] == row[k] for k in LEAD_COLS if k != "updated")
            self.db.x(f"UPDATE amo_leads SET {', '.join(k + '=?' for k in LEAD_COLS)}, synced=? WHERE lead_id=?",
                      (*row.values(), now, lead["id"]))
            if same:
                return False
            if old[0]["order_id"] and self.on_lead:
                try:
                    self.on_lead(lead["id"])
                except Exception:  # noqa: BLE001 — ошибка одной заявки не должна останавливать обмен
                    log.exception("Не удалось обновить заказ по сделке %s", lead["id"])
        else:
            self.db.x(f"INSERT INTO amo_leads(lead_id, {', '.join(LEAD_COLS)}, synced, first_seen) "
                      f"VALUES(?{', ?' * len(LEAD_COLS)}, ?, ?)", (lead["id"], *row.values(), now, now))
        return True

    # ---- обмен по расписанию
    def start(self):
        if self.thread:
            return
        self.thread = threading.Thread(target=self._loop, name="amocrm", daemon=True)
        self.thread.start()
        self.hook_thread = threading.Thread(target=self._hook_loop, name="amocrm-hook", daemon=True)
        self.hook_thread.start()

    def _hook_loop(self):
        while True:
            self.hook_wake.wait(60)
            self.hook_wake.clear()
            time.sleep(1)            # amoCRM шлёт несколько событий подряд — собираем их в один запрос
            try:
                self.process_hooks()
            except AmoError as ex:
                log.warning("amoCRM, вебхук: %s", ex)
            except Exception:  # noqa: BLE001
                log.exception("amoCRM, вебхук: сбой")

    def _loop(self):
        while True:
            s = self.settings()
            if self.ready():
                try:
                    self.sync()
                except AmoError:
                    pass                    # уже в журнале: «amoCRM обмен: …»
                except Exception:  # noqa: BLE001
                    log.exception("amoCRM: сбой обмена")
            self.wake.wait(max(1, int(s.get("interval_min") or 5)) * 60)
            self.wake.clear()
