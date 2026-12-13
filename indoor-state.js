/* Shared indoor contract. Policy is a local static JSON; no telemetry is sent. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.MeteoIndoorState = factory();
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';
  let policy = null;
  const configure = value => { policy = value; };
  function instant(value) {
    if (typeof value !== 'string' || !/(Z|[+-]\d\d:\d\d)$/.test(value)) return null;
    const time = Date.parse(value);
    return Number.isFinite(time) ? time : null;
  }
  function age(value, now = Date.now()) {
    const time = instant(value);
    if (time === null) return null;
    const minutes = (now - time) / 60000;
    return minutes >= -(policy?.clock_skew_minutes ?? 5) ? Math.max(0, minutes) : null;
  }
  function evaluate(latest = {}, collector = {}, publication = {}, now = Date.now()) {
    latest ||= {}; collector ||= {}; publication ||= {};
    if (!policy) return {state:'unverified', label:'Neověřeno', can_assess:false, message:'Aktuální stav objektu nelze vyhodnotit.', device_state:'unknown', collection_state:'unknown', measurement_state:'unknown', publication_state:'unknown'};
    const measurement = latest.schema_version === 2 ? latest.measured_at : null;
    const measuredAge = age(measurement, now), attemptAge = age(collector.last_attempt_at, now);
    const successAge = age(collector.last_success_at, now), fetchedAge = age(latest.fetched_at, now);
    const device = collector.device || {}, deviceAge = age(device.checked_at, now);
    const deviceState = deviceAge !== null && deviceAge <= policy.outage_minutes ? device.state || 'unknown' : 'unknown';
    const collectionOutage = (attemptAge !== null && attemptAge > policy.outage_minutes) || (collector.ok === false && successAge !== null && successAge > policy.outage_minutes);
    const collectionState = attemptAge === null ? 'unknown' : collectionOutage ? 'outage' : collector.ok === false ? 'error' : 'ok';
    const measurementState = measuredAge === null ? 'unknown' : measuredAge <= policy.fresh_minutes ? 'fresh' : 'delayed';
    let publicationState = publication.status || 'unknown';
    const category = collector.last_result?.category, lastPublicationError = instant(publication.last_error?.at), lastPublished = instant(publication.last_success_at);
    if(publication.last_result?.ok === false || (lastPublicationError !== null && (lastPublished === null || lastPublicationError > lastPublished))) publicationState = 'error';
    const validValue = typeof latest.latest_indoor_c === 'number' && Number.isFinite(latest.latest_indoor_c);
    let state;
    if (deviceState === 'offline') state = 'device_offline';
    else if (collectionState === 'outage') state = 'collection_outage';
    else if (collectionState === 'error') state = policy.transient_categories.includes(category) ? 'delayed' : 'error';
    else if (publicationState === 'error') state = 'error';
    else if (latest.attempt_id && collector.attempt_id && latest.attempt_id !== collector.attempt_id) state = 'unverified';
    else if (!validValue || [measuredAge, attemptAge, successAge, fetchedAge].some(v => v === null)) state = 'unverified';
    else if (Math.max(measuredAge, successAge, fetchedAge) > policy.fresh_minutes) state = 'delayed';
    else state = 'current';
    return {state, label:policy.labels[state], can_assess:state === 'current',
      message:state === 'current' ? 'Údaje o objektu jsou aktuální.' : policy.unverified_message,
      device_state:deviceState, collection_state:collectionState, measurement_state:measurementState, publication_state:publicationState,
      measured_at:measurement ?? null, measurement_age_minutes:measuredAge,
      fetched_at:latest.fetched_at ?? null, fetch_age_minutes:fetchedAge,
      last_attempt_at:collector.last_attempt_at ?? null, last_success_at:collector.last_success_at ?? null,
      last_published_at:publication.last_success_at ?? null};
  }
  function alertsFresh(alerts, now = Date.now()) {
    const minutes = age(alerts?.computed_at_utc || alerts?.computed_at_local, now);
    return !!policy && minutes !== null && minutes <= policy.alerts_fresh_minutes;
  }
  function formatTime(value) {
    const stamp = instant(value);
    return stamp === null ? 'neznámý' : new Intl.DateTimeFormat('cs-CZ', {timeZone:'Europe/Prague', dateStyle:'short', timeStyle:'short'}).format(new Date(stamp));
  }
  function formatAge(value, now = Date.now()) {
    const minutes = age(value, now);
    if (minutes === null) return 'neznámé stáří';
    const m = Math.floor(minutes);
    return m < 1 ? 'méně než minutu' : m < 60 ? `${m} min` : `${Math.floor(m/60)} h ${m%60} min`;
  }
  return {configure, evaluate, age, instant, alertsFresh, formatTime, formatAge};
});
