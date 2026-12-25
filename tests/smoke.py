"""Duman testi: uygulama açılıyor, sayfalar ve temel akış (cast -> TV'ye load) çalışıyor.

Ağ erişimi gerektirmez (doğrudan .m3u8 linki yt-dlp'ye uğramaz).
  python tests/smoke.py
"""
import asyncio
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["TVCAST_DATA"] = tempfile.mkdtemp()

from fastapi.testclient import TestClient  # noqa: E402

from app.discover import discover_episodes, discover_status  # noqa: E402
from app.main import app  # noqa: E402
from app.pageextract import cryptojs_decrypt, find_video  # noqa: E402
from app.resolver import normalize_url  # noqa: E402
from app.series import episode_url_template, fill_episode_url, parse_series  # noqa: E402


class _LocalHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        ctype = "text/html; charset=utf-8"
        m_link = re.match(r"^/the-mentalist-1-sezon-(\d+)-bolum-izle/$", self.path)
        m_probe = re.match(r"^/probe-show-(\d+)-sezon-(\d+)-bolum-izle/$", self.path)
        if self.path == "/page":
            body = (b"<html><head><title>Deneme Video</title></head><body>"
                    b"<iframe src=\"/player\"></iframe></body></html>")
        elif self.path == "/player":
            body = (b"<html><body><script>var p = jwplayer.setup({file: '/stream/master', "
                    b"type: 'application/vnd.apple.mpegurl'});</script></body></html>")
        elif self.path in ("/stream/master", "/stream/index.m3u8"):
            if not self.headers.get("Referer"):
                self.send_response(403)
                self.end_headers()
                return
            body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n/stream/index.m3u8\n"
            ctype = "application/vnd.apple.mpegurl"
        elif self.path == "/seg-mislabeled.png":
            # Bazı CDN'ler TS parçasına yanlışlıkla m3u8 content-type'ı veriyor
            body = b"\x47" + b"\x11\x12\x13" * 2000
            ctype = "application/x-mpegURL"
        elif m_link:
            ep = int(m_link.group(1))
            if ep not in (1, 2, 3):
                self.send_response(404)
                self.end_headers()
                return
            body = ("<html><title>The Mentalist Bölüm</title><iframe src='/player'></iframe>"
                    "<a href='/the-mentalist-1-sezon-1-bolum-izle/'>1</a>"
                    "<a href='/the-mentalist-1-sezon-2-bolum-izle/'>2</a>"
                    "<a href='/the-mentalist-1-sezon-3-bolum-izle/'>3</a></html>").encode()
        elif m_probe:
            season, ep = int(m_probe.group(1)), int(m_probe.group(2))
            if season == 1 and ep in (1, 2):
                body = b"<html><title>Probe Show</title>Bolum</html>"
            else:
                self.send_response(404)
                self.end_headers()
                return
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_page_extractor():
    # CryptoJS AES (OpenSSL Salted__) çözümü
    cipher = ("U2FsdGVkX1//7yxKr6uSOvMWK6qnKxJQezdeAEUGNG+5d76ohbVUwef/WRIy71BQgPFhV7p/"
              "wLtGJFQDy+mWko+DxJOeFzkb+3C6BKymCuE=")
    plain = cryptojs_decrypt(cipher, "testkey")
    assert plain and "/media/film.mp4" in plain, plain

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        found = asyncio.run(find_video(base + "/page"))
        assert found, "iframe içindeki akış bulunamadı"
        media_url, kind, title, headers = found
        assert media_url == base + "/stream/master" and kind == "hls", found
        assert title == "Deneme Video", title
        assert headers.get("Referer") == base + "/player", headers

        assert normalize_url("  bak https://ornek.com/izle/1  ") == "https://ornek.com/izle/1"
        assert normalize_url("www.ornek.com/izle/1") == "https://www.ornek.com/izle/1"

        s1 = parse_series("https://www.dizibox.live/the-mentalist-1-sezon-1-bolum-izle/",
                          "The Mentalist 1.Sezon 1.Bölüm")
        s2 = parse_series("https://www.dizibox.live/the-mentalist-1-sezon-2-bolum-izle/",
                          "The Mentalist 1.Sezon 2.Bölüm")
        assert s1 and s2 and s1["key"] == s2["key"] == "dizibox.live|the-mentalist", (s1, s2)
        assert s1["season"] == 1 and s2["episode"] == 2, (s1, s2)
        other = parse_series("https://baska.site/the-mentalist-1-sezon-1-bolum-izle/", "")
        assert other and other["key"] != s1["key"], other
        assert parse_series("https://cdn.com/film.mp4", "Bir Film") is None

        tpl = episode_url_template("https://www.dizibox.live/the-mentalist-1-sezon-1-bolum-izle/")
        assert tpl == "https://www.dizibox.live/the-mentalist-{season}-sezon-{episode}-bolum-izle/", tpl
        assert fill_episode_url(tpl, 2, 5) == \
            "https://www.dizibox.live/the-mentalist-2-sezon-5-bolum-izle/"
        tpl_s = episode_url_template("https://site.com/the-mentalist-s01e02")
        assert fill_episode_url(tpl_s, 2, 5) == "https://site.com/the-mentalist-s02e05", tpl_s
        status = discover_status("https://www.dizibox.live/the-mentalist-1-sezon-1-bolum-izle/")
        assert status["allowed"] and status["template"], status
        assert discover_status("https://example.com/the-mentalist-1-sezon-1-bolum-izle/")["allowed"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_series_discovery():
    old = os.environ.get("TVCAST_DISCOVER_DOMAINS")
    os.environ["TVCAST_DISCOVER_DOMAINS"] = "127.0.0.1"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        # Sayfadaki bağlantılardan keşif
        r = asyncio.run(discover_episodes(base + "/the-mentalist-1-sezon-1-bolum-izle/"))
        assert r["method"] == "link" and len(r["episodes"]) == 3, r
        assert [e["episode"] for e in r["episodes"]] == [1, 2, 3], r["episodes"]
        # Sayfada bağlantı yoksa adres kalıbından yoklama
        r = asyncio.run(discover_episodes(base + "/probe-show-1-sezon-1-bolum-izle/"))
        assert r["method"] == "pattern" and len(r["episodes"]) == 2, r
        assert [e["episode"] for e in r["episodes"]] == [1, 2], r["episodes"]

        with TestClient(app) as c:
            c.delete("/api/history")
            r = c.post("/api/series/discover", json={
                "url": base + "/the-mentalist-1-sezon-1-bolum-izle/", "title": "The Mentalist"})
            assert r.status_code == 200 and r.json()["added"] == 3, r.text
            hist = c.get("/api/history").json()
            assert len(hist) == 3 and all(e.get("discovered") for e in hist), hist
            assert all(e["series"]["key"] == "127.0.0.1|the-mentalist" for e in hist), hist
            assert all(e["series"]["can_discover"] for e in hist), hist
            fav_url = hist[0]["url"]
            assert c.post("/api/history/favorite", json={"url": fav_url, "favorite": True}).json()["ok"]
            hist = c.get("/api/history").json()
            assert any(e["url"] == fav_url and e["favorite"] for e in hist), hist
            assert c.delete("/api/history/item", params={"url": fav_url}).status_code == 200
            assert len(c.get("/api/history").json()) == 2
            r = c.post("/api/series/discover", json={
                "url": "https://example.com/the-mentalist-1-sezon-1-bolum-izle/"})
            assert r.status_code == 403, r.text
            c.delete("/api/history")
            assert c.get("/api/history").json() == []
    finally:
        server.shutdown()
        server.server_close()
        if old is None:
            os.environ.pop("TVCAST_DISCOVER_DOMAINS", None)
        else:
            os.environ["TVCAST_DISCOVER_DOMAINS"] = old


def _wait_state(c, pred, timeout=10):
    deadline = time.time() + timeout
    st = {}
    while time.time() < deadline:
        st = c.get("/api/state").json()
        if pred(st):
            return st
        time.sleep(0.05)
    raise AssertionError(f"state bekleme zaman aşımı: {st}")


def test_auto_next():
    import app.main as main_mod
    old = os.environ.get("TVCAST_DISCOVER_DOMAINS")
    os.environ["TVCAST_DISCOVER_DOMAINS"] = "127.0.0.1"
    old_countdown = main_mod.NEXT_COUNTDOWN
    main_mod.NEXT_COUNTDOWN = 0.35
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with TestClient(app) as c:
            c.delete("/api/history")
            r = c.post("/api/series/discover", json={
                "url": base + "/the-mentalist-1-sezon-1-bolum-izle/",
                "title": "The Mentalist"})
            assert r.status_code == 200 and r.json()["total"] == 3, r.text

            with c.websocket_connect("/ws/tv") as tv, \
                    c.websocket_connect("/ws/remote") as rem:
                r = c.post("/api/cast", json={
                    "url": base + "/the-mentalist-1-sezon-1-bolum-izle/",
                    "title": "The Mentalist 1.Sezon 1.Bölüm"})
                assert r.status_code == 200 and r.json()["ok"], r.text
                msg = tv.receive_json()
                while msg.get("type") != "load":
                    msg = tv.receive_json()
                first_id = msg["id"]

                st = c.get("/api/state").json()
                assert st["next"] and st["next"]["title"] == "The Mentalist 1.Sezon 2.Bölüm", st
                assert st["next"]["deadline"] is None, st["next"]

                # Next episode butonuyla hemen sonraki bölüme geç
                rem.send_json({"type": "cmd", "action": "next"})
                st = _wait_state(c, lambda s: (s.get("now") or {}).get("page_url", "")
                                 .endswith("/the-mentalist-1-sezon-2-bolum-izle/"))
                assert st["next"] and st["next"]["title"] == "The Mentalist 1.Sezon 3.Bölüm", st
                msg = tv.receive_json()
                while msg.get("type") != "load":
                    msg = tv.receive_json()
                assert msg["id"] != first_id and msg["title"] == "The Mentalist 1.Sezon 2.Bölüm", msg
                second_id = msg["id"]

                # Bitişte geri sayım başlar; Vazgeç otomatik geçişi iptal eder
                tv.send_json({"type": "status", "id": second_id, "time": 600.0,
                              "duration": 600.0, "paused": False, "ended": True})
                st = _wait_state(c, lambda s: bool((s.get("next") or {}).get("deadline")))
                rem.send_json({"type": "cmd", "action": "cancel_next"})
                st = _wait_state(c, lambda s: (s.get("next") or {}).get("deadline") is None)
                assert st["next"]["title"] == "The Mentalist 1.Sezon 3.Bölüm", st["next"]
                time.sleep(0.5)
                st = c.get("/api/state").json()
                assert st["now"]["page_url"].endswith("/the-mentalist-1-sezon-2-bolum-izle/"), st

                # Yeniden bitişe gelince geri sayım sonunda otomatik sonraki bölüm
                tv.send_json({"type": "status", "id": second_id, "time": 599.0,
                              "duration": 600.0, "paused": False, "ended": False})
                _wait_state(c, lambda s: not s["tv"].get("ended"))
                tv.send_json({"type": "status", "id": second_id, "time": 600.0,
                              "duration": 600.0, "paused": False, "ended": True})
                _wait_state(c, lambda s: bool((s.get("next") or {}).get("deadline")))
                st = _wait_state(c, lambda s: (s.get("now") or {}).get("page_url", "")
                                 .endswith("/the-mentalist-1-sezon-3-bolum-izle/"))
                assert st["next"] is None, st
                msg = tv.receive_json()
                while msg.get("type") != "load":
                    msg = tv.receive_json()
                assert msg["title"] == "The Mentalist 1.Sezon 3.Bölüm", msg
            c.delete("/api/history")
    finally:
        main_mod.hub.now, main_mod.hub.tv, main_mod.hub.next = None, {}, None
        server.shutdown()
        server.server_close()
        main_mod.NEXT_COUNTDOWN = old_countdown
        if old is None:
            os.environ.pop("TVCAST_DISCOVER_DOMAINS", None)
        else:
            os.environ["TVCAST_DISCOVER_DOMAINS"] = old


def test_watched_state():
    from app.main import store
    with TestClient(app) as c:
        c.delete("/api/history")
        url1 = "https://www.dizibox.live/the-mentalist-1-sezon-1-bolum-izle/"
        url2 = "https://www.dizibox.live/the-mentalist-1-sezon-2-bolum-izle/"
        for url in (url1, url2):
            store.add_history({"url": url, "media": None, "kind": "hls",
                               "extractor": "test", "title": url})
        # İzleme ortasında izlendi sayılmamalı, konum kaydedilmeli
        store.set_position(url1, 120, 600)
        hist = {e["url"]: e for e in c.get("/api/history").json()}
        assert hist[url1]["watched"] is False and hist[url1]["pos"] == 120, hist[url1]
        # Sona yaklaşınca izlendi işaretlenmeli ve konum kalkmalı
        store.set_position(url1, 560, 600)
        hist = {e["url"]: e for e in c.get("/api/history").json()}
        assert hist[url1]["watched"] is True and hist[url1]["pos"] is None, hist[url1]
        # Bitiş bildirimi süre bilinmese bile izlendi yapar
        store.set_position(url2, 5, None, ended=True)
        hist = {e["url"]: e for e in c.get("/api/history").json()}
        assert hist[url2]["watched"] is True, hist[url2]
        # Tek kayıt kaldırma izlendi bilgisini de temizler
        c.delete("/api/history/item", params={"url": url1})
        assert not store.is_watched(url1)
        assert c.delete("/api/history").status_code == 200
        assert store.watched == {}


def test_proxy_passthrough():
    from app.main import proxy

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with TestClient(app) as c:
            sid = proxy.register({"Referer": base + "/page"})
            r = c.get(f"/p/{sid}/seg.png", params={"u": base + "/seg-mislabeled.png"})
            assert r.status_code == 200, r.status_code
            assert r.content == b"\x47" + b"\x11\x12\x13" * 2000, len(r.content)
            assert r.headers["content-type"] == "video/mp2t", r.headers
            r = c.get(f"/p/{sid}/m.m3u8", params={"u": base + "/stream/master"})
            assert r.status_code == 200 and "#EXTM3U" in r.text, r.text
            assert "/p/" in r.text, r.text
    finally:
        server.shutdown()
        server.server_close()


def main():
    test_page_extractor()
    test_proxy_passthrough()
    test_watched_state()
    test_series_discovery()
    test_auto_next()
    with TestClient(app) as c:
        for path in ("/", "/tv", "/qr.svg", "/static/tv.js", "/static/remote.js",
                     "/static/vendor/hls.min.js", "/api/state", "/api/history"):
            r = c.get(path)
            assert r.status_code == 200, f"{path} -> {r.status_code}"

        h = c.get("/api/health").json()
        assert h["ok"] is True and h["version"], h

        # Statik dosyalar sürüm parametresiyle istenmeli ve no-cache dönmeli (eski JS önbellekte kalmasın)
        assert f'/static/tv.js?v={h["version"]}"' in c.get("/tv").text
        assert f'/static/remote.js?v={h["version"]}"' in c.get("/").text
        assert c.get("/static/tv.js").headers["cache-control"] == "no-cache"

        with c.websocket_connect("/ws/tv") as tv:
            r = c.post("/api/cast", json={"url": "https://example.com/video/index.m3u8",
                                          "page": "https://example.com/izle/1", "title": "Test"})
            assert r.status_code == 200 and r.json()["ok"], r.text
            msg = tv.receive_json()
            while msg.get("type") != "load":
                msg = tv.receive_json()
            assert msg["kind"] == "hls" and msg["src"].startswith("/p/"), msg
            # TV bitiş bildirince geçmişte izlendi işaretlenmeli
            tv.send_json({"type": "status", "id": msg["id"], "time": 600.0,
                          "duration": 600.0, "paused": False, "ended": True})
            hist = []
            for _ in range(40):
                hist = c.get("/api/history").json()
                if hist and hist[0].get("watched"):
                    break
                time.sleep(0.05)

        assert hist and hist[0]["url"] == "https://example.com/izle/1", hist
        assert hist[0]["watched"] is True and hist[0]["pos"] is None, hist[0]

        # Favori, tek kayıt kaldırma ve tümünü temizleme
        r = c.post("/api/history/favorite", json={"url": hist[0]["url"], "favorite": True})
        assert r.status_code == 200 and r.json()["ok"], r.text
        hist = c.get("/api/history").json()
        assert hist[0]["favorite"] is True and hist[0]["kind"] == "hls", hist
        r = c.post("/api/history/favorite", json={"url": "https://yok.example/", "favorite": True})
        assert r.status_code == 404, r.text
        r = c.delete("/api/history/item", params={"url": hist[0]["url"]})
        assert r.status_code == 200, r.text
        assert c.get("/api/history").json() == []
        c.post("/api/cast", json={"url": "https://example.com/video/index.m3u8"})
        assert len(c.get("/api/history").json()) == 1
        assert c.delete("/api/history").status_code == 200
        assert c.get("/api/history").json() == []

        # Aynı dizi + kaynak bölümleri API'de ortak series anahtarıyla dönmeli
        for ep in (1, 2):
            r = c.post("/api/cast", json={
                "url": "https://example.com/video/index.m3u8",
                "page": f"https://www.dizibox.live/the-mentalist-1-sezon-{ep}-bolum-izle/",
                "title": f"The Mentalist 1.Sezon {ep}.Bölüm",
            })
            assert r.status_code == 200, r.text
        hist = c.get("/api/history").json()
        assert len(hist) == 2 and all(e["series"]["key"] == "dizibox.live|the-mentalist" for e in hist), hist
        c.delete("/api/history")

        r = c.post("/api/cast", json={"url": "dosya://yok"})
        assert r.status_code == 422, r.text
    print("smoke OK")


if __name__ == "__main__":
    main()
