(() => {
  const LIVE_BASE = 'https://raw.githubusercontent.com/chongxxl-code/meteo-nove-hrabeci/main/';
  const fmtAge = m => {
    if (m == null) return '—';
    if (m < 90) return `${Math.round(m)} min`;
    return `${(m/60).toFixed(m >= 600 ? 0 : 1)} h`;
  };
  const labels = {ok:'OK', delayed:'ZPOŽDĚNÍ', stale:'STALE', error:'CHYBA'};
  const colors = {ok:'var(--g)', delayed:'var(--w)', stale:'#ff9d55', error:'#ff6f66'};
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

  async function liveJson(path) { return MeteoIndoorUI.fetchJSON('./'+path+'?_='+Date.now()); }

  const pct = v => Number.isFinite(Number(v)) ? `${Math.round(Number(v) * 100)} %` : '—';
  const sourceByName = (h, name) => {
    const source=(h?.sources || []).find(s=>s.name===name);
    if(!source)return null;
    const age=MeteoIndoorState.age(source.observed_at_utc);
    return {...source,observation_age_minutes:age,data_fresh:source.data_fresh===true&&age!==null&&age<=source.expected_max_gap_minutes};
  };
  const qualityTone = state => state === 'good' ? 'var(--g)' : state === 'warn' ? 'var(--w)' : '#ff6f66';

  let healthCache=null;
  async function loadHealth(refresh=true){
    if(!refresh&&!healthCache)return;
    const central = document.querySelector('.central');
    if (!central) return;
    let host = document.getElementById('healthgrid');
    if (!host) {
      host = document.createElement('div');
      host.id = 'healthgrid';
      host.className = 'centralgrid';
      host.style.marginTop = '10px';
      const note = document.getElementById('centralnote');
      (note || central.lastElementChild)?.after(host);
    }

    try {
      const [h, status, thermal] = refresh ? await Promise.all([
        liveJson('data/health-status.json'),
        liveJson('data/status.json').catch(() => null),
        liveJson('data/indoor-thermal-model.json').catch(() => null),
      ]) : healthCache;
      healthCache=[h,status,thermal];

      const indoor = sourceByName(h, 'indoor');
      const sohland = sourceByName(h, 'sohland');
      const chmi = sourceByName(h, 'chmi');
      const radar = sourceByName(h, 'radar');
      const thermalHealth = sourceByName(h, 'thermal_model');

      const indoorCoverage = indoor?.quality?.coverage;
      const truth=MeteoIndoorUI.current();
      const indoorFresh = truth.measurement_age_minutes;
      const indoorState = truth.can_assess ? 'good' : 'bad';
      const indoorText = truth.label+' · měření '+MeteoIndoorState.formatAge(truth.measured_at);

      const weatherCandidates = [sohland, chmi]
        .filter(Boolean)
        .filter(s => s.data_fresh && s.observation_age_minutes != null)
        .sort((a,b) => Number(a.observation_age_minutes) - Number(b.observation_age_minutes));
      const weather = weatherCandidates[0] || sohland || chmi;
      const weatherAge = weather?.observation_age_minutes;
      const weatherState = weather?.data_fresh ? (weather?.coverage_sufficient === false ? 'warn' : 'good') : 'bad';
      const weatherText = weatherAge == null ? 'unknown' : `fresh ${fmtAge(weatherAge)}`;

      const models = status?.models || {};
      const forecastAvailable = ['dwd','chmi','ec'].filter(k => models?.[k]?.ok === true).length;
      const forecastState = forecastAvailable === 3 ? 'good' : forecastAvailable >= 2 ? 'warn' : 'bad';
      const forecastText = `${forecastAvailable}/3 models available`;

      const rq = radar?.quality || {};
      const radarRatio = Number(rq.coverage);
      let radarText = 'unknown', radarState = 'bad';
      if (radar?.data_fresh) {
        if (radar?.coverage_sufficient && Number.isFinite(radarRatio) && radarRatio >= .999) {
          radarText = 'full';
          radarState = 'good';
        } else if (radar?.coverage_sufficient || (Number.isFinite(radarRatio) && radarRatio > 0)) {
          radarText = 'partial';
          radarState = 'warn';
        } else {
          radarText = 'insufficient';
          radarState = 'bad';
        }
      } else if (radar) {
        radarText = 'stale';
      }

      const fc = thermal?.passive_forecast?.forecast_coverage_contract || {};
      const modelReady = thermal?.prediction_ready === true;
      const inputRecentOk = thermalHealth?.data_fresh === true && thermalHealth?.coverage_sufficient !== false;
      const forecastCoverageOk = fc.coverage_sufficient !== false;
      const thermalOk = modelReady && inputRecentOk && forecastCoverageOk && truth.can_assess;
      const thermalState = thermalOk ? 'good' : (modelReady || inputRecentOk ? 'warn' : 'bad');
      const thermalText = thermalOk ? 'sufficient coverage' : modelReady ? 'partial coverage' : 'insufficient coverage';

      const rows = [
        ['Indoor', indoorText, indoorState],
        ['Weather', weatherText, weatherState],
        ['Forecast', forecastText, forecastState],
        ['Radar', radarText, radarState],
        ['Thermal model', thermalText, thermalState],
      ];

      host.innerHTML = rows.map(([label, value, state]) =>
        `<div class="stat"><span>${esc(label)}</span><b ${label==='Indoor'?'id="health-indoor"':''} style="color:${qualityTone(state)}">${esc(value)}</b></div>`
      ).join('');

      const note = document.getElementById('centralnote');
      if (note) {
        note.textContent = 'Zařízení, sběr, stáří měření a publikace se vyhodnocují odděleně; pokrytí historie není dostupnost živých dat.';
      }
    } catch (e) {
      host.innerHTML = '<div class="stat"><span>DATA QUALITY</span><b style="color:#ff6f66">unavailable</b></div>';
    }
  }

  window.addEventListener('indoor-state',e=>{
    const node=document.getElementById('health-indoor');
    if(node){node.textContent=e.detail.state.label+' · měření '+MeteoIndoorState.formatAge(e.detail.state.measured_at);node.style.color=qualityTone(e.detail.state.can_assess?'good':'bad')}
    loadHealth(false);
  });

  function refreshAll() {
    loadHealth();

  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', refreshAll);
  else refreshAll();

  setInterval(refreshAll, 60000);
  window.addEventListener('focus', refreshAll);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshAll(); });
})();
