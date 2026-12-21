"""Обновление приложения водителя без ручной рассылки APK.

Сборка на GitHub выкладывает подписанный APK в выпуск (Release) репозитория вместе с version.json.
Сервер раз в 10 минут смотрит последний выпуск, скачивает APK к себе и раздаёт телефонам:
  GET /api/app/update      → {"build": 117, "version": "2.6", "url": "/api/app/update.apk"} или {"build": 0}
  GET /api/app/update.apk  → сам файл
Телефоны ходят только на наш сервер — GitHub им не нужен."""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("updates")
UA = {"User-Agent": "AvtoVes-server", "Accept": "application/vnd.github+json"}


class Updates:
    def __init__(self, data_dir: str | Path, repo: str, every_s: int = 600):
        self.dir = Path(data_dir) / "app_update"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.repo = repo.strip()
        self.every_s = every_s
        self.checked = 0.0
        self.lock = threading.Lock()
        self.info = self._load()

    def _load(self) -> dict:
        try:
            info = json.loads((self.dir / "latest.json").read_text(encoding="utf-8"))
            return info if (self.dir / info["file"]).is_file() else {}
        except (OSError, ValueError, KeyError):
            return {}

    @staticmethod
    def _get(url: str, timeout: int = 30) -> bytes:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:  # noqa: S310
            return r.read()

    def refresh(self) -> dict:
        """Последний выпуск на GitHub; новый APK скачивается один раз и лежит в data/app_update."""
        if not self.repo:
            return self.info
        rel = json.loads(self._get(f"https://api.github.com/repos/{self.repo}/releases/latest"))
        assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
        if "version.json" not in assets or "AvtoVes.apk" not in assets:
            return self.info
        ver = json.loads(self._get(assets["version.json"]))
        build = int(ver["build"])
        if build <= int(self.info.get("build") or 0):
            return self.info
        data = self._get(assets["AvtoVes.apk"], timeout=180)
        if len(data) < 100_000 or data[:2] != b"PK":           # APK — это zip
            raise ValueError("скачанный APK повреждён")
        name = f"avtoves-{build}.apk"
        (self.dir / (name + ".tmp")).write_bytes(data)
        (self.dir / (name + ".tmp")).replace(self.dir / name)
        info = {"build": build, "version": str(ver.get("version") or ""), "file": name, "size": len(data)}
        (self.dir / "latest.json").write_text(json.dumps(info), encoding="utf-8")
        for old in self.dir.glob("avtoves-*.apk"):
            if old.name != name:
                old.unlink(missing_ok=True)
        self.info = info
        log.info("новая версия приложения водителя: %s (сборка %s)", info["version"], build)
        return info

    def latest(self) -> dict:
        """Что знаем сейчас; проверка GitHub — в фоне, не чаще раза в 10 минут."""
        now = time.time()
        if now - self.checked > self.every_s and self.lock.acquire(blocking=False):
            self.checked = now

            def work():
                try:
                    self.refresh()
                except Exception as ex:  # noqa: BLE001 — нет связи с GitHub: раздаём то, что уже скачано
                    log.warning("проверка обновления приложения: %s", ex)
                finally:
                    self.lock.release()
            threading.Thread(target=work, name="app-update", daemon=True).start()
        return self.info

    def apk(self) -> Path | None:
        f = self.dir / self.info["file"] if self.info.get("file") else None
        return f if f and f.is_file() else None
