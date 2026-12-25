// Telefon kumandası
'use strict';

const $ = (id) => document.getElementById(id);
let ws = null;
let state = null;
let dragging = false;
let histItems = [];
let histFilter = 'all';
let histQuery = '';
let lastNowId = null;
let currentPage = null;
let nextTickTimer = null;
const collapsedGroups = new Set();
const discoveringGroups = new Set();
const discoverNotes = new Map();

function fmt(s) {
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
  return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(sec).padStart(2, '0');
}

function fmtRel(ts) {
  if (!ts) return '';
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (sec < 60) return 'az önce';
  if (sec < 3600) return Math.floor(sec / 60) + ' dk önce';
  if (sec < 86400) return Math.floor(sec / 3600) + ' sa önce';
  if (sec < 86400 * 7) return Math.floor(sec / 86400) + ' gün önce';
  return new Date(ts * 1000).toLocaleDateString('tr-TR', { day: 'numeric', month: 'short' });
}

function siteName(url) {
  try { return new URL(url).hostname.replace(/^www\./, ''); } catch (e) { return url || ''; }
}

// Paylaşım metninin içinden linki ayıklar; şemasız adreslere https:// ekler
function normalizeInput(raw) {
  const s = (raw || '').trim();
  if (!s) return '';
  const m = s.match(/https?:\/\/[^\s<>"']+/i);
  if (m) return m[0].replace(/[),.;!?]+$/, '');
  if (!s.includes('://')) {
    const b = s.match(/(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:\/[^\s<>"']*)?/i);
    if (b) return 'https://' + b[0].replace(/[),.;!?]+$/, '');
  }
  return s;
}

function send(action, value) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'cmd', action, value }));
}

function connect() {
  ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/remote');
  ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.type === 'state') render(m);
  };
  ws.onclose = () => {
    $('tvChip').textContent = 'sunucu bağlantısı yok';
    $('tvChip').className = 'chip bad';
    setTimeout(connect, 2000);
  };
}

function setMsg(text, cls) {
  $('msg').textContent = text || '';
  $('msg').className = 'msg ' + (cls || '');
}

function render(s) {
  const nowId = s.now ? s.now.id : null;
  const changed = nowId !== lastNowId;
  lastNowId = nowId;
  currentPage = s.now ? s.now.page_url : null;
  state = s;
  $('tvChip').textContent = s.tvs ? 'TV bağlı' : 'TV bağlı değil';
  $('tvChip').className = 'chip ' + (s.tvs ? 'ok' : 'bad');
  if (s.busy) setMsg(s.busy, 'busy');
  else if (s.error) setMsg(s.error, 'err');
  else if ($('msg').classList.contains('busy')) setMsg('');  // başka cihazdan yapılan gönderim bitti

  const now = s.now, tv = s.tv || {};
  $('now').classList.toggle('hidden', !now);
  if (!now) {
    renderNext(null);
    if (changed) renderHistory();
    return;
  }
  if (changed) loadHistory();
  $('nowTitle').textContent = now.title;
  const meta = [now.kind === 'hls' ? 'HLS' : 'Dosya', now.extractor];
  if (tv.error) meta.push('⚠ ' + tv.error);
  else if (!s.tvs) meta.push('TV\'de /tv sayfasını aç');
  else if (tv.buffering) meta.push('yükleniyor…');
  else if (tv.muted) meta.push('🔇 TV\'de ses kapalı — TV kumandasında OK');
  $('nowMeta').textContent = meta.filter(Boolean).join(' · ');
  renderNext(s.next);

  const dur = tv.duration || 0;
  $('seek').max = dur || 0;
  $('seek').disabled = !dur;
  if (!dragging) {
    $('seek').value = tv.time || 0;
    $('tCur').textContent = fmt(tv.time);
  }
  $('tDur').textContent = dur ? fmt(dur) : (tv.time != null ? 'canlı' : '–');
  $('toggle').textContent = tv.paused === false ? '❚❚' : '▶';
  $('restart').classList.toggle('hidden', !(now.start > 0));
  if (tv.volume != null && document.activeElement !== $('vol')) $('vol').value = Math.round(tv.volume * 100);
}

function stopNextTick() {
  if (nextTickTimer) { clearInterval(nextTickTimer); nextTickTimer = null; }
}

