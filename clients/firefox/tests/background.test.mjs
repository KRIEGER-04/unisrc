import test from 'node:test';import assert from 'node:assert/strict';import {makeMock,TOKEN} from './mock-server.mjs';import {DATA_TYPES} from '../dist/js/contracts.js';import {locatorObservation} from '../dist/js/extraction.js';
function area(){const data={};return {data,get:async k=>Object.fromEntries((Array.isArray(k)?k:[k]).filter(key=>key in data).map(key=>[key,structuredClone(data[key])])),set:async v=>Object.assign(data,structuredClone(v)),remove:async k=>{for(const key of Array.isArray(k)?k:[k])delete data[key];},clear:async()=>{for(const key of Object.keys(data))delete data[key];}};}
const local=area(),session=area();let listener,revoked=false,menuListener;const noop={addListener(){}};const ext='moz-extension://test/';globalThis.browser={storage:{local,session},runtime:{id:'test',getURL:p=>ext+p,onMessage:{addListener:f=>listener=f},onInstalled:noop},permissions:{getAll:async()=>({data_collection:DATA_TYPES}),contains:async()=>!revoked,remove:async()=>true,onRemoved:noop},menus:{onClicked:{addListener:f=>menuListener=f}}};await import('../dist/js/background.js');
const sender={id:'test',url:ext+'popup.html'};async function msg(type,args={}){const r=await listener({type,...args},sender);if(!r.ok)throw Error(r.error);return r.value;}
const draft=(clientKey)=>({clientKey,destination:'fixture.reference',mode:'bookmark',sensitivity:'unknown',acquisition:'none',note:'  Private retry reason Ω\n ',tags:[],confidence:'low',rationale:'synthetic assessment',handling:'stage',observation:locatorObservation('https://example.org/article'),confirmed:true});
test('Background: sender isolation, session-only credential/payload, lost receipt and duplicate click',async t=>{const m=makeMock();await new Promise(r=>m.server.listen(0,'127.0.0.1',r));t.after(()=>{m.server.closeAllConnections();m.server.close();});const o={base:'http://127.0.0.1:'+m.server.address().port,development:true,dashboardPath:'/capture',destination:'fixture.reference',publicDefault:false};assert.equal(listener({type:'state'},{id:'test',url:'https://example.org'}),undefined);const state=await msg('connect',{options:o,token:TOKEN});assert.equal(state.connected,true);assert.ok(!JSON.stringify(state).includes(TOKEN));assert.ok(!JSON.stringify(local.data).includes(TOKEN));m.controls.loseNext=true;const key=crypto.randomUUID();const d=draft(key);let s=await msg('submit',{draft:d});assert.equal(s.pending.id,key);assert.equal(m.records.size,1);assert.ok(!JSON.stringify(local.data).includes('synthetic assessment'));assert.equal(JSON.parse(session.data.pending.body).items[0].user_assessment.confidence,'low');assert.equal(JSON.parse(session.data.pending.body).context.user_note,d.note);assert.ok(!JSON.stringify(local.data).includes('Private retry reason'));await assert.rejects(msg('submit',{draft:d}),/pending/);await assert.rejects(msg('connect',{options:o,token:TOKEN+'changed'}),/another server\/credential/);session.data.pending.nextAt=0;s=await msg('retry');assert.equal(s.pending,undefined);assert.equal(s.last.outcome.label,'Staged');assert.equal(s.last.items[0].confidence,'low');assert.equal(m.requests.length,1);assert.equal(session.data.pending,undefined);assert.equal((await msg('submit',{draft:d})).last.id,s.last.id);assert.equal(m.requests.length,1);await assert.rejects(msg('submit',{draft:{...d,note:'A new reason'}}),/key conflict/);assert.equal((await msg('refresh')).last.id,s.last.id);revoked=true;await assert.rejects(msg('submit',{draft:draft(crypto.randomUUID())}),/permission/);revoked=false;await msg('disconnect',{discard:true,clear:true});assert.deepEqual(local.data,{});assert.deepEqual(session.data,{});});

test('Recent status: bounded history, server progress after reopening, stale status, no replay, credential isolation',async t=>{
  const m=makeMock();await new Promise(r=>m.server.listen(0,'127.0.0.1',r));t.after(()=>{m.server.closeAllConnections();m.server.close();});
  const o={base:'http://127.0.0.1:'+m.server.address().port,development:true,dashboardPath:'/capture',destination:'fixture.reference',publicDefault:false};
  await msg('connect',{options:o,token:TOKEN});
  const keys=[], drafts=[];let s;
  for(let n=0;n<6;n++){
    const key=crypto.randomUUID();keys.push(key);
    drafts.push({...draft(key),sensitivity:'public',handling:'retain'});
    s=await msg('submit',{draft:drafts.at(-1)});
    assert.equal(s.last.outcome.label,'Submitted');
  }
  assert.equal(s.recent.length,5);assert.equal(session.data.recent.length,5);
  assert.ok(!JSON.stringify(session.data.recent).includes('synthetic assessment'));
  assert.ok(!JSON.stringify(local.data).includes(s.last.id));
  assert.equal(m.statusRequests.length,0);
  const latest=m.records.get(keys.at(-1)).receipt.items[0];
  latest.processing_state='leased';
  const reopened=await msg('state');assert.equal(reopened.last.outcome.label,'Submitted');
  s=await msg('refresh');assert.equal(s.last.outcome.label,'Processing');assert.equal(m.statusRequests.length,5);assert.ok(m.statusRequests.every(path=>path.startsWith("/api/v2/captures/")));
  Object.assign(latest,{processing_state:'registered',reference_state:'saved',native_commit_verified:true,source_version_id:crypto.randomUUID(),coverage:'link_only',delivery_state:'pending'});
  s=await msg('refresh');assert.equal(s.last.outcome.label,'Saved');assert.equal(s.last.stale,false);assert.ok(s.last.checkedAt>0);
  const lastChecked=s.last.checkedAt;
  m.controls.statusError=503;
  s=await msg('refresh');assert.equal(s.last.outcome.label,'Saved');assert.equal(s.last.stale,true);assert.equal(s.last.checkedAt,lastChecked);
  assert.equal(m.requests.length,6);assert.equal(m.records.size,6);
  m.controls.statusError=0;
  s=await msg('refresh');assert.equal(s.last.stale,false);
  // A previously seen capture key in the bounded history must not resubmit.
  await msg('submit',{draft:drafts[1]});assert.equal(m.requests.length,6);
  m.controls.statusError=401;s=await msg('refresh');assert.equal(s.connected,false);assert.deepEqual(s.recent,[]);assert.equal(session.data.recent,undefined);
  await msg('disconnect',{discard:true,clear:true});
});

