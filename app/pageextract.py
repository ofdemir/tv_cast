"""Genel sayfa çıkarıcı: yt-dlp'nin tanımadığı sayfalarda videoyu bulmaya çalışır.

Sayfayı tarayıcı başlıklarıyla indirir; <video>/<source>, iframe ve JS içindeki
m3u8/mp4 adaylarını toplar; iframe'leri birkaç seviye takip eder. Bazı oynatıcılar
video adresini CryptoJS.AES ile şifreli yazdığı için bu biçimi de çözer.
Adaylar gerçekten HLS/video döndürüyor mu diye kısa bir istekle doğrulanır.
"""
import base64
import hashlib
import html
import re
import urllib.parse

import httpx

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/129.0 Safari/537.36")

MAX_PAGES = 8
MAX_DEPTH = 3
MAX_PAGE_BYTES = 4 * 1024 * 1024
PROBE_BYTES = 256 * 1024
STATIC_EXT = re.compile(
    r"\.(?:js|css|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|eot|json|xml|txt|pdf|zip|rar)$", re.I)
MEDIA_HINT = re.compile(r"\.(?:m3u8|mp4|m4v|webm|mkv|mov)(?:$|[?#])", re.I)


class _NotFound(Exception):
    pass


# ------------------------------------------------------------------ AES (CryptoJS uyumu)
def _gf_mul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _gf_inv(a: int) -> int:
    if not a:
        return 0
    p, base, exp = 1, a, 254
    while exp:
        if exp & 1:
            p = _gf_mul(p, base)
        base = _gf_mul(base, base)
        exp >>= 1
    return p


def _rotl8(x: int, n: int) -> int:
    return ((x << n) | (x >> (8 - n))) & 0xFF


def _make_tables():
    sbox = []
    for i in range(256):
        inv = _gf_inv(i)
        sbox.append(inv ^ _rotl8(inv, 1) ^ _rotl8(inv, 2) ^ _rotl8(inv, 3) ^
                    _rotl8(inv, 4) ^ 0x63)
    inv_sbox = [0] * 256
    for i, v in enumerate(sbox):
        inv_sbox[v] = i
    return sbox, inv_sbox


SBOX, INV_SBOX = _make_tables()


def _expand_key(key: bytes):
    nk = len(key) // 4  # 4 -> AES-128, 8 -> AES-256
    nr = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        temp = w[i - 1][:]
        if i % nk == 0:
            temp = temp[1:] + temp[:1]
            temp = [SBOX[b] for b in temp]
            temp[0] ^= rcon
            rcon = _gf_mul(rcon, 2)
        elif nk > 6 and i % nk == 4:
            temp = [SBOX[b] for b in temp]
        w.append([w[i - nk][j] ^ temp[j] for j in range(4)])
    return w, nr


def _add_round_key(state, w, rnd):
    for c in range(4):
        for r in range(4):
            state[4 * c + r] ^= w[4 * rnd + c][r]


def _inv_shift_rows(state):
    out = state[:]
    for r in range(1, 4):
        for c in range(4):
            out[4 * c + r] = state[4 * ((c - r) % 4) + r]
    return out


def _inv_mix_columns(state):
    out = state[:]
    for c in range(4):
        i = 4 * c
        a0, a1, a2, a3 = state[i:i + 4]
        out[i] = _gf_mul(a0, 14) ^ _gf_mul(a1, 11) ^ _gf_mul(a2, 13) ^ _gf_mul(a3, 9)
        out[i + 1] = _gf_mul(a0, 9) ^ _gf_mul(a1, 14) ^ _gf_mul(a2, 11) ^ _gf_mul(a3, 13)
        out[i + 2] = _gf_mul(a0, 13) ^ _gf_mul(a1, 9) ^ _gf_mul(a2, 14) ^ _gf_mul(a3, 11)
        out[i + 3] = _gf_mul(a0, 11) ^ _gf_mul(a1, 13) ^ _gf_mul(a2, 9) ^ _gf_mul(a3, 14)
    return out


