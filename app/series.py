"""Geçmişteki dizi bölümlerini aynı dizi + kaynak altında gruplamak için başlık/URL ayrıştırma."""
import re
import urllib.parse

_TR_MAP = str.maketrans({
    "ı": "i", "İ": "i", "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g",
    "ü": "u", "Ü": "u", "ö": "o", "Ö": "o", "ç": "c", "Ç": "c",
    "â": "a", "î": "i", "û": "u",
})


def normalize_key(text: str) -> str:
    s = (text or "").translate(_TR_MAP).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def _clean_series_title(s: str) -> str:
    s = re.sub(r"\s+", " ", s or "").strip(" -–—:|.,")
    s = re.sub(r"\s+(?:izle|full|hd|1080p|720p|türkçe altyazılı|altyazılı)\b.*$",
               "", s, flags=re.I).strip(" -–—:|.,")
    return s


def _prettify_slug(slug: str) -> str:
    return re.sub(r"[\s_-]+", " ", slug).strip().title()


_TITLE_PATTERNS = [
    # The Mentalist 1.Sezon 2.Bölüm / The Mentalist 1. Sezon 2. Bölüm
    (re.compile(r"^(.*?)\s+(\d{1,2})\s*\.?\s*Sezon\s*[:\-–]?\s*(\d{1,3})\s*\.?\s*Bölüm\b",
                re.I), (1, 2, 3)),
    # The Mentalist Sezon 1 Bölüm 2
    (re.compile(r"^(.*?)\s+Sezon\s*[:\-–]?\s*(\d{1,2})\s*[.\-–:]?\s*Bölüm\s*[:\-–]?\s*(\d{1,3})\b",
                re.I), (1, 2, 3)),
    # The Mentalist Season 1 Episode 2
    (re.compile(r"^(.*?)\s+Season\s*(\d{1,2})\s*Episode\s*(\d{1,3})\b", re.I), (1, 2, 3)),
    # The Mentalist S01E02 / S01.E02
    (re.compile(r"^(.*?)\s+S(\d{1,2})\s*[.\-]?\s*E(\d{1,3})\b", re.I), (1, 2, 3)),
    # The Mentalist 1x02
    (re.compile(r"^(.*?)\s+(\d{1,2})\s*x\s*(\d{1,3})\b", re.I), (1, 2, 3)),
]

_URL_PATTERNS = [
    # /the-mentalist-1-sezon-1-bolum-izle/
    (re.compile(r"(?:^|/)(.+?)-(\d{1,2})[-_]sezon[-_/]+(\d{1,3})[-_]bolum", re.I), (1, 2, 3)),
    # /dizi/the-mentalist/sezon-1/bolum-2
    (re.compile(r"(?:^|/)(.+?)[-_/]+sezon[-_/]?(\d{1,2})[-_/]+bolum[-_/]?(\d{1,3})",
                re.I), (1, 2, 3)),
    # /the-mentalist/1-sezon/2-bolum veya /the-mentalist-sezon-1-bolum-2
    (re.compile(r"(?:^|/)(.+?)[-_/]+(\d{1,2})[-_]sezon[-_/]+bolum[-_/]?(\d{1,3})", re.I),
     (1, 2, 3)),
    # /the-mentalist-s01e02
    (re.compile(r"(?:^|/)(.+?)[-_/]+s(\d{1,2})[-_.]?e(\d{1,3})(?:[-_/]|$)", re.I),
     (1, 2, 3)),
    # /the-mentalist-1x02
    (re.compile(r"(?:^|/)(.+?)[-_/]+(\d{1,2})x(\d{1,3})(?:[-_/]|$)", re.I), (1, 2, 3)),
]


def _match_patterns(patterns, text):
    for rx, groups in patterns:
        m = rx.search(text)
        if not m:
            continue
        raw = m.group(groups[0])
        # Slug'ta "dizi" gibi ön ek segmenti kalmışsa son parçayı al
        if "/" in raw:
            raw = raw.rstrip("/").rsplit("/", 1)[-1]
        season = int(m.group(groups[1]))
        episode = int(m.group(groups[2]))
        return raw, season, episode
    return None, None, None


def parse_series(url: str, title: str = ""):
    """Bölüm bilgisi çıkarılabilirse {key,title,source,season,episode}, yoksa None döndürür."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    source = re.sub(r"^(?:www|m)\.", "", host)
    path = urllib.parse.unquote(parsed.path or "")

    title_slug, t_season, t_episode = _match_patterns(_TITLE_PATTERNS, title or "")
    url_slug, u_season, u_episode = _match_patterns(_URL_PATTERNS, path)

    title_name = _clean_series_title(title_slug) if title_slug else ""
    if url_slug:
        key_slug = normalize_key(url_slug)
        display = title_name or _prettify_slug(url_slug)
        season = u_season if u_season is not None else t_season
        episode = u_episode if u_episode is not None else t_episode
    elif title_name:
        key_slug = normalize_key(title_name)
        display = title_name
        season, episode = t_season, t_episode
    else:
        return None

    if not key_slug:
        return None
    return {
        "key": f"{source}|{key_slug}",
        "title": display,
        "source": source,
        "season": season,
        "episode": episode,
    }
