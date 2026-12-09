/* Opt-in scratch integration. Uses the built browser boundary against a real running API.
   Does not emulate Firefox installation. Does not log the bearer token or submit private data. */
import assert from 'node:assert/strict';
import { DATA_TYPES, envelope, locator } from '../dist/js/contracts.js';
import { discover, send, status, byRequest } from '../dist/js/api.js';
import { outcome } from '../dist/js/receipt-status.js';
import { locatorObservation } from '../dist/js/extraction.js';
if(process.env.SCRATCH_FIREFOX_E2E!=='1')throw Error('Set SCRATCH_FIREFOX_E2E=1 only for a disposable stack/vault.');
const token=process.env.CAPTURE_FIREFOX_TOKEN||'';
const base=process.env.CAPTURE_URL||'http://127.0.0.1:8765';
const url=new URL(base);assert.equal(url.protocol,'http:');assert.equal(url.hostname,'127.0.0.1');assert.equal(url.pathname,'/');assert.equal(url.username,'');assert.equal(url.password,'');assert.equal(url.search,'');assert.equal(url.hash,'');
const options={base:base.replace(/\/$/,''),development:true,dashboardPath:'/',destination:'',publicDefault:false};
// Only for node-side contract tests. Real extension still checks actual Firefox consent/permissions.
globalThis.browser={permissions:{getAll:async()=>({data_collection:DATA_TYPES}),contains:async()=>true}};
const caps=await discover(options,token);options.installationId=caps.installationId;options.principalId=caps.principalId;options.destination=process.env.DOCSRC_TEST_COLLECTION||(caps.destinations.length===1?caps.destinations[0].id:'');assert.ok(caps.destinations.some(d=>d.id===options.destination),'Select DOCSRC_TEST_COLLECTION for a multi-collection fixture.');
const articleUrl=locator(process.env.FIREFOX_TEST_ARTICLE_URL||'https://example.org/');
const obs=()=>locatorObservation(articleUrl,'Public test article');
const draft=(overrides)=>({destination:options.destination,mode:'bookmark',sensitivity:'public',acquisition:'none',note:'Synthetic scratch integration',tags:['fixture'],confidence:'medium',rationale:'Synthetic test annotation, not a factual judgment.',handling:'retain',observation:obs(),confirmed:true,...overrides});
const hybrid=()=>({...obs(),profile_hint:'article',snapshot:{scope:'article_extract',format:'text',content:'Synthetic browser-observation fixture, not a claim about the fetched page.',extractor:'fixture',extractor_version:'1',truncated:false,warnings:[]}});
async function submit(name,d){const key=crypto.randomUUID(),body=JSON.stringify(envelope(d,caps,key,new Date().toISOString()));const r=await send(options,token,body,d.destination);const recovered=await byRequest(options,token,key,d.destination);assert.equal(recovered?.id,r.id);assert.equal(recovered.items[0].id,r.items[0].id);console.log(name,'accepted',r.id,'item',r.items[0].id);return {name,d,key,r};}
const entries=[await submit('bookmark',draft({})),await submit('staged',draft({handling:'stage',mode:'page',acquisition:'none',observation:hybrid()}))];
if(process.env.FIREFOX_TEST_ARTICLE_URL){entries.push(await submit('url-retrieval',draft({mode:'url',acquisition:'server_if_allowed'})));entries.push(await submit('hybrid',draft({mode:'auto',acquisition:'server_if_allowed',observation:hybrid()})));}
for(const e of entries){let r=e.r;const stop=Date.now()+120000;while(Date.now()<stop){r=await status(options,token,r.id,e.d.destination,e.key);assert.equal(r.items[0].id,e.r.items[0].id);const i=r.items[0],result=outcome(i,e.d.acquisition==='server_if_allowed');if(e.name==='staged'){assert.equal(result.label,'Staged');assert.equal(i.version_id,null);assert.equal(i.delivery_state,'not_released');break;}if(['Failed','Partially saved','Status unknown','Withdrawn','Unavailable','Filtered'].includes(result.label))throw Error(e.name+': '+result.label+' '+(i.reason||''));if(['Saved','Already saved'].includes(result.label))break;await new Promise(r=>setTimeout(r,2000));}
const i=r.items[0],result=outcome(i,e.d.acquisition==='server_if_allowed');console.log(e.name,result.label,'coverage',i.coverage,'delivery',i.delivery_state,'version',i.version_id);if(e.name!=='staged'){assert.ok(['Saved','Already saved'].includes(result.label));}}
console.log('Scratch API → registry checks passed. Inspect actual note/artifact bytes and assessment via owner dashboard. Firefox toolbar remains a separate gate.');
