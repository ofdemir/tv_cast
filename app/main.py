"""TV Cast sunucusu.

  /        telefon kumandası
  /tv      TV'de açık duran alıcı sayfa
  /ws/tv, /ws/remote   anlık komut/durum kanalı
  /api/cast            link gönder (yt-dlp ile çözülür, TV'ye yüklenir)
  /p/...               medya proxy'si
"""
import asyncio
import io
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager

import segno
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .discover import DiscoverError, discover_episodes, discover_status
from .proxy import Proxy
from .resolver import ResolveError, normalize_url, resolve
from .series import parse_series
from .store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
DATA = os.environ.get("TVCAST_DATA", os.path.join(os.path.dirname(HERE), "data"))


def _read_version():
    # Deploy betiği sürüm klasörüne VERSION dosyası yazar; geliştirmede "dev"
    try:
        with open(os.path.join(os.path.dirname(HERE), "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "dev"
    except OSError:
        return "dev"


VERSION = _read_version()


class Hub:
    def __init__(self):
        self.tvs: set[WebSocket] = set()
        self.remotes: set[WebSocket] = set()
        self.now: dict | None = None  # şu an TV'ye yüklenen içerik
        self.tv: dict = {}  # TV'nin son bildirdiği durum
        self.next: dict | None = None  # hazır/geri sayımdaki sonraki bölüm
        self.busy: str | None = None  # "çözümleniyor" mesajı
        self.error: str | None = None

    def state(self):
        now = {k: v for k, v in self.now.items() if k != "src"} if self.now else None
        nxt = ({k: v for k, v in self.next.items() if k != "now_id"}
               if self.next else None)
        return {"type": "state", "now": now, "tv": self.tv, "tvs": len(self.tvs),
                "next": nxt, "busy": self.busy, "error": self.error}

    async def _send(self, sockets, msg):
        data = json.dumps(msg)
        for ws in list(sockets):
            try:
                await ws.send_text(data)
            except Exception:  # noqa: BLE001 — kopan istemci
                sockets.discard(ws)

    async def to_tvs(self, msg):
        await self._send(self.tvs, msg)

    async def broadcast_state(self):
        await self._send(self.remotes, self.state())

    def load_msg(self, start=None):
        n = self.now
        return {"type": "load", "id": n["id"], "src": n["src"], "kind": n["kind"],
                "title": n["title"], "start": start if start is not None else n.get("start", 0)}


hub = Hub()
proxy = Proxy()
store = Store(os.path.join(DATA, "state.json"))
NEXT_COUNTDOWN = 10  # saniye
_cast_lock = asyncio.Lock()
_next_task: asyncio.Task | None = None
_next_gen = 0


def _next_public():
    n = hub.next
    if not n:
        return None
    return {k: v for k, v in n.items() if k != "now_id"}


async def _send_next_to_tvs():
    pub = _next_public()
    await hub.to_tvs({"type": "next", "active": bool(pub), **(pub or {})})


async def _cancel_countdown(notify=True):
    """Geri sayımı durdurur; sonraki bölüm butonu (varsa) kalır."""
    global _next_task, _next_gen
    _next_gen += 1
    task = _next_task
    _next_task = None
    if task is not None and task is not asyncio.current_task():
        task.cancel()
    if hub.next:
        hub.next["deadline"] = None
    if notify:
        await _send_next_to_tvs()
        await hub.broadcast_state()


async def _clear_next(notify=True):
    global _next_task, _next_gen
    _next_gen += 1
    task = _next_task
    _next_task = None
    if task is not None and task is not asyncio.current_task():
        task.cancel()
    hub.next = None
    if notify:
        await _send_next_to_tvs()
        await hub.broadcast_state()


def _known_series_episodes(series_key: str) -> dict[str, dict]:
    eps: dict[str, dict] = {}
    cat = store.catalog.get(series_key)
    if cat:
        for ep in cat.get("episodes", []):
            url = ep.get("url")
            if url:
                eps[url] = {
                    "url": url,
                    "title": ep.get("title") or cat.get("title") or url,
                    "season": ep.get("season"),
                    "episode": ep.get("episode"),
                }
    for e in store.history:
        url = e.get("url")
        if not url or url in eps:
            continue
        info = parse_series(url, e.get("title") or "")
        if info and info["key"] == series_key:
            eps[url] = {
                "url": url,
                "title": e.get("title") or url,
                "season": info.get("season"),
                "episode": info.get("episode"),
            }
    return eps


def _next_episode_for_current() -> dict | None:
    if not hub.now:
        return None
    page_url = hub.now.get("page_url") or ""
    info = parse_series(page_url, hub.now.get("title") or "")
    if not info or info.get("season") is None or info.get("episode") is None:
        return None
    eps = _known_series_episodes(info["key"])
    if page_url not in eps:
        eps[page_url] = {
            "url": page_url,
            "title": hub.now.get("title") or page_url,
            "season": info["season"],
            "episode": info["episode"],
        }
    cur = (int(info["season"]), int(info["episode"]))
    ordered = sorted(eps.values(),
                     key=lambda e: (e.get("season") or 0, e.get("episode") or 0,
                                    e.get("url") or ""))
    for ep in ordered:
        if (int(ep.get("season") or 0), int(ep.get("episode") or 0)) > cur:
            return {"url": ep["url"], "title": ep["title"],
                    "season": ep.get("season"), "episode": ep.get("episode")}
    return None


async def _start_next_countdown():
    if not hub.now:
        return
    nxt = _next_episode_for_current()
    if not nxt:
        if hub.next:
            await _clear_next()
        return
    now_id = hub.now["id"]
    if not hub.next or hub.next.get("now_id") != now_id:
        hub.next = {**nxt, "now_id": now_id, "deadline": None,
                    "seconds": NEXT_COUNTDOWN}
    else:
        hub.next.update(nxt)
        if hub.next.get("deadline"):
            return  # geri sayım zaten sürüyor
    global _next_task, _next_gen
    _next_gen += 1
    gen = _next_gen
    deadline = time.time() + NEXT_COUNTDOWN
    hub.next["deadline"] = deadline
    hub.next["seconds"] = NEXT_COUNTDOWN
    _next_task = asyncio.create_task(_auto_next_after(gen, now_id))
    await _send_next_to_tvs()
    await hub.broadcast_state()


async def _auto_next_after(gen: int, now_id: str):
    try:
        while True:
            n = hub.next
            if (not n or gen != _next_gen or n.get("now_id") != now_id
                    or not n.get("deadline")):
                return
            remaining = n["deadline"] - time.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining, 0.5))
    except asyncio.CancelledError:
        return
    if gen != _next_gen or not hub.now or hub.now.get("id") != now_id:
        return
    if hub.next and hub.next.get("deadline"):
        await _advance_next()