function renderNext(next) {
  const box = $('nextBox'), info = $('nextInfo'), cancel = $('cancelNext');
  if (!next || !next.url) {
    stopNextTick();
    box.classList.add('hidden');
    return;
  }
  box.classList.remove('hidden');
  const title = next.title || 'Sonraki bölüm';
  if (next.deadline) {
    cancel.classList.remove('hidden');
    const tick = () => {
      const rem = Math.max(0, Math.ceil(next.deadline - Date.now() / 1000));
      info.textContent = rem > 0
        ? 'Sonraki bölüm ' + rem + ' sn içinde otomatik başlayacak: ' + title
        : 'Sonraki bölüm başlatılıyor: ' + title;
      if (rem <= 0) stopNextTick();
    };
    stopNextTick();
    tick();
    nextTickTimer = setInterval(tick, 250);
  } else {
    stopNextTick();
    cancel.classList.add('hidden');
    info.textContent = 'Sonraki bölüm: ' + title;
  }
}

// extra: eklentiden gelen doğrudan linkler için {page, title, kind, user_agent}
async function cast(url, referer, start, extra) {
  url = normalizeInput(url);
  if (!url) { setMsg('Geçerli bir link yapıştır', 'err'); return; }
  $('castBtn').disabled = true;
  setMsg('Link çözümleniyor…', 'busy');
  try {
    const r = await fetch('/api/cast', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ url, referer: referer || null,
                                         start: start === undefined ? null : start }, extra || {})),
    });
    const j = await r.json();
    if (!j.ok) setMsg(j.error, 'err');
    else {
      setMsg((j.tv_connected ? 'TV\'ye gönderildi: ' : 'Hazır, TV bağlanınca başlayacak: ') + j.title +
             (j.start ? ' (kaldığın yer ' + fmt(j.start) + ')' : ''), '');
      $('url').value = '';
    }
  } catch (e) {
    setMsg('Sunucuya ulaşılamadı: ' + e, 'err');
  } finally {
    $('castBtn').disabled = false;
    loadHistory();
  }
}

async function loadHistory() {
  try {
    histItems = await (await fetch('/api/history')).json();
    renderHistory();
  } catch (e) { /* sessizce geç */ }
}

function filteredHistory() {
  const q = histQuery.toLocaleLowerCase('tr');
  return histItems.filter((it) => {
    if (histFilter === 'continue' && !(it.pos > 0)) return false;
    if (histFilter === 'fav' && !it.favorite) return false;
    if (!q) return true;
    return [it.title, it.url, it.extractor, it.series && it.series.title]
      .filter(Boolean)
      .some((s) => String(s).toLocaleLowerCase('tr').includes(q));
  });
}

function buildHistoryCard(it, tag) {
  const li = document.createElement(tag || 'li');
  li.className = 'h-item' + (it.watched ? ' watched' : '') +
    (currentPage && it.url === currentPage ? ' playing' : '');

  const top = document.createElement('div'); top.className = 'h-top';
  const t = document.createElement('div'); t.className = 'h-title'; t.textContent = it.title || it.url;
  const fav = document.createElement('button');
  fav.type = 'button';
  fav.className = 'icon-btn' + (it.favorite ? ' on' : '');
  fav.textContent = it.favorite ? '★' : '☆';
  fav.title = it.favorite ? 'Favoriden çıkar' : 'Favorilere ekle';
  fav.onclick = () => toggleFavorite(it);
  top.append(t, fav);

  const meta = document.createElement('div'); meta.className = 'h-meta';
  if (it.kind) {
    const b = document.createElement('span'); b.className = 'badge';
    b.textContent = (it.kind === 'hls' ? 'HLS' : 'MP4') + (it.media ? ' · eklenti' : '');
    meta.append(b);
  }
  if (it.discovered) {
    const b = document.createElement('span'); b.className = 'badge disc';
    b.textContent = 'keşif';
    meta.append(b);
  }
  if (it.watched) {
    const b = document.createElement('span'); b.className = 'badge watched';
    b.textContent = '✓ izlendi';
    meta.append(b);
  }
  if (it.series && it.series.season != null && it.series.episode != null) {
    const ep = document.createElement('span'); ep.className = 'badge ep';
    ep.textContent = 'S' + it.series.season + ' B' + it.series.episode;
    meta.append(ep);
  }
  const site = document.createElement('span'); site.textContent = siteName(it.url);
  meta.append(site);
  if (it.ts) {
    const when = document.createElement('span'); when.textContent = '· ' + fmtRel(it.ts);
    meta.append(when);
  }
  li.append(top, meta);

  if (it.pos > 0) {
    const info = document.createElement('div'); info.className = 'progress-info';
    if (it.dur > 0) {
      const pct = Math.min(100, Math.round(100 * it.pos / it.dur));
      const bar = document.createElement('div'); bar.className = 'progress';
      const fill = document.createElement('div'); fill.style.width = pct + '%';
      bar.append(fill);
      li.append(bar);
      info.textContent = fmt(it.pos) + ' / ' + fmt(it.dur) + ' · %' + pct;
    } else {
      info.textContent = 'Kaldığın yer: ' + fmt(it.pos);
    }
    li.append(info);
  }

  const acts = document.createElement('div'); acts.className = 'h-actions';
  const go = document.createElement('button');
  go.type = 'button'; go.className = 'primary sm';
  go.textContent = it.pos > 0 ? '▶ Devam et' : '▶ Oynat';
  go.onclick = () => castEntry(it);
  acts.append(go);
  if (it.pos > 0) {
    const restart = document.createElement('button');
    restart.type = 'button'; restart.className = 'sm';
    restart.textContent = '⏮ Baştan';
    restart.onclick = () => castEntry(it, 0);
    acts.append(restart);
  }
  const del = document.createElement('button');
  del.type = 'button'; del.className = 'sm';
  del.textContent = 'Kaldır';
  del.onclick = () => removeHistoryItem(it);
  acts.append(del);
  li.append(acts);
  return li;
}