def _decrypt_block(block: bytes, w, nr: int) -> bytes:
    state = list(block)
    _add_round_key(state, w, nr)
    for rnd in range(nr - 1, 0, -1):
        state = _inv_shift_rows(state)
        state = [INV_SBOX[b] for b in state]
        _add_round_key(state, w, rnd)
        state = _inv_mix_columns(state)
    state = _inv_shift_rows(state)
    state = [INV_SBOX[b] for b in state]
    _add_round_key(state, w, 0)
    return bytes(state)


def _evp_key_iv(password: bytes, salt: bytes, key_len: int = 32, iv_len: int = 16):
    out, prev = b"", b""
    while len(out) < key_len + iv_len:
        prev = hashlib.md5(prev + password + salt).digest()
        out += prev
    return out[:key_len], out[key_len:key_len + iv_len]


def cryptojs_decrypt(cipher_b64: str, password: str) -> str | None:
    """CryptoJS.AES.encrypt/decrypt (OpenSSL 'Salted__' + EVP_BytesToKey) çözer."""
    try:
        data = base64.b64decode(cipher_b64, validate=False)
    except Exception:  # noqa: BLE001
        return None
    if data[:8] == b"Salted__":
        salt, ct = data[8:16], data[16:]
    else:
        salt, ct = b"", data
    if not ct or len(ct) % 16:
        return None
    key_len = 32 if len(ct) else 32
    key, iv = _evp_key_iv(password.encode("utf-8"), salt, key_len)
    w, nr = _expand_key(key)
    out = bytearray()
    prev = iv
    for off in range(0, len(ct), 16):
        enc = ct[off:off + 16]
        dec = _decrypt_block(enc, w, nr)
        out.extend(a ^ b for a, b in zip(dec, prev))
        prev = enc
    pad = out[-1]
    if not 1 <= pad <= 16 or bytes(out[-pad:]) != bytes([pad]) * pad:
        return None
    try:
        return bytes(out[:-pad]).decode("utf-8")
    except UnicodeDecodeError:
        return None


_DECRYPT_RE = re.compile(
    r"CryptoJS\.AES\.decrypt\(\s*[\"']([^\"']+)[\"']\s*,\s*([^)]+?)\s*\)")


def decrypt_blocks(page: str) -> list[str]:
    """Sayfadaki CryptoJS.AES.decrypt("...", "anahtar") çağrılarını çözer."""
    out = []
    for m in _DECRYPT_RE.finditer(page):
        cipher, keyexpr = m.group(1), m.group(2).strip()
        km = re.match(r"^[\"']([^\"']+)[\"']$", keyexpr)
        if km:
            key = km.group(1)
        elif re.fullmatch(r"[A-Za-z_$][\w$]*", keyexpr):
            vm = re.search(
                rf"(?:var|let|const)?\s*{re.escape(keyexpr)}\s*=\s*[\"']([^\"']+)[\"']",
                page)
            if not vm:
                continue
            key = vm.group(1)
        else:
            continue
        text = cryptojs_decrypt(cipher, key)
        if text:
            out.append(text)
    return out


# ------------------------------------------------------------------ HTML ayrıştırma
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_OG_TITLE_RE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"']og:title[\"'][^>]+content\s*=\s*[\"']([^\"']+)",
    re.I)
_IFRAME_RE = re.compile(r"<(?:iframe|embed)\b[^>]*?\bsrc\s*=\s*[\"']?([^\"'\s>]+)", re.I)
_MEDIA_TAG_RE = re.compile(
    r"<(?:video|source|audio)\b[^>]*?\bsrc\s*=\s*[\"']?([^\"'\s>]+)", re.I)
_META_VIDEO_RE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"'](?:og:video(?::url|:secure_url)?|twitter:player:stream)[\"']"
    r"[^>]+content\s*=\s*[\"']([^\"']+)", re.I)
_JS_FILE_RE = re.compile(
    r"(?:file|source|videoUrl|video_url|contentUrl|streamUrl|stream)\s*[:=]\s*[\"']([^\"']{4,1000})[\"']",
    re.I)
_ABS_MEDIA_RE = re.compile(
    r"(?:(?:https?:)?//[^\s\"'<>\\]+|/[^\s\"'<>\\]+)\.(?:m3u8|mp4|m4v|webm|mkv|mov)"
    r"(?:\?[^\s\"'<>\\]*)?", re.I)


