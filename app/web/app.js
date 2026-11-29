/* Kamera-Rekorder – Oberfläche. Reines JavaScript, keine Abhängigkeiten.
   Alle Texte vom Dienst (Namen, Adressen, Meldungen) werden nur als Text eingefügt, nie als HTML. */
(function () {
  'use strict';

  var POLL_MS = 3000;
  var STATUS_TIMEOUT_MS = 4000;
  var WRITE_TIMEOUT_MS = 15000;
  var EVENTS_SHORT = 10;

  var $ = function (id) { return document.getElementById(id); };
  var NS = 'http://www.w3.org/2000/svg';

  // ------------------------------------------------------------------ Zustand
  var S = {
    status: null,        // letzter erfolgreicher Status
    receivedAt: 0,       // Date.now() beim Empfang
    skew: 0,             // Server-Zeit minus lokale Zeit
    stale: false,
    failure: null,       // ApiError des letzten fehlgeschlagenen Abrufs
    seq: 0,              // laufende Nummer der Anfragen
    applied: 0,          // höchste Nummer, die angezeigt wurde
    events: [],
    eventsSig: '',
    eventsAll: false,
    retDirty: false,
    polling: false,
    timer: null
  };
  var cards = new Map();   // Kamera-ID -> Kartenobjekt

  // ------------------------------------------------------------------ DOM-Hilfen
  function h(tag, props) {
    var el = document.createElement(tag);
    if (props) {
      Object.keys(props).forEach(function (k) {
        var v = props[k];
        if (v === null || v === undefined || v === false) return;
        if (k === 'class') el.className = v;
        else if (k === 'text') el.textContent = v;
        else if (k.indexOf('on') === 0) el.addEventListener(k.slice(2), v);
        else el.setAttribute(k, v === true ? '' : v);
      });
    }
    for (var i = 2; i < arguments.length; i++) {
      var kid = arguments[i];
      if (kid === null || kid === undefined || kid === false) continue;
      el.append(kid);   // Text wird als Text eingefügt
    }
    return el;
  }

  function setText(el, text) { if (el.textContent !== text) el.textContent = text; }
  function setAttr(el, name, val) { if (el.getAttribute(name) !== val) el.setAttribute(name, val); }

  var ICONS = {
    ok: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M8 12.5l2.7 2.7 5.3-5.7' }]],
    warn: [['path', { d: 'M12 3.8L21.4 20H2.6z' }], ['path', { d: 'M12 10v4.2' }], ['path', { d: 'M12 17.2v.1' }]],
    error: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M9 9l6 6M15 9l-6 6' }]],
    off: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M8 12h8' }]],
    unknown: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M9.6 9.6a2.5 2.5 0 1 1 3.6 2.2c-.8.4-1.2 1-1.2 1.8' }], ['path', { d: 'M12 17v.1' }]],
    info: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M12 11v5' }], ['path', { d: 'M12 8v.1' }]],
    fill: [['path', { d: 'M12 3.8L21.4 20H2.6z' }], ['path', { d: 'M12 10v4.2' }], ['path', { d: 'M12 17.2v.1' }]]
  };

  function icon(name) {
    var svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('class', 'ic');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    (ICONS[name] || ICONS.unknown).forEach(function (part) {
      var node = document.createElementNS(NS, part[0]);
      Object.keys(part[1]).forEach(function (k) { node.setAttribute(k, part[1][k]); });
      svg.appendChild(node);
    });
    return svg;
  }

  function levelOf(l) { return (l === 'ok' || l === 'warn' || l === 'error' || l === 'off') ? l : 'unknown'; }

  function setIcon(holder, name) {
    if (holder.dataset.icon === name) return;
    holder.dataset.icon = name;
    holder.replaceChildren(icon(name));
  }

  // ------------------------------------------------------------------ Formatierung
  var nf1 = new Intl.NumberFormat('de-DE', { maximumFractionDigits: 1 });
  var nf0 = new Intl.NumberFormat('de-DE', { maximumFractionDigits: 0 });

  function isNum(v) { return typeof v === 'number' && isFinite(v); }

  function fmtBytes(b) {
    if (!isNum(b)) return '–';
    if (b >= 1e12) return nf1.format(b / 1e12) + ' TB';
    if (b >= 1e9) return nf1.format(b / 1e9) + ' GB';
    return nf0.format(b / 1e6) + ' MB';
  }

  function nowMs() { return Date.now() + S.skew; }

  function pad2(n) { return (n < 10 ? '0' : '') + n; }
  function clock(d) { return pad2(d.getHours()) + ':' + pad2(d.getMinutes()); }
  function dayKey(d) { return d.getFullYear() * 10000 + d.getMonth() * 100 + d.getDate(); }

  function fmtWhen(iso) {
    var t = iso ? Date.parse(iso) : NaN;
    if (isNaN(t)) return '–';
    var d = new Date(t), n = new Date(nowMs());
    var y = new Date(n.getFullYear(), n.getMonth(), n.getDate() - 1);
    if (dayKey(d) === dayKey(n)) return 'heute ' + clock(d);
    if (dayKey(d) === dayKey(y)) return 'gestern ' + clock(d);
    var date = pad2(d.getDate()) + '.' + pad2(d.getMonth() + 1) + '.';
    if (d.getFullYear() !== n.getFullYear()) date += d.getFullYear();
    return date + ' ' + clock(d);
  }

  function fmtDuration(ms) {
    var min = Math.floor(ms / 60000);
    if (min < 1) return 'weniger als 1 Min.';
    var days = Math.floor(min / 1440), hrs = Math.floor((min % 1440) / 60), m = min % 60;
    if (days > 0) return days + (days === 1 ? ' Tag ' : ' Tage ') + hrs + ' Std.';
    if (hrs > 0) return hrs + ' Std. ' + m + ' Min.';
    return m + ' Min.';
  }

  function fmtSince(iso) {
    var t = iso ? Date.parse(iso) : NaN;
    if (isNaN(t)) return '–';
    return 'seit ' + fmtDuration(Math.max(0, nowMs() - t));
  }

  function fmtAgo(iso) {
    var t = iso ? Date.parse(iso) : NaN;
    if (isNaN(t)) return '–';
    var s = Math.max(0, Math.round((nowMs() - t) / 1000));
    if (s < 60) return 'vor ' + s + ' Sek.';
    if (s < 3600) return 'vor ' + Math.floor(s / 60) + ' Min.';
    return fmtWhen(iso);
  }

  function fmtClockSec(ms) {
    var d = new Date(ms);
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
  }

  function fmtDays(x) {
    if (!isNum(x)) return 'noch nicht bekannt (die Datenrate wird noch ermittelt)';
    if (x < 1) return 'weniger als 1 Tag';
    var n = x >= 10 ? Math.round(x) : Math.round(x * 10) / 10;
    return 'ca. ' + nf1.format(n) + (n === 1 ? ' Tag' : ' Tage');
  }

  function fmtRate(kbps) {
    if (!isNum(kbps) || kbps <= 0) return '–';
    var mbit = kbps >= 1000 ? nf1.format(kbps / 1000) + ' Mbit/s' : nf0.format(kbps) + ' kbit/s';
    return mbit + ' (ca. ' + fmtBytes(kbps * 125 * 86400) + ' pro Tag)';
  }

  function fmtVideo(v) {
    if (!v || !isNum(v.width) || !isNum(v.height)) return '–';
    var s = v.width + ' × ' + v.height;
    if (isNum(v.fps)) s += ', ' + nf1.format(v.fps) + ' Bilder pro Sek.';
    return s;
  }

  // ------------------------------------------------------------------ Anfragen
  function ApiError(message, opts) {
    this.name = 'ApiError';
    this.message = message;
    this.status = (opts && opts.status) || 0;
    this.field = (opts && opts.field) || null;
    this.network = !!(opts && opts.network);
  }
  ApiError.prototype = Object.create(Error.prototype);

  var NO_ANSWER = 'Der Aufnahmedienst antwortet nicht. Bitte später noch einmal versuchen.';

  function api(method, path, body, timeoutMs) {
    var ctl = new AbortController();
    var timer = setTimeout(function () { ctl.abort(); }, timeoutMs || WRITE_TIMEOUT_MS);
    var opts = { method: method, headers: { 'Accept': 'application/json' }, signal: ctl.signal, cache: 'no-store' };
    if (method !== 'GET') {
      opts.headers['Content-Type'] = 'application/json';
      opts.headers['X-Kamera-Rekorder'] = '1';
      opts.body = JSON.stringify(body === undefined ? {} : body);
    }
    return fetch(path, opts).then(function (res) {
      return res.text().then(function (txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : null; } catch (e) { data = null; }
        if (!res.ok) {
          var msg = data && typeof data.error === 'string' && data.error ? data.error :
            'Der Aufnahmedienst meldet einen Fehler (Nummer ' + res.status + ').';
          throw new ApiError(msg, { status: res.status, field: data && data.field });
        }
        if (data === null || typeof data !== 'object') {
          throw new ApiError('Der Aufnahmedienst hat eine unverständliche Antwort geschickt.', { status: res.status });
        }
        return data;
      });
    }, function () {
      throw new ApiError(NO_ANSWER, { network: true });
    }).then(function (v) { clearTimeout(timer); return v; }, function (e) {
      clearTimeout(timer);
      if (e instanceof ApiError) throw e;
      throw new ApiError(NO_ANSWER, { network: true });
    });
  }

  // Schreibende Anfrage; die Antwort enthält den vollständigen Status.
  function write(method, path, body) {
    var seq = ++S.seq;
    return api(method, path, body, WRITE_TIMEOUT_MS).then(function (res) {
      if (res && res.overall && res.cameras) applyStatus(res, seq);
      return res;
    });
  }

  // ------------------------------------------------------------------ Abfrage-Schleife
  function applyStatus(st, seq) {
    if (seq <= S.applied) return;     // ältere Antwort überholt: verwerfen
    S.applied = seq;
    S.status = st;
    S.receivedAt = Date.now();
    var srv = Date.parse(st.now);
    S.skew = isNaN(srv) ? 0 : srv - S.receivedAt;
    S.stale = false;
    S.failure = null;
    render();
  }

  function markFailed(err) {
    S.failure = err;
    S.stale = true;
    renderHero();
    document.body.dataset.stale = 'true';
  }

  function poll() {
    if (S.polling) return;
    S.polling = true;
    clearTimeout(S.timer);
    var seq = ++S.seq;
    api('GET', '/api/status', undefined, STATUS_TIMEOUT_MS).then(function (st) {
      applyStatus(st, seq);
      return api('GET', '/api/events?limit=100', undefined, STATUS_TIMEOUT_MS).then(function (ev) {
        renderEvents(ev && Array.isArray(ev.events) ? ev.events : []);
      }, function () { /* Protokoll bleibt, wie es war */ });
    }, function (err) {
      markFailed(err);
    }).then(function () {
      S.polling = false;
      S.timer = setTimeout(poll, POLL_MS);
    });
  }

  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && !S.polling) poll();
  });

  // ------------------------------------------------------------------ Darstellung: Kopf
  var LEVEL_WORD = { ok: 'Alles in Ordnung', warn: 'Achtung', error: 'Problem', unknown: 'Keine Verbindung' };
  var TAB_WORD = { ok: 'In Ordnung', warn: 'Achtung', error: 'Problem', unknown: 'Keine Verbindung' };

  function countText(cams) {
    if (!cams.length) return 'Keine Kamera eingerichtet.';
    var on = cams.filter(function (c) { return c.enabled; });
    if (!on.length) return 'Keine Kamera eingeschaltet.';
    var rec = on.filter(function (c) { return c.state === 'recording'; }).length;
    return rec + ' von ' + on.length + (on.length === 1 ? ' eingeschalteten Kamera nimmt auf.' : ' eingeschalteten Kameras nehmen auf.');
  }

  function renderHero() {
    var hero = $('hero');
    var level, text, sub;
    if (S.stale) {
      level = 'unknown';
      text = S.failure && S.failure.network ? 'Der Aufnahmedienst antwortet nicht'
        : 'Der Aufnahmedienst meldet einen Fehler';
      sub = (S.failure && !S.failure.network ? S.failure.message + ' ' : '') +
        'Ob die Kameras gerade aufnehmen, lässt sich nicht sagen. ' +
        (S.status ? 'Die angezeigten Werte sind veraltet (Stand: ' + fmtWhen(new Date(S.receivedAt + S.skew).toISOString()) + ' Uhr). ' : '') +
        'Es wird automatisch weiter versucht.';
    } else if (S.status) {
      var st = S.status;
      level = levelOf(st.overall && st.overall.level);
      if (level === 'unknown') level = 'warn';
      text = (st.overall && st.overall.text) || '';
      sub = countText(st.cameras || []) + ' Stand: ' + fmtClockSec(S.receivedAt + S.skew) + ' Uhr.';
    } else {
      level = 'unknown';
      text = 'Zustand wird geladen …';
      sub = '';
    }
    hero.dataset.level = level;
    setIcon($('hero-icon'), level);
    setText($('hero-label'), S.status || S.stale ? LEVEL_WORD[level] : 'Zustand');
    setText($('hero-text'), text);
    setText($('hero-sub'), sub);
    document.body.dataset.stale = S.stale ? 'true' : 'false';
    var title = (S.status || S.stale ? TAB_WORD[level] + ' – ' : '') + 'Kamera-Rekorder';
    if (document.title !== title) document.title = title;
  }

  // ------------------------------------------------------------------ Darstellung: Kameras
  function fact(label, id) {
    var dd = h('dd', { text: '–' });
    return { row: h('div', null, h('dt', { text: label }), dd), dd: dd, id: id };
  }

  function buildCard() {
    var c = {};
    c.root = h('article', { class: 'card' });
    c.icon = h('span', { class: 'badge-icon', 'aria-hidden': 'true' });
    c.name = h('h3', { class: 'cam-name' });
    c.url = h('p', { class: 'cam-url' });
    c.badgeIcon = h('span', { 'aria-hidden': 'true', style: 'display:flex' });
    c.badgeText = h('span');
    c.badge = h('p', { class: 'badge' }, c.badgeIcon, c.badgeText);
    c.detail = h('p', { class: 'cam-detail' });
    c.facts = {
      since: fact('Zustand'), last: fact('Letzte Daten'), rate: fact('Datenrate'),
      video: fact('Bild'), size: fact('Belegt'), gaps: fact('Unterbrechungen')
    };
    var dl = h('dl', { class: 'facts' });
    Object.keys(c.facts).forEach(function (k) { dl.append(c.facts[k].row); });
    c.bEdit = h('button', { type: 'button', class: 'btn', text: 'Bearbeiten', onclick: function () { openCamDialog(c.cam, c.bEdit); } });
    c.bRestart = h('button', { type: 'button', class: 'btn', text: 'Neu verbinden', onclick: function () { doRestart(c); } });
    c.bFolder = h('button', { type: 'button', class: 'btn', text: 'Aufnahmen zeigen', onclick: function () { doOpenFolder(c.cam.id, c.cam.name); } });
    c.bRemove = h('button', { type: 'button', class: 'btn btn-quiet', text: 'Entfernen', onclick: function () { openDelDialog(c.cam, c.bRemove); } });
    var actions = h('div', { class: 'card-actions' }, c.bEdit, c.bRestart, c.bFolder, c.bRemove);
    c.root.append(h('div', { class: 'card-head' }, h('div', { class: 'card-title' }, c.name, c.url)), c.badge, c.detail, dl, actions);
    return c;
  }

  function updateCard(c, cam) {
    c.cam = cam;
    var level = levelOf(cam.level);
    c.root.dataset.level = level;
    setIcon(c.badgeIcon, level);
    setText(c.name, cam.name || '');
    setText(c.url, cam.url || '');
    setText(c.badgeText, cam.state_text || '');
    setText(c.detail, cam.detail || '');
    var f = c.facts;
    setText(f.since.dd, fmtSince(cam.since));
    setText(f.last.dd, fmtAgo(cam.last_data_at));
    setText(f.rate.dd, fmtRate(cam.bitrate_kbps));
    setText(f.video.dd, fmtVideo(cam.video));
    setText(f.size.dd, fmtBytes(cam.recordings_bytes));
    setText(f.gaps.dd, isNum(cam.interruptions_24h) ? cam.interruptions_24h + ' in 24 Std.' : '–');
    setAttr(c.bEdit, 'aria-label', 'Bearbeiten: ' + cam.name);
    setAttr(c.bRestart, 'aria-label', 'Neu verbinden: ' + cam.name);
    setAttr(c.bFolder, 'aria-label', 'Aufnahmen zeigen: ' + cam.name);
    setAttr(c.bRemove, 'aria-label', 'Entfernen: ' + cam.name);
    c.bRestart.disabled = !cam.enabled;
    c.root.setAttribute('aria-labelledby', 'cn-' + cam.id);
    c.name.id = 'cn-' + cam.id;
  }

  function renderCameras(cams) {
    var list = $('cam-list');
    var seen = new Set();
    var cursor = list.firstElementChild;
    cams.forEach(function (cam) {
      var c = cards.get(cam.id);
      if (!c) { c = buildCard(); cards.set(cam.id, c); }
      updateCard(c, cam);
      seen.add(cam.id);
      if (c.root === cursor) cursor = cursor.nextElementSibling;
      else list.insertBefore(c.root, cursor);
    });
    cards.forEach(function (c, id) {
      if (!seen.has(id)) { c.root.remove(); cards.delete(id); }
    });
    $('cam-empty').hidden = cams.length > 0;
  }

  function doRestart(c) {
    if (c.busy) return;
    c.busy = true;
    var name = c.cam.name;
    write('POST', '/api/cameras/' + encodeURIComponent(c.cam.id) + '/restart', {}).then(function () {
      toast('ok', 'Die Kamera „' + name + '“ verbindet sich neu.');
    }, function (e) { toast('error', e.message); }).then(function () { c.busy = false; });
  }

  var folderBusy = false;
  function doOpenFolder(camId, name) {
    if (folderBusy) return;
    folderBusy = true;
    write('POST', '/api/open-folder', camId ? { camera_id: camId } : {}).then(function () {
      toast('ok', camId ? 'Die Aufnahmen von „' + name + '“ werden im Finder gezeigt.' : 'Die Aufnahmen werden im Finder gezeigt.');
    }, function (e) { toast('error', e.message); }).then(function () { folderBusy = false; });
  }

  // ------------------------------------------------------------------ Darstellung: Speicher
  function renderStorage(st) {
    var s = st.storage || {};
    var prob = $('st-problem');
    var probText = s.problem || (s.available === false ? 'Der Speicherort ist nicht verfügbar.' : '');
    prob.hidden = !probText;
    setIcon(prob.querySelector('.alert-icon'), 'error');
    setText($('st-problem-text'), probText || '');

    setText($('st-path'), s.path || '–');
    var kind = '–';
    if (s.path) kind = s.is_external ? 'Externe Platte' + (s.volume_name ? ' „' + s.volume_name + '“' : '')
      : 'Dieser Mac' + (s.volume_name ? ' (' + s.volume_name + ')' : '');
    setText($('st-kind'), kind);
    setText($('st-rec'), fmtBytes(s.recordings_bytes) + (isNum(s.recordings_files) ? ' in ' + nf0.format(s.recordings_files) + ' Dateien' : ''));
    setText($('st-oldest'), fmtWhen(s.oldest_recording));
    setText($('st-newest'), fmtWhen(s.newest_recording));
    setText($('st-days'), fmtDays(s.days_capacity_estimate));
    var lc = st.last_cleanup;
    setText($('st-cleanup'), lc && lc.text ? lc.text + (lc.at ? ' (' + fmtWhen(lc.at) + ')' : '') : '–');

    var total = s.disk_total_bytes, free = s.disk_free_bytes, rec = s.recordings_bytes;
    var bar = $('st-bar');
    if (isNum(total) && total > 0 && isNum(free)) {
      var r = isNum(rec) ? Math.min(rec, total) : 0;
      var other = Math.max(0, total - free - r);
      $('st-bar-rec').style.width = (r / total * 100).toFixed(2) + '%';
      $('st-bar-other').style.width = (other / total * 100).toFixed(2) + '%';
      setText($('lg-rec'), fmtBytes(r));
      setText($('lg-other'), fmtBytes(other));
      setText($('lg-free'), fmtBytes(free) + ' von ' + fmtBytes(total));
      setAttr(bar, 'aria-label', 'Belegung des Datenträgers: Aufnahmen ' + fmtBytes(r) + ', anderes ' + fmtBytes(other) + ', frei ' + fmtBytes(free));
    } else {
      $('st-bar-rec').style.width = '0';
      $('st-bar-other').style.width = '0';
      setText($('lg-rec'), isNum(rec) ? fmtBytes(rec) : '–');
      setText($('lg-other'), '–');
      setText($('lg-free'), '–');
      setAttr(bar, 'aria-label', 'Belegung des Datenträgers: unbekannt');
    }
  }

  // ------------------------------------------------------------------ Darstellung: Aufbewahrung
  var R = {
    age: $('ret-age-on'), days: $('ret-age-days'), free: $('ret-free'),
    totalOn: $('ret-total-on'), total: $('ret-total-gb')
  };
  var RET_ERR = { max_age_days: 'ret-age-days-err', min_free_gb: 'ret-free-err', max_total_gb: 'ret-total-gb-err' };
  var RET_FIELD = { max_age_enabled: R.age, max_age_days: R.days, min_free_gb: R.free, max_total_enabled: R.totalOn, max_total_gb: R.total };

  function syncRetention(ret) {
    if (!ret || S.retDirty) return;
    if (R.age.checked !== !!ret.max_age_enabled) R.age.checked = !!ret.max_age_enabled;
    if (R.totalOn.checked !== !!ret.max_total_enabled) R.totalOn.checked = !!ret.max_total_enabled;
    [[R.days, ret.max_age_days], [R.free, ret.min_free_gb], [R.total, ret.max_total_gb]].forEach(function (p) {
      var v = isNum(p[1]) ? String(p[1]) : '';
      if (p[0].value !== v) p[0].value = v;
    });
  }

  function retDraftChanged() {
    var ret = S.status && S.status.retention;
    if (!ret) return false;
    return R.age.checked !== !!ret.max_age_enabled || R.totalOn.checked !== !!ret.max_total_enabled ||
      R.days.value.trim() !== String(ret.max_age_days) || R.free.value.trim() !== String(ret.min_free_gb) ||
      R.total.value.trim() !== String(ret.max_total_gb);
  }

  function updateRetentionUi() {
    R.days.disabled = !R.age.checked;
    R.total.disabled = !R.totalOn.checked;
    var mode = $('ret-mode');
    var fill = !R.age.checked;
    mode.dataset.mode = fill ? 'fill' : 'age';
    setIcon(mode.querySelector('.mode-icon'), fill ? 'warn' : 'ok');
    var n = R.days.value.trim() || '…';
    setText(mode.querySelector('.mode-text'), fill
      ? 'Ohne Altersgrenze: Es wird gespeichert, bis der Platz knapp wird. Dann werden die ältesten Aufnahmen überschrieben, also gelöscht. Wie weit die Aufnahmen zurückreichen, hängt dann nur vom freien Platz ab.'
      : 'Mit Altersgrenze: Aufnahmen, die älter als ' + n + (n === '1' ? ' Tag' : ' Tage') + ' sind, werden gelöscht.');
    var dirty = S.retDirty;
    $('ret-dirty').hidden = !dirty;
    $('ret-reset').disabled = !dirty;
  }

  function markRetDirty() {
    S.retDirty = retDraftChanged();
    updateRetentionUi();
  }

  function renderRetention(st) {
    syncRetention(st.retention);
    updateRetentionUi();
    setText($('ret-text'), st.retention_text || '–');
  }

  function clearRetErrors() {
    Object.keys(RET_ERR).forEach(function (k) { fieldError(RET_FIELD[k], $(RET_ERR[k]), ''); });
    var box = $('ret-error'); box.hidden = true; box.textContent = '';
  }

  function fieldError(input, errEl, msg) {
    errEl.hidden = !msg;
    errEl.textContent = msg || '';
    if (msg) input.setAttribute('aria-invalid', 'true'); else input.removeAttribute('aria-invalid');
  }

  function parseNum(text) {
    var t = String(text).trim().replace(',', '.');
    if (t === '' || !/^[0-9]+(\.[0-9]+)?$/.test(t)) return NaN;
    return parseFloat(t);
  }

  function saveRetention(ev) {
    ev.preventDefault();
    if (S.retBusy) return;
    clearRetErrors();
    var cur = (S.status && S.status.retention) || {};
    var bad = null;
    function check(input, errId, min, max, integer, label, active) {
      var v = parseNum(input.value);
      var ok = !isNaN(v) && v >= min && v <= max && (!integer || Math.floor(v) === v);
      if (ok) return v;
      if (!active) return null;                       // ausgeschaltet: gespeicherten Wert behalten
      fieldError(input, $(errId), integer ? 'Bitte eine ganze Zahl von ' + min + ' bis ' + max + ' eingeben.' : 'Bitte eine Zahl von ' + min + ' bis ' + max + ' eingeben.');
      if (!bad) bad = input;
      return null;
    }
    var days = check(R.days, 'ret-age-days-err', 1, 3650, true, 'Tage', R.age.checked);
    var free = check(R.free, 'ret-free-err', 1, 10000, false, 'GB', true);
    var total = check(R.total, 'ret-total-gb-err', 1, 100000, false, 'GB', R.totalOn.checked);
    if (bad) { bad.focus(); return; }
    var body = {
      max_age_enabled: R.age.checked, max_age_days: days === null ? cur.max_age_days : days,
      min_free_gb: free,
      max_total_enabled: R.totalOn.checked, max_total_gb: total === null ? cur.max_total_gb : total
    };
    S.retBusy = true;
    write('PUT', '/api/retention', body).then(function () {
      S.retDirty = false;
      renderRetention(S.status);
      toast('ok', 'Die Aufbewahrung wurde gespeichert und es wurde aufgeräumt.');
    }, function (e) {
      var input = e.field && RET_FIELD[e.field];
      if (input && RET_ERR[e.field]) {
        fieldError(input, $(RET_ERR[e.field]), e.message);
        input.focus();
      } else {
        var box = $('ret-error'); box.textContent = e.message; box.hidden = false; box.focus();
      }
    }).then(function () { S.retBusy = false; });
  }

  // ------------------------------------------------------------------ Darstellung: Protokoll
  function camName(id) {
    if (!id) return 'Allgemein';
    var c = cards.get(id);
    return c && c.cam ? c.cam.name : 'Entfernte Kamera';
  }

  function renderEvents(events) {
    var sig = JSON.stringify(events) + '|' + S.eventsAll + '|' + cards.size;
    S.events = events;
    if (sig === S.eventsSig) return;
    S.eventsSig = sig;
    var list = $('ev-list');
    var shown = S.eventsAll ? events : events.slice(0, EVENTS_SHORT);
    var frag = document.createDocumentFragment();
    shown.forEach(function (e) {
      var level = e.level === 'error' ? 'error' : e.level === 'warn' ? 'warn' : 'info';
      var word = level === 'error' ? 'Fehler' : level === 'warn' ? 'Warnung' : 'Hinweis';
      var ic = h('span', { class: 'ev-icon' }, icon(level === 'info' ? 'info' : level), h('span', { class: 'sr-only', text: word + ': ' }));
      frag.append(h('li', { 'data-level': level }, ic,
        h('span', { class: 'ev-time', text: fmtWhen(e.at) }),
        h('span', { class: 'ev-cam', text: camName(e.camera_id) }),
        h('span', { class: 'ev-text', text: e.text || '' })));
    });
    list.replaceChildren(frag);
    $('ev-empty').hidden = events.length > 0;
    var more = $('ev-more');
    if (events.length > EVENTS_SHORT) {
      more.hidden = false;
      more.textContent = S.eventsAll ? 'Weniger anzeigen' : 'Ältere Einträge anzeigen (' + (events.length - EVENTS_SHORT) + ')';
    } else {
      more.hidden = true;
    }
  }

  // ------------------------------------------------------------------ Gesamtdarstellung
  function render() {
    var st = S.status;
    renderHero();
    renderCameras(st.cameras || []);
    renderStorage(st);
    renderRetention(st);
    $('btn-folder').disabled = false;
  }

  // ------------------------------------------------------------------ Hinweise
  function toast(kind, text) {
    var box = $('toasts');
    var level = kind === 'error' ? 'error' : 'ok';
    var t = h('div', { class: 'toast', 'data-level': level });
    t.append(icon(level), h('p', null, kind === 'error' ? h('span', { class: 'sr-only', text: 'Fehler: ' }) : null, text));
    var close = h('button', { type: 'button', 'aria-label': 'Hinweis schließen', text: '×', onclick: function () { t.remove(); } });
    t.append(close);
    box.append(t);
    while (box.children.length > 3) box.firstElementChild.remove();
    setTimeout(function () { t.remove(); }, kind === 'error' ? 12000 : 5000);
  }

  // ------------------------------------------------------------------ Dialog-Grundlagen
  var FOCUSABLE = 'button:not([disabled]), input:not([disabled]):not([type="hidden"]), [href], select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  function setupDialog(dlg, form) {
    dlg.addEventListener('keydown', function (e) {
      if (e.key !== 'Tab') return;
      var items = Array.prototype.filter.call(dlg.querySelectorAll(FOCUSABLE), function (el) { return el.offsetParent !== null; });
      if (!items.length) return;
      var first = items[0], last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });
    dlg.addEventListener('cancel', function (e) { if (dlg.dataset.busy === '1') e.preventDefault(); });
    dlg.addEventListener('close', function () {
      var opener = dlg._opener;
      if (opener && document.contains(opener) && !opener.disabled) opener.focus();
      else $('btn-add').focus();
    });
  }

  function showFormError(box, msg) {
    box.textContent = msg;
    box.hidden = false;
    box.focus();
  }

  function setBusy(dlg, btn, busy, idleText, busyText) {
    dlg.dataset.busy = busy ? '1' : '0';
    btn.textContent = busy ? busyText : idleText;
    btn.setAttribute('aria-disabled', busy ? 'true' : 'false');
  }

  // ------------------------------------------------------------------ Kamera-Dialog
  var CD = {
    dlg: $('dlg-cam'), form: $('cam-form'), title: $('dlg-cam-title'), err: $('cam-error'),
    name: $('cam-name'), url: $('cam-url'), user: $('cam-user'), pass: $('cam-pass'),
    hint: $('cam-pass-hint'), clear: $('cam-clear'), clearWrap: $('cam-clear-wrap'), enabled: $('cam-enabled'),
    save: $('cam-save'), cam: null
  };
  var CAM_ERR = { name: 'cam-name-err', url: 'cam-url-err', username: 'cam-user-err', password: 'cam-pass-err' };
  var CAM_FIELD = { name: CD.name, url: CD.url, username: CD.user, password: CD.pass };

  function clearCamErrors() {
    Object.keys(CAM_ERR).forEach(function (k) { fieldError(CAM_FIELD[k], $(CAM_ERR[k]), ''); });
    CD.err.hidden = true; CD.err.textContent = '';
  }

  function updateClearUi() {
    var on = CD.clear.checked;
    CD.pass.disabled = on;
    if (on) CD.pass.value = '';
    if (CD.cam) {
      CD.hint.textContent = on ? 'Das gespeicherte Passwort wird beim Speichern gelöscht.'
        : CD.cam.has_password ? 'Ein Passwort ist gespeichert (aus Sicherheitsgründen wird es nicht angezeigt). Feld leer lassen, um es zu behalten.'
          : 'Es ist noch kein Passwort gespeichert.';
    }
  }

  function openCamDialog(cam, opener) {
    CD.cam = cam || null;
    CD.dlg._opener = opener || null;
    clearCamErrors();
    CD.title.textContent = cam ? 'Kamera bearbeiten' : 'Kamera hinzufügen';
    CD.name.value = cam ? cam.name : '';
    CD.url.value = cam ? cam.url : '';
    CD.user.value = cam ? cam.username || '' : '';
    CD.pass.value = '';
    CD.clear.checked = false;
    CD.clearWrap.hidden = !(cam && cam.has_password);
    CD.enabled.checked = cam ? !!cam.enabled : true;
    if (cam) updateClearUi();
    else CD.hint.textContent = 'Nur nötig, wenn die Kamera ein Passwort verlangt. Es wird sicher im Schlüsselbund dieses Macs gespeichert.';
    CD.pass.disabled = false;
    setBusy(CD.dlg, CD.save, false, 'Speichern', 'Speichert …');
    CD.dlg.showModal();
  }

  function submitCam(ev) {
    ev.preventDefault();
    if (CD.dlg.dataset.busy === '1') return;
    clearCamErrors();
    var bad = null;
    function fail(input, key, msg) { fieldError(input, $(CAM_ERR[key]), msg); if (!bad) bad = input; }
    var name = CD.name.value.trim(), url = CD.url.value.trim();
    if (!name) fail(CD.name, 'name', 'Bitte einen Namen eingeben, zum Beispiel „Haustür“.');
    else if (name.length > 60) fail(CD.name, 'name', 'Der Name darf höchstens 60 Zeichen lang sein.');
    if (!url) fail(CD.url, 'url', 'Bitte die Adresse der Kamera eingeben.');
    else if (!/^[a-z][a-z0-9+.\-]*:\/\//i.test(url)) fail(CD.url, 'url', 'Die Adresse muss mit rtsp:// beginnen, zum Beispiel rtsp://192.168.1.31:554/mpeg/media.amp');
    else if (/^[a-z][a-z0-9+.\-]*:\/\/[^\/?#]*@/i.test(url)) fail(CD.url, 'url', 'Benutzername und Passwort bitte in die eigenen Felder eintragen, nicht in die Adresse.');
    if (bad) { bad.focus(); return; }

    var body = { name: name, url: url, username: CD.user.value.trim(), enabled: CD.enabled.checked };
    if (CD.pass.value !== '') body.password = CD.pass.value;
    if (CD.cam && CD.clear.checked) body.clear_password = true;
    var editing = CD.cam;
    setBusy(CD.dlg, CD.save, true, 'Speichern', 'Speichert …');
    var req = editing ? write('PUT', '/api/cameras/' + encodeURIComponent(editing.id), body) : write('POST', '/api/cameras', body);
    req.then(function () {
      CD.dlg.dataset.busy = '0';
      CD.pass.value = '';
      CD.dlg.close();
      toast('ok', editing ? 'Die Änderungen an „' + name + '“ wurden gespeichert. Die Kamera verbindet sich neu.' : 'Die Kamera „' + name + '“ wurde hinzugefügt.');
    }, function (e) {
      setBusy(CD.dlg, CD.save, false, 'Speichern', 'Speichert …');
      var input = e.field && CAM_FIELD[e.field];
      if (input) { fieldError(input, $(CAM_ERR[e.field]), e.message); input.focus(); }
      else showFormError(CD.err, e.message);
    });
  }

  // ------------------------------------------------------------------ Entfernen
  var DD = { dlg: $('dlg-del'), form: $('del-form'), text: $('dlg-del-text'), title: $('dlg-del-title'), err: $('del-error'), ok: $('del-ok'), cam: null };

  function openDelDialog(cam, opener) {
    DD.cam = cam;
    DD.dlg._opener = opener;
    DD.err.hidden = true;
    DD.title.textContent = 'Kamera „' + cam.name + '“ entfernen?';
    DD.text.textContent = 'Die Kamera wird nicht mehr aufgenommen, und ihr gespeichertes Passwort wird gelöscht. ' +
      'Die bisherigen Aufnahmen bleiben erhalten; sie werden weiterhin nach den Regeln unter „Aufbewahrung“ gelöscht, sobald sie zu alt sind.';
    setBusy(DD.dlg, DD.ok, false, 'Entfernen', 'Entfernt …');
    DD.dlg.showModal();
  }

  function submitDel(ev) {
    ev.preventDefault();
    if (DD.dlg.dataset.busy === '1' || !DD.cam) return;
    var cam = DD.cam;
    setBusy(DD.dlg, DD.ok, true, 'Entfernen', 'Entfernt …');
    write('DELETE', '/api/cameras/' + encodeURIComponent(cam.id)).then(function () {
      DD.dlg.dataset.busy = '0';
      DD._gone = true;
      DD.dlg._opener = null;
      DD.dlg.close();
      toast('ok', 'Die Kamera „' + cam.name + '“ wurde entfernt. Die Aufnahmen bleiben erhalten.');
    }, function (e) {
      setBusy(DD.dlg, DD.ok, false, 'Entfernen', 'Entfernt …');
      showFormError(DD.err, e.message);
    });
  }

  // ------------------------------------------------------------------ Speicherort-Dialog
  var SD = {
    dlg: $('dlg-storage'), err: $('sto-error'), list: $('sto-list'), loading: $('sto-loading'),
    custom: $('sto-custom'), customRadio: $('sto-custom-radio'), customErr: $('sto-custom-err'), save: $('sto-save')
  };

  function selectedPath() {
    var r = SD.dlg.querySelector('input[name="loc"]:checked');
    if (!r) return null;
    return r.value === '__custom' ? SD.custom.value.trim() : r.value;
  }

  function loadVolumes() {
    SD.loading.hidden = false;
    SD.loading.textContent = 'Vorschläge werden geladen …';
    SD.list.replaceChildren();
    var currentPath = S.status && S.status.storage ? S.status.storage.path : '';
    api('GET', '/api/volumes', undefined, 8000).then(function (res) {
      SD.loading.hidden = true;
      var locs = Array.isArray(res.locations) ? res.locations : [];
      var matched = false;
      locs.forEach(function (l, i) {
        var radio = h('input', { type: 'radio', name: 'loc', value: l.path, id: 'loc-' + i });
        if (l.is_current || l.path === currentPath) { radio.checked = true; matched = true; }
        var meta = (isNum(l.free_bytes) && isNum(l.total_bytes)) ? fmtBytes(l.free_bytes) + ' frei von ' + fmtBytes(l.total_bytes) : '';
        var main = h('span', { class: 'loc-main' },
          h('span', { class: 'loc-title', text: l.label || l.path }),
          h('span', { class: 'loc-path', text: l.path }),
          (meta || l.is_current) ? h('span', { class: 'loc-meta' }, meta, (meta && l.is_current) ? ' · ' : '', l.is_current ? h('span', { class: 'loc-current', text: 'Aktueller Speicherort' }) : null) : null);
        SD.list.append(h('div', { class: 'loc' }, h('label', { class: 'loc-label' }, radio, main)));
      });
      if (!matched) { SD.customRadio.checked = true; SD.custom.value = currentPath || ''; }
    }, function (e) {
      SD.loading.hidden = false;
      SD.loading.textContent = 'Die Vorschläge konnten nicht geladen werden (' + e.message + ') Sie können unten trotzdem einen Ordner eintragen.';
      SD.customRadio.checked = true;
      SD.custom.value = currentPath || '';
    });
  }

  function openStorageDialog(opener) {
    SD.dlg._opener = opener;
    SD.err.hidden = true;
    fieldError(SD.custom, SD.customErr, '');
    SD.custom.value = '';
    SD.customRadio.checked = false;
    setBusy(SD.dlg, SD.save, false, 'Speicherort ändern', 'Speichert …');
    loadVolumes();
    SD.dlg.showModal();
  }

  function submitStorage(ev) {
    ev.preventDefault();
    if (SD.dlg.dataset.busy === '1') return;
    SD.err.hidden = true;
    fieldError(SD.custom, SD.customErr, '');
    var p = selectedPath();
    var isCustom = SD.customRadio.checked;
    function bad(msg) {
      if (isCustom || !p) { fieldError(SD.custom, SD.customErr, msg); SD.custom.focus(); }
      else showFormError(SD.err, msg);
    }
    if (!p) { bad('Bitte einen Speicherort auswählen oder einen Ordnerpfad eintragen.'); return; }
    if (p.charAt(0) !== '/') { bad('Bitte einen vollständigen Pfad angeben, der mit / beginnt.'); return; }
    var cur = S.status && S.status.storage && S.status.storage.path;
    if (cur && p.replace(/\/+$/, '') === cur.replace(/\/+$/, '') && S.status.storage.available !== false) { bad('Das ist bereits der aktuelle Speicherort.'); return; }
    setBusy(SD.dlg, SD.save, true, 'Speicherort ändern', 'Speichert …');
    write('PUT', '/api/storage', { path: p }).then(function () {
      SD.dlg.dataset.busy = '0';
      SD.dlg.close();
      toast('ok', 'Der Speicherort wurde geändert. Neue Aufnahmen werden dort gespeichert.');
    }, function (e) {
      setBusy(SD.dlg, SD.save, false, 'Speicherort ändern', 'Speichert …');
      if (e.field === 'path' && isCustom) { fieldError(SD.custom, SD.customErr, e.message); SD.custom.focus(); }
      else showFormError(SD.err, e.message);
    });
  }

  // ------------------------------------------------------------------ Aufräumen
  var cleanBusy = false;
  function doCleanup() {
    if (cleanBusy) return;
    cleanBusy = true;
    write('POST', '/api/cleanup', {}).then(function () {
      var lc = S.status && S.status.last_cleanup;
      toast('ok', 'Aufgeräumt: ' + (lc && lc.text ? lc.text : 'fertig') + '.');
    }, function (e) { toast('error', e.message); }).then(function () { cleanBusy = false; });
  }

  // ------------------------------------------------------------------ Start
  function init() {
    [CD.dlg, DD.dlg, SD.dlg].forEach(function (d) { setupDialog(d); });
    $('btn-add').addEventListener('click', function (e) { openCamDialog(null, e.currentTarget); });
    $('btn-add-empty').addEventListener('click', function (e) { openCamDialog(null, e.currentTarget); });
    CD.form.addEventListener('submit', submitCam);
    $('cam-cancel').addEventListener('click', function () { CD.dlg.close(); });
    CD.clear.addEventListener('change', updateClearUi);

    DD.form.addEventListener('submit', submitDel);
    $('del-cancel').addEventListener('click', function () { DD.dlg.close(); });

    $('btn-storage').addEventListener('click', function (e) { openStorageDialog(e.currentTarget); });
    $('btn-folder').addEventListener('click', function () { doOpenFolder(null); });
    $('btn-cleanup').addEventListener('click', doCleanup);
    $('sto-form').addEventListener('submit', submitStorage);
    $('sto-cancel').addEventListener('click', function () { SD.dlg.close(); });
    SD.custom.addEventListener('focus', function () { SD.customRadio.checked = true; });
    SD.custom.addEventListener('input', function () { SD.customRadio.checked = true; });

    $('ret-form').addEventListener('submit', saveRetention);
    [R.age, R.totalOn, R.days, R.free, R.total].forEach(function (el) {
      el.addEventListener('input', markRetDirty);
      el.addEventListener('change', markRetDirty);
    });
    $('ret-reset').addEventListener('click', function () {
      S.retDirty = false;
      clearRetErrors();
      if (S.status) renderRetention(S.status);
    });
    $('ev-more').addEventListener('click', function () {
      S.eventsAll = !S.eventsAll;
      renderEvents(S.events);
    });

    renderHero();
    updateRetentionUi();
    poll();
  }

  init();
})();