test('Recent status: legacy bookmark commit and changed account/server isolation',async t=>{
  const m=makeMock({legacy:true}),other=makeMock({legacy:true,token:TOKEN+'changed'});
  for(const fixture of [m,other]){await new Promise(r=>fixture.server.listen(0,'127.0.0.1',r));t.after(()=>{fixture.server.closeAllConnections();fixture.server.close();});}
  const options=fixture=>({base:'http://127.0.0.1:'+fixture.server.address().port,development:true,dashboardPath:'/capture',destination:'fixture.reference',publicDefault:false});
  await msg('connect',{options:options(m),token:TOKEN});
  const key=crypto.randomUUID();let s=await msg('submit',{draft:{...draft(key),sensitivity:'public',handling:'retain',confidence:'unassessed',rationale:''}});
  const item=m.records.get(key).receipt.items[0];item.state='registered';item.version_id=crypto.randomUUID();
  s=await msg('refresh');assert.equal(s.last.outcome.label,'Saved');assert.match(s.last.outcome.detail,/Bookmark/);
  s=await msg('connect',{options:options(other),token:TOKEN+'changed'});assert.equal(s.recent.length,0);assert.equal(session.data.recent,undefined);
  await msg('refresh');assert.equal(other.statusRequests.length,0);
  await msg('disconnect',{discard:true,clear:true});
});


test('Named destinations: credential-free trusted capture, separate histories, stale-view and retry fences',async t=>{
  const first=makeMock({modern:true,trusted:true}),second=makeMock({modern:true});
  for(const fixture of [first,second]){
    await new Promise(r=>fixture.server.listen(0,'127.0.0.1',r));
    t.after(()=>{fixture.server.closeAllConnections();fixture.server.close();});
  }
  const options=(fixture,destination='fixture.reference')=>({base:'http://127.0.0.1:'+fixture.server.address().port,development:true,dashboardPath:'/',destination,publicDefault:false});
  let s=await msg('connect',{profile:'Biology',options:options(first),token:''});
  const bio=s.activeProfile, bioBinding=s.viewBinding;
  assert.equal(s.connected,true);assert.equal(s.options.principalId,'trusted-capture');
  assert.equal(s.capabilities.destinations.length,1);
  const key=crypto.randomUUID(), capture={draft:draft(key),profileId:bio,viewBinding:bioBinding};
  s=await msg('submit',capture);
  assert.equal(s.last.destination,'fixture.reference');
  assert.equal(first.requests[0].headers.authorization,undefined);
  assert.equal(first.requests[0].headers['x-docsrc-client'],'1');
  assert.equal(first.requests[0].headers['x-docsrc-installation'],s.options.installationId);
  s=await msg('connect',{profile:'Finance',options:options(second),token:TOKEN});
  const finance=s.activeProfile, financeBinding=s.viewBinding;
  assert.notEqual(finance,bio);assert.equal(s.profiles.length,2);assert.deepEqual(s.recent,[]);
  assert.ok(!JSON.stringify(local.data).includes(TOKEN));
  await assert.rejects(msg('submit',capture),/Destination changed/);
  s=await msg('submit',{draft:draft(crypto.randomUUID()),profileId:finance,viewBinding:financeBinding});
  assert.equal(second.requests[0].headers.authorization,'Bearer '+TOKEN);
  s=await msg('switchProfile',{id:bio});
  assert.equal(s.last.id,first.records.get(key).receipt.capture_id);
  // Same server can host a second independently pinned collection.
  s=await msg('connect',{profile:'Other Biology',options:options(first,'other.reference'),token:''});
  assert.equal(s.profiles.length,3);assert.deepEqual(s.recent,[]);
  s=await msg('switchProfile',{id:bio});
  first.controls.loseNext=true;
  const pendingKey=crypto.randomUUID();
  s=await msg('submit',{draft:draft(pendingKey),profileId:bio,viewBinding:s.viewBinding});
  assert.equal(s.pending.id,pendingKey);
  await assert.rejects(msg('switchProfile',{id:finance}),/pending capture/);
  await assert.rejects(msg('connect',{profile:'Biology',options:options(second),token:TOKEN,replace:true}),/Pending capture|pending capture/);
  const pending=session.data['pending'];pending.nextAt=0;
  s=await msg('retry');assert.equal(s.pending,undefined);assert.equal(first.requests.length,2);
  await assert.rejects(msg('connect',{profile:'Biology',options:options(second),token:TOKEN}),/Destination changed/);
  assert.equal((await msg('switchProfile',{id:finance})).recent.length,1);
  await msg('disconnect',{discard:true,clear:true});
});
