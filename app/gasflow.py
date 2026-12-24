"""Движение газа по весам и по записям — в килограммах.

Правило одно: газ никуда не девается. Между двумя взвешиваниями машины
    изменение веса = залито на базе + долито в пути − слито клиентам − слито на базу (и топливо в баках).
Отсюда «залито на базе» известно даже без тары (она одинакова в обоих взвешиваниях) и даже если машина
взвесилась только при выезде: предыдущее взвешивание и записи водителя говорят, сколько газа в ней было.
Такие загрузки помечены est — «расчётно».
"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import containers

EST_DAYS = 7            # предыдущее взвешивание старше — расчёту не верим
EST_MIN_KG = 300        # меньше — погрешность весов, топливо, люди в кабине


def move_kg(m: dict, density: float) -> float:
    """Сколько килограммов в записи по базе. Ввели в тоннах — столько и есть, от плотности не зависит."""
    if m.get("kg") is not None:
        return m["kg"]
    if m.get("amount") is not None and m.get("unit") in ("t", "kg"):
        return m["amount"] * (1000 if m["unit"] == "t" else 1)
    return m["liters"] * density


class Flow:
    """Все взвешивания и записи с газом разом: считается один раз на запрос."""

    def __init__(self, db, density: float):
        self.db, self.density = db, density
        has = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='table'")}
        self.fuel_dens = db.fuel_settings()[0]
        fuel = {r["weighing_id"]: r["liters"] for r in db.q("SELECT weighing_id, liters FROM weigh_fuel")} if "weigh_fuel" in has else {}
        boxes = containers.carried(db)                       # перевозки контейнеров: их вес — не газ в цистерне машины
        tanks = {v["plate"] for v in db.q("SELECT plate FROM vehicles WHERE tank_l IS NOT NULL")} if boxes else set()
        self.weighs: dict[str, list[dict]] = {}
        self.trips: list[tuple[dict, dict]] = []             # «заехал → уехал» одним рейсом
        for t in db.q("SELECT t.*, a.kind AS k1, a.trailer AS tr1, b.kind AS k2, b.trailer AS tr2 FROM trips t "
                      "LEFT JOIN weighings a ON a.id=t.w1_id LEFT JOIN weighings b ON b.id=t.w2_id "
                      "WHERE t.status<>'cancelled' AND t.plate<>'' AND t.w1_ts IS NOT NULL ORDER BY t.w1_ts, t.id"):
            def ev(n, role, gas):
                f = t.get(f"fuel{n}_l")
                trailer = t[f"tr{n}"] or t.get("trailer") or ""
                return {"box": trailer not in tanks and containers.aboard(boxes.get(t["plate"]), t[f"w{n}_ts"]), "wid": t[f"w{n}_id"], "trip": t["id"], "plate": t["plate"], "ts": t[f"w{n}_ts"], "w": t[f"w{n}"],
                        "trailer": trailer, "role": role, "gas": gas, "kind": t[f"k{n}"] or "",
                        "fuel": f if f is not None else fuel.get(t[f"w{n}_id"])}
            only_out = t["w2_id"] is None and t["k1"] == "departure"        # взвесился только на выезде
            first = ev(1, "departure" if only_out else "arrival", t["gas_in"])
            mine = self.weighs.setdefault(t["plate"], [])
            mine.append(first)
            if t["w2_ts"] is not None:
                second = ev(2, "departure", t["gas_out"])
                mine.append(second)
                self.trips.append((first, second))
        for mine in self.weighs.values():
            mine.sort(key=lambda e: (e["ts"], e["wid"] or 0))
        # записи с газом по машинам: + пришло в цистерну, − ушло
        self.ops: dict[str, list[dict]] = {}

        def op(plate, ts, kg, kind, **more):
            if plate:
                self.ops.setdefault(plate, []).append({"ts": ts, "kg": kg, "kind": kind, **more})
        gas_plates = {v["plate"] for v in db.q("SELECT plate FROM vehicles WHERE tank_l IS NOT NULL OR gas_fleet=1")}
        if "unloads" in has:
            for r in db.q("SELECT plate, trailer, ts, liters FROM unloads WHERE deleted IS NULL"):
                op(r["plate"], r["ts"], -r["liters"] * density, "unload", trailer=r["trailer"] or "")
                gas_plates |= {r["plate"], r["trailer"]}
        if "refuels" in has:
            for r in db.q("SELECT plate, ts, liters, tonnes FROM refuels WHERE deleted IS NULL"):
                op(r["plate"], r["ts"], r["tonnes"] * 1000 if r["tonnes"] else r["liters"] * density, "refuel")
        if "base_moves" in has:
            for r in db.q("SELECT * FROM base_moves WHERE deleted IS NULL AND kind IN ('loading','return') AND plate<>''"):
                kg = move_kg(r, density)
                op(r["plate"], r["ts"], kg if r["kind"] == "loading" else -kg, r["kind"], base_id=r["base_id"])
        for mine in self.ops.values():
            mine.sort(key=lambda o: o["ts"])
        self.gas_plates = gas_plates - {"", None}
        self._loads = None

    # ---- загрузки на базе с весами
    def _between(self, plate: str, a: str, b: str, kinds=None) -> float:
        return sum(o["kg"] for o in self.ops.get(plate, []) if a < o["ts"] <= b and (kinds is None or o["kind"] in kinds))

    def _delta(self, a: dict, b: dict) -> float:
        """На сколько килограммов газа стало больше от взвешивания a к b (тара одна и та же, топливо — если известно)."""
        burnt = (b["fuel"] - a["fuel"]) * self.fuel_dens if a["fuel"] is not None and b["fuel"] is not None else 0.0
        return b["w"] - a["w"] - burnt

    def loads(self) -> tuple[list[dict], list[dict]]:
        """(загрузки, чего не хватило для расчёта)."""
        if self._loads is not None:
            return self._loads
        base = self.db.q("SELECT id FROM bases WHERE scale=1 AND active=1 ORDER BY id LIMIT 1")
        out, gaps = [], []
        if not base:
            self._loads = (out, gaps)
            return self._loads
        bid = base[0]["id"]

        def add(e, kg, ts, how, comment, key):
            out.append({"id": key, "base_id": bid, "kind": "loading", "source": "scale", "ts": ts, "plate": e["plate"],
                        "trailer": e["trailer"], "liters": round(kg / self.density), "kg": round(kg), "doc": "",
                        "comment": comment, "est": how != "pair", "how": how})

        def gap(e, text):
            gaps.append({"ts": e["ts"], "plate": e["plate"], "trailer": e["trailer"], "text": text})

        for a, b in self.trips:
            gas = self.gas_plates & {a["plate"], a["trailer"], b["trailer"]}
            if a["box"] or b["box"]:
                continue
            if a["gas"] is not None and b["gas"] is not None:
                kg, comment = b["gas"] - a["gas"], "по весам"
            elif not gas or not (a["kind"] == "arrival" and b["kind"] == "departure"):
                continue                                     # не газовоз: весы взвешивают и другие машины
            elif a["trailer"] != b["trailer"]:
                gap(b, "Уехал с другим прицепом, а тара не записана: сколько залили, не известно")
                continue
            else:
                kg, comment = self._delta(a, b), "по весам, тара не записана"
            # слив на базу и загрузка, записанные руками между взвешиваниями, уже учтены в остатке базы отдельно
            kg -= self._between(a["plate"], a["ts"], b["ts"], ("return", "loading"))
            add(b, kg, b["ts"], "pair", comment, f"t{b['trip']}")
        for plate, mine in self.weighs.items():
            for i, e in enumerate(mine):
                if e["kind"] not in ("arrival", "departure") or not self.gas_plates & {plate, e["trailer"]}:
                    continue
                prev = mine[i - 1] if i else None
                out_only = e["role"] == "departure" and not (prev and prev["trip"] == e["trip"])
                in_again = e["role"] == "arrival" and prev is not None and prev["role"] == "arrival" and prev["kind"] == "arrival"
                if not out_only and not in_again:
                    continue
                if e["box"] or prev and prev["box"]:
                    continue
                old = prev and prev["ts"] < (datetime.fromisoformat(e["ts"]) - timedelta(days=EST_DAYS)).isoformat(timespec="seconds")
                if not prev or old or prev["trailer"] != e["trailer"]:
                    if out_only:
                        gap(e, "Не взвесился при въезде, и сравнить не с чем: " + (
                            "раньше эта машина не взвешивалась" if not prev else
                            f"прошлое взвешивание больше {EST_DAYS} дней назад" if old else "прошлый раз был другой прицеп"))
                    continue
                kg = self._delta(prev, e) - self._between(plate, prev["ts"], e["ts"])
                if kg > EST_MIN_KG:
                    if out_only:
                        add(e, kg, e["ts"], "out", "расчётно: не взвесился при въезде", f"e{e['wid']}")
                    else:
                        add(prev, kg, prev["ts"], "in", "расчётно: не взвесился при выезде", f"e{prev['wid']}")
                elif out_only and kg < -EST_MIN_KG:
                    gap(e, f"Не взвесился при въезде; газа меньше, чем должно быть по записям, на {round(-kg)} кг")
        out.sort(key=lambda x: x["ts"])
        gaps.sort(key=lambda x: x["ts"], reverse=True)
        self._loads = (out, gaps)
        return self._loads

    # ---- сколько газа в машине
    def truck_now(self, plate: str, kind: str = "") -> dict | None:
        """Расчётный остаток: последнее взвешивание плюс всё, что записано после. plate — машина или прицеп (kind='trailer')."""
        if kind == "trailer":
            seen = [e for mine in self.weighs.values() for e in mine if e["trailer"] == plate]
        else:
            seen = self.weighs.get(plate, [])
        seen = [e for e in seen if e["gas"] is not None]
        if not seen:
            return None
        last = max(seen, key=lambda e: (e["ts"], e["wid"] or 0))
        later = [e["ts"] for e in self.weighs[last["plate"]] if e["ts"] > last["ts"]]        # потом тягач ушёл с другим прицепом
        cut = min(later) if later and kind == "trailer" else "9999"
        ops = [o for o in self.ops.get(last["plate"], []) if last["ts"] < o["ts"] < cut
               and (kind != "trailer" or not o.get("trailer") or o["trailer"] == plate)]
        kg = max(0.0, last["gas"] + sum(o["kg"] for o in ops))
        return {"kg": round(kg), "liters": round(kg / self.density), "at": ops[-1]["ts"] if ops else last["ts"],
                "weighed": last["ts"], "wid": last["wid"], "with": last["trailer"]}

    def truck_period(self, plate: str, start: str, end: str) -> dict:
        """Газ машины за период, кг: было, залито, долито, слито, вернул на базу, не сходится с весами, осталось."""
        steps = [(e["ts"], 0, e) for e in self.weighs.get(plate, [])] + [(o["ts"], 1, o) for o in self.ops.get(plate, [])]
        # «не взвесился при выезде»: газ залит, но видно это только по следующему приезду
        steps += [(x["ts"], 1, {"kind": "est", "kg": x["kg"]}) for x in self.loads()[0] if x["plate"] == plate and x["how"] == "in"]
        steps.sort(key=lambda s: (s[0], s[1]))
        bal = opening = last = None
        began = False
        tot = {"loaded": 0.0, "refuel": 0.0, "unload": 0.0, "return": 0.0, "diff": 0.0}
        checks = 0                  # сколько раз весы можно было сравнить с записями
        trailers = set()
        for ts, is_op, x in steps:
            if ts > end:
                break
            inside = ts >= start
            if inside and not began:
                opening, began = bal, True
            if is_op:
                bal = None if bal is None else bal + x["kg"]
                if inside and x["kind"] in ("refuel", "unload", "return"):
                    tot[x["kind"]] += abs(x["kg"])
                elif inside and x["kind"] == "loading":
                    tot["loaded"] += x["kg"]
                continue
            if inside and x["trailer"]:
                trailers.add(x["trailer"])
            if x["gas"] is not None:
                if inside and bal is not None and x["role"] == "arrival" and last and last["trailer"] == x["trailer"]:
                    tot["diff"] += x["gas"] - bal
                    checks += 1
                bal = x["gas"]
            last = x
        if not began:
            opening = bal
        tot["loaded"] += sum(x["kg"] for x in self.loads()[0] if x["plate"] == plate and start <= x["ts"] <= end)
        return {"plate": plate, "trailers": sorted(trailers), "active": began, "start": opening, "end": bal,
                "weighed": last["ts"] if last else None, "checks": checks, **tot}