def _clean_text(s: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s))).strip()


def page_title(page: str) -> str:
    m = _OG_TITLE_RE.search(page) or _TITLE_RE.search(page)
    return _clean_text(m.group(1))[:160] if m else ""


def _norm_text(page: str) -> str:
    # JS kaçışları ve HTML entity'leri URL aramasını bozmasın
    s = page.replace("\\/", "/").replace("\\u002F", "/").replace("\\u0026", "&")
    s = re.sub(r"\\u003A", ":", s, flags=re.I)
    return html.unescape(s)


def find_iframes(page: str, base: str) -> list[str]:
    urls = []
    for m in _IFRAME_RE.finditer(_norm_text(page)):
        u = urllib.parse.urljoin(base, html.unescape(m.group(1)))
        if u.startswith(("http://", "https://")) and u not in urls:
            urls.append(u)
    return urls


def find_media_candidates(page: str, base: str) -> list[tuple[str, int]]:
    """Sayfadaki olası medya adresleri: (url, öncelik) listesi. Yüksek öncelik önce."""
    text = _norm_text(page)
    found: dict[str, int] = {}

    def add(raw, prio):
        if not raw:
            return
        raw = html.unescape(raw).strip().strip("\"'")
        if not raw or raw.startswith(("data:", "blob:", "javascript:", "#")):
            return
        u = urllib.parse.urljoin(base, raw.replace("\\/", "/"))
        if not u.startswith(("http://", "https://")):
            return
        path = urllib.parse.urlparse(u).path
        if STATIC_EXT.search(path) and not MEDIA_HINT.search(u):
            return
        if found.get(u, -1) < prio:
            found[u] = prio

    for m in _MEDIA_TAG_RE.finditer(text):
        add(m.group(1), 100)
    for m in _META_VIDEO_RE.finditer(text):
        add(m.group(1), 95)
    # JS oynatıcı yapılandırması: type mpegurl / hls geçen file: alanları
    for m in _JS_FILE_RE.finditer(text):
        val = m.group(1)
        ctx = text[max(0, m.start() - 120):m.end() + 160].lower()
        prio = 90 if ("mpegurl" in ctx or "m3u8" in ctx or "hls" in ctx) else 70
        add(val, prio)
    for m in _ABS_MEDIA_RE.finditer(text):
        val = m.group(0)
        prio = 85 if ".m3u8" in val.lower() else 80
        add(val, prio)

    return sorted(found.items(), key=lambda kv: -kv[1])


# ------------------------------------------------------------------ ağ taraması
def _page_headers(base_url: str, referer: str | None, user_agent: str | None) -> dict:
    h = {
        "User-Agent": user_agent or DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
    }
    if referer:
        h["Referer"] = referer
    return h


def _origin(url: str) -> str:
    p = urllib.parse.urlparse(url)
    return f"{p.scheme}://{p.netloc}/"


async def _read_limited(it, limit: int, first: bytes = b"") -> bytes:
    chunks, total = [first], len(first)
    if total < limit:
        async for chunk in it:
            chunks.append(chunk)
            total += len(chunk)
            if total >= limit:
                break
    return b"".join(chunks)[:limit]


async def _fetch(client: httpx.AsyncClient, url: str, headers: dict):
    """(tür, içerik, final_url) döndürür: ('hls'|'native'|'html'|'other', bytes, url)."""
    async with client.stream("GET", url, headers=headers) as r:
        if r.status_code >= 400:
            raise _NotFound(f"{url} -> {r.status_code}")
        ct = r.headers.get("content-type", "").lower()
        it = r.aiter_bytes()
        first = b""
        if "mpegurl" not in ct:
            async for chunk in it:
                first = chunk
                break
            head = first.lstrip(b"\xef\xbb\xbf \r\n\t")[:16]
            if ct.startswith("video/") or head[4:8] in (b"ftyp", b"moov", b"mdat"):
                return "native", b"", str(r.url)
            if head.startswith(b"#EXTM3U"):
                body = await _read_limited(it, 1024 * 1024, first)
                return "hls", body, str(r.url)
            is_html = ("html" in ct or "xml" in ct or not ct or
                       head.startswith((b"<!doctype", b"<html", b"<script", b"<")))
            if not is_html:
                return "other", b"", str(r.url)
            body = await _read_limited(it, MAX_PAGE_BYTES, first)
            text = body.decode("utf-8", "replace")
            if text.lstrip("\ufeff \r\n\t").startswith("#EXTM3U"):
                return "hls", body, str(r.url)
            return "html", body, str(r.url)
        body = await _read_limited(it, 1024 * 1024)
        return "hls", body, str(r.url)


