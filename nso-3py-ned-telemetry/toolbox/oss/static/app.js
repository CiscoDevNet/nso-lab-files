'use strict';
const $ = id => document.getElementById(id);
const devices = ['xr-1', 'xr-2', 'xr-3', 'xr-4'];
let current = null;
let browserConnected = false;
const desired = Object.fromEntries(devices.map(name => [name, 40]));
const messages = {};
const pending = {};

function text(id, value) { $(id).textContent = value; }
function pill(id, value, kind = '') { text(id, value); $(id).className = `pill ${kind}`; }
async function post(path, payload) {
  const response = await fetch(new URL(path, location.href), {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}
function error(message) { text('operation', message); $('operation').className = 'notice bad'; }
async function operate(kind, inputs = {}) {
  try { await post('api/operations', {kind, ...inputs}); }
  catch (failure) { error(failure.message); }
}
function graph(canvas, history, hot) {
  const ratio = window.devicePixelRatio || 1;
  const width = canvas.clientWidth, height = canvas.clientHeight;
  canvas.width = width * ratio; canvas.height = height * ratio;
  const ctx = canvas.getContext('2d'); ctx.scale(ratio, ratio);
  const y = value => height - 8 - value / 120 * (height - 16);
  for (const value of [40, 80, 120]) {
    ctx.beginPath(); ctx.strokeStyle = value === 80 ? '#e7b1b9' : '#e9eff5';
    ctx.setLineDash(value === 80 ? [3, 3] : []); ctx.moveTo(0, y(value)); ctx.lineTo(width, y(value)); ctx.stroke();
  }
  ctx.setLineDash([]);
  if (!history.length) return;
  const start = history[0].time, duration = Math.max(1, history[history.length - 1].time - start);
  const x = item => 3 + (item.time - start) / duration * (width - 6);
  ctx.beginPath(); ctx.moveTo(x(history[0]), y(history[0].temp));
  for (const item of history) ctx.lineTo(x(item), y(item.temp));
  ctx.lineWidth = 2; ctx.strokeStyle = hot ? '#bd344c' : '#0878d8'; ctx.stroke();
  const last = history[history.length - 1];
  ctx.beginPath(); ctx.arc(x(last), y(last.temp), 3, 0, Math.PI * 2); ctx.fillStyle = ctx.strokeStyle; ctx.fill();
}
for (const name of devices) {
  const card = document.createElement('article'); card.id = name; card.className = 'device';
  // Only fixed, authored device identities are used in this template.
  card.innerHTML = `<div class="device-head"><h3>${name}</h3><span class="role" id="${name}-role">Standby</span></div>
    <div class="measured"><span class="reading" id="${name}-temp">—</span><span class="degree">°C</span></div>
    <div class="sample-age" id="${name}-age">No Kafka sample yet</div>
    <canvas class="graph" id="${name}-graph" role="img" aria-label="${name} temperature history"></canvas>
    <div class="graph-axis"><span>Earlier samples</span><span>Latest</span></div>
    <div class="control"><div class="control-heading"><label for="${name}-dial">Set simulator temperature</label><output id="${name}-desired" for="${name}-dial">40.0 °C</output></div>
    <input id="${name}-dial" aria-label="${name} simulator temperature" type="range" min="0" max="120" step="0.1" value="40">
    <button class="quiet apply" id="${name}-apply">Apply temperature</button><div class="control-message" id="${name}-message">Control changes appear in the next sample.</div></div>`;
  $('devices').append(card);
  $(`${name}-dial`).addEventListener('input', event => { desired[name] = Number(event.target.value); text(`${name}-desired`, `${desired[name].toFixed(1)} °C`); });
  $(`${name}-apply`).addEventListener('click', async () => {
    try {
      $(`${name}-apply`).disabled = true;
      const previousArrival = current?.temperatures[name].arrived_ms ?? 0;
      const reply = await post('api/temperature', {device: name, temp: desired[name]});
      pending[name] = {temp: desired[name], previousArrival};
      messages[name] = reply.message;
      text(`${name}-message`, reply.message);
    } catch (failure) { text(`${name}-message`, failure.message); }
    finally { $(`${name}-apply`).disabled = false; }
  });
}

function render(state) {
  current = state;
  const busy = state.operation.state === 'RUNNING';
  const ready = state.readiness.ready && state.northbound.connected && browserConnected;
  pill('browser-link', browserConnected ? 'Browser live' : 'Browser reconnecting', browserConnected ? 'good' : 'bad');
  pill('nso-link', state.northbound.connected ? 'NSO YANG-PUSH live' : 'NSO disconnected', state.northbound.connected ? 'good' : 'bad');
  const freshCount = browserConnected ? Object.values(state.temperatures).filter(item => !item.stale).length : 0;
  pill('kafka-link', `Kafka · ${freshCount}/4 fresh`, freshCount === 4 ? 'good' : '');
  text('readiness', state.readiness.reason + (state.northbound.connected ? '' : ` · ${state.northbound.error}`));
  $('readiness').className = `notice ${ready ? 'good' : ''}`;
  const service = state.service;
  if (service) {
    $('left').value = service['left-device'];
    $('right').value = service['right-device'];
    $('mode').value = service['delivery-mode'] || 'model';
  }
  text('service-state', service ? (state.northbound.connected && browserConnected ? service.state : 'UNCONFIRMED') : 'No service');
  $('service-state').className = `state ${!state.northbound.connected || !browserConnected ? '' : service?.state === 'ACTIVE' ? 'active' : service?.state === 'FAILED' ? 'failed' : service ? 'pending' : ''}`;
  text('service-pair', service ? `${service['left-device']} ↔ ${service['right-device']} · ${service['delivery-mode'] || 'model'} delivery` : 'Choose two active participants');
  text('service-detail', service ? service.failure || (service.state === 'ACTIVE' ? 'Both devices have reported activation.' : 'Waiting for both device activation notifications…') : 'Both devices must report activation before the service becomes ACTIVE.');
  text('service-source', service ? service.source === 'YANG-PUSH' ? 'State received through NSO YANG-PUSH.' : service.source.startsWith('reconciled') ? 'State reconciled after connecting to NSO.' : 'Configuration received; activation is observed through YANG-PUSH.' : 'Service state arrives through NSO YANG-PUSH.');
  $('provision').disabled = !ready || busy || Boolean(service);
  $('undeploy').disabled = !ready || busy || !service;
  $('retry').disabled = !ready || busy || !service || service.state === 'ACTIVE';
  for (const id of ['left', 'right', 'mode']) $(id).disabled = busy || Boolean(service);
  $('monitor-start').disabled = !ready || busy;
  $('monitor-stop').disabled = !browserConnected || busy || state.monitoring.state === 'STOPPED';
  $('refresh').disabled = busy || !browserConnected;
  pill('monitor-state', state.monitoring.state, state.monitoring.state === 'RUNNING' ? 'good' : '');
  text('freshness', `Interval ${state.monitoring.interval_seconds || '3'} s · stale after ${state.freshness_ms / 1000} s`);
  const pair = service ? [service['left-device'], service['right-device']] : [];
  for (const name of devices) {
    const item = state.temperatures[name];
    $(name).className = `device ${item.hot ? 'hot' : ''}`;
    text(`${name}-role`, pair.includes(name) ? 'Active participant' : 'Standby');
    text(`${name}-temp`, item.temp === null ? '—' : item.temp.toFixed(1));
    const age = item.arrived_ms === null ? '' : `${Math.max(0, (state.time_ms - item.arrived_ms) / 1000).toFixed(1)} s ago`;
    text(`${name}-age`, item.temp === null ? 'No Kafka sample yet' : !browserConnected ? 'UNCONFIRMED · Browser disconnected' : `${item.stale ? 'STALE · ' : 'Kafka · '}${age}`);
    $(`${name}-graph`).setAttribute('aria-label', `${name}: ${item.temp ?? 'unknown'} Celsius, ${item.stale ? 'stale' : 'fresh'}, ${item.history.length} samples`);
    graph($(`${name}-graph`), item.history, item.hot);
    if (pending[name] && item.temp === pending[name].temp && item.arrived_ms > pending[name].previousArrival) {
      text(`${name}-message`, 'Temperature confirmed by a fresh Kafka sample.');
      delete pending[name];
    }
  }
  const alarms = $('alarms');
  // Keep buttons stable while focused: rebuild only when actionable state changes.
  const signature = JSON.stringify([devices.map(name => { const t = state.temperatures[name]; return [name,t.hot,t.stale,t.acknowledged,t.alarm_epoch]; }), state.suggestions,busy,ready]);
  if (alarms.dataset.signature !== signature) {
    alarms.dataset.signature = signature; alarms.replaceChildren();
    let count = 0;
    for (const name of devices) {
      const item = state.temperatures[name]; if (!item.hot) continue; count++;
      const row = document.createElement('div'); row.className = 'alarm'; row.dataset.device = name;
      const detail = document.createElement('div'); const title = document.createElement('strong');
      title.textContent = `${name} · High temperature${item.acknowledged ? ' · Acknowledged' : ''}${item.stale ? ' · Data stale' : ''}`;
      const description = document.createElement('p');
      const suggestion = state.suggestions.find(s => s.from === name);
      description.textContent = suggestion?.to ? `Suggested standby: ${suggestion.to}. The other participant is preserved.` : pair.includes(name) ? 'No eligible standby suggestion. Monitoring, reachability and fresh cool samples are required.' : 'Standby is excluded until it cools and fresh samples confirm recovery.';
      detail.append(title, description); row.append(detail);
      const buttons = document.createElement('div'); buttons.className = 'buttons';
      const ack = document.createElement('button'); ack.className = 'quiet'; ack.textContent = 'Acknowledge'; ack.disabled = item.acknowledged || !browserConnected;
      ack.addEventListener('click', async () => { try { await post('api/acknowledge', {device:name,alarm_epoch:item.alarm_epoch}); } catch (failure) { error(failure.message); } });
      buttons.append(ack);
      if (suggestion?.to) {
        const move = document.createElement('button'); move.className = 'danger'; move.textContent = `Accept migration to ${suggestion.to}`; move.disabled = busy || !ready;
        move.addEventListener('click', () => operate('migrate', suggestion)); buttons.append(move);
      }
      row.append(buttons); alarms.append(row);
    }
    if (!count) alarms.textContent = 'No active temperature alarms.';
  }
  text('operation', state.operation.state === 'IDLE' ? 'Ready for your next action.' : `${state.operation.kind}: ${state.operation.state.toLowerCase()}${state.operation.error ? ' · ' + state.operation.error : ''}`);
  $('operation').className = `notice ${state.operation.state === 'FAILED' ? 'bad' : state.operation.state === 'SUCCEEDED' ? 'good' : ''}`;
  text('sample-count', `${state.kafka.accepted} fresh samples · ${state.kafka.rejected} replayed or invalid records ignored`);
}
$('provision-form').addEventListener('submit', event => { event.preventDefault(); operate('provision', {left:$('left').value,right:$('right').value,mode:$('mode').value}); });
$('undeploy').addEventListener('click', () => operate('undeploy'));
$('retry').addEventListener('click', () => operate('retry'));
$('refresh').addEventListener('click', () => operate('refresh'));
$('monitor-form').addEventListener('submit', event => { event.preventDefault(); operate('monitor-start', {interval:$('interval').value}); });
$('monitor-stop').addEventListener('click', () => operate('monitor-stop'));
const stream = new EventSource(new URL('api/events', location.href));
stream.addEventListener('state', event => { browserConnected = true; render(JSON.parse(event.data)); });
stream.onerror = () => { browserConnected = false; if (current) render(current); };
window.addEventListener('resize', () => { if (current) render(current); });
