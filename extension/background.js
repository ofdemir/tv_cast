// Sekmelerin (iframe'ler dahil) yaptığı ağ isteklerini yalnızca GÖZLEMLER; hiçbir isteği değiştirmez.
// Video manifestlerini/dosyalarını ve tarayıcının o istekte gönderdiği Referer'ı sekme bazında saklar.
// Yalnızca ses ya da yalnızca görüntü taşıyan akışlar (ayrı ses/video izleri) listeye alınmaz.
'use strict';

const MEDIA_EXT = { m3u8: 'hls', mp4: 'native', m4v: 'native', webm: 'native', mkv: 'native' };
const MEDIA_CT = [
  [/mpegurl/i, 'hls'],
  [/^video\/(mp4|webm|x-matroska)/i, 'native'],
];
// Yalnızca ses içeren dosyalar hiç listeye girmesin
const AUDIO_CT = /^audio\//i;
const AUDIO_EXT = /\.(mp3|m4a|m4b|aac|ogg|oga|opus|wav|flac|weba|aif|aiff|wma|ac3|eac3|dts|mp2|mpa)$/i;
// HLS/DASH parçaları, altyazı, anahtar vb. — listeyi kirletmesin
const SKIP_EXT = /\.(ts|m4s|vtt|srt|key|jpg|jpeg|png|gif|webp|js|css|json|mpd)$/i;
// HLS ana listesindeki CODECS alanından ses/video izlerini ayırt etmek için
const VIDEO_CODEC = /^(avc1|avc3|hvc1|hev1|dvh1|dvhe|vp8|vp9|vp08|vp09|av01|vvc1|vvi1|mp4v)/i;
const AUDIO_CODEC = /^(mp4a|ac-3|ec-3|opus|flac|alac|dtsc|dtse|mp3)/i;
// Uzantısı ve content-type'ı m3u8 demese de HLS listesi olabilir (ör. jwplayer "type: mpegurl").
// Bu tür yanıtların ilk baytlarına bakılır; şüpheli tüm istekler indirilmez.
const SNIFF_CT = /^(?:text\/html|text\/plain|application\/(?:octet|binary)-stream)?(?:;|$)/i;
const MAX_PER_TAB = 25;
const MAX_PLAYLIST_CACHE = 200;
const MAX_SNIFF_CACHE = 300;
const SNIFF_TTL = 3 * 60 * 1000;
const MAX_PLAYLIST_BYTES = 1024 * 1024;

const key = (tabId) => 'tab:' + tabId;
const baseOf = (url) => url.split('?')[0];
const pending = new Map(); // requestId -> Referer (onSendHeaders'tan)
// HLS liste sınıflandırması: sorgusuz URL -> { kind, children }
// kind: "av" (ses+görüntü), "audio" / "video" / "variant" (tek iz / ana listenin alt listesi), null
const playlists = new Map();
const sniffed = new Map(); // içerik koklaması yapılan sorgusuz URL -> zaman

function extKind(url) {
  try {
    const path = new URL(url).pathname;
    if (SKIP_EXT.test(path) || AUDIO_EXT.test(path)) return 'skip';
    const m = path.match(/\.([a-z0-9]{2,5})$/i);
    return (m && MEDIA_EXT[m[1].toLowerCase()]) || null;
  } catch (e) { return 'skip'; }
}

// storage.session okuma-yazma yarışını önlemek için kayıtları sırayla işle
let chain = Promise.resolve();
function queued(op) {
  chain = chain.then(op).catch(() => {});
}

function remember(tabId, item) {
  queued(() => store(tabId, item));
}

async function store(tabId, item) {
  const k = key(tabId);
  const data = (await chrome.storage.session.get(k))[k] || { items: [] };
  const base = baseOf(item.url);
  // Aynı dosyanın Range istekleri ya da token'ı değişen tekrarları tek kayıt olsun
  const existing = data.items.find((x) => baseOf(x.url) === base);
  if (existing) {
    existing.url = item.url;
    existing.ts = item.ts;
    existing.hits = (existing.hits || 1) + 1;
  } else {
    data.items.push(item);
    if (data.items.length > MAX_PER_TAB) data.items.shift();
  }
  await chrome.storage.session.set({ [k]: data });
  updateBadge(tabId, data.items);
}

