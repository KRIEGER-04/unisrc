const field = id => document.getElementById(id);
let pending, csrf, next, selectedCollection;
let activePage = "overview-page", libraryNext, captureNext;
const selectedStage = new Map();
// randomUUID requires a secure context; getRandomValues is also available on
// explicitly selected private HTTP origins. Keep cryptographic UUIDv4 IDs.
function requestId() {
  const bytes=crypto.getRandomValues(new Uint8Array(16));
  bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
  const h=Array.from(bytes,b=>b.toString(16).padStart(2,"0")).join("");
  return [h.slice(0,8),h.slice(8,12),h.slice(12,16),h.slice(16,20),h.slice(20)].join("-");
}
field("lan-warning").hidden=location.protocol!=="http:"||["127.0.0.1","localhost"].includes(location.hostname);
function scopedPath(path) {
  if(selectedCollection && path.startsWith("/api/v2/") &&
     !path.startsWith("/api/v2/session") && path!=="/api/v2/collections" &&
     !path.startsWith("/api/v2/collections/")) {
    return "/api/v2/collections/"+selectedCollection+path.slice("/api/v2".length);
  }
  return path;
}
async function call(path, body, authorization) {
  const headers = {"Content-Type": "application/json"};
  if (authorization) headers.Authorization = "Bearer " + authorization;
  if (csrf && body !== undefined) headers["X-CSRF-Token"] = csrf;
  const response = await fetch(scopedPath(path), {method: body === undefined ? "GET" : "POST",
    cache:"no-store", credentials:"same-origin", redirect:"error", headers,
    body:body === undefined ? undefined : JSON.stringify(body)});
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : "Request failed (" + response.status + ")");
  return result;
}
function report(fn) {
  return async event => {
    event.preventDefault();
    try { await fn(); } catch (error) { field("status").textContent = error.message; }
  };
}
function append(parent, tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  parent.append(element);
  return element;
}
function button(parent,label,fn) { append(parent,"button",label).onclick=report(fn); }
function link(parent,label,url,download=false) {
  const a=append(parent,"a",label);a.href=scopedPath(url);
  if(download)a.download="";else {a.target="_blank";a.rel="noopener noreferrer";}
  parent.append(document.createTextNode(" "));
  return a;
}


