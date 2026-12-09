const field = id => document.getElementById(id);
let profile, pending, csrf, next;
let activePage = "capture-page", libraryNext, connectorData;
const selectedStage = new Map();
async function call(path, body, authorization) {
  const headers = {"Content-Type": "application/json"};
  if (authorization) headers.Authorization = "Bearer " + authorization;
  if (csrf && body !== undefined) headers["X-CSRF-Token"] = csrf;
  const response = await fetch(path, {method: body === undefined ? "GET" : "POST",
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
async function list(after) {
  const query = new URLSearchParams({limit:"25"});
  for (const id of ["destination","state","disposition"]) if(field(id).value) query.set(id,field(id).value);
  if (after) query.set("after",after);
  const data = await call("/api/v2/captures?" + query);
  const panel = field("results"); panel.replaceChildren();
  selectedStage.clear(); updateBulk();
  field("review").replaceChildren();
  for (const capture of data.captures) for (const item of capture.items) {
    if (field("state").value && item.processing_state !== field("state").value ||
        field("disposition").value && item.disposition !== field("disposition").value) continue;
    const row=append(panel,"section","");
    append(row,"p",[capture.destination,item.item_id,item.disposition,item.processing_state,item.reference_state,
      item.coverage,item.reason_code,"delivery " + item.delivery_state].filter(Boolean).join(" · "));
    if (!profile.review.includes(capture.destination) || item.retention === "deleted") continue;
    if (item.disposition === "staged" && item.revision && item.processing_state === "needs_review") {
      const check = document.createElement("input"); check.type="checkbox";
      check.setAttribute("aria-label","Select staged "+item.item_id);
      check.onchange=()=>{if(check.checked) selectedStage.set(item.item_id,item.revision);else selectedStage.delete(item.item_id);updateBulk();};
      row.prepend(check);
    }
    if (["staged","filtered"].includes(item.disposition) && item.revision && item.processing_state==="needs_review")
      button(row,"Discard",async()=>{if(confirm("Discard this staged input? It will not be saved.")) await action("delete");});
    async function action(name) {
      await call("/api/v2/items/"+item.item_id+"/actions",{action:name,revision:item.revision});
      await refresh();
    }
    const failed = item.processing_state === "failed" && item.payload_available;
    if ((item.processing_state === "needs_review" || failed) && item.disposition !== "filtered") {
      const label = failed ? "Inspect failed capture " : item.disposition === "staged" ? "Review staged " : "Review ";
      button(row,label + item.item_id, async () => {
        const payload=await call("/api/v2/items/"+item.item_id+"/review");
        const detail=field("review");detail.replaceChildren();
        if(payload.metadata?.metadata?.title) append(detail,"strong",payload.metadata.metadata.title);
        if(payload.locator) append(detail,"p",payload.locator);
        append(detail,"pre",payload.preview);
        if(payload.preview_truncated) append(detail,"p","Showing the first 64 KiB.");
        if(payload.context?.user_note?.trim()) {
          append(detail,"strong","Why saved (private, applies to every item in this submission)");
          append(detail,"pre",payload.context.user_note);
        }
        if(item.revision) for(const assessment of await call("/api/v2/items/"+item.item_id+"/assessments"))
          append(detail,"p",[assessment.assessor,assessment.confidence,assessment.rationale].filter(Boolean).join(" · "));
        if (item.disposition === "staged") {
          button(detail,"Promote",()=>action("promote"));
          button(detail,"Archive",()=>action("filter"));
        } else if (!failed) {
          button(detail,"Approve for reference library",async()=>{
            await call("/api/v1/review/"+item.item_id,{action:"approve_reference"});await refresh();
          });
        }
      });
    }
    if (item.disposition === "filtered") button(row,"Restore",()=>action("restore"));
    if (item.retryable) button(row,"Retry",()=>action("retry"));
    if (item.processing_state === "needs_reconciliation" && item.revision) button(row,"Check native receipt",()=>action("reconcile"));
  }
  next=data.next;
  field("next").hidden=!next;
}
async function messages(recipient, panel, after=0) {
  const data=await call("/api/v1/messages?"+new URLSearchParams({recipient,after,limit:20}));
  panel.replaceChildren();append(panel,"h3",recipient+" · "+data.unread+" unread");
  for (const m of data.messages) {
    const p=append(panel,"p",m.body.title+" ");
    for (const action of (m.read_at?["dismiss"]:["read","dismiss"])) {
      button(p,action==="read"?"Mark read":"Dismiss",async()=>{
        await call("/api/v1/messages/"+encodeURIComponent(recipient)+"/"+m.seq+"/"+action,{});
        await messages(recipient,panel,after);
      });
    }
  }
  if (data.messages.length===20) button(panel,"Next messages",()=>messages(recipient,panel,data.next));
}
async function refresh() {
  await list();
  const ops=field("ops");ops.replaceChildren();
  if (profile.review.length) {
    const data=await call("/api/v2/operations");
    append(ops,"h2","Operations");
    append(ops,"p","Worker health: "+data.worker_health);
    for(const q of data.queues) append(ops,"p",[q.destination,q.disposition,q.state,q.items].join(" · "));
    for(const w of data.workers) append(ops,"p",w.destination+" · "+w.worker+" · "+w.health+" · active leases "+w.active+" · last registration "+(w.last_success||"unknown"));
    for(const s of data.schedules) append(ops,"p",[s.id,s.paused?"paused":"scheduled",s.coverage||"unknown",s.last_success||"no recorded success"].join(" · "));
  }
  const inbox=field("inbox");inbox.replaceChildren();
  if(profile.inbox.length) append(inbox,"h2","Messages");
  for(const recipient of profile.inbox) await messages(recipient,append(inbox,"section",""));
}
async function connected(session) {
  csrf=session.csrf;profile=await call("/api/v1/client");
  field("token").value="";field("connect").hidden=true;field("dashboard").hidden=false;
  field("dest").replaceChildren(...profile.submit.map(id=>new Option(id,id)));
  field("destination").replaceChildren(new Option("All",""),...Array.from(new Set([...profile.submit,...profile.review])).map(id=>new Option(id,id)));
  field("capture").hidden=!profile.submit.length;
  for(const e of document.querySelectorAll(".review-only")) e.hidden=!profile.review.length;
  field("library-destination").replaceChildren(new Option("All",""),...profile.review.map(id=>new Option(id,id)));
  await refresh();
}
field("connect").onsubmit=report(async()=>connected(await call("/api/v2/session",{},field("token").value)));
field("logout").onclick=report(async()=>{await call("/api/v2/session/logout",{});location.reload();});
field("filters").onsubmit=report(refresh);
field("next").onclick=report(()=>list(next));
field("capture").onsubmit=report(async()=>{
  const kind=field("kind").value, value=field("content").value;
  const entry={item_id:"entry",handling_intent:field("handling").value,
    ...(kind==="text"?{text:value}:{locator:value,capture_intent:kind==="bookmark"?"bookmark":"url_only"}),
    ...(field("confidence").value==="unassessed"?{}:{user_assessment:{confidence:field("confidence").value}})};
  const body={schema_version:2,requested_destination:field("dest").value,source_channel:"web",sensitivity:field("sensitivity").value,items:[entry]};
  const binding=JSON.stringify(body);
  if (!pending || pending.binding!==binding) pending={binding,id:crypto.randomUUID()};
  const reply=await call("/api/v2/captures",{...body,capture_id:pending.id});
  pending=null;field("status").textContent="Receipt "+reply.capture_id;field("content").value="";await refresh();
});
call("/api/v2/session").then(connected).catch(()=>{});


function updateBulk() {
  const box=field("bulk");box.replaceChildren();box.hidden=!selectedStage.size;
  if(!selectedStage.size)return;
  append(box,"strong",selectedStage.size+" selected");
  for(const [label,action] of [["Save selected","promote"],["Discard selected","delete"]]) button(box,label,async()=>{
    if(!confirm(label+" ("+selectedStage.size+")?"))return;
    const items=[...selectedStage];let errors=0;
    for(const [id,revision] of items) {
      try {await call("/api/v2/items/"+id+"/actions",{action,revision});} catch {errors++;}
    }
    await refresh();field("status").textContent=(items.length-errors)+" completed"+(errors?" · "+errors+" require review":"");
  });
}

async function showPage(page) {
  activePage=page;
  for(const p of document.querySelectorAll(".dashboard-page"))p.hidden=p.id!==page;
  for(const b of document.querySelectorAll("[data-panel]"))b.setAttribute("aria-pressed",String(b.dataset.panel===page));
  if(page==="library-page")await library();
  else if(page==="connectors-page")await connectors();
  else await refresh();
}
for(const b of document.querySelectorAll("[data-panel]"))b.onclick=report(()=>showPage(b.dataset.panel));

function link(parent,label,url,download=false) {
  const a=append(parent,"a",label);a.href=url;
  if(download)a.download="";else {a.target="_blank";a.rel="noopener noreferrer";}
  parent.append(document.createTextNode(" "));
  return a;
}

async function library(after) {
  const query=new URLSearchParams({limit:"25",order:field("library-order").value});
  for(const [key,id] of [["destination","library-destination"],["connector","library-connector"],["keyword","library-keyword"]])
    if(field(id).value.trim())query.set(key,field(id).value.trim());
  if(after)query.set("after",after);
  const result=await call("/api/v2/library?"+query);
  const panel=field("library-results");panel.replaceChildren();field("library-detail").replaceChildren();
  if(!result.records.length)append(panel,"p","No matching saved sources.");
  for(const r of result.records) {
    const row=append(panel,"section","");
    append(row,"h3",r.metadata?.title||r.classification?.title||r.external_id);
    append(row,"p",[r.metadata?.author||r.classification?.author,r.namespace,r.destination,r.registered_at,
      r.connectors.join(", "),r.version_count+" version(s)",r.classification?.coverage].filter(Boolean).join(" · "));
    if(r.url)link(row,"Open original",r.url);
    button(row,"Inspect saved source",()=>libraryDetail(r));
  }
  libraryNext=result.next;field("library-next").hidden=!libraryNext;
}
field("library-filters").onsubmit=report(()=>library());
field("library-next").onclick=report(()=>library(libraryNext));

async function libraryDetail(record) {
  const data=await call("/api/v2/library/"+record.id);
  const panel=field("library-detail");panel.replaceChildren();
  append(panel,"h3",record.metadata?.title||record.classification?.title||record.external_id);
  if(record.url)link(panel,"Open original",record.url);
  const preview=append(panel,"section","");
  for(const v of data.versions) {
    const row=append(panel,"section","");
    append(row,"p",v.registered_at+" · "+v.id+" · "+(v.classification.coverage||"unknown"));
    const base="/api/v2/library/"+record.id+"/versions/"+v.id;
    button(row,"Read saved content",async()=>{
      const value=await call(base+"/preview");preview.replaceChildren();
      append(preview,"h3",value.role==="normalized_note"?"Saved Markdown":"Provider record (metadata only)");
      append(preview,"pre",value.text);
      if(value.truncated)append(preview,"p","Preview limited to 64 KiB; download for full content.");
    });
    for(const a of v.artifacts)link(row,"Download "+a.name,base+"/artifacts/"+encodeURIComponent(a.id),true);
  }
  button(panel,"Withdraw access",async()=>{
    if(!confirm("Withdraw this source from delivery and normal access? Stored files are retained. This is not deletion."))return;
    await call("/api/v2/library/"+record.id+"/withdraw",{latest_version:data.record.latest_version,confirmed:true});
    await library();field("status").textContent="Source withdrawn. Files retained.";
  });
}

async function connectors() {
  connectorData=await call("/api/v2/connectors");
  const panel=field("connector-list");panel.replaceChildren();field("connector-editor").replaceChildren();
  field("scheduler-health").textContent=connectorData.scheduler?.responding?
    "Scheduler last contact: "+connectorData.scheduler.last_seen:"Scheduler contact unknown. Start the collection service.";
  if(!connectorData.destinations.length){append(panel,"p","Connector administration requires submit and review access.");return;}
  button(panel,"Add connector",()=>connectorEditor());
  if(!connectorData.instances.length)append(panel,"p","No configured connectors.");
  for(const s of connectorData.instances) {
    const row=append(panel,"section","");
    const d=s.definition;
    append(row,"h3",(d?.label||s.id)+" · "+(d?.kind||"legacy schedule"));
    append(row,"p",[s.destination,!s.enabled?"disabled":s.paused?"paused":s.running?"running":"scheduled",
      s.coverage||"coverage unknown","Next: "+s.due,"Last success: "+(s.last_success||"none"),
      s.failures?s.failures+" failures":"",s.last_error].filter(Boolean).join(" · "));
    if(d) {
      append(row,"p","Interval "+d.interval_seconds+" s · "+d.admission_default+" · "+Object.entries(s.last_counts||{}).map(([k,v])=>k+" "+v).join(", "));
      button(row,"Edit configuration",()=>connectorEditor(s));
    } else append(row,"p","Import its original TOML configuration before editing.");
    for(const name of [s.enabled?"disable":"enable",s.paused?"resume":"pause",...(s.enabled&&!s.paused&&!s.running?["run-now"]:[])])
      button(row,name.replace("-"," "),async()=>{
        await call("/api/v2/connectors/"+encodeURIComponent(s.id)+"/actions",{revision:s.revision,action:name});
        await connectors();
      });
  }
  button(panel,"Refresh connector status",connectors);
}

function connectorEditor(instance) {
  const panel=field("connector-editor");panel.replaceChildren();
  const existing=instance?.definition;
  append(panel,"h3",existing?"Edit connector":"New connector");
  const form=document.createElement("form");panel.append(form);
  function input(label,value="",type="text",disabled=false) {
    const l=append(form,"label",label+" ");const e=document.createElement("input");
    e.type=type;e.value=value;e.disabled=disabled;l.append(e);return e;
  }
  function select(label,choices,value,disabled=false,parent=form) {
    const l=append(parent,"label",label+" ");const e=document.createElement("select");
    e.replaceChildren(...choices.map(v=>new Option(v.label||v.value,v.value)));
    if(value!==undefined)e.value=value;e.disabled=disabled;l.append(e);return e;
  }
  const id=input("Instance ID",existing?.id||"","text",!!existing);
  id.required=true;id.pattern="[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}";
  const label=input("Label",existing?.label||"");
  const kind=select("Connector",connectorData.kinds.map(k=>({value:k.kind,label:k.label})),existing?.kind,!!existing);
  const dest=select("Destination",connectorData.destinations.map(value=>({value})),existing?.destination,!!existing);
  const interval=input("Interval (seconds)",existing?.interval_seconds||3600,"number");interval.min="300";interval.max="604800";interval.required=true;
  const admission=select("Default admission",[{value:"stage"},{value:"auto_save"},{value:"classify",label:"Classify (stages until supported)"}],existing?.admission_default||"stage");
  const start=select("Initial collection",[],undefined,!!existing);
  const days=input("Backfill days",existing?.backfill_days||7,"number",!!existing);days.min="1";days.max="90";
  const settings=document.createElement("fieldset");form.append(settings);let controls=[];
  function render() {
    const spec=connectorData.kinds.find(k=>k.kind===kind.value);
    start.replaceChildren(...spec.start_modes.map(v=>new Option(v==="from_now"?(kind.value==="rss"?"From now (first successful feed baseline)":"From current UTC day"):v==="available"?"Current provider window":"Bounded backfill",v)));
    start.value=existing?.initial_mode||"from_now";
    settings.replaceChildren();append(settings,"legend","Connector-specific configuration");
    controls=[];
    for(const [name,schema] of Object.entries(spec.settings_schema.properties||{})) {
      const l=append(settings,"label",name.replaceAll("_"," ")+" ");
      let e;const value=existing?.settings?.[name]??schema.default;
      if(schema.enum) {e=document.createElement("select");e.replaceChildren(...schema.enum.map(v=>new Option(v,v)));if(value!==undefined)e.value=value;}
      else if(schema.type==="object"||schema.type==="array") {
        e=document.createElement("textarea");e.rows=3;e.value=JSON.stringify(value??(schema.type==="object"?{}:[]),null,2);
      } else {e=document.createElement("input");e.type=schema.type==="integer"?"number":"text";e.value=value??"";}
      if((spec.settings_schema.required||[]).includes(name))e.required=true;
      if(existing&&!["author_policies","acquisition"].includes(name))e.disabled=true;
      l.append(e);controls.push({name,schema,e});
      if(name==="author_policies")append(settings,"p",'Per-author overrides, for example {"Trusted author":"auto_save","Other author":"stage"}.');
    }
  }
  kind.onchange=render;render();
  append(form,"button","Save connector");
  form.onsubmit=report(async()=>{
    const specific={};
    for(const {name,schema,e} of controls) specific[name]=["object","array"].includes(schema.type)?JSON.parse(e.value):
      schema.type==="integer"?Number(e.value):e.value;
    const definition={id:id.value,label:label.value,kind:kind.value,destination:dest.value,
      interval_seconds:Number(interval.value),admission_default:admission.value,initial_mode:start.value,
      backfill_days:start.value==="backfill"?Number(days.value):null,settings:specific,recipient:existing?.recipient||null};
    if(existing)await call("/api/v2/connectors/"+encodeURIComponent(instance.id),{revision:instance.revision,definition});
    else await call("/api/v2/connectors",definition);
    await connectors();field("status").textContent="Connector configuration saved.";
  });
}