function renderHistory() {
  const ul = $('history');
  ul.innerHTML = '';
  $('clearHistory').classList.toggle('hidden', !histItems.length);
  const items = filteredHistory();
  if (!items.length) {
    const d = document.createElement('li');
    d.className = 'empty';
    d.textContent = histItems.length ? 'Sonuç bulunamadı' : 'Henüz izlenen yok';
    ul.append(d);
    return;
  }

  // Aynı dizi + aynı kaynak (site) bölümlerini grupla
  const groups = new Map();
  for (const it of items) {
    const key = it.series ? it.series.key : '__single:' + it.url;
    if (!groups.has(key)) groups.set(key, { key, series: it.series || null, items: [] });
    groups.get(key).items.push(it);
  }
  for (const g of groups.values()) {
    if (!g.series) {
      for (const it of g.items) ul.append(buildHistoryCard(it, 'li'));
      continue;
    }
    g.items.sort((a, b) =>
      ((a.series && a.series.season) || 0) - ((b.series && b.series.season) || 0) ||
      ((a.series && a.series.episode) || 0) - ((b.series && b.series.episode) || 0) ||
      (b.ts || 0) - (a.ts || 0));

    const wrap = document.createElement('li'); wrap.className = 'h-group';
    const head = document.createElement('div'); head.className = 'h-group-head';
    const collapsed = collapsedGroups.has(g.key);
    const toggle = document.createElement('button');
    toggle.type = 'button'; toggle.className = 'h-group-toggle';
    const arrow = document.createElement('span'); arrow.className = 'h-group-arrow';
    arrow.textContent = collapsed ? '▸' : '▾';
    const main = document.createElement('span'); main.className = 'h-group-main';
    const title = document.createElement('span'); title.className = 'h-group-title';
    title.textContent = g.series.title;
    const sub = document.createElement('span'); sub.className = 'h-group-sub';
    const favCount = g.items.filter((x) => x.favorite).length;
    const watchedCount = g.items.filter((x) => x.watched).length;
    sub.textContent = [g.series.source, g.items.length + ' bölüm',
                       watchedCount ? watchedCount + ' izlendi' : '',
                       favCount ? '★ ' + favCount : ''].filter(Boolean).join(' · ');
    const note = discoverNotes.get(g.key);
    if (note) {
      sub.append(' · ');
      const ns = document.createElement('span');
      ns.className = 'h-group-note' + (note.startsWith('⚠') ? ' bad' : '');
      ns.textContent = note;
      sub.append(ns);
    }
    main.append(title, sub);
    toggle.append(arrow, main);
    toggle.onclick = () => {
      if (collapsedGroups.has(g.key)) collapsedGroups.delete(g.key);
      else collapsedGroups.add(g.key);
      renderHistory();
    };
    head.append(toggle);
    if (g.series.can_discover) {
      const busy = discoveringGroups.has(g.key);
      const dbtn = document.createElement('button');
      dbtn.type = 'button'; dbtn.className = 'mini h-discover';
      dbtn.disabled = busy;
      dbtn.textContent = busy ? '⏳ Keşfediliyor…' : '🔎 Keşfet';
      dbtn.title = 'Bu dizinin bölümlerini izinli kaynakta ara';
      dbtn.onclick = (ev) => { ev.stopPropagation(); discoverSeries(g); };
      head.append(dbtn);
    }
    const body = document.createElement('div');
    body.className = 'h-group-body' + (collapsed ? ' hidden' : '');
    for (const ep of g.items) body.append(buildHistoryCard(ep, 'div'));
    wrap.append(head, body);
    ul.append(wrap);
  }
}