function pretty(panel,value) { panel.replaceChildren(); append(panel,"pre",JSON.stringify(value,null,2)); }
async function overview() { pretty(field("overview"),await call("/api/v2/overview")); }
async function operations(data) {
  data=data||await call("/api/v2/operations");
  const panel=field("ops");
  pretty(panel,data);
  button(panel,"Refresh operations",()=>operations());
  button(panel,"Recover committed file operations (installation-wide)",async()=>{
    await operations(await call("/api/v2/operations/recover",{}));
    field("status").textContent="Recovery executed; pending items are shown above.";
  });
  button(panel,"Reconcile library index",async()=>{
    const result=await call("/api/v2/library/reconcile",{});
    append(panel,"pre",JSON.stringify(result,null,2));
    field("status").textContent=result.indexed+" indexed · "+result.issues.length+" issues";
  });
  for(const item of data.operations.reviews) {
    if(item.action==="promote"&&item.status==="pending"&&item.state==="promoting") {
      button(panel,"Resume promotion "+item.candidate_id,async()=>{
        await reviewAction({...item,revision:item.revision-1},"promote",false,item.request_id);
        await operations();
      });
    }
  }
}
async function settings() {
  const data=await call("/api/v2/settings");
  pretty(field("settings"),{installation_id:data.installation_id,library:data.library,origin:data.origin,lan_http:data.lan_http});
  field("max-items").value=String(data.staging.max_items);
  field("max-bytes").value=String(data.staging.max_bytes);
  pretty(field("tag-vocabulary"),data.tag_vocabulary);
  const panel=field("credentials");panel.replaceChildren();
  for(const credential of data.credentials) {
    const row=append(panel,"section","");
    append(row,"h3",credential.label);
    append(row,"p",credential.role+(credential.collection?" · "+credential.collection:"")+" · "+credential.credential_id+(credential.revoked_at?" · Revoked":" · Active"));
    if(!credential.revoked_at)button(row,"Revoke",async()=>{
      if(!confirm("Revoke this credential and its sessions?"))return;
      await call("/api/v2/settings/credentials/"+credential.credential_id+"/revoke",{});
      await settings();
    });
  }
}
field("staging-limits").onsubmit=report(async()=>{
  await call("/api/v2/settings/staging-limits",{max_items:Number(field("max-items").value),max_bytes:Number(field("max-bytes").value)});
  await settings();field("status").textContent="Staging limits saved.";
});
field("tag-form").onsubmit=report(async()=>{
  const tags=field("tag-input").value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
  await call("/api/v2/settings/tag-vocabulary",{tags,remove:field("tag-change").value==="remove"});
  field("tag-input").value="";await settings();field("status").textContent="Tag vocabulary updated.";
});
function switchCollection(value) {
  if(pending) {
    field("collection-select").value=selectedCollection||"";
    throw Error("Resolve the pending capture before switching collections.");
  }
  location.hash="collection="+encodeURIComponent(value);
  location.reload();
}
field("collection-select").onchange=report(()=>switchCollection(field("collection-select").value));
field("collection-create").onsubmit=report(async()=>{
  if(pending)throw Error("Resolve the pending capture before creating another collection.");
  const result=await call("/api/v2/collections",{id:field("collection-id").value});
  switchCollection(result.id);
});
async function connected(session) {
  csrf=session.csrf;
  field("logout").hidden=session.authentication==="trusted";
  field("trusted-warning").hidden=session.authentication!=="trusted"||["127.0.0.1","localhost"].includes(location.hostname);
  field("token").value="";field("connect").hidden=true;field("dashboard").hidden=false;
  const available=session.collections||[];
  const requested=new URLSearchParams(location.hash.slice(1)).get("collection");
  selectedCollection=available.length===1?available[0]:available.includes(requested)?requested:null;
  const selector=field("collection-select");
  selector.replaceChildren(new Option("Choose collection",""),...available.map(id=>new Option(id,id)));
  selector.options[0].disabled=true;
  selector.value=selectedCollection||"";
  field("collection-picker").hidden=available.length===1;
  field("dashboard-nav").hidden=!selectedCollection;
  field("dest").replaceChildren(...(selectedCollection?[new Option(selectedCollection,selectedCollection)]:[]));
  field("capture").hidden=!selectedCollection;
  if(selectedCollection) await showPage(activePage);
  else {
    for(const p of document.querySelectorAll(".dashboard-page"))p.hidden=true;
    field("status").textContent="Choose a collection to continue.";
  }
}
field("connect").onsubmit=report(async()=>connected(await call("/api/v2/session",{},field("token").value)));
field("logout").onclick=report(async()=>{await call("/api/v2/session/logout",{});location.reload();});
async function showPage(page) {
  if(!selectedCollection)return;
  activePage=page;
  for(const p of document.querySelectorAll(".dashboard-page"))p.hidden=p.id!==page;
  for(const b of document.querySelectorAll("[data-panel]"))b.setAttribute("aria-pressed",String(b.dataset.panel===page));
  if(page==="overview-page")await overview();
  else if(page==="capture-page")await captures();
  else if(page==="staging-page")await list();
  else if(page==="library-page")await library();
  else if(page==="index-page")await indexDashboard(true);
  else if(page==="connectors-page")await connectors();
  else if(page==="consumers-page")await consumers();
  else if(page==="settings-page")await settings();
  else if(page==="operations-page")await operations();
}
for(const b of document.querySelectorAll("[data-panel]"))b.onclick=report(()=>showPage(b.dataset.panel));
async function consumers() {
  const data=await call("/api/v2/consumers");
  const panel=field("consumer-list");panel.replaceChildren();
  for(const item of data.items) {
    const row=append(panel,"section","");
    append(row,"h3",item.name);
    append(row,"p",item.state+" · "+item.backfill+" · "+item.profile);
    append(row,"p","Subscription ID: "+item.id);
    append(row,"p",item.credential_configured?"Token configured":"No token configured");
    append(row,"pre",JSON.stringify(item.counts,null,2));
    const act=async(action)=>{
      if(action==="revoke"&&!confirm("Permanently revoke this subscription? Pending deliveries are canceled. Consumer-owned copies are not deleted."))return;
      await call("/api/v2/consumers/"+item.id+"/actions",{revision:item.revision,action});
      await consumers();
      field("status").textContent="Consumer "+action+" completed.";
    };
    if(item.state!=="revoked") {
      button(row,item.state==="active"?"Pause":"Resume",()=>act(item.state==="active"?"pause":"resume"));
      button(row,"Revoke subscription",()=>act("revoke"));
    }
  }
  if(!data.items.length)append(panel,"p","No consumers configured.");
}
field("consumer-create").onsubmit=report(async()=>{
  await call("/api/v2/consumers",{name:field("consumer-name").value,backfill:field("consumer-backfill").value});
  field("consumer-name").value="";
  await consumers();
});
let connectorKinds=[];
async function connectors() {
  const data=await call("/api/v2/connectors");
  connectorKinds=data.kinds;
  const panel=field("connector-list");panel.replaceChildren();
  field("connector-editor").replaceChildren();
  for(const item of data.items) {
    const row=append(panel,"section","");
    append(row,"h3",item.definition.label||item.id);
    append(row,"p",[item.definition.kind,item.enabled?"Enabled":"Paused",
      item.error_code||item.coverage||"Not polled",item.pending_batch?"Frozen pending batch":null].filter(Boolean).join(" · "));
    append(row,"p","Next due: "+item.due_at+" · Last successful page: "+(item.last_success||"never"));
    append(row,"pre",JSON.stringify(item.counts,null,2));
    button(row,"Edit",()=>connectorEditor(item));
    const act=async(action,digest)=>{const result=await call("/api/v2/connectors/"+item.id+"/actions",
      {revision:item.revision,action,...(digest?{digest}:{})});await connectors();
      field("status").textContent=result.error_code||("Connector "+action+" completed.");};
    button(row,item.enabled?"Pause":"Resume",()=>act(item.enabled?"pause":"resume"));
    button(row,"Run once",()=>act("poll"));
    if(!item.enabled&&item.pending_batch)button(row,"Discard pending batch",async()=>{
      if(confirm("Discard unadmitted frozen inputs without advancing the cursor? Accepted/staged items remain."))await act("discard_pending",item.batch_digest);
    });
  }
  if(!data.items.length)append(panel,"p","No connectors configured.");
}
field("connector-new").onclick=report(()=>connectorEditor(null));
function connectorEditor(item) {
  const panel=field("connector-editor");panel.replaceChildren();
  append(panel,"h3",item?"Edit connector":"Create paused connector");
  const form=append(panel,"form","");
  function labeled(label,tag,value) {
    const l=append(form,"label",label+" ");const el=append(l,tag,"");
    el.setAttribute("aria-label",label);
    if(value!==undefined)el.value=value;
    return el;
  }
  const definition=item?.definition||{};
  const id=labeled("ID","input",definition.id||"");id.required=true;id.disabled=!!item;
  const kind=labeled("Kind","select");
  for(const entry of connectorKinds)kind.append(new Option(entry.label,entry.kind));
  kind.value=definition.kind||connectorKinds[0]?.kind;kind.disabled=!!item;
  const label=labeled("Label","input",definition.label||"");
  const interval=labeled("Interval (seconds)","input",definition.interval_seconds||3600);interval.type="number";interval.min="300";interval.max="604800";
  const mode=labeled("Initial collection","select");
  const days=labeled("Backfill days","input",definition.backfill_days||7);days.type="number";days.min="1";days.max="90";
  const admission=labeled("Admission","select");
  for(const [v,l] of [["stage","Stage"],["auto_save","Save"],["classify","Classify (stages)"]])admission.append(new Option(l,v));
  admission.value=definition.admission_default||"stage";
  const settings=labeled("Provider settings (JSON)","textarea");settings.rows=8;settings.required=true;
  const schema=append(form,"pre","");
  function updateKind(){
    const model=connectorKinds.find(x=>x.kind===kind.value);
    mode.replaceChildren(...model.start_modes.map(v=>new Option(v,v)));
    mode.value=definition.initial_mode||"from_now";mode.disabled=!!item;
    days.disabled=!!item||mode.value!=="backfill";
    const defaults=Object.fromEntries(Object.entries(model.settings_schema.properties||{}).map(([k,v])=>[k,v.default??(v.type==="object"?{}:"")]));
    settings.value=JSON.stringify(item?definition.settings:defaults,null,2);
    schema.textContent=JSON.stringify(model.settings_schema,null,2);
  }
  kind.onchange=updateKind;mode.onchange=()=>{days.disabled=!!item||mode.value!=="backfill";};updateKind();
  append(form,"button","Save connector");
  form.onsubmit=report(async()=>{
    const updated={...definition,collection:selectedCollection,id:id.value,kind:kind.value,label:label.value,interval_seconds:Number(interval.value),
      initial_mode:mode.value,backfill_days:mode.value==="backfill"?Number(days.value):null,
      admission_default:admission.value,settings:JSON.parse(settings.value)};
    await call("/api/v2/connectors/configure",{definition:updated,revision:item?.revision??null});
    await connectors();field("status").textContent="Connector configuration saved.";
  });
}
function chooseInput() {
  const kind=field("kind").value;
  field("capture-content").hidden=kind==="image";
  field("snapshot-locator").hidden=kind!=="snapshot";
  field("image-input").hidden=kind!=="image";
  field("capture-note").disabled=kind==="image";
  field("confidence").disabled=kind==="image";
  if(kind==="image")field("handling").value="stage";
}
field("kind").onchange=chooseInput;
function encodeImage(file) {
  if(!file||file.size>8*1024*1024||!["image/png","image/jpeg"].includes(file.type))throw Error("Select one JPEG or PNG up to 8 MiB.");
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(String(reader.result).split(",",2)[1]);
    reader.onerror=()=>reject(Error("Could not read selected image."));
    reader.readAsDataURL(file);
  });
}
field("capture").onsubmit=report(async()=>{
  const kind=field("kind").value,value=field("content").value;
  let body,path="/api/v2/captures";
  if(kind==="image") {
    const file=field("image-file").files[0];
    const data=await encodeImage(file);
    path="/api/v2/images";
    body={requested_destination:field("dest").value,sensitivity:field("sensitivity").value,
          filename:file.name,media_type:file.type,content_base64:data,handling_intent:field("handling").value,profile:"image"};
  } else {
    if(!value.trim())throw Error("Enter content or a URL.");
    const item={item_id:"entry",kind:"web_capture",handling_intent:field("handling").value,
      user_assessment:{confidence:field("confidence").value}};
    if(kind==="text")Object.assign(item,{text:value,capture_intent:"content_only",acquisition_policy:"none"});
    else if(kind==="snapshot")Object.assign(item,{locator:field("snapshot-url").value,capture_intent:"page",acquisition_policy:"none",
      snapshot:{scope:"article_extract",format:"text",content:value,extractor:"dashboard",extractor_version:"1",truncated:false,warnings:[]}});
    else Object.assign(item,{locator:value,capture_intent:kind==="bookmark"?"bookmark":"url_only",
      acquisition_policy:kind==="bookmark"?"none":"server_if_allowed"});
    body={schema_version:2,requested_destination:field("dest").value,source_channel:"web",
      sensitivity:field("sensitivity").value,context:{user_note:field("capture-note").value||null,tags:[]},items:[item]};
  }
  const binding=JSON.stringify(body);
  // Preserve the exact same envelope/ID for uncertain retries.
  if(!pending||pending.binding!==binding||pending.path!==path)pending={binding,path,id:requestId()};
  const reply=await call(path,{...body,capture_id:pending.id});
  pending=null;
  field("status").textContent="Receipt "+reply.capture_id+" · "+reply.items[0].reference_state;
  field("content").value="";field("capture-note").value="";field("image-file").value="";
  await captures();
});
async function captures(offset=0) {
  const data=await call("/api/v2/captures?"+new URLSearchParams({limit:"25",offset:String(offset)}));
  const panel=field("capture-results");panel.replaceChildren();
  for(const capture of data.items) {
    const item=capture.items[0],row=append(panel,"section","");
    append(row,"h3",capture.capture_id);
    append(row,"p",[item.reference_state,item.processing_state,item.coverage,item.reason_code].filter(Boolean).join(" · "));
    append(row,"p",capture.received_at);
  }
  if(!data.items.length)append(panel,"p","No capture receipts.");
  captureNext=data.next_offset;field("capture-next").hidden=captureNext===null;
}
field("capture-next").onclick=report(()=>captures(captureNext));
async function list(offset=0) {
  const query=new URLSearchParams({limit:"25",offset:String(offset),state:field("state").value});
  const data=await call("/api/v2/staging?"+query);
  const panel=field("results");panel.replaceChildren();selectedStage.clear();updateBulk();
  field("review").replaceChildren();
  field("staging-capacity").textContent=data.capacity.items+" / "+data.capacity.max_items+" candidates · "+
    data.capacity.bytes+" / "+data.capacity.max_bytes+" bytes"+(data.capacity.backpressure?" · Backpressure":"");
  for(const item of data.items) {
    const row=append(panel,"section","");
    const title=item.outputs?.[0]?.metadata?.title||item.input?.locator||item.input?.file?.name||item.candidate_id;
    append(row,"h3",title);
    append(row,"p",[item.state,item.retrieval,"revision "+item.revision].join(" · "));
    if(["inbox","filtered"].includes(item.state)) {
      const check=document.createElement("input");check.type="checkbox";check.setAttribute("aria-label","Select "+item.candidate_id);
      check.onchange=()=>{if(check.checked)selectedStage.set(item.candidate_id,item);else selectedStage.delete(item.candidate_id);updateBulk();};
      row.append(check);
    }
    button(row,"Review "+item.candidate_id,()=>review(item.candidate_id));
  }
  if(!data.items.length)append(panel,"p","No candidates in this view.");
  next=data.next_offset;field("next").hidden=next===null;
}
async function reviewAction(item,action,approval=false,requestId=requestId()) {
  return call("/api/v2/staging/"+item.candidate_id+"/actions",
    {request_id:requestId,revision:item.revision,action,allow_hosted_vision:approval});
}
async function review(id) {
  const item=await call("/api/v2/staging/"+id);
  const panel=field("review");panel.replaceChildren();
  append(panel,"h3","Review "+id);append(panel,"p",item.state+" · "+item.retrieval+" · revision "+item.revision);
  for(const output of item.outputs||[]) {
    append(panel,"h3",output.metadata?.title||output.source_id||"Output");
    if(output.coverage)append(panel,"p","Coverage: "+output.coverage);
    if(output.preview!==undefined)append(panel,"pre",output.preview);
    for(const asset of output.artifacts||[])link(panel,"Download "+asset.name,"/api/v2/staging/"+id+"/artifact?"+
      new URLSearchParams({revision:String(item.revision),role:asset.role,name:asset.name,output:String((item.outputs||[]).indexOf(output)+1)}),true);
  }
  if(item.input)append(panel,"pre",JSON.stringify(item.input,null,2));
  for(const note of item.capture_annotations||[]) {
    append(panel,"p","Human confidence: "+note.confidence);
    if(note.note)append(panel,"pre",note.note);
    if(note.rationale)append(panel,"pre",note.rationale);
  }
  for(const action of ["acquire","refresh","promote","filter","restore","discard"]) {
    const allowed=action==="restore"?item.state==="filtered":action==="discard"?["inbox","filtered"].includes(item.state):
      action==="filter"?item.state==="inbox":item.state==="inbox"&&(action==="acquire"?["unacquired","failed","uncertain"].includes(item.retrieval):item.retrieval==="ready");
    if(!allowed)continue;
    // Retain action ID in the button closure for uncertain-response replay.
    const key=requestId();
    button(panel,action[0].toUpperCase()+action.slice(1),async()=>{
      if(action==="discard"&&!confirm("Permanently discard this private candidate?"))return;
      const hosted=action==="acquire"&&!!item.input?.vision_model;
      if(hosted&&!confirm("Authorize hosted vision for this candidate (one paid call per configured model, including fallbacks)?"))return;
      await reviewAction(item,action,hosted,key);
      await list();field("status").textContent="Review action completed: "+action;
    });
  }
}
function updateBulk() {
  const box=field("bulk");box.replaceChildren();box.hidden=!selectedStage.size;
  if(!selectedStage.size)return;
  append(box,"strong",selectedStage.size+" selected");
  for(const [label,action] of [["Promote selected","promote"],["Filter selected","filter"],["Discard selected","discard"]])button(box,label,async()=>{
    if(!confirm(label+" ("+selectedStage.size+")?"))return;
    let errors=0,completed=0;
    for(const item of selectedStage.values()) {
      try {await reviewAction(item,action);completed++;}catch{errors++;}
    }
    await list();field("status").textContent=completed+" completed"+(errors?" · "+errors+" require review":"");
  });
}
field("filters").onsubmit=report(()=>list());
field("next").onclick=report(()=>list(next));
async function library(offset=0) {
  const data=await call("/api/v2/library/search",{query:field("library-keyword").value||null,
    author:field("library-author").value?[field("library-author").value]:[],
    tags:field("library-tag").value?[field("library-tag").value]:[],
    since:field("library-since").value||null,until:field("library-until").value||null,limit:25,offset});
  const panel=field("library-results");panel.replaceChildren();field("library-detail").replaceChildren();
  for(const row of data.items) {
    const section=append(panel,"section","");
    append(section,"h3",row.metadata.title);
    append(section,"p",[row.kind,row.coverage,row.date_key||"Unknown date",...row.metadata.authors].filter(Boolean).join(" · "));
    button(section,"Versions",()=>libraryDetail(row));
  }
  if(!data.items.length)append(panel,"p","No matching saved sources.");
  if(data.unindexed)append(panel,"p",data.unindexed+" unindexed sources require reconciliation.");
  libraryNext=data.next_offset;field("library-next").hidden=libraryNext===null;
}
field("library-filters").onsubmit=report(()=>library());
field("library-next").onclick=report(()=>library(libraryNext));
field("show-withdrawn").onclick=report(async()=>{
  const data=await call("/api/v2/library/withdrawn");const panel=field("library-results");
  panel.replaceChildren();field("library-detail").replaceChildren();field("library-next").hidden=true;
  for(const item of data.items){const row=append(panel,"section",item.source_id+" · withdrawn");
    button(row,"Plan permanent deletion",()=>deletionPlan("/api/v2/library/"+item.source_id,field("library-detail")));}
  if(!data.items.length)append(panel,"p","No withdrawn sources.");
});
async function libraryDetail(record) {
  const base="/api/v2/library/"+record.source_id;
  const data=await call(base+"/versions");
  const panel=field("library-detail");panel.replaceChildren();
  append(panel,"h3",record.metadata.title);
  if(record.metadata.source_url) {
    const url=new URL(record.metadata.source_url);
    if(["https:","http:"].includes(url.protocol)&&!url.username&&!url.password)link(panel,"Open original",url.href);
  }
  const preview=append(panel,"section","");
  for(const v of data.items) {
    const row=append(panel,"section","");
    append(row,"p",(v.is_current?"Current · ":"Historical · ")+v.accepted_at+" · "+v.version_id+" · "+v.coverage);
    const version=base+"/versions/"+v.version_id;
    button(row,"Read saved content",async()=>{
      const value=await call(version+"/preview");preview.replaceChildren();
      append(preview,"h3","Verified Markdown");append(preview,"pre",value.text);
      if(value.truncated)append(preview,"p","Preview limited to 64 KiB; download for full content.");
    });
    link(row,"Download Markdown",version+"/markdown",true);
    button(row,"Artifacts",async()=>{
      const manifests=await call(version+"/artifacts");preview.replaceChildren();
      for(const asset of manifests.items)link(preview,"Download "+asset.name,version+"/artifact?"+
        new URLSearchParams({role:asset.role,name:asset.name}),true);
    });
  }
  button(panel,"Withdraw access",async()=>{
    if(!confirm("Withdraw normal access? Stored files are retained. This is not deletion."))return;
    await call(base+"/withdraw",{version_id:record.version_id});await library();
    field("status").textContent="Source withdrawn. Files retained.";
  });
  button(panel,"Plan permanent deletion",()=>deletionPlan(base,preview));
  button(panel,"Correct metadata",()=>metadataForm(record,base,preview));
}
async function deletionPlan(base,preview) {
  const plan=await call(base+"/delete-plan");preview.replaceChildren();
  append(preview,"h3","Deletion plan");append(preview,"p",plan.versions.length+" versions · "+
    plan.files.filter(f=>f.action==="delete").length+" exclusive files · "+plan.files.filter(f=>f.action==="preserve").length+" shared files retained");
  append(preview,"pre",JSON.stringify({blockers:plan.blockers,digest:plan.digest,files:plan.files.map(f=>({path:f.path,action:f.action}))},null,2));
  if(plan.can_delete)button(preview,"Confirm exact deletion",async()=>{
    if(!confirm("Permanently remove this source and its exclusively owned files?"))return;
    await call(base+"/delete",{digest:plan.digest});await library();field("status").textContent="Managed source deleted.";
  });
}
function metadataForm(record,base,panel) {
  panel.replaceChildren();append(panel,"h3","Correct metadata");
  const form=append(panel,"form","");
  function input(label,value,area=false) {
    const l=append(form,"label",label+" ");
    const el=append(l,area?"textarea":"input","");
    el.value=value;return el;
  }
  const title=input("Title",record.metadata.title);
  const authors=input("Authors (one per line)",record.metadata.authors.join("\n"),true);
  const tags=input("Tags (one per line)",record.metadata.tags.join("\n"),true);
  const date=input("Published date",record.metadata.published_at||"");
  append(form,"button","Save metadata");
  let previous=null;
  form.onsubmit=report(async()=>{
    const list=el=>el.value.split(/\r?\n/).map(v=>v.trim()).filter(Boolean);
    const body={version_id:record.version_id,title:title.value,authors:list(authors),tags:list(tags),
      published_at:date.value||null,clear_date:!date.value};
    const key=JSON.stringify(body);
    if(!previous||previous.key!==key)previous={key,id:requestId()};
    await call(base+"/metadata",{...body,request_id:previous.id});
    await library();field("status").textContent="Metadata saved.";
  });
}