async function removeItems(tabId, urls) {
  const k = key(tabId);
  const data = (await chrome.storage.session.get(k))[k];
  if (!data || !data.items.length) return;
  const drop = new Set(urls.map(baseOf));
  const before = data.items.length;
  data.items = data.items.filter((x) => !drop.has(baseOf(x.url)));
  if (data.items.length === before) return;
  await chrome.storage.session.set({ [k]: data });
  updateBadge(tabId, data.items);
}

function updateBadge(tabId, items) {
  const n = visible(items).length;
  chrome.action.setBadgeText({ tabId, text: n ? String(n) : '' });
  chrome.action.setBadgeBackgroundColor({ tabId, color: '#ffb300' });
}

// Popup ile aynı mantık: HLS varsa sadece HLS göster (mp4 olarak görünen parçaları gizler)
function visible(items) {
  const hls = items.filter((x) => x.kind === 'hls');
  return hls.length ? hls : items.filter((x) => x.kind === 'native');
}

function absOf(url, base) {
  try { return new URL(url, base).href; } catch (e) { return url; }
}

function pathOf(url, base) {
  try { return new URL(url, base).pathname; } catch (e) { return ''; }
}

// Bir HLS metnini sınıflandır: ana listede (master) ses+video birlikte mi, tek iz mi?
// Medya listesinde parça uzantısı ses ise "audio" döner; aksi halde bilinmiyor (null).
function parsePlaylist(text, baseUrl) {
  const lines = text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  const variants = [];
  for (let i = 0; i < lines.length; i++) {
    if (!/^#EXT-X-STREAM-INF:/i.test(lines[i])) continue;
    const uri = lines[i + 1] && !lines[i + 1].startsWith('#') ? lines[i + 1] : null;
    variants.push({ attrs: lines[i], uri });
  }

  if (!variants.length) {
    // Medya listesi: parça ya da başlangıç (init) dosyası ses uzantılıysa yalnızca sestir.
    const seg = lines.find((l) => !l.startsWith('#'));
    const map = (lines.find((l) => /^#EXT-X-MAP:/i.test(l)) || '').match(/URI="([^"]+)"/i);
    if ([seg, map && map[1]].some((u) => u && AUDIO_EXT.test(pathOf(u, baseUrl)))) {
      return { kind: 'audio', children: [] };
    }
    return { kind: null, children: [] };
  }

  // Ana liste: ayrı ses gruplarını ve varyantları topla
  const audioGroups = new Set();
  const children = [];
  for (const l of lines) {
    if (!/^#EXT-X-MEDIA:/i.test(l) || !/TYPE=AUDIO/i.test(l)) continue;
    const group = l.match(/GROUP-ID="([^"]+)"/i);
    const uri = l.match(/URI="([^"]+)"/i);
    if (group) audioGroups.add(group[1]);
    if (uri) children.push({ url: absOf(uri[1], baseUrl), kind: 'audio' });
  }

  let video = false, audio = false, combined = false, groupAudio = false;
  for (const { attrs, uri } of variants) {
    const codecs = ((attrs.match(/CODECS="([^"]*)"/i) || [])[1] || '')
      .split(',').map((s) => s.trim()).filter(Boolean);
    const v = codecs.some((c) => VIDEO_CODEC.test(c));
    const a = codecs.some((c) => AUDIO_CODEC.test(c));
    const group = (attrs.match(/(?:^|,)\s*AUDIO="([^"]+)"/i) || [])[1];
    const usesGroup = !!group && audioGroups.has(group);
    if (v && a) combined = true;
    else if (v) { video = true; if (usesGroup) groupAudio = true; }
    else if (a) audio = true;
    else if (usesGroup) combined = true;
    // Ana liste tutulduğunda alt listeler gereksiz: tekrar listeye eklenmesinler.
    if (uri) children.push({ url: absOf(uri, baseUrl), kind: 'variant' });
  }

  let kind = null;
  if (combined || (video && groupAudio)) kind = 'av';
  else if (video && !audio) kind = 'video';
  else if (audio && !video) kind = 'audio';
  return { kind, children };
}

function cachePlaylist(base, info) {
  if (playlists.size >= MAX_PLAYLIST_CACHE) playlists.delete(playlists.keys().next().value);
  playlists.set(base, info);
}

const isListText = (s) => /^\ufeff?\s*#EXTM3U/i.test(s.slice(0, 64));

// İstek yapan iframe'in içinde (sayfa bağlamında) liste metnini okur.
// Buraya enjekte edilen fetch, tarayıcı tarafından o iframe'in Referer'ı ile gönderilir;
// eklenti servis çalışanından yapılan fetch ise Referer GÖNDEREMEZ (Chrome engelliyor) ve
// bazı sunucular Referer yoksa liste yerine hata sayfası döndürüyor.
async function readPlaylistInPage(url, maxBytes) {
  try {
    const r = await fetch(url, { credentials: 'include', cache: 'no-store' });
    if (!r.ok || !r.body) return null;
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let text = '';
    while (text.length < maxBytes) {
      const { done, value } = await reader.read();
      if (done) break;
      text += dec.decode(value, { stream: true });
    }
    try { await reader.cancel(); } catch (e) { /* akış zaten kapalı */ }
    return text;
  } catch (e) {
    return null;
  }
}

// Listeyi isteğin yapıldığı karede indirmeyi dene; olmazsa ana sayfada da dene
// (ana sayfadan yapılan istek farklı origin'e gider, sunucu CORS'a izin vermiyorsa başarısız olur).
async function sniffViaFrame(tabId, frameId, url) {
  if (!(tabId >= 0)) return null;
  const frames = [];
  if (frameId >= 0) frames.push(frameId);
  if (!frames.includes(0)) frames.push(0);
  for (const fid of frames) {
    try {
      const [res] = await chrome.scripting.executeScript({
        target: { tabId, frameIds: [fid] },
        world: 'MAIN',
        func: readPlaylistInPage,
        args: [url, MAX_PLAYLIST_BYTES],
      });
      const text = res && res.result;
      if (typeof text === 'string' && isListText(text)) return { text, url };
    } catch (e) { /* kare kaybolmuş / enjeksiyon engellenmiş: sıradaki yolu dene */ }
  }
  return null;
}

// Listeyi indirir; "#EXTM3U" ile başlamıyorsa hiçbir şey döndürmez.
// Önce isteği yapan kare (doğru Referer), olmazsa eklentinin kendisi dener.
async function fetchPlaylistText(url, referer, tabId, frameId) {
  const inFrame = await sniffViaFrame(tabId, frameId, url);
  if (inFrame) return inFrame;

  const opts = { credentials: 'include', cache: 'no-store', signal: AbortSignal.timeout(4000) };
  try {
    if (referer) { opts.referrer = new URL(referer).href; opts.referrerPolicy = 'unsafe-url'; }
  } catch (e) { /* geçersiz referer: göndermeden devam */ }
  let r;
  try { r = await fetch(url, opts); } catch (e) { return null; }
  if (!r.ok || !r.body) return null;
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let text = '', size = 0, checked = false;
  try {
    while (size < MAX_PLAYLIST_BYTES) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      text += dec.decode(value, { stream: true });
      if (!checked && text.length >= 16) {
        checked = true;
        if (!isListText(text)) return null;
      }
    }
    text += dec.decode();
    if (!isListText(text)) return null;
    return { text, url: r.url || url };
  } catch (e) {
    return null;
  } finally {
    try { await reader.cancel(); } catch (e) { /* akış zaten kapalı */ }
  }
}

function cacheChildren(info) {
  for (const c of info.children) {
    if (c.kind) cachePlaylist(baseOf(c.url), { kind: c.kind, children: [] });
  }
}

// HLS metnini indirip sınıflandır. Hata/erişim sorununda null (filtre uygulanmaz).
async function inspectHls(url, referer, tabId, frameId) {
  const base = baseOf(url);
  const hit = playlists.get(base);
  if (hit) return hit;
  const res = await fetchPlaylistText(url, referer, tabId, frameId);
  if (!res) return null;
  const info = parsePlaylist(res.text, res.url);
  cachePlaylist(base, info);
  if (baseOf(res.url) !== base) cachePlaylist(baseOf(res.url), info);
  cacheChildren(info);
  return info;
}

function pruneChildren(tabId, children) {
  const urls = children
    .filter((c) => c.kind === 'audio' || c.kind === 'video' || c.kind === 'variant')
    .map((c) => c.url);
  if (urls.length) queued(() => removeItems(tabId, urls));
}

function singleTrack(kind) {
  return kind === 'audio' || kind === 'video' || kind === 'variant';
}

function rememberHls(tabId, item, frameId) {
  const base = baseOf(item.url);
  const known = playlists.get(base);
  if (known && singleTrack(known.kind)) return; // tek iz / ana listenin altı: hiç ekleme
  remember(tabId, item); // hemen göster; inceleme tek iz olduğunu söylerse geri alınır
  if (known) {
    pruneChildren(tabId, known.children);
    return;
  }
  inspectHls(item.url, item.referer, tabId, frameId).then((info) => {
    if (!info) return;
    if (singleTrack(info.kind)) {
      queued(() => removeItems(tabId, [item.url]));
    } else {
      pruneChildren(tabId, info.children);
    }
  }).catch(() => {});
}

// Uzantısı/content-type'ı HLS demeyen ama liste olabilecek GET yanıtlarını kokla.
function maybeSniff(d, referer, ct) {
  if (d.method !== 'GET' || !SNIFF_CT.test(ct)) return;
  const cl = (d.responseHeaders || []).find((h) => h.name.toLowerCase() === 'content-length');
  if (cl && Number(cl.value) > 4 * 1024 * 1024) return;
  const base = baseOf(d.url);
  const seen = sniffed.get(base);
  if (seen && Date.now() - seen < SNIFF_TTL) return;
  if (sniffed.size >= MAX_SNIFF_CACHE) sniffed.delete(sniffed.keys().next().value);
  sniffed.set(base, Date.now());

  fetchPlaylistText(d.url, referer, d.tabId, d.frameId).then((res) => {
    if (!res) return;
    const known = playlists.get(base);
    if (known && singleTrack(known.kind)) return; // bu arada alt liste olarak işaretlenmiş
    const info = known || parsePlaylist(res.text, res.url);
    cachePlaylist(base, info);
    if (baseOf(res.url) !== base) cachePlaylist(baseOf(res.url), info);
    cacheChildren(info);
    if (singleTrack(info.kind)) return;
    const item = { url: d.url, kind: 'hls', referer, frame: d.frameId ? 'iframe' : 'sayfa', ts: Date.now() };
    remember(d.tabId, item);
    pruneChildren(d.tabId, info.children);
  }).catch(() => {});
}

const FILTER = { urls: ['<all_urls>'], types: ['xmlhttprequest', 'media', 'other'] };

chrome.webRequest.onSendHeaders.addListener((d) => {
  if (d.tabId < 0) return;
  const ref = (d.requestHeaders || []).find((h) => h.name.toLowerCase() === 'referer');
  if (ref) pending.set(d.requestId, ref.value);
}, FILTER, ['requestHeaders', 'extraHeaders']);

chrome.webRequest.onHeadersReceived.addListener((d) => {
  const referer = pending.get(d.requestId) || d.initiator || null;
  pending.delete(d.requestId);
  if (d.tabId < 0 || d.statusCode >= 400) return;
  const ct = ((d.responseHeaders || []).find((h) => h.name.toLowerCase() === 'content-type') || {}).value || '';
  if (AUDIO_CT.test(ct)) return; // yalnızca ses
  let kind = extKind(d.url);
  if (kind === 'skip') return;
  if (!kind) {
    const hit = MEDIA_CT.find(([re]) => re.test(ct));
    kind = hit ? hit[1] : null;
  }
  if (!kind) { maybeSniff(d, referer, ct); return; }
  const item = { url: d.url, kind, referer, frame: d.frameId ? 'iframe' : 'sayfa', ts: Date.now() };
  if (kind === 'hls') rememberHls(d.tabId, item, d.frameId);
  else remember(d.tabId, item);
}, FILTER, ['responseHeaders']);

chrome.webRequest.onErrorOccurred.addListener((d) => pending.delete(d.requestId), FILTER);

// Sekme başka sayfaya geçince ya da kapanınca listeyi sıfırla
chrome.tabs.onUpdated.addListener((tabId, info) => {
  if (info.status === 'loading' && info.url) {
    chrome.storage.session.remove(key(tabId));
    chrome.action.setBadgeText({ tabId, text: '' });
  }
});
chrome.tabs.onRemoved.addListener((tabId) => chrome.storage.session.remove(key(tabId)));
