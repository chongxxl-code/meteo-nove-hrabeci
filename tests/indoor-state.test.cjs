const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '..');
const S = require('../indoor-state.js');
const policy = require('../config/indoor-state-policy.json');
S.configure(policy);
const now = Date.parse('2026-12-13T12:00:00Z');
function fixture(time = now) {
  const at = new Date(time).toISOString();
  return [{schema_version:2, latest_indoor_c:7, measured_at:at, fetched_at:at},
    {ok:true, last_attempt_at:at, last_success_at:at, device:{state:'online', checked_at:at}},
    {status:'pending', last_success_at:new Date(time-420000).toISOString()}];
}
test('all six states have one shared meaning', () => {
  const [l,c,p] = fixture();
  assert.equal(S.evaluate(l,c,p,now).state,'current');
  assert.equal(S.evaluate(l,c,p,now+21*60000).state,'delayed');
  assert.equal(S.evaluate(l,c,p,now+6*3600000).state,'collection_outage');
  assert.equal(S.evaluate(l,{...c,device:{state:'offline',checked_at:c.last_attempt_at}},p,now).state,'device_offline');
  assert.equal(S.evaluate({...l,measured_at:null},c,p,now).state,'unverified');
  assert.equal(S.evaluate(l,{...c,ok:false,last_result:{category:'authorization'}},p,now).state,'error');
});
test('six-hour outage retains last known value and recovery requires new data', () => {
  const args=fixture(), before=JSON.stringify(args);
  assert.equal(S.evaluate(...args,now+6*3600000).can_assess,false);
  assert.equal(JSON.stringify(args),before);
  assert.equal(S.evaluate(...fixture(now+6*3600000),now+6*3600000).can_assess,true);
});
test('unknown source timestamp and legacy poll timestamp remain unverified', () => {
  const [l,c,p]=fixture();
  assert.equal(S.evaluate({...l,schema_version:1,last_timestamp:l.fetched_at},c,p,now).measured_at,null);
  assert.equal(S.evaluate({...l,measured_at:null},c,p,now).can_assess,false);
  assert.equal(S.instant('2026-10-25T02:30:00'),null);
});
test('backend and browser agree across states, boundaries and mixed generations', () => {
  const {spawnSync}=require('node:child_process');
  const cases=[];
  for(const minutes of [0,20,20.01,45,45.01,360])cases.push([...fixture(now-minutes*60000),now]);
  for(const category of ['authorization','rate_limited','timeout','session_limit','invalid_response']){
    const [l,c,p]=fixture();cases.push([l,{...c,ok:false,last_result:{category}},p,now]);
  }
  for(const change of [{measured_at:null},{schema_version:1},{latest_indoor_c:null},{attempt_id:'new'}]){
    const [l,c,p]=fixture();cases.push([{...l,...change},{...c,attempt_id:'old'},p,now]);
  }
  for(const state of ['online','offline','unknown']){
    const [l,c,p]=fixture();cases.push([l,{...c,device:{state,checked_at:c.last_attempt_at}},p,now]);
  }
  const [l,c,p]=fixture();cases.push([l,c,{...p,last_error:{at:c.last_success_at,category:'publication_transport'}},now]);
  const [old,oldCollector,oldPublication]=fixture(now-6*3600000);
  const failing={...oldCollector,last_attempt_at:c.last_attempt_at,ok:false,last_result:{category:'network'}};
  assert.equal(S.evaluate(old,failing,oldPublication,now).state,'collection_outage');
  cases.push([old,failing,oldPublication,now]);
  const failedPublication={...p,last_success_at:c.last_success_at,last_error:{at:c.last_success_at},last_result:{ok:false}};
  assert.equal(S.evaluate(l,c,failedPublication,now).state,'error');
  cases.push([l,c,failedPublication,now]);
  const code="import json,sys; from datetime import datetime,timezone; sys.path.insert(0,'scripts'); from indoor_state import evaluate; print(json.dumps([evaluate(a,b,c,datetime.fromtimestamp(n/1000,timezone.utc)) for a,b,c,n in json.load(sys.stdin)]))";
  const result=spawnSync(process.env.STABILIZATION_PYTHON || 'python',['-c',code],{cwd:root,input:JSON.stringify(cases),encoding:'utf8',env:{...process.env,PYTHONDONTWRITEBYTECODE:'1',PYTHONIOENCODING:'utf-8'}});
  assert.equal(result.status,0,result.stderr||String(result.error));
  const actual=cases.map(args=>S.evaluate(...args));
  const expected=JSON.parse(result.stdout);
  actual.forEach((value,i)=>{
    for(const field of ['measurement_age_minutes','fetch_age_minutes']){
      if(value[field]!==null)assert.ok(Math.abs(value[field]-expected[i][field])<1e-9,field);
      else assert.equal(expected[i][field],null);
      delete value[field];delete expected[i][field];
    }
  });
  assert.deepEqual(actual,expected);
});
test('Czech display respects both DST boundaries', () => {
  assert.match(S.formatTime('2026-03-29T00:55:00Z'),/1:55/);
  assert.match(S.formatTime('2026-03-29T01:05:00Z'),/3:05/);
  assert.equal(S.instant('2026-10-25T02:55:00+02:00')+600000,S.instant('2026-10-25T02:05:00+01:00'));
});
test('stale weather risk data cannot claim a current all-clear', () => {
  assert.equal(S.alertsFresh({computed_at_local:'2026-12-13T13:00:00+01:00'},now),true);
  assert.equal(S.alertsFresh({computed_at_local:'2026-12-13T07:00:00+01:00'},now),false);
});
test('open page clock expires data without a refresh or network response', () => {
  let clock=now, fetches=0;
  class Clock extends Date { static now(){return clock;} }
  const timers=[],nodes=new Map();
  const node=()=>({textContent:'',dataset:{},setAttribute(){},after(){},prepend(){},querySelector(){return node();}});
  const document={readyState:'complete',hidden:false,querySelector:()=>node(),createElement:()=>node(),
    getElementById:id=>{if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);},addEventListener(){}};
  const context={Date:Clock,Intl,AbortController,document,location:{hostname:'localhost',pathname:'/indoor.html'},
    CustomEvent:class {constructor(type,options){this.type=type;this.detail=options.detail;}},
    fetch:()=>{fetches++;return new Promise(()=>{});},setTimeout:()=>0,clearTimeout(){},
    setInterval:(fn,delay)=>timers.push({fn,delay}),addEventListener(){},dispatchEvent(){}};
  context.window=context;context.globalThis=context;
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(root,'indoor-state.js'),'utf8'),context);
  context.MeteoIndoorState.configure(policy);
  vm.runInContext(fs.readFileSync(path.join(root,'indoor-status-ui.js'),'utf8'),context);
  const [latest,collector,publication]=fixture();
  Object.assign(context.MeteoIndoorUI.data,{latest,collector,publication});
  context.MeteoIndoorUI.tick();
  assert.equal(nodes.get('truth-state').textContent,'Aktuální');
  const networkCount=fetches;
  clock+=6*3600000;timers.find(x=>x.delay===30000).fn();
  assert.equal(nodes.get('truth-state').textContent,'Výpadek sběru');
  assert.equal(nodes.get('truth-message').textContent,'Aktuální stav objektu nelze vyhodnotit.');
  assert.equal(nodes.get('truth-value').textContent,'7,0 °C');
  assert.equal(fetches,networkCount);
});
test('changed browser files and inline page scripts parse', () => {
  for(const name of ['indoor-state.js','indoor-status-ui.js','health-ui.js','sw.js'])new vm.Script(fs.readFileSync(path.join(root,name),'utf8'),{filename:name});
  for(const name of ['index.html','indoor.html','alerts.html']){
    const text=fs.readFileSync(path.join(root,name),'utf8');
    for(const match of text.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g))new vm.Script(match[1],{filename:name});
    assert.ok(text.includes('indoor-state.js?v=21'));assert.ok(text.includes('indoor-status-ui.js?v=21'));
    if(name==='index.html')assert.equal([...text.matchAll(/src="\.\/health-ui\.js/g)].length,1);
  }
});
test('detail view withholds live claims during outage and restores them on recovery', () => {
  const text=fs.readFileSync(path.join(root,'indoor.html'),'utf8');
  const source=text.slice(text.indexOf('function renderDetailState('),text.indexOf("window.addEventListener('indoor-state'"));
  const nodes=new Map(),el=id=>{if(!nodes.has(id))nodes.set(id,{textContent:''});return nodes.get(id);};
  const [latest,collector,publication]=fixture(Date.now());
  Object.assign(latest,{latest_setpoint_c:7,dp2_raw:'manual',dp32_raw:'off'});
  const context={el,num:String,MeteoIndoorState:S,detailModel:{generated_at:latest.fetched_at,passive_forecast:{horizons:[{hours:12,inside_median_c:6.5}]}}};
  vm.createContext(context);vm.runInContext(source,context);
  context.renderDetailState({state:S.evaluate(latest,collector,publication),latest});
  assert.equal(el('heatcall').textContent,'NE');assert.equal(el('f12').textContent,'6.5 °C');
  context.renderDetailState({state:S.evaluate(latest,collector,publication,Date.now()+6*3600000),latest});
  assert.equal(el('heatcall').textContent,'NEOVĚŘENO');assert.equal(el('f12').textContent,'—');
  assert.equal(el('latest').textContent,'7');assert.match(el('modelnote').textContent,/nelze vyhodnotit/);
  context.renderDetailState({state:S.evaluate(latest,collector,publication),latest});
  assert.equal(el('heatcall').textContent,'NE');assert.equal(el('f12').textContent,'6.5 °C');
  assert.doesNotMatch(el('modelnote').textContent,/nelze vyhodnotit/);
});
