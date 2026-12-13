/* One clock-driven view of indoor state across the homepage, detail and alerts. */
(() => {
  'use strict';
  const S = window.MeteoIndoorState;
  const LIVE = 'https://raw.githubusercontent.com/chongxxl-code/meteo-nove-hrabeci/main/';
  const liveHost = location.hostname === 'chongxxl-code.github.io';
  const data = {latest:{}, collector:{}, publication:{}};
  let inFlight = null, readFailed = false;
  let alertsData = null, alertsFlight = null;
  const esc = text => String(text ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function renderAlerts() {
    const root = document.getElementById('riskgrid') || (location.pathname.endsWith('alerts.html') ? document.getElementById('grid') : null);
    if (!root || !alertsData) return;
    const fresh = S.alertsFresh(alertsData), detail = root.id === 'grid';
    root.innerHTML = (alertsData.alerts || []).map(alert => {
      const tone = fresh ? alert.level : 'yellow';
      const headline = fresh ? (Number(alert.rank) > 0 ? alert.headline : 'Bez zvýšeného signálu v podkladech') : Number(alert.rank) > 0 ? 'Poslední signál: ' + alert.headline : 'Neověřeno · zastaralé podklady';
      return detail ? `<section class="card ${esc(tone)}"><div class="head"><div class="name">${esc(alert.icon)} ${esc(alert.name)}</div><span class="level">${fresh ? 'vyhodnoceno' : 'neověřeno'}</span></div><h3>${esc(headline)}</h3><ul class="why">${(alert.reasons || []).map(r => '<li>' + esc(r) + '</li>').join('')}</ul></section>` : `<div class="riskitem ${esc(tone)}"><div class="riskname">${esc(alert.icon)} ${esc(alert.name)}</div><div class="riskheadline">${esc(headline)}</div></div>`;
    }).join('');
    const active = (alertsData.alerts || []).filter(a => Number(a.rank) > 0);
    const text = (fresh ? active.length ? 'Aktivní lokální signály: ' + active.map(a => a.name).join(', ') + '.' : 'Bez zvýšeného signálu v dostupných meteorologických podkladech.' : 'Lokální rizika nelze aktuálně vyhodnotit; zobrazen poslední výpočet.')
      + ' Výpočet ' + S.formatTime(alertsData.computed_at_utc || alertsData.computed_at_local) + ' · před ' + S.formatAge(alertsData.computed_at_utc || alertsData.computed_at_local)
      + (current().can_assess ? '' : ' Aktuální stav objektu nelze vyhodnotit.');
    value(detail ? 'summary' : 'risknote', text);
  }
  async function refreshAlerts() {
    if (!document.getElementById('riskgrid') && !location.pathname.endsWith('alerts.html')) return;
    if (alertsFlight) return alertsFlight;
    alertsFlight = fetchJSON('./data/alerts.json?_=' + Date.now()).then(d => { alertsData = d; renderAlerts(); })
      .catch(() => { renderAlerts(); }).finally(() => { alertsFlight = null; });
    return alertsFlight;
  }
  async function fetchJSON(url) {
    const local = String(url).replace(/^\.\//, '');
    const sources = liveHost && local.startsWith('data/') ? [LIVE + local, './' + local] : [url];
    let error;
    for (const source of sources) {
      const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 10000);
      try {
        const response = await fetch(source, {cache:'no-store', signal:controller.signal});
        if (!response.ok) throw new Error('Data unavailable');
        return await response.json();
      } catch (e) { error = e; }
      finally { clearTimeout(timer); }
    }
    throw error;
  }
  let policyLoaded = false;
  async function loadPolicy() {
    try { S.configure(await fetchJSON('./config/indoor-state-policy.json')); policyLoaded = true; }
    catch (_) { /* Remain unverified; retry on the next scheduled refresh. */ }
  }
  const ready = loadPolicy();
  function current() {
    const state = S.evaluate(data.latest, data.collector, data.publication);
    if (readFailed) return {...state, state:'unverified', label:'Neověřeno', can_assess:false,
      message:'Aktuální stav objektu nelze vyhodnotit.', browser_read_state:'error'};
    return state;
  }
  function value(id, text) { const node = document.getElementById(id); if (node) node.textContent = text; }
  function tick() {
    const state = current(), root = document.getElementById('indoor-truth');
    if (root) {
      root.dataset.state = state.state;
      value('truth-state', state.label); value('truth-message', state.message);
      const temp = data.latest.latest_indoor_c;
      value('truth-value', typeof temp === 'number' && Number.isFinite(temp) ? temp.toLocaleString('cs-CZ', {minimumFractionDigits:1}) + ' °C' : '—');
      value('truth-measured', state.measured_at ? S.formatTime(state.measured_at) + ' · před ' + S.formatAge(state.measured_at) : 'neznámý · cloudový snapshot čas měření nepotvrzuje');
      value('truth-fetched', S.formatTime(state.fetched_at) + (state.fetched_at ? ' · před ' + S.formatAge(state.fetched_at) : ''));
      value('truth-attempt', S.formatTime(state.last_attempt_at));
      value('truth-success', S.formatTime(state.last_success_at));
      value('truth-published', S.formatTime(state.last_published_at));
      value('truth-device', {online:'připojení potvrzeno cloudem', offline:'odpojení potvrzeno cloudem', unknown:'neověřeno'}[state.device_state] || 'neověřeno');
      value('truth-collection', {ok:'poslední pokus úspěšný', error:'poslední pokus selhal', outage:'chybí aktuální pokus', unknown:'neověřeno'}[state.collection_state]);
      value('truth-publication', state.browser_read_state === 'error' ? 'načtení se nezdařilo; ponechány poslední údaje' : state.publication_state === 'error' ? 'poslední publikace selhala' : state.last_published_at ? 'poslední potvrzená publikace níže' : 'potvrzení dosud není dostupné');
    }
    window.dispatchEvent(new CustomEvent('indoor-state', {detail:{state, ...data}}));
    renderAlerts();
    return state;
  }
  async function refresh() {
    if (inFlight) return inFlight;
    inFlight = (async () => {
      await ready;
      if (!policyLoaded) await loadPolicy();
      try {
        const [latest, collector, publication] = await Promise.all([
          fetchJSON('./data/indoor-latest.json?_=' + Date.now()),
          fetchJSON('./data/indoor-collector-status.json?_=' + Date.now()),
          fetchJSON('./data/indoor-publication-status.json?_=' + Date.now()).catch(() => data.publication),
        ]);
        Object.assign(data, {latest, collector, publication}); readFailed = false;
      } catch (_) { readFailed = true; }
      tick(); return data;
    })().finally(() => { inFlight = null; });
    return inFlight;
  }
  function start() {
    const main = document.querySelector('main');
    if (!main) return;
    const panel = document.createElement('section'); panel.id = 'indoor-truth'; panel.className = 'card';
    panel.setAttribute('aria-label', 'Aktuálnost a důvěryhodnost údajů o objektu');
    panel.innerHTML = '<div class="truth-heading"><div><span class="label">DOHLED NAD OBJEKTEM</span><strong id="truth-state">Neověřeno</strong></div><div class="truth-temperature"><b id="truth-value">—</b><span>poslední známá teplota</span></div></div><p id="truth-message" role="status">Aktuální stav objektu nelze vyhodnotit.</p><div class="truth-time">Doložené měření: <span id="truth-measured">neznámý čas</span><br>Získáno z cloudu: <span id="truth-fetched">neznámý čas</span></div><details><summary>Zařízení, sběr a publikace</summary><dl><dt>Zařízení</dt><dd id="truth-device"></dd><dt>Sběr</dt><dd id="truth-collection"></dd><dt>Publikace</dt><dd id="truth-publication"></dd><dt>Poslední pokus</dt><dd id="truth-attempt"></dd><dt>Poslední úspěšný sběr</dt><dd id="truth-success"></dd><dt>Poslední potvrzená publikace</dt><dd id="truth-published"></dd></dl><p>Potvrzení publikace se přenáší následující aktualizací. Aktuální teplota jednoho senzoru nepotvrzuje bezpečnost všech míst objektu.</p></details>';
    const top = main.querySelector('.top');
    if (top) top.after(panel); else main.prepend(panel);
    tick(); refresh(); refreshAlerts();
    setInterval(tick, 30000); // Freshness changes even when every network request fails.
    setInterval(refresh, 120000);
    setInterval(refreshAlerts, 120000);
    window.addEventListener('focus', () => { tick(); refresh(); });
    document.addEventListener('visibilitychange', () => { if (!document.hidden) { tick(); refresh(); } });
  }
  window.MeteoIndoorUI = {data, ready, current, tick, refresh, fetchJSON};
  window.MeteoAlerts = {refresh:refreshAlerts, setData(d) { alertsData = d; renderAlerts(); }};
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