// Owner-only semantic research dashboard. All model calls are prepared and
// executed by the server's existing bounded worker, never in the browser.
let indexState, indexFormRevision=0, indexTopics=[], indexSignature, indexPollBusy=false;
let indexTopicRevision=null,reviewRevision=null,reviewOffset=0,reviewNext=null,reviewLoaded=false;
let reviewModeRevision=null,reviewSavedMode=null;
const reviewSelected=new Map();
let authorNext=null, dossierNext=null, researchNext=null, researchSelection=null;
const indexEndpoint=action=>"/api/v2/index/"+action;
const linesOf=id=>field(id).value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
const numberOf=id=>Number(field(id).value);
const countOf=n=>Number(n||0).toLocaleString();
function indexTable(panel,headers,rows) {
  panel.replaceChildren();
  if(!rows.length){append(panel,"p","No entries.");return;}
  const table=append(panel,"table",""),head=append(append(table,"thead",""),"tr","");
  for(const label of headers)append(head,"th",label).scope="col";
  const body=append(table,"tbody","");
  for(const row of rows){const tr=append(body,"tr","");for(const value of row)append(tr,"td",String(value??"—"));}
}
function loadIndexConfig() {
  const s=indexState?.schedule;
  indexFormRevision=s?.revision||0;
  if(!s)return;
  field("index-model").value=s.model;
  field("index-authors").value=s.selector.author.join("\n");
  field("index-tags").value=s.selector.tags.join("\n");
  // Other selection fields configured by the CLI must not be silently
  // removed by editing the dashboard's smaller author/tag form.
  field("index-all").checked=!s.selector.author.length&&!s.selector.tags.length&&!s.selector.kind.length&&!s.selector.since&&!s.selector.until;
  for(const [id,value] of [["index-input",s.max_input_tokens],["index-output",s.max_output_tokens],
      ["index-documents",s.max_documents],["index-interval",s.interval_seconds],["index-daily",s.max_batches_per_day]])
    field(id).value=String(value);
  if(!field("dossier-model").value)field("dossier-model").value=s.model;
}
function modelOptions() {
  return {model:field("index-model").value.trim(),max_input_tokens:numberOf("index-input"),
    max_output_tokens:numberOf("index-output")};
}
function batchOptions() {
  const s=indexState?.schedule;
  // Preserve CLI-defined date/kind restrictions while editing an existing
  // configuration. The saved revision fences concurrent owner edits.
  const prior=s&&s.revision===indexFormRevision?s.selector:null;
  return {...modelOptions(),author:linesOf("index-authors"),tags:linesOf("index-tags"),
    kind:prior?.kind||[],since:prior?.since||null,until:prior?.until||null,
    all_sources:field("index-all").checked,max_documents:numberOf("index-documents")};
}
function confirmHosted(model,description) {
  return confirm(description+" in "+selectedCollection+" using "+model+
    "? Selected source text or taxonomy may be sent to the configured hosted provider and incur charges.");
}
async function indexStatus() {
  const s=await call(indexEndpoint("status"));indexState=s;
  const panel=field("index-progress");panel.replaceChildren();
  for(const [label,value] of [["Indexed",s.indexed+" / "+s.active_sources],["Unindexed",s.unindexed],
      ["Partial sources",s.partial_sources],["Pending publication",s.pending_publication],
      ["Stale notes",s.stale_projections],["Topics",s.topics],["Pending reviews",s.pending_review_documents],
      ["Provisional topics",s.provisional_topics],["Failed jobs",s.jobs.failed||0]]) {
    const cell=append(panel,"div","");cell.className="index-metric";
    append(cell,"span",label);append(cell,"strong",String(value));
  }
  const progress=append(panel,"div","");progress.className="index-progress";
  const bar=append(progress,"progress","");bar.max=Math.max(1,s.active_sources);bar.value=s.indexed;
  bar.setAttribute("aria-label","Semantic indexing coverage");
  append(progress,"p",countOf(s.indexed)+" of "+countOf(s.active_sources)+" active sources indexed · "+
    countOf(s.usage.input_tokens)+" reported input tokens · "+countOf(s.usage.output_tokens)+" reported output tokens");
  append(progress,"p",s.usage.priced_batches?s.usage.reported_cost.toLocaleString(undefined,{maximumFractionDigits:6})+
    " reported provider cost across "+s.usage.priced_batches+" priced jobs (not a complete bill).":"No provider cost reported.");
  if(s.catalog_missing)append(progress,"p",s.catalog_missing+" catalog sources require reconciliation.");
  const current=field("index-job");current.replaceChildren();
  append(current,"p",s.running_job?"Running "+s.running_job.kind+" · "+s.running_job.model+" · "+s.running_job.created_at:"No running semantic job.");
  if(s.running_job)button(current,"Cancel current job",async()=>{
    if(!confirm("Fence this job's result? A request already sent may still incur charges."))return;
    await call(indexEndpoint("cancel"),{job_id:s.running_job.id});await indexDashboard(false);
  });
  if(s.publication_intents)append(current,"p","Unfinished publication requires recovery before more indexing.");
  append(current,"p",s.views.enabled?(s.views.complete?"Generated views enabled.":"Generated views require refresh."):"Generated views are disabled.");
  const config=field("index-schedule");config.replaceChildren();
  if(s.schedule){
    const q=s.schedule;
    append(config,"p",(q.enabled?"Active":"Paused")+" · "+q.last_status+" · revision "+q.revision);
    append(config,"p","Scope: "+(q.selector.author.join(", ")||"all authors")+
      (q.selector.tags.length?" · tags "+q.selector.tags.join(", "):"")+
      (q.selector.kind.length?" · kinds "+q.selector.kind.join(", "):"")+
      (q.selector.since?" · since "+q.selector.since:"")+(q.selector.until?" · until "+q.selector.until:""));
    append(config,"p",q.model+" · "+q.attempts_today+"/"+q.max_batches_per_day+" attempted batches on "+(q.usage_day||"no usage day"));
    if(q.due_at)append(config,"p","Next check: "+q.due_at);
    button(config,q.enabled?"Pause indexing":"Resume indexing",async()=>{
      if(!q.enabled&&!confirmHosted(q.model,"Resume automatic indexing of the saved source scope"))return;
      await call(indexEndpoint("control"),{revision:q.revision,action:q.enabled?"pause":"resume",allow_hosted:!q.enabled});
      await indexDashboard(false);
      // This control changed the revision but not the selection. If the
      // form had a different saved revision, require an explicit reload.
      if(indexFormRevision===q.revision)indexFormRevision=indexState.schedule.revision;
    });
    field("index-config").querySelector("button[type=submit]").disabled=q.enabled;
  }else append(config,"p","No automatic schedule configured.");
  indexTable(field("index-history"),["Kind","Model","State","Started","Input / output","Error"],s.recent_jobs.map(j=>
    [j.kind,j.model,j.state,j.created_at,(j.input_tokens??"—")+" / "+(j.output_tokens??"—"),j.error_code||"—"]));
  updateReviewStatus(s);
  return s;
}
async function authorCoverage(offset=0) {
  const data=await call(indexEndpoint("authors")+"?limit=50&offset="+offset);
  indexTable(field("index-author-coverage"),["Author","Indexed / total","Unindexed","Failed unindexed","Stale notes"],
    data.items.map(a=>[a.display,a.indexed+" / "+a.sources,a.unindexed,a.failed_unindexed,a.stale_projections]));
  authorNext=data.next_offset;field("index-authors-next").hidden=authorNext===null;
}
function renderIndexTopics() {
  const panel=field("index-topics");panel.replaceChildren();
  const q=field("index-topic-filter").value.trim().toLowerCase();
  const topics=indexTopics.filter(t=>!q||[t.path,t.label,t.description,...t.aliases].some(x=>x.toLowerCase().includes(q)));
  append(panel,"p",topics.length+" matching topics"+(topics.length>100?" · showing first 100; narrow the filter":""));
  for(const topic of topics.slice(0,100)) {
    const row=append(panel,"section","");
    append(row,"h3",topic.label);
    append(row,"p",topic.path+" · "+(topic.provisional?"Provisional · "+topic.pending_sources+" pending sources":topic.direct_sources+" direct sources"));
    append(row,"p",topic.description);
    if(topic.aliases.length)append(row,"p","Aliases: "+topic.aliases.join(", "));
    if(!topic.provisional)button(row,"Use topic",()=>{
      field("research-topic").value=topic.path;field("dossier-topic").value=topic.path;
      field("research-author").value=linesOf("index-authors").length===1?linesOf("index-authors")[0]:"";
      field("dossier-author").value=field("research-author").value;
      if(!field("dossier-model").value)field("dossier-model").value=field("index-model").value;
    });
  }
}
async function taxonomyPanel() {
  const data=await call(indexEndpoint("topics"));indexTopics=data.items;indexTopicRevision=data.revision;renderIndexTopics();
  const proposals=await call(indexEndpoint("proposals"));
  const panel=field("index-proposals");panel.replaceChildren();
  const names=new Map(indexTopics.map(t=>[t.id,t.path]));
  for(const item of proposals.items) {
    const row=append(panel,"section","");append(row,"h3",item.stale?"Stale merge proposal":"Review merge proposal");
    for(const merge of item.merges)append(row,"p",(names.get(merge.source_id)||merge.source_id)+" → "+
      (names.get(merge.target_id)||merge.target_id)+": "+merge.reason);
    const act=async action=>{
      if(!confirm((action==="apply"?"Apply the exact reviewed topic merges":"Discard this proposal")+"?"))return;
      await call(indexEndpoint("proposal"),{proposal_id:item.proposal_id,digest:item.digest,action});
      await indexDashboard(false);
    };
    if(!item.stale)button(row,"Apply reviewed merges",()=>act("apply"));
    button(row,"Discard proposal",()=>act("discard"));
  }
}
async function dossierPanel(offset=0) {
  const data=await call(indexEndpoint("dossiers")+"?limit=50&offset="+offset);
  const panel=field("index-dossiers");panel.replaceChildren();
  for(const item of data.items) {
    const row=append(panel,"section","");
    append(row,"h3",item.topic+(item.author?" · "+item.author:" · all authors"));
    append(row,"p",item.state+(item.usable?"":" · evidence changed; synthesis hidden")+" · "+item.model+
      " · "+item.source_count+" input sources"+(item.current_source_count!==undefined?" / "+item.current_source_count+" current":""));
    if(item.usable)button(row,"Read cached synthesis",()=>dossierDetail(item.job_id));
    button(row,"Select for regeneration",()=>{
      field("dossier-topic").value=item.topic;field("dossier-author").value=item.author||"";
      field("dossier-model").value=item.model;
    });
  }
  if(!data.items.length)append(panel,"p","No cached syntheses yet.");
  dossierNext=data.next_offset;field("index-dossiers-next").hidden=dossierNext===null;
}
async function dossierDetail(job) {
  const value=await call(indexEndpoint("dossiers/"+job)),panel=field("dossier-detail");
  panel.replaceChildren();
  append(panel,"h3","Cached synthesis");append(panel,"p",value.cache.state+" · "+value.cache.model);
  if(!value.synthesis){append(panel,"p","Evidence changed. Regenerate this dossier.");return;}
  const sources=new Map(value.sources.map(s=>[s.version_id,s]));
  const headings={overview:"Overview",arguments:"Principal arguments and mechanisms",
    development:"Developments over time",contradictions:"Contradictions and qualifications"};
  for(const [key,label] of Object.entries(headings)){
    if(!value.synthesis[key].length)continue;
    append(panel,"h3",label);
    for(const claim of value.synthesis[key]){
      const p=append(panel,"p",claim.text+" ");
      for(const vid of claim.versions){const s=sources.get(vid);if(s)link(p,s.title,
        "/api/v2/library/"+s.source_id+"/versions/"+s.version_id+"/markdown",true);}
    }
  }
}

