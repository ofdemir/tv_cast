"""Geçmiş ve 'kaldığın yerden devam' konumları (data/state.json)."""
import json
import os
import time

MAX_HISTORY = 30
SAVE_EVERY = 10  # sn
FINISH_MARGIN = 90  # sona bu kadar kala bitmiş say


class Store:
    def __init__(self, path: str):
        self.path = path
        self.data = {"history": [], "positions": {}, "catalog": {}, "watched": {}}
        self._dirty = False
        self._last_save = 0.0
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.data.update(json.load(f))
            except (OSError, ValueError):
                pass
        self.data.setdefault("catalog", {})
        self.data.setdefault("watched", {})

    @property
    def history(self):
        return self.data["history"]

    @property
    def catalog(self):
        return self.data["catalog"]

    @property
    def watched(self):
        return self.data["watched"]

    def is_watched(self, key: str) -> bool:
        return key in self.watched

    def mark_watched(self, key: str):
        self.watched[key] = int(time.time())

    def unmark_watched(self, key: str):
        self.watched.pop(key, None)

    def position(self, key: str) -> float | None:
        p = self.data["positions"].get(key)
        return p["t"] if p else None

    def position_info(self, key: str) -> dict | None:
        return self.data["positions"].get(key)

    @staticmethod
    def _finished(t: float, duration: float | None, ended: bool) -> bool:
        if ended:
            return True
        if not duration or duration <= 0:
            return False
        # Uzun bölümlerde son 90 sn, kısa videolarda son %10 bitmiş sayılır
        return t >= max(duration - FINISH_MARGIN, duration * 0.9)

    def set_position(self, key: str, t: float, duration: float | None,
                     ended: bool = False):
        pos = self.data["positions"]
        finished = self._finished(t, duration, ended)
        if finished:
            had_pos = pos.pop(key, None) is not None
            was_watched = self.is_watched(key)
            self.mark_watched(key)
            if had_pos or not was_watched:
                self._dirty = True
                self.save()
            return
        if t < 30 or (duration and t > duration - FINISH_MARGIN):
            # Başlarda ya da sona yakınsa konum hatırlamaya değmez
            changed = pos.pop(key, None) is not None
        else:
            changed = abs((pos.get(key) or {}).get("t", -100) - t) >= 5
            if changed:
                pos[key] = {"t": round(t, 1), "d": duration, "ts": int(time.time())}
        if changed:
            self._dirty = True
            self.maybe_save()

    def _catalog_favorite(self, url: str) -> bool:
        for entry in self.catalog.values():
            for ep in entry.get("episodes", []):
                if ep.get("url") == url:
                    return bool(ep.get("favorite"))
        return False

    def add_history(self, entry: dict):
        old = next((e for e in self.history if e.get("url") == entry["url"]), None)
        favorite = bool(old and old.get("favorite")) or self._catalog_favorite(entry["url"])
        h = [e for e in self.history if e.get("url") != entry["url"]]
        h.insert(0, {**entry, "favorite": favorite, "ts": int(time.time())})
        self.data["history"] = h[:MAX_HISTORY]
        keep = {e["url"] for e in self.data["history"]}
        self.data["positions"] = {k: v for k, v in self.data["positions"].items() if k in keep}
        self._dirty = True
        self.save()

    def add_catalog_episodes(self, series_key: str, series: dict,
                             episodes: list[dict]) -> tuple[int, int]:
        """Keşfedilen bölümleri dizi kataloğuna ekler; (toplam, yeni) döndürür."""
        catalog = self.data.setdefault("catalog", {})
        entry = catalog.setdefault(series_key, {"title": series.get("title", ""),
                                                "source": series.get("source", ""),
                                                "episodes": []})
        entry["title"] = series.get("title") or entry.get("title", "")
        entry["source"] = series.get("source") or entry.get("source", "")
        entry["updated"] = int(time.time())
        old = {ep["url"]: ep for ep in entry.get("episodes", [])}
        added = 0
        for ep in episodes:
            prev = old.get(ep["url"])
            if prev is None:
                added += 1
                old[ep["url"]] = {**ep, "favorite": False}
            else:
                prev.update({k: v for k, v in ep.items() if k != "favorite"})
        entry["episodes"] = sorted(
            old.values(),
            key=lambda e: (e.get("season") or 0, e.get("episode") or 0, e.get("url", "")))
        self._dirty = True
        self.save()
        return len(entry["episodes"]), added

    def remove_history(self, url: str):
        before = len(self.history)
        self.data["history"] = [e for e in self.history if e.get("url") != url]
        self.data["positions"].pop(url, None)
        watched_changed = self.watched.pop(url, None) is not None
        catalog_changed = False
        for entry in self.catalog.values():
            eps = entry.get("episodes", [])
            kept = [ep for ep in eps if ep.get("url") != url]
            if len(kept) != len(eps):
                entry["episodes"] = kept
                catalog_changed = True
        if len(self.data["history"]) != before or catalog_changed or watched_changed:
            self._dirty = True
            self.save()

    def clear_history(self):
        if self.history or self.data["positions"] or self.catalog or self.watched:
            self.data["history"] = []
            self.data["positions"] = {}
            self.data["catalog"] = {}
            self.data["watched"] = {}
            self._dirty = True
            self.save()

    def set_favorite(self, url: str, favorite: bool) -> bool:
        found = False
        for e in self.history:
            if e.get("url") == url:
                e["favorite"] = bool(favorite)
                found = True
        for entry in self.catalog.values():
            for ep in entry.get("episodes", []):
                if ep.get("url") == url:
                    ep["favorite"] = bool(favorite)
                    found = True
        if found:
            self._dirty = True
            self.save()
        return found

    def maybe_save(self):
        if time.time() - self._last_save >= SAVE_EVERY:
            self.save()

    def save(self):
        if not self._dirty:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
        self._dirty = False
        self._last_save = time.time()
