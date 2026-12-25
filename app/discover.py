"""İzin verilen kaynak sitelerde bir dizinin bölümlerini keşfeder.

İki yöntem kullanır:
  1. Bölüm sayfasındaki ve aynı diziye ait sezon/dizi sayfalarındaki bağlantıları tarar.
  2. Bulunan bağlantı azsa, URL'deki sezon/bölüm kalıbından adres üretip varlığını yoklar.

Yalnızca `TVCAST_DISCOVER_DOMAINS` (virgülle ayrılmış) ve varsayılan izinli
alan adlarına (şu an dizibox.live) istek atar; yönlendirmelerde de aynı kuralı uygular.
"""
import asyncio
import html
import os
import re
import urllib.parse

import httpx

from .series import episode_url_template, fill_episode_url, parse_series

DEFAULT_DOMAINS = ("dizibox.live",)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
MAX_BYTES = 1_500_000
MAX_INDEX_PAGES = 24
MAX_SEASONS = 15
MAX_EPISODES = 50
MISS_STREAK = 3
EMPTY_SEASON_STREAK = 2
PROBE_BATCH = 6
MAX_PROBES = 360
TIMEOUT = httpx.Timeout(12, connect=6)

_HREF_RE = re.compile(r"""href\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.I)


class DiscoverError(Exception):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def allowed_domains() -> tuple[str, ...]:
    raw = os.environ.get("TVCAST_DISCOVER_DOMAINS", "")
    domains = [d.strip().lower().lstrip(".").rstrip(".")
               for d in raw.split(",") if d.strip()]
    for d in DEFAULT_DOMAINS:
        if d not in domains:
            domains.append(d)
    return tuple(domains)


def is_allowed_url(url: str) -> bool:
    try:
        p = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    if p.username or p.password:
        return False
    host = p.hostname.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in allowed_domains())


def discover_status(url: str) -> dict:
    """Arayüzde 'Bölümleri keşfet' butonu gösterilsin mi?"""
    allowed = is_allowed_url(url)
    template = episode_url_template(url) if allowed else None
    if not allowed:
        reason = "Bu kaynak alan adı keşif için izinli değil"
    elif not template:
        reason = "Linkten sezon/bölüm adres kalıbı çıkarılamadı"
    else:
        reason = None
    return {"allowed": allowed, "template": template, "reason": reason}


def _headers(referer: str | None = None) -> dict:
    h = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
    }
    if referer:
        h["Referer"] = referer
    return h


async def _get(client: httpx.AsyncClient, url: str, referer: str | None = None,
               max_bytes: int = MAX_BYTES) -> tuple[str, str]:
    cur = url
    for _ in range(5):
        if not is_allowed_url(cur):
            raise DiscoverError("İzin verilmeyen alan adına yönlendirildi", 403)
        async with client.stream("GET", cur, headers=_headers(referer)) as r:
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("location")
                if not loc:
                    raise DiscoverError(f"Yönlendirme hatası ({r.status_code})", 502)
                cur = urllib.parse.urljoin(cur, loc)
                continue
            if r.status_code == 403:
                raise DiscoverError(
                    "Kaynak site sunucu isteklerini engelliyor (403 / bot koruması)", 502)
            if r.status_code >= 400:
                raise DiscoverError(f"Sayfa açılamadı ({r.status_code})", 502)
            chunks, total = [], 0
            async for chunk in r.aiter_bytes():
                chunks.append(chunk)
                total += len(chunk)
                if total >= max_bytes:
                    break
            body = b"".join(chunks)[:max_bytes]
            return str(r.url), body.decode("utf-8", "replace")
    raise DiscoverError("Çok fazla yönlendirme", 502)


async def _probe(client: httpx.AsyncClient, url: str) -> bool:
    """Bölüm sayfası var mı? (yalnızca başlıkları okuyup bağlantıyı kapatır)"""
    cur = url
    wanted_path = urllib.parse.urlparse(url).path.rstrip("/")
    for _ in range(5):
        if not is_allowed_url(cur):
            return False
        headers = _headers()
        headers["Range"] = "bytes=0-16383"
        async with client.stream("GET", cur, headers=headers) as r:
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("location")
                if not loc:
                    return False
                cur = urllib.parse.urljoin(cur, loc)
                continue
            if r.status_code == 403:
                raise DiscoverError(
                    "Kaynak site keşif isteklerini engelliyor (403 / bot koruması)", 502)
            if r.status_code in (404, 410) or not (200 <= r.status_code < 300):
                return False
            if urllib.parse.urlparse(cur).path.rstrip("/") != wanted_path:
                return False  # var olmayan bölüm ana sayfaya yönlendiriliyor olabilir
            ct = r.headers.get("content-type", "").lower()
            if "html" in ct or not ct:
                first = b""
                async for chunk in r.aiter_bytes():
                    first += chunk
                    if len(first) >= 16384:
                        break
                text = first.decode("utf-8", "replace")
                m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
                title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip().lower() if m else ""
                if re.search(r"\b(404|not found|sayfa bulunamadı|bulunamadı)\b", title):
                    return False
            return True
    return False


def _links(page_html: str, base: str):
    for m in _HREF_RE.finditer(page_html):
        raw = html.unescape(m.group(1) or m.group(2)).strip()
        if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        u = urllib.parse.urljoin(base, raw)
        p = urllib.parse.urlparse(u)
        if p.scheme not in ("http", "https"):
            continue
        u = urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))
        if is_allowed_url(u):
            yield u


def _episode_info(url: str, target_key: str):
    info = parse_series(url)
    if not info or info["key"] != target_key:
        return None
    if info.get("season") is None or info.get("episode") is None:
        return None
    return info


def _is_episode_link(url: str, target_key: str) -> bool:
    return _episode_info(url, target_key) is not None


def _is_index_candidate(url: str, target_key: str, slug: str) -> bool:
    p = urllib.parse.urlparse(url)
    path = (p.path or "").lower()
    if re.search(r"/(?:wp-json|wp-admin|wp-content|wp-login|feed)(?:/|$)", path):
        return False
    if "comment-page" in path or "/comment" in path:
        return False
    if not slug or slug not in path:
        return False
    if _is_episode_link(url, target_key):
        return False
    # Sezon sayfası (/dizi/slug/2-sezon-slug/) veya dizi sayfası (/diziler/slug-izle/)
    return ("sezon" in path or "/dizi" in path or "season" in path)


def _remember(found: dict, url: str, target_key: str, display: str):
    info = _episode_info(url, target_key)
    if not info:
        return
    season, episode = info["season"], info["episode"]
    entry = {
        "url": url,
        "season": season,
        "episode": episode,
        "title": f"{display} {season}.Sezon {episode}.Bölüm",
    }
    old = found.get((season, episode))
    if old is None or (len(entry["url"]), entry["url"]) < (len(old["url"]), old["url"]):
        found[(season, episode)] = entry


async def _probe_pattern(client: httpx.AsyncClient, template: str, source_season: int,
                         target_key: str, found: dict, display: str) -> bool:
    probes = 0
    added = False

    async def check(season: int, episode: int):
        nonlocal probes
        probes += 1
        if probes > MAX_PROBES:
            return season, episode, False, ""
        url = fill_episode_url(template, season, episode)
        if not is_allowed_url(url):
            return season, episode, False, ""
        try:
            ok = await _probe(client, url)
        except httpx.HTTPError:
            ok = False
        return season, episode, ok, url

    max_season = max(MAX_SEASONS, int(source_season or 1))
    empty_streak = 0
    for season in range(1, max_season + 1):
        if probes >= MAX_PROBES:
            break
        season_count = 0
        misses = 0
        for start in range(1, MAX_EPISODES + 1, PROBE_BATCH):
            if probes >= MAX_PROBES:
                break
            nums = list(range(start, min(start + PROBE_BATCH, MAX_EPISODES + 1)))
            results = await asyncio.gather(*(check(season, e) for e in nums),
                                           return_exceptions=True)
            for res in results:
                if isinstance(res, DiscoverError):
                    raise res
                if isinstance(res, Exception):
                    misses += 1
                    continue
                _, episode, ok, url = res
                if ok:
                    _remember(found, url, target_key, display)
                    season_count += 1
                    added = True
                    misses = 0
                else:
                    misses += 1
                if misses >= MISS_STREAK or probes >= MAX_PROBES:
                    break
            if misses >= MISS_STREAK or probes >= MAX_PROBES:
                break
        if season_count:
            empty_streak = 0
        else:
            empty_streak += 1
        if season >= int(source_season or 1) and empty_streak >= EMPTY_SEASON_STREAK:
            break
    return added


async def discover_episodes(url: str, title_hint: str | None = None) -> dict:
    url = (url or "").strip()
    status = discover_status(url)
    if not status["allowed"]:
        raise DiscoverError(status["reason"], 403)
    template = status["template"]
    if not template:
        raise DiscoverError(status["reason"], 422)

    info = parse_series(url, title_hint or "")
    if not info or info.get("season") is None or info.get("episode") is None:
        raise DiscoverError("Bu link bir dizi bölümüne benzemiyor", 422)
    target_key = info["key"]
    display = info["title"]
    slug = target_key.split("|", 1)[-1]
    found: dict = {}
    _remember(found, url, target_key, display)
    method = None

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        final_url, page = await _get(client, url)
        queue: list[str] = []
        seen_pages = {url.split("#")[0]}
        for link in _links(page, final_url):
            if _is_episode_link(link, target_key):
                _remember(found, link, target_key, display)
            elif _is_index_candidate(link, target_key, slug):
                queue.append(link)

        pages = 0
        while queue and pages < MAX_INDEX_PAGES:
            nxt = queue.pop(0).split("#")[0]
            if nxt in seen_pages:
                continue
            seen_pages.add(nxt)
            try:
                idx_final, idx_page = await _get(client, nxt, referer=final_url)
            except DiscoverError:
                continue
            except httpx.HTTPError:
                continue
            pages += 1
            for link in _links(idx_page, idx_final):
                if _is_episode_link(link, target_key):
                    _remember(found, link, target_key, display)
                elif (_is_index_candidate(link, target_key, slug)
                      and link.split("#")[0] not in seen_pages
                      and len(queue) < MAX_INDEX_PAGES * 3):
                    queue.append(link)

        if len(found) >= 2:
            method = "link"
        else:
            if await _probe_pattern(client, template, info["season"], target_key,
                                    found, display) and len(found) >= 2:
                method = "pattern"

    if len(found) < 2:
        raise DiscoverError(
            "Bölüm linki bulunamadı: sayfada bağlantı yok ve adres kalıbı doğrulanamadı", 404)

    episodes = sorted(found.values(), key=lambda e: (e["season"], e["episode"]))
    return {
        "series": {"key": target_key, "title": display, "source": info["source"]},
        "episodes": episodes,
        "method": method,
        "template": template,
    }
