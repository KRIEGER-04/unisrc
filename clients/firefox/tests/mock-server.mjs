/* Synthetic test harness only. In-memory, no real archive, no provider retrieval. Never expose to a network. */
import {createServer} from 'node:http';
import {randomUUID} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
const caps=JSON.parse(readFileSync(new URL('./fixtures/capabilities-v2.json',import.meta.url),'utf8'));
export const TOKEN='fixture-only-not-a-real-secret-0000000000';
export function makeMock({legacy=false,token=TOKEN,modern=false,trusted=false,installationId=randomUUID().replaceAll('-','')}={}){
 const records=new Map(),requests=[],statusRequests=[];const controls={loseNext:false,nextStatus:0,malformedReceipt:false,statusError:0};
 const server=createServer(async(req,res)=>{
  function reply(status,value,headers={}){res.writeHead(status,{'Content-Type':'application/json','Cache-Control':'no-store',...headers});res.end(JSON.stringify(value));}
  const anonymous=trusted&&req.headers.authorization===undefined&&req.headers['x-docsrc-client']==='1';
  if(!anonymous&&req.headers.authorization!=='Bearer '+token)return reply(401,{detail:'authentication_required'});
  const principal=anonymous?'trusted-capture':'capture-fixture';
  const pinned=req.headers['x-docsrc-installation'];
  if(modern&&(pinned!==undefined&&pinned!==installationId||req.headers['x-docsrc-principal']!==undefined&&req.headers['x-docsrc-principal']!==principal))
    return reply(409,{detail:'destination_changed'});
  let path=req.url;
  if(modern&&path.startsWith('/api/v2/collections/')){
    const match=/^\/api\/v2\/collections\/([^/]+)(\/.*)$/.exec(path);
    if(!match||!caps.destinations.includes(decodeURIComponent(match[1])))return reply(403,{detail:'collection_scope'});
    path='/api/v2'+match[2];
  }
  if(['/api/v2/capabilities','/api/v1/client/capabilities'].includes(path)&&req.method==='GET')return legacy?reply(404,{detail:'not_found'}):reply(200,modern?{...caps,dashboard_path:'/',installation_id:installationId,principal_id:principal,authentication:trusted?'trusted':'required'}:caps);
  if(path==='/api/v1/client'&&req.method==='GET')return reply(200,{submit:['fixture.reference','other.reference'],review:[],inbox:[],capture_only:true});
  if(req.method==='GET'&&/^\/api\/v2\/captures\/by-request\/[0-9a-f-]+$/.test(path)){const r=records.get(path.split('/').at(-1));return r?reply(200,r.receipt):reply(404,{detail:'capture_not_found'});}
  if(req.method==='GET'&&new RegExp(`^/api/v${legacy?1:2}/captures/[0-9a-f-]+$`).test(path)){statusRequests.push(path);if(controls.statusError)return reply(controls.statusError,{detail:'synthetic_status_error'});const r=[...records.values()].find(x=>(x.receipt.id||x.receipt.capture_id)===path.split('/').at(-1));return r?reply(200,r.receipt):reply(404,{detail:'capture_not_found'});}
  if(req.method!=='POST'||path!==`/api/v${legacy?1:2}/captures`)return reply(404,{detail:'not_found'});
  const chunks=[];let size=0;for await(const c of req){size+=c.length;if(size>2097152){return reply(413,{detail:'too_large'});}chunks.push(c);}const body=Buffer.concat(chunks).toString('utf8');requests.push({path,body,headers:req.headers});
  if(controls.nextStatus){const s=controls.nextStatus;controls.nextStatus=0;return reply(s,{detail:'synthetic_failure'},s===429?{'Retry-After':'2'}:{});}
  let request;try{request=JSON.parse(body);}catch{return reply(422,{detail:'invalid'});}const item=request.items?.[0];if(request.schema_version!==(legacy?1:2)||!item||!caps.destinations.includes(request.requested_destination)||request.sensitivity==='clinical')return reply(422,{detail:'invalid'});
  const old=records.get(request.capture_id);if(old&&old.body!==body)return reply(409,{detail:'conflict'});
  let r=old?.receipt;
  if(!r){const now=new Date().toISOString(), stage=!legacy&&item.handling_intent==='stage', state=stage||request.sensitivity!=='public'?'needs_review':'queued';
    r=legacy?{id:randomUUID(),destination:request.requested_destination,principal:'fixture-principal',items:[{id:randomUUID(),client_id:item.item_id,kind:item.kind,state}]}:{schema:'CaptureStatus/v2',capture_id:randomUUID(),request_key:request.capture_id,destination:request.requested_destination,received_at:now,items:[{item_id:randomUUID(),client_item_id:item.item_id,processing_state:state,handling_intent:item.handling_intent,disposition:stage?'staged':'retained',reference_state:stage?'staged':'not_saved',already_saved:false,publication_state:'unknown',accepted_scope:item.snapshot?.scope||(item.text?'supplied_text':'locator_only'),assessment:{confidence:item.user_assessment?.confidence||'unassessed'},retrieval_state:item.acquisition_policy==='server_if_allowed'?'requested':'not_requested',coverage:null,reason_code:null,native_commit_verified:false,retryable:false,source_version_id:null,delivery_state:'not_released',updated_at:now,payload_available:true,retention:'available',revision:1}]};records.set(request.capture_id,{body,receipt:r});}
  if(controls.loseNext){controls.loseNext=false;return req.socket.destroy();}
  if(controls.malformedReceipt){controls.malformedReceipt=false;return reply(202,{id:r.id||r.capture_id});}
  return reply(202,r,{Location:`/api/v${legacy?1:2}/captures/`+(r.id||r.capture_id)});
 });return {server,records,requests,statusRequests,controls};}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){const legacy=process.argv.includes('--legacy');const {server}=makeMock({legacy});server.listen(8765,'127.0.0.1',()=>console.log(`SYNTHETIC ONLY: http://127.0.0.1:8765 (${legacy?'v1':'canonical-shaped v2 fixture'}). Token: ${TOKEN}. No actual vault or retrieval.`));}