async def _advance_next() -> bool:
    async with _cast_lock:
        n = hub.next
        if not n or not hub.now or n.get("now_id") != hub.now.get("id"):
            return False
        target = dict(n)
        await _clear_next()
        code, payload = await _cast_core(
            url=target["url"], page=target["url"], title=target.get("title"))
        return code == 200 and bool(payload.get("ok"))


async def _keepalive():
    # Bazı TV tarayıcıları boşta kalan WebSocket'i kapatır; periyodik ping bağlantıyı canlı tutar.
    while True:
        await asyncio.sleep(20)
        await hub.to_tvs({"type": "ping"})


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(_keepalive())
    yield
    task.cancel()
    await _clear_next(notify=False)
    store.save()
    await proxy.close()


app = FastAPI(title="TV Cast", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def static_no_cache(request: Request, call_next):
    # Tarayıcı statik dosyayı saklayabilir ama kullanmadan önce sunucuya sormalı (ETag ile 304)
    resp = await call_next(request)
    if request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


def _page(name):
    # /static/... adreslerine sürüm ekle: yeni sürümde önbellekteki eski JS hiç kullanılmaz
    with open(os.path.join(STATIC, name), encoding="utf-8") as f:
        html = f.read()
    return re.sub(r'((?:src|href)="/static/[^"?]+)"', lambda m: f'{m.group(1)}?v={VERSION}"', html)


PAGES = {name: _page(name) for name in ("remote.html", "tv.html")}


@app.get("/")
async def remote_page():
    return HTMLResponse(PAGES["remote.html"], headers={"Cache-Control": "no-cache"})


@app.get("/tv")
async def tv_page():
    return HTMLResponse(PAGES["tv.html"], headers={"Cache-Control": "no-cache"})


@app.get("/qr.svg")
async def qr(request: Request):
    buf = io.BytesIO()
    segno.make(str(request.base_url), error="m").save(buf, kind="svg", scale=8, border=2,
                                                       dark="#000", light="#fff")
    return Response(buf.getvalue(), media_type="image/svg+xml")


class CastReq(BaseModel):
    url: str
    referer: str | None = None
    start: float | None = None  # None: kaldığı yerden; 0: baştan
    # Tarayıcı eklentisinden gelen doğrudan medya linkleri için:
    page: str | None = None  # videonun izlendiği sayfa (geçmiş/kaldığın yer anahtarı)
    title: str | None = None
    kind: str | None = None  # "hls" | "native"; verilirse yt-dlp'ye uğramaz
    user_agent: str | None = None


async def _cast_core(url: str, referer: str | None = None, start: float | None = None,
                     page: str | None = None, title: str | None = None,
                     kind: str | None = None, user_agent: str | None = None):
    hub.busy, hub.error = "Link çözümleniyor…", None
    await hub.broadcast_state()
    try:
        r = await resolve(url, referer or None, kind, user_agent)
    except ResolveError as e:
        hub.busy, hub.error = None, str(e)
        await hub.broadcast_state()
        return 422, {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001 — yt-dlp beklenmedik hatalar fırlatabilir
        hub.busy, hub.error = None, f"Beklenmeyen hata: {e!r}"[:300]
        await hub.broadcast_state()
        return 500, {"ok": False, "error": hub.error}

    sid = proxy.register(r.headers)
    page_url = (page or normalize_url(url)).strip()
    media = url.strip() if page else None  # eklentiden gelen doğrudan link
    title = (title or "").strip() or r.title
    start = start if start is not None else (store.position(page_url) or 0)
    extractor = "eklenti" if media else r.extractor
    hub.now = {"id": secrets.token_hex(4), "page_url": page_url, "media": media, "title": title,
               "kind": r.kind, "src": proxy.url(sid, r.url), "start": start,
               "extractor": extractor, "referer": referer,
               "user_agent": user_agent}
    hub.busy, hub.tv = None, {}
    store.add_history({"url": page_url, "media": media, "kind": kind or r.kind,
                       "extractor": extractor, "title": title, "referer": referer,
                       "user_agent": user_agent})
    nxt = _next_episode_for_current()
    hub.next = ({**nxt, "now_id": hub.now["id"], "deadline": None,
                 "seconds": NEXT_COUNTDOWN} if nxt else None)
    await hub.to_tvs(hub.load_msg())
    await hub.broadcast_state()
    return 200, {"ok": True, "title": title, "kind": r.kind, "start": start,
                 "tv_connected": bool(hub.tvs)}


@app.post("/api/cast")
async def cast(req: CastReq):
    await _clear_next()
    async with _cast_lock:
        code, payload = await _cast_core(
            req.url, req.referer, req.start, req.page, req.title, req.kind, req.user_agent)
    return JSONResponse(payload, status_code=code)


@app.get("/api/health")
async def health():
    return {"ok": True, "version": VERSION}


def _series_payload(url: str, title: str = ""):
    info = parse_series(url, title)
    if not info:
        return None
    status = discover_status(url)
    info["can_discover"] = bool(status["allowed"] and status["template"])
    info["discover"] = status
    return info


@app.get("/api/history")
async def history():
    out = []
    seen: set[str] = set()
    catalog_by_url = {}
    for key, cat in store.catalog.items():
        for ep in cat.get("episodes", []):
            catalog_by_url[ep["url"]] = (key, cat, ep)

    for e in store.history:
        info = store.position_info(e["url"]) or {}
        cat = catalog_by_url.get(e["url"])
        favorite = bool(e.get("favorite")) or bool(cat and cat[2].get("favorite"))
        out.append({**e, "favorite": favorite,
                    "pos": info.get("t"), "dur": info.get("d"),
                    "watched": store.is_watched(e["url"]),
                    "series": _series_payload(e["url"], e.get("title") or "")})
        seen.add(e["url"])

    for key, cat in store.catalog.items():
        for ep in cat.get("episodes", []):
            url = ep["url"]
            if url in seen:
                continue
            info = store.position_info(url) or {}
            title = ep.get("title") or cat.get("title") or url
            series = _series_payload(url, title)
            if not series:
                status = discover_status(url)
                series = {
                    "key": key, "title": cat.get("title") or "", "source": cat.get("source") or "",
                    "season": ep.get("season"), "episode": ep.get("episode"),
                    "can_discover": bool(status["allowed"] and status["template"]),
                    "discover": status,
                }
            out.append({
                "url": url, "media": None, "kind": None, "extractor": None,
                "title": title, "referer": None, "user_agent": None,
                "favorite": bool(ep.get("favorite")), "ts": 0, "discovered": True,
                "pos": info.get("t"), "dur": info.get("d"),
                "watched": store.is_watched(url), "series": series,
            })
            seen.add(url)

    out.sort(key=lambda e: (not e["favorite"], -e.get("ts", 0)))
    return out


class DiscoverReq(BaseModel):
    url: str
    title: str | None = None


_discover_lock = asyncio.Lock()


@app.post("/api/series/discover")
async def series_discover(req: DiscoverReq):
    url = normalize_url(req.url)
    if _discover_lock.locked():
        return JSONResponse({"ok": False, "error": "Başka bir keşif sürüyor, biraz bekle"},
                            status_code=409)
    async with _discover_lock:
        try:
            result = await asyncio.wait_for(discover_episodes(url, req.title), timeout=90)
        except DiscoverError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=e.status)
        except asyncio.TimeoutError:
            return JSONResponse({"ok": False, "error": "Keşif zaman aşımına uğradı"},
                                status_code=504)
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": f"Keşif hatası: {e!r}"[:300]},
                                status_code=500)
    total, added = store.add_catalog_episodes(
        result["series"]["key"], result["series"], result["episodes"])
    return {"ok": True, "added": added, "total": total, "method": result["method"],
            "series": result["series"], "template": result["template"]}