async function discoverSeries(g) {
  if (discoveringGroups.has(g.key)) return;
  const base = g.items.find((x) => x && x.url);
  if (!base) return;
  discoveringGroups.add(g.key);
  discoverNotes.delete(g.key);
  renderHistory();
  try {
    const r = await fetch('/api/series/discover', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: base.url, title: g.series.title }),
    });
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || 'Keşif başarısız');
    collapsedGroups.delete(g.key);
    if (j.added > 0) {
      discoverNotes.set(g.key, j.added + ' yeni bölüm eklendi');
      setMsg((g.series.title || 'Dizi') + ': ' + j.added + ' yeni bölüm eklendi', '');
    } else {
      discoverNotes.set(g.key, 'Yeni bölüm bulunamadı (' + j.total + ' bölüm)');
      setMsg((g.series.title || 'Dizi') + ': yeni bölüm bulunamadı', '');
    }
  } catch (e) {
    const msg = e && e.message ? e.message : String(e);
    discoverNotes.set(g.key, '⚠ ' + msg);
    setMsg(msg, 'err');
  } finally {
    discoveringGroups.delete(g.key);
    await loadHistory();
  }
}

async function toggleFavorite(it) {
  try {
    await fetch('/api/history/favorite', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: it.url, favorite: !it.favorite }),
    });
    await loadHistory();
  } catch (e) { setMsg('Favori güncellenemedi', 'err'); }
}

async function removeHistoryItem(it) {
  if (!confirm('"' + (it.title || it.url) + '" listeden kaldırılsın mı?')) return;
  try {
    await fetch('/api/history/item?url=' + encodeURIComponent(it.url), { method: 'DELETE' });
    await loadHistory();
  } catch (e) { setMsg('Kayıt kaldırılamadı', 'err'); }
}

async function clearHistory() {
  if (!confirm('Tüm izleme geçmişi, keşfedilen bölümler ve kayıtlı konumlar silinsin mi?')) return;
  try {
    await fetch('/api/history', { method: 'DELETE' });
    await loadHistory();
  } catch (e) { setMsg('Geçmiş temizlenemedi', 'err'); }
}

// ------------------------------------------------------------ olaylar
$('castForm').addEventListener('submit', (e) => {
  e.preventDefault();
  const url = normalizeInput($('url').value);
  if (!/^https?:\/\//i.test(url)) { setMsg('Geçerli bir http(s) linki yapıştır', 'err'); return; }
  $('url').value = url;
  cast(url, $('referer').value.trim());
});
document.querySelectorAll('[data-rel]').forEach((b) => {
  b.onclick = () => send('seekrel', +b.dataset.rel);
});
$('toggle').onclick = () => send((state && state.tv && state.tv.paused === false) ? 'pause' : 'play');
$('stop').onclick = () => send('stop');
$('mute').onclick = () => send('mute');
$('nextBtn').onclick = () => send('next');
$('cancelNext').onclick = () => send('cancel_next');
$('restart').onclick = () => { if (state && state.now) castEntry({ url: state.now.page_url, media: state.now.media,
  kind: state.now.kind, title: state.now.title, referer: state.now.referer, user_agent: state.now.user_agent }, 0); };

// Eklentiyle gönderilmiş kayıtlar doğrudan medya linkiyle tekrar oynatılır (link süresi dolmuş olabilir)
function castEntry(it, start) {
  if (it.media) cast(it.media, it.referer, start, { page: it.url, title: it.title, kind: it.kind, user_agent: it.user_agent });
  else cast(it.url, it.referer, start);
}
$('seek').addEventListener('input', () => { dragging = true; $('tCur').textContent = fmt($('seek').value); });
$('seek').addEventListener('change', () => { send('seek', +$('seek').value); setTimeout(() => { dragging = false; }, 800); });
$('vol').addEventListener('change', () => send('volume', $('vol').value / 100));

$('histSearch').addEventListener('input', (e) => { histQuery = e.target.value.trim(); renderHistory(); });
document.querySelectorAll('#histTabs .tab').forEach((tab) => {
  tab.onclick = () => {
    histFilter = tab.dataset.filter;
    document.querySelectorAll('#histTabs .tab').forEach((b) => b.classList.toggle('active', b === tab));
    renderHistory();
  };
});
$('clearHistory').onclick = clearHistory;

// Bookmarklet: bulunduğu sayfanın linkini bu kumandaya ?cast= ile yollar
const bm = "javascript:(function(){window.open('" + location.origin +
           "/?cast='+encodeURIComponent(location.href),'tvcast')})()";
$('bookmarklet').href = bm;
$('bmCode').textContent = bm;

// ?cast=<link> ile açıldıysa otomatik gönder
const params = new URLSearchParams(location.search);
const incoming = params.get('cast') || params.get('url') || params.get('text');
if (incoming) {
  const link = normalizeInput(incoming);
  history.replaceState(null, '', '/');
  if (/^https?:\/\//i.test(link)) { $('url').value = link; cast(link, params.get('referer')); }
}

connect();
loadHistory();
fetch('/api/health').then((r) => r.json()).then((h) => { $('version').textContent = h.version; }).catch(() => {});
