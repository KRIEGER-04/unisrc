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