class FavoriteReq(BaseModel):
    url: str
    favorite: bool = True


@app.post("/api/history/favorite")
async def history_favorite(req: FavoriteReq):
    if not store.set_favorite(req.url, req.favorite):
        return JSONResponse({"ok": False, "error": "Kayıt bulunamadı"}, status_code=404)
    return {"ok": True}


@app.delete("/api/history/item")
async def history_remove(url: str):
    store.remove_history(url)
    return {"ok": True}


@app.delete("/api/history")
async def history_clear():
    store.clear_history()
    return {"ok": True}


@app.get("/api/state")
async def state():
    return hub.state()


@app.api_route("/p/{sid}/{name}", methods=["GET", "HEAD"])
async def media_proxy(sid: str, name: str, request: Request):
    return await proxy.handle(request, sid)


@app.websocket("/ws/tv")
async def ws_tv(ws: WebSocket):
    await ws.accept()
    hub.tvs.add(ws)
    next_waiting = bool(hub.next and hub.next.get("deadline") and hub.tv.get("ended"))
    if hub.now and not next_waiting:  # TV sayfası yenilendiyse kaldığı yerden yükle
        await ws.send_text(json.dumps(hub.load_msg(start=hub.tv.get("time") or None)))
    if hub.next and hub.next.get("deadline"):
        await ws.send_text(json.dumps({"type": "next", "active": True,
                                       **_next_public()}))
    await hub.broadcast_state()
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            mtype = msg.get("type")
            if mtype == "status":
                if hub.now and msg.get("id") == hub.now["id"]:
                    prev = hub.tv
                    same_id = prev.get("id") == msg.get("id")
                    was_ended = bool(same_id and prev.get("ended"))
                    hub.tv = msg
                    if msg.get("time") is not None:
                        store.set_position(hub.now["page_url"], msg["time"],
                                           msg.get("duration"), bool(msg.get("ended")))
                    if msg.get("ended") and not was_ended:
                        await _start_next_countdown()
                    elif not msg.get("ended") and was_ended:
                        await _cancel_countdown()
                await hub.broadcast_state()
            elif mtype == "next":
                await _advance_next()
            elif mtype == "cancel_next":
                await _cancel_countdown()
    except (WebSocketDisconnect, RuntimeError, ValueError):
        pass
    finally:
        hub.tvs.discard(ws)
        await hub.broadcast_state()


@app.websocket("/ws/remote")
async def ws_remote(ws: WebSocket):
    await ws.accept()
    hub.remotes.add(ws)
    await ws.send_text(json.dumps(hub.state()))
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            if msg.get("type") != "cmd":
                continue
            action = msg.get("action")
            if action == "stop":
                await _clear_next(notify=False)
                hub.now, hub.tv = None, {}
                await _send_next_to_tvs()
                store.save()
                await hub.broadcast_state()
                await hub.to_tvs(msg)
                continue
            if action == "next":
                await _advance_next()
                continue
            if action in ("cancel_next", "cancelnext"):
                await _cancel_countdown()
                continue
            await hub.to_tvs(msg)
    except (WebSocketDisconnect, RuntimeError, ValueError):
        pass
    finally:
        hub.remotes.discard(ws)