async def _probe(client: httpx.AsyncClient, url: str, referer: str,
                 user_agent: str | None):
    """Adayın gerçekten HLS/video olup olmadığını kısa isteklerle doğrular."""
    base = _page_headers(url, referer, user_agent)
    base["Range"] = "bytes=0-262143"
    try:
        async with client.stream("GET", url, headers=base) as r:
            if r.status_code >= 400:
                return None
            ct = r.headers.get("content-type", "").lower()
            if "mpegurl" in ct:
                return "hls"
            first = b""
            total = 0
            async for chunk in r.aiter_bytes():
                first += chunk
                total += len(chunk)
                if total >= PROBE_BYTES:
                    break
            head = first.lstrip(b"\xef\xbb\xbf \r\n\t")[:16]
            if head.startswith(b"#EXTM3U"):
                return "hls"
            if ct.startswith("video/") or ct.startswith("application/octet-stream"):
                return "native"
            if head[4:8] in (b"ftyp", b"moov", b"mdat"):
                return "native"
            if "html" in ct or head.startswith((b"<!doctype", b"<html")):
                return None
            if MEDIA_HINT.search(url) and len(first) > 128:
                return "hls" if ".m3u8" in url.lower() else "native"
    except httpx.HTTPError:
        return None
    return None


def _headers_for_media(referer: str, user_agent: str | None) -> dict:
    h = {"User-Agent": user_agent or DEFAULT_UA}
    if referer:
        h["Referer"] = referer
        h["Origin"] = _origin(referer).rstrip("/")
    return h


async def find_video(url: str, referer: str | None = None,
                     user_agent: str | None = None):
    """Sayfayı ve iframe'lerini tarar. Bulursa (medya_url, tür, başlık, başlıklar)."""
    timeout = httpx.Timeout(15, connect=8)
    root_title = ""
    visited: set[str] = set()
    queue: list[tuple[str, int, str | None]] = [(url, 0, referer)]
    fetched = 0
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        while queue and fetched < MAX_PAGES:
            page_url, depth, page_ref = queue.pop(0)
            key_url = page_url.split("#")[0]
            if key_url in visited:
                continue
            visited.add(key_url)
            fetched += 1
            headers = _page_headers(page_url, page_ref, user_agent)
            try:
                kind, body, final_url = await _fetch(client, page_url, headers)
            except (httpx.HTTPError, _NotFound):
                continue
            if kind in ("hls", "native"):
                return (final_url, kind, root_title or page_url,
                        _headers_for_media(page_ref or _origin(final_url), user_agent))
            if kind != "html":
                continue
            page = body.decode("utf-8", "replace")
            if not root_title:
                root_title = page_title(page) or ""

            # Şifreli oynatıcı HTML'i varsa çözüp aynı sayfanın parçası gibi tara
            decrypted = decrypt_blocks(page)
            scan_text = page + "\n" + "\n".join(decrypted)

            candidates = find_media_candidates(scan_text, final_url)
            for cand_url, _prio in candidates[:16]:
                for ref in _referer_options(final_url, page_ref, url):
                    media_kind = await _probe(client, cand_url, ref, user_agent)
                    if media_kind:
                        title = root_title or page_title(scan_text) or cand_url
                        return (cand_url, media_kind, title,
                                _headers_for_media(ref, user_agent))

            if depth < MAX_DEPTH:
                for frm in find_iframes(scan_text, final_url):
                    if frm.split("#")[0] not in visited and len(queue) < MAX_PAGES * 2:
                        queue.append((frm, depth + 1, final_url))
    return None


def _referer_options(page_url: str, inherited: str | None, root: str) -> list[str]:
    opts = []
    for r in (page_url, _origin(page_url), inherited, _origin(root)):
        if r and r not in opts:
            opts.append(r)
    return opts