// Taxonomy entries are cached in indexTopics (at most 2048 definitions).
// Search, dropdown selection and tag editing make no requests per keystroke.
function updateReviewStatus(s) {
  field("semantic-review-status").textContent=s.pending_review_documents+" documents awaiting review · "+
    s.provisional_topics+" provisional topics"+(reviewRevision!==null&&reviewRevision!==s.taxonomy_revision?
      " · Review queue changed; refresh before saving.":"");
  // Preserve an unsaved mode choice during polling, but never use a stale revision.
  const mode=field("semantic-review-mode");
  if(reviewSavedMode===null||mode.value===reviewSavedMode){
    mode.value=s.review_mode;reviewSavedMode=s.review_mode;reviewModeRevision=s.taxonomy_revision;
  }
}
function topicMatches(t,q) {
  return !q||[t.path,t.label,...t.aliases].some(v=>v.toLowerCase().includes(q));
}
function topicPicker(parent,{allowNew=false,filter=()=>true,placeholder="Find a tag…",label="Select tag"}={},onPick) {
  const bar=append(parent,"div","");bar.className="toolbar";
  const input=append(bar,"input","");input.type="search";input.placeholder=placeholder;input.maxLength=240;
  input.setAttribute("aria-label",placeholder);
  const select=append(bar,"select","");select.setAttribute("aria-label",label);
  let matches=[];
  function options(){
    const q=input.value.trim().replace(/^#/,"").toLowerCase();
    matches=indexTopics.filter(t=>filter(t)&&topicMatches(t,q));
    const prior=select.value;select.replaceChildren();
    const first=append(select,"option",matches.length?matches.length+" matching tags"+(matches.length>100?" · first 100; type to narrow":""):"No matching tags");first.value="";
    for(const t of matches.slice(0,100)){
      const opt=append(select,"option",t.path+(t.provisional?" (provisional)":""));opt.value=t.path;
    }
    if(matches.some(t=>t.path===prior))select.value=prior;
  }
  const pick=async()=>{
    const value=input.value.trim().replace(/^#/,"").toLowerCase();
    let tag=select.value;
    if(!tag&&value){
      const byPath=matches.find(t=>t.path===value);
      const exact=matches.filter(t=>[t.label,...t.aliases].some(s=>s.toLowerCase()===value));
      if(byPath)tag=byPath.path;
      else if(exact.length===1)tag=exact[0].path;
      else if(exact.length>1)throw Error("Choose the exact tag from the dropdown.");
      else if(allowNew&&/^[a-z0-9]+(?:-[a-z0-9]+)*(?:\/[a-z0-9]+(?:-[a-z0-9]+)*)*$/.test(value))tag=value;
    }
    if(!tag)throw Error(allowNew?"Select a tag or enter a lowercase hierarchical path.":"Select an existing tag.");
    await onPick(tag);input.value="";options();
  };
  input.oninput=()=>{select.value="";options();};
  select.onchange=()=>{if(select.value)input.value=select.value;};
  input.onkeydown=e=>{if(e.key==="ArrowDown"){e.preventDefault();select.focus();}
    if(e.key==="Enter"){e.preventDefault();report(pick)(e);}};
  button(bar,allowNew?"Add / create tag":label,pick);
  options();
  return {input,select};
}
function reviewInput(parent,label,value,limit) {
  const wrap=append(parent,"label",label+" "),input=append(wrap,"input","");
  input.value=value;input.maxLength=limit;
  return input;
}
async function reviewMutation(action,body) {
  const result=await call(indexEndpoint(action),{revision:reviewRevision,...body});
  await indexDashboard(false);await reviewPanel(0);
  const pub=result.publication;
  field("status").textContent="Review saved"+(pub?
    " · "+(pub.published??0)+" published · "+(pub.pending??0)+" awaiting publication"+
    ((pub.error_code||pub.failures?.length)?" · publication needs attention":""):"");
}
function renderReviewTopicPicker() {
  const picker=field("semantic-review-topic-picker"),detail=field("semantic-review-topic-detail");
  picker.replaceChildren();detail.replaceChildren();
  if(!indexTopics.some(t=>t.provisional)){
    append(picker,"p","No provisional topics.");return;
  }
  topicPicker(picker,{filter:t=>t.provisional,placeholder:"Find a provisional topic…",label:"Resolve topic"},path=>{
    const t=indexTopics.find(x=>x.path===path&&x.provisional);
    if(!t)throw Error("Topic changed; refresh the queue.");
    detail.replaceChildren();append(detail,"h4",t.path+" · "+t.pending_sources+" pending sources");
    append(detail,"p","Approval affects every matching review-new document. Review-all assignments remain pending.");
    const editedPath=reviewInput(detail,"Path",t.path,240);
    const editedLabel=reviewInput(detail,"Label",t.label,160);
    const editedDescription=reviewInput(detail,"Description",t.description,1024);
    const aliasesLabel=append(detail,"label","Aliases (one per line) "),aliases=append(aliasesLabel,"textarea","");
    aliases.rows=3;aliases.value=t.aliases.join("\n");
    button(detail,"Rename / approve globally",async()=>{
      if(!confirm("Approve this definition and necessary ancestors globally? Review-new assignments will be committed."))return;
      await reviewMutation("review-topic",{topic_id:t.id,action:"approve",path:editedPath.value.trim(),
        label:editedLabel.value.trim(),description:editedDescription.value.trim(),
        aliases:aliases.value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean)});
    });
    const hasChildren=indexTopics.some(x=>x.path.startsWith(t.path+"/"));
    if(hasChildren){append(detail,"p","Resolve child topics before merging or rejecting this parent. Rename / approve can move its subtree.");return;}
    topicPicker(detail,{filter:x=>x.id!==t.id,placeholder:"Find replacement topic…",label:"Merge into selected topic"},async target=>{
      const replacement=indexTopics.find(x=>x.path===target);
      if(!replacement)throw Error("Choose an existing replacement.");
      if(!confirm("Map every proposal of "+t.path+" to "+target+"?"))return;
      await reviewMutation("review-topic",{topic_id:t.id,action:"merge",target_id:replacement.id});
    });
    button(detail,"Reject topic globally",async()=>{
      if(!confirm("Remove this proposed topic from every document and section?"))return;
      await reviewMutation("review-topic",{topic_id:t.id,action:"reject"});
    });
  });
}
function documentEdit(item,tags) {
  return {source_id:item.source_id,version_id:item.version_id,job_id:item.job_id,tags:[...tags].sort()};
}
function updateReviewBulk(){
  const panel=field("semantic-review-bulk");panel.replaceChildren();
  append(panel,"span",reviewSelected.size+" selected");
  if(reviewSelected.size)button(panel,"Save / approve selected documents",async()=>{
    if(!confirm("Commit the selected documents' edited tag sets and globally approve their selected provisional topics?"))return;
    await reviewMutation("review-documents",{edits:[...reviewSelected.values()].map(x=>documentEdit(x.item,x.tags))});
  });
}
async function reviewPanel(offset=0) {
  const params=new URLSearchParams({limit:"20",offset:String(offset),pending:field("semantic-review-scope").value,
    query:field("semantic-review-query").value.trim()});
  let data=await call(indexEndpoint("reviews")+"?"+params);
  // Keep the full taxonomy and the review list on one revision. An editor
  // holding an earlier revision is fenced even if a poll updates the cache.
  if(indexTopicRevision!==data.revision||indexState?.taxonomy_revision!==data.revision){
    await indexStatus();await taxonomyPanel();
    data=await call(indexEndpoint("reviews")+"?"+params);
    if(indexTopicRevision!==data.revision||indexState.taxonomy_revision!==data.revision)throw Error("Index changed during review load; refresh again.");
  }
  reviewRevision=data.revision;reviewOffset=offset;reviewNext=data.next_offset;reviewLoaded=true;
  updateReviewStatus({...indexState,...data,taxonomy_revision:data.revision});
  renderReviewTopicPicker();reviewSelected.clear();updateReviewBulk();
  const panel=field("semantic-review-documents");panel.replaceChildren();
  for(const item of data.items){
    const row=append(panel,"section",""),tags=new Set([...item.approved,...item.pending]);
    const selectLabel=append(row,"label","Select document "),check=append(selectLabel,"input","");check.type="checkbox";
    check.onchange=()=>{if(check.checked)reviewSelected.set(item.source_id,{item,tags});
      else reviewSelected.delete(item.source_id);updateReviewBulk();};
    append(row,"h4",item.title);
    append(row,"p",[item.date_key,...item.authors,item.mode||"Committed"].filter(Boolean).join(" · "));
    append(row,"p",item.summary);
    const version="/api/v2/library/"+item.source_id+"/versions/"+item.version_id;
    const preview=append(row,"div","");preview.hidden=true;
    button(row,"Read source",async()=>{
      if(!preview.hidden){preview.hidden=true;return;}
      const value=await call(version+"/preview");
      preview.replaceChildren();append(preview,"pre",value.text);
      if(value.truncated)append(preview,"p","Preview limited to 64 KiB; download for full text.");
      preview.hidden=false;
    });
    link(row,"Download accepted Markdown",version+"/markdown",true);
    const chosen=append(row,"div","");chosen.className="toolbar";
    function render(){
      chosen.replaceChildren();
      for(const tag of [...tags].sort()){
        const t=indexTopics.find(x=>x.path===tag);
        const chip=append(chosen,"span",tag+(t?.provisional?" (provisional)":item.pending.includes(tag)?" (pending assignment)":
          !item.approved.includes(tag)?" (edited)":" (approved)")+" ");
        chip.className="semantic-tag-chip";
        button(chip,"Remove",()=>{tags.delete(tag);render();});
        chip.lastElementChild.setAttribute("aria-label","Remove "+tag);
      }
      if(!tags.size)append(chosen,"span","No semantic tags selected.");
    }
    render();
    topicPicker(row,{allowNew:true,placeholder:"Search existing tags or type a new path…"},tag=>{tags.add(tag);render();});
    button(row,"Save / approve document tags",async()=>{
      if(!confirm("Save this exact semantic tag set? Selected provisional definitions will be approved globally."))return;
      await reviewMutation("review-documents",{edits:[documentEdit(item,tags)]});
    });
  }
  if(!data.items.length)append(panel,"p","No documents in this review view.");
  field("semantic-review-prev").hidden=offset===0;
  field("semantic-review-next").hidden=reviewNext===null;
}
field("semantic-review-mode-form").onsubmit=report(async()=>{
  const mode=field("semantic-review-mode").value;
  await call(indexEndpoint("review-mode"),{revision:reviewModeRevision,mode});
  reviewSavedMode=null;await indexDashboard(false);await reviewPanel();
  field("status").textContent="Review mode saved. Existing proposals are unchanged.";
});
field("semantic-review-filter").onsubmit=report(()=>reviewPanel(0));
field("semantic-review-prev").onclick=report(()=>reviewPanel(Math.max(0,reviewOffset-20)));
field("semantic-review-next").onclick=report(()=>reviewPanel(reviewNext));

function signature(s) {
  return JSON.stringify([s.taxonomy_revision,s.active_sources,s.indexed,s.published,s.pending_taxonomy_proposals,
    s.pending_review_documents,s.provisional_topics,s.review_mode,
    s.running_job?.id,s.jobs,s.recent_jobs[0]?.id,s.recent_jobs[0]?.state]);
}
async function indexDashboard(load=false) {
  const s=await indexStatus(),nextSignature=signature(s);
  if(indexSignature!==nextSignature)field("dossier-detail").replaceChildren();
  indexSignature=nextSignature;
  if(load)loadIndexConfig();
  await Promise.all([authorCoverage(),taxonomyPanel(),dossierPanel()]);
  if(!reviewLoaded)await reviewPanel();
}
field("index-refresh").onclick=report(async()=>{await indexDashboard(false);await reviewPanel();});
field("index-load-config").onclick=report(async()=>{await indexStatus();loadIndexConfig();});
field("index-authors-next").onclick=report(()=>authorCoverage(authorNext));
field("index-dossiers-next").onclick=report(()=>dossierPanel(dossierNext));
field("index-topic-filter").oninput=renderIndexTopics;
field("index-config").onsubmit=report(async()=>{
  await call(indexEndpoint("schedule"),{...batchOptions(),revision:indexFormRevision,interval_seconds:numberOf("index-interval"),
    max_batches_per_day:numberOf("index-daily"),allow_hosted:false});
  await indexDashboard(true);field("status").textContent="Paused indexing schedule saved.";
});
field("index-build").onclick=report(async()=>{
  if(!field("index-config").reportValidity())return;
  const body=batchOptions();if(!confirmHosted(body.model,"Index one selected batch"))return;
  const result=await call(indexEndpoint("build"),{...body,allow_hosted:true});await indexDashboard(false);
  field("status").textContent=result.state==="idle"?"No eligible batch; inspect blocked or unindexed sources.":"Indexing batch started.";
});
field("index-publish").onclick=report(async()=>{
  const result=await call(indexEndpoint("publish"),{limit:128});await indexDashboard(false);
  field("status").textContent=result.published+" published · "+result.pending+" pending · "+result.failures.length+" failures";
});
field("index-views").onclick=report(async()=>{await call(indexEndpoint("views"),{});await indexDashboard(false);
  field("status").textContent="Generated author and topic views refreshed.";});
field("index-consolidate").onclick=report(async()=>{
  const body=modelOptions();if(!body.model)throw Error("Specify an indexing model first.");
  if(!confirmHosted(body.model,"Propose equivalent-topic merges using taxonomy only"))return;
  const result=await call(indexEndpoint("consolidate"),{...body,allow_hosted:true});await indexDashboard(false);
  field("status").textContent=result.state==="idle"?"Fewer than two topics.":"Taxonomy review job started.";
});
field("dossier-form").onsubmit=report(async()=>{
  const body={topic:field("dossier-topic").value.trim(),author:field("dossier-author").value.trim()||null,
    model:field("dossier-model").value.trim(),max_input_tokens:numberOf("dossier-input"),max_output_tokens:numberOf("dossier-output")};
  if(!confirmHosted(body.model,"Reuse a matching dossier or synthesize its original sources"))return;
  const result=await call(indexEndpoint("dossier"),{...body,allow_hosted:true});
  await indexDashboard(false);
  if(result.state==="cached"){await dossierDetail(result.cache.job_id);field("status").textContent="Dossier reused without inference.";}
  else field("status").textContent="Dossier synthesis started.";
});
function researchFilters() {
  return {query:field("research-query").value.trim()||null,
    author:field("research-author").value.trim()?[field("research-author").value.trim()]:[],
    topics:field("research-topic").value.trim()?[field("research-topic").value.trim()]:[],
    since:field("research-since").value.trim()||null,until:field("research-until").value.trim()||null};
}
function showResearchCoverage(value) {
  field("research-coverage").textContent=value?
    value.indexed+" / "+value.sources+" scoped sources indexed · "+value.unindexed+" unindexed · "+value.partial+" partial":"";
}
async function researchSearch(offset=0) {
  if(offset===0)researchSelection=researchFilters();
  const response=await call("/api/v2/research/search",{...researchSelection,limit:25,offset});
  const data=response.result,panel=field("research-results");panel.replaceChildren();
  showResearchCoverage(data.semantic_coverage);
  for(const item of data.items){
    const row=append(panel,"section","");append(row,"h3",item.metadata.title);
    append(row,"p",[item.date_key,...item.metadata.authors,item.coverage].filter(Boolean).join(" · "));
    if(item.semantic_summary)append(row,"p","Summary: "+item.semantic_summary);
    if(item.semantic_tags.length)append(row,"p",item.semantic_tags.join(" · "));
    link(row,"Download original Markdown","/api/v2/library/"+item.source_id+"/versions/"+item.version_id+"/markdown",true);
  }
  if(!data.items.length)append(panel,"p","No matching saved sources.");
  researchNext=data.next_offset;field("research-next").hidden=researchNext===null;
}
field("research-form").onsubmit=report(()=>researchSearch());
field("research-next").onclick=report(()=>researchSearch(researchNext));
field("research-export").onclick=report(async()=>{
  if(!field("research-form").reportValidity())return;
  const data=(await call("/api/v2/research/export",{...researchFilters(),tokens:numberOf("research-tokens")})).result;
  showResearchCoverage(data.semantic_coverage);
  const url=URL.createObjectURL(new Blob([data.markdown],{type:"text/markdown;charset=utf-8"}));
  try{
    const a=document.createElement("a");a.href=url;a.download="docsrc-"+selectedCollection+"-corpus.md";
    document.body.append(a);a.click();a.remove();
  }finally{setTimeout(()=>URL.revokeObjectURL(url),1000);}
  field("status").textContent=data.sources+" sources · "+data.estimated_tokens+" estimated tokens · "+
    (data.omitted_sources===null?data.omitted+" omitted entries":data.omitted_sources+" omitted sources");
});
setInterval(async()=>{
  if(activePage!=="index-page"||!selectedCollection||indexPollBusy||document.hidden)return;
  indexPollBusy=true;
  try{
    const s=await indexStatus(),nextSignature=signature(s);
    if(nextSignature!==indexSignature){
      indexSignature=nextSignature;await Promise.all([authorCoverage(),taxonomyPanel(),dossierPanel()]);
      // Never keep displaying a cached text panel after its source set may
      // have changed. Reopen from the current cache list.
      field("dossier-detail").replaceChildren();
    }
  }catch(error){field("status").textContent=error.message;}
  finally{indexPollBusy=false;}
},3000);

chooseInput();
async function startDashboard() {
  try { await connected(await call("/api/v2/session")); return; } catch {}
  try {
    const access=await call("/api/v2/access");
    if(access.authentication==="trusted") await connected(await call("/api/v2/session",{}));
    else field("connect").hidden=false;
  } catch(error) {
    field("status").textContent=error.message;
    field("connect").hidden=false;
  }
}
void startDashboard();
