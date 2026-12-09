import { type Options, type Capabilities, type Receipt, type Target, type Mode, type Observation, validateOptions, validateToken, permissionPattern, dashboardUrl, uuid, MODES, obj, envelope, safeId, fail, LIMITS } from './contracts.js';
import { discover, send, status, byRequest, ApiError, checkPermissions } from './api.js';
import { inspectTab, extract, locatorObservation } from './extraction.js';
import { RECENT_LIMIT, outcome, redactReceipt, type ReceiptEntry } from './receipt-status.js';
type StoredProfile = { id: string; label: string; options: Options };
type Auth = {
    contractRevision: 2;
    token: string;
    binding: string;
    capabilities: Capabilities;
};
type Pending = {
    profileId?: string;
    base: string;
    binding: string;
    destination: string;
    id: string;
    version: 1 | 2;
    body: string;
    contractRevision?: 2;
    attempts: number;
    nextAt: number;
    blocked: boolean;
    message: string;
};
const session = browser.storage.session, local = browser.storage.local;
// All mutation operations serialize even if multiple popups or options tabs are open.
let serial: Promise<unknown> = Promise.resolve();
function locked<T>(f: () => Promise<T>): Promise<T> { const next = serial.then(f, f); serial = next.catch(() => { }); return next; }
const init = session.setAccessLevel ? session.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' }) : Promise.resolve();
async function get<T>(s: StorageArea, k: string): Promise<T | undefined> { return (await s.get(k))[k] as T | undefined; }
async function profiles(): Promise<StoredProfile[]> {
    return await get<StoredProfile[]>(local,'profiles') ?? [];
}
async function activeProfile(): Promise<string> {
    return await get<string>(local,'activeProfile') ?? 'default';
}
function slot(id: string, key: string): string { return id === 'default' ? key : key + ':' + id; }
async function activeSlot(key: string): Promise<string> { return slot(await activeProfile(),key); }
async function options() {
    const id = await activeProfile();
    const selected = (await profiles()).find(p=>p.id===id);
    const v = selected?.options ?? (id==='default' ? await get<Options>(local,'options') : undefined);
    return v ? validateOptions(v) : undefined;
}
async function auth() {
    const a = await get<Auth>(session, await activeSlot('auth'));
    return a?.contractRevision === 2 ? a : undefined;
}
async function clearConnection(id=undefined as string | undefined) {
    const key = id ?? await activeProfile();
    await session.remove(['auth','last','recent'].map(k=>slot(key,k)));
}
async function storeOptions(opts: Options) {
    const id = await activeProfile();
    const all = await profiles();
    const selected = all.find(p=>p.id===id);
    if(selected) await local.set({profiles:all.map(p=>p.id===id?{...p,options:opts}:p)});
    else await local.set({options:opts});
}
function profileName(value: unknown): string {
    if(typeof value!=='string'||!/^[A-Za-z0-9][A-Za-z0-9 _-]{0,47}$/.test(value)||value!==value.trim())
        fail('Enter a destination name (1–48 letters, digits, spaces, underscores or hyphens).');
    return value;
}
async function switchProfile(id: string) {
    const p=await get<Pending>(session,'pending');
    if(p && (p.profileId??'default')!==id)
        fail('Resolve the pending capture before switching destinations.');
    if(!(await profiles()).some(x=>x.id===id)) fail('Unknown destination profile.');
    await local.set({activeProfile:id});
    return state();
}
async function sha(s: string) { const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(s)); return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join(''); }
async function requireConnection() { const opts = await options(), a = await auth(); if (!opts || !a)
    fail('Connect to the server in Settings.'); await checkPermissions(opts.base); return { opts, a }; }
function publicPending(p: Pending) { return { destination: p.destination, base:p.base, id: p.id, attempts: p.attempts, nextAt: p.nextAt, blocked: p.blocked, message: p.message }; }
function publicReceipt(entry: ReceiptEntry) {
    const r = entry.receipt;
    return { id: r.id, destination: r.destination, checkedAt: entry.checkedAt, stale: entry.stale === true || !entry.checkedAt,
        outcome: outcome(r.items[0]!, entry.version, entry.requestedRetrieval),
        items: r.items.map(i => ({ id: i.id, client_id: i.client_id, state: i.state, kind: i.kind, reason: i.reason, version_id: i.version_id, handling_intent: i.handling_intent, confidence: i.user_assessment?.confidence, coverage: i.coverage, retrieval_state: i.retrieval_state, delivery_state: i.delivery_state, reference_state: i.reference_state, disposition: i.disposition, retention: i.retention, accepted_scope: i.accepted_scope, native_commit_verified: i.native_commit_verified, retryable: i.retryable, payload_available: i.payload_available })) };
}
async function recentFor(opts: Options, a: Auth): Promise<ReceiptEntry[]> {
    const existing = await get<ReceiptEntry[]>(session, await activeSlot('recent'));
    const legacy = existing === undefined ? await get<ReceiptEntry>(session, await activeSlot('last')) : undefined;
    return (existing ?? (legacy ? [legacy] : [])).filter(e => e.base === opts.base && e.binding === a.binding && (e.version === 1 || e.receipt.request_key === e.clientKey) && a.capabilities.destinations.some(d => d.id === e.receipt.destination)).slice(0, RECENT_LIMIT);
}
async function saveRecent(entries: ReceiptEntry[]) {
    await session.set({ [await activeSlot('recent')]: entries.slice(0, RECENT_LIMIT).map(e => ({ ...e, receipt: redactReceipt(e.receipt) })) });
    await session.remove(await activeSlot('last'));
}
async function state() {
    const opts = await options(), a = await auth(), p = await get<Pending>(session, 'pending');
    const recent = opts && a ? (await recentFor(opts, a)).map(publicReceipt) : [];
    const all=await profiles(), selected=await activeProfile();
    return { options: opts, connected: !!(opts && a), capabilities: a?.capabilities, pending: p ? publicPending(p) : undefined, last: recent[0], recent,
        profiles: all.map(({id,label,options})=>({id,label,base:options.base,destination:options.destination})), activeProfile:selected,
        viewBinding:a?.binding,
        dashboard: opts ? dashboardUrl(opts.base, opts.dashboardPath) : undefined };
}
async function connect(raw: unknown, rawToken: unknown, rawName?: unknown, replaceExisting=false) {
    const opts=validateOptions(raw), token=rawToken==='' ? '' : validateToken(rawToken);
    // A named profile is a single pinned installation/collection/principal.
    // Preserve old unnamed fixture routes without treating them as modern pins.
    const label=rawName===undefined?'Default':profileName(rawName);
    const all=await profiles();
    const existing=rawName===undefined?all.find(p=>p.id==='default'):all.find(p=>p.label===label);
    const id=existing?.id ?? (rawName===undefined?'default':crypto.randomUUID());
    const pending=await get<Pending>(session,'pending');
    if(pending && (pending.profileId??'default')!==id)
        fail('Pending capture belongs to another server/credential. Resolve it first.');
    if(pending && pending.base!==opts.base)
        fail('Pending capture belongs to another server/credential.');
    if(replaceExisting && pending) fail('Resolve the pending capture before replacing a destination.');
    // Never trust identity supplied by a UI; discover the actual endpoint.
    delete opts.installationId; delete opts.principalId; delete opts.authentication;
    if(pending && !existing?.options.installationId && pending.binding!==await sha(opts.base+'\n'+token))
        fail('Pending capture belongs to another server/credential. Reconnect with the original credential.');
    const caps=await discover(opts,token);
    if(!caps.destinations.length) fail('Credential has no reference destinations.');
    if(!token && (caps.authentication!=='trusted'||!caps.installationId||!caps.principalId))
        fail('Server does not explicitly support credential-free capture.');
    if(rawName!==undefined && (!caps.installationId||!caps.principalId||caps.version!==2))
        fail('Named profiles require a current Docsrc server with stable identity.');
    if(!opts.destination && caps.destinations.length===1) opts.destination=caps.destinations[0]!.id;
    if(!caps.destinations.some(d=>d.id===opts.destination))
        fail('Select an authorized collection: '+caps.destinations.map(d=>d.id).join(', '));
    if(caps.installationId) {
        opts.installationId=caps.installationId; opts.principalId=caps.principalId;
        opts.authentication=token?'required':'trusted';
    }
    const previous=existing?.options;
    if(rawName!==undefined && previous && !replaceExisting &&
        (previous.base!==opts.base||previous.destination!==opts.destination||
         previous.installationId!==opts.installationId||previous.principalId!==opts.principalId||
         previous.authentication!==opts.authentication))
        fail('Destination changed. Reconcile old captures, then explicitly replace this profile.');
    const binding=await sha(opts.installationId
        ? [opts.base,opts.installationId,opts.principalId,opts.destination,opts.authentication].join('\n')
        : opts.base+'\n'+token);
    if(pending && (pending.binding!==binding||pending.destination!==opts.destination))
        fail('Pending capture belongs to another server/credential. Explicitly discard it or reconnect with the original credential.');
    const prev=await get<Auth>(session,slot(id,'auth'));
    if(!prev||prev.binding!==binding) await session.remove([slot(id,'last'),slot(id,'recent')]);
    if(caps.version===2&&!opts.dashboardPath&&caps.dashboardPath) opts.dashboardPath=caps.dashboardPath;
    if(!existing&&all.length>=32) fail('Destination profile limit reached (32).');
    const updated={id,label,options:opts};
    await local.set({profiles:[...all.filter(p=>p.id!==id),updated],activeProfile:id});
    await session.set({[slot(id,'auth')]:{contractRevision:2,token,binding,
        capabilities:opts.installationId?{...caps,destinations:caps.destinations.filter(d=>d.id===opts.destination)}:caps}});
    if(previous && permissionPattern(previous.base)!==permissionPattern(opts.base) &&
       !all.some(p=>p.id!==id&&permissionPattern(p.options.base)===permissionPattern(previous.base)))
        await browser.permissions.remove({origins:[permissionPattern(previous.base)]}).catch(()=>false);
    return state();
}
async function attempt(p: Pending) {
    const { opts, a } = await requireConnection();
    if ((p.profileId??'default')!==await activeProfile() || p.base !== opts.base || p.binding !== a.binding)
        fail('Credential/server changed; original capture cannot be replayed.');
    if (p.blocked || p.attempts >= 5)
        fail('Retry blocked; reconcile or explicitly discard the pending capture.');
    if (Date.now() < p.nextAt)
        fail('Retry-After/backoff has not elapsed.');
    if (!a.capabilities.destinations.some(d => d.id === p.destination) || a.capabilities.version !== p.version)
        fail('Original capture destination/protocol is no longer available.');
    p.attempts++;
    p.message = 'Sending; no durable receipt yet.';
    await session.set({ pending: p });
    try {
        // For an uncertain POST, reconcile the original request key before identical replay.
        let r = p.version === 2 && (p.attempts > 1 || p.contractRevision !== 2) ? await byRequest(opts, a.token, p.id, p.destination) : undefined;
        if (!r && p.version === 2 && p.contractRevision !== 2) {
            p.blocked = true;
            throw new ApiError('Old v2 request not found; incompatible frozen payload cannot be replayed. Reconcile or discard explicitly.', 409);
        }
        if (!r) r = await send(opts, a.token, p.body, p.version, p.destination);
        const request = JSON.parse(p.body) as {
            submitted_at: string;
            items: Record<string, unknown>[];
        };
        const submitted = request.items[0]!, item = r.items[0]!;
        if (p.version === 1 && item.kind !== submitted.kind) fail('Receipt kind does not match submission.');
        if (p.version === 2 && (r.request_key !== p.id || item.handling_intent !== submitted.handling_intent)) fail('Receipt binding mismatch.');
        // Current disposition and confidence can change after authorized review. No rationale echo is expected.
        const last: ReceiptEntry = { base: p.base, binding: p.binding, version: p.version, clientKey: p.id, submittedAt: request.submitted_at, requestDigest: await sha(p.body), receipt: r, checkedAt: Date.now(), requestedRetrieval: submitted.acquisition_policy === 'server_if_allowed' };
        const history = await recentFor(opts, a);
        await saveRecent([last, ...history.filter(e => e.receipt.id !== r.id && (p.version === 2 || e.receipt.principal === r.principal))]);
        await session.remove('pending');
        return state();
    }
    catch (error) {
        const e = error instanceof ApiError ? error : new ApiError('Receipt validation failed; outcome unknown. Reconcile before discarding.');
        if (e.status === 401 || e.status === 403 || e.status === 422)
            await clearConnection();
        p.blocked = ![0, 401, 403, 429, 500, 502, 503, 504].includes(e.status) || p.attempts >= 5;
        p.nextAt = Date.now() + Math.max(e.retryAfter, Math.min(60000, 1000 * 2 ** p.attempts) + Math.floor(Math.random() * 1000));
        p.message = e.message + (p.blocked ? ' Automatic replay blocked.' : ' Retry sends identical bytes.');
        await session.set({ pending: p });
        return state();
    }
}
async function submit(input: unknown) {
    const { opts, a } = await requireConnection();
    if (await get<Pending>(session, 'pending'))
        fail('An immutable pending submission exists. Retry or explicitly discard it first.');
    const draft = obj(input);
    const key = uuid(draft.clientKey);
    const previous = (await recentFor(opts, a)).find(entry => entry.clientKey === key);
    const payload = envelope(draft, a.capabilities, key, previous?.submittedAt ?? new Date().toISOString());
    const body = JSON.stringify(payload);
    if (previous) {
        if (previous.requestDigest !== await sha(body))
            fail('Request key conflict. Start a new capture to submit a different reason or input.');
        return state();
    }
    const pending: Pending = {
        profileId:await activeProfile(), base: opts.base, binding: a.binding, destination: payload.requested_destination,
        id: payload.capture_id, version: payload.schema_version, body, contractRevision: 2,
        attempts: 0, nextAt: 0, blocked: false, message: 'Ready to send.'
    };
    await session.set({ pending });
    return attempt(pending);
}
async function targetForPopup() { const tabs = await browser.tabs.query({ active: true, currentWindow: true }); return tabs[0] ? inspectTab(tabs[0], 'auto') : { mode: 'auto', error: 'No active page.' }; }
async function contextAction(info: MenuInfo, tab?: Tab) {
    if (!tab || tab.incognito)
        return;
    let t: Target;
    const mode: Mode = info.menuItemId === 'capture-link' ? 'url' : info.menuItemId === 'capture-selection' ? 'selection' : 'auto';
    if ((info.frameId ?? 0) !== 0)
        t = { mode, error: 'Subframe capture is unsupported.' };
    else if (mode === 'url') {
        try {
            if (!info.linkUrl)
                throw Error('No link target.');
            const o = locatorObservation(info.linkUrl);
            t = { mode, linkTarget: true, url: o.locator, observation: o };
        }
        catch (e) {
            t = { mode, error: (e as Error).message };
        }
    }
    else {
        t = await inspectTab(tab, mode);
        if (info.pageUrl && tab.url !== info.pageUrl)
            t = { mode, error: 'The selected tab navigated.' };
        if (t.url && mode === 'selection') {
            try {
                t.observation = await extract(t, mode, 'unknown');
            }
            catch (e) {
                t.error = (e as Error).message;
            }
        }
    }
    const id = crypto.randomUUID();
    await session.set({ context: { id, target: t, expires: Date.now() + 10 * 60 * 1000 } });
    await browser.tabs.create({ url: browser.runtime.getURL('popup.html') + '#' + id });
}
async function dispatch(message: unknown, sender: Sender) {
    await init;
    const m = obj(message);
    switch (m.type) {
        case 'state': return state();
        case 'connect': return connect(m.options, m.token, m.profile, m.replace === true);
        case 'switchProfile': return switchProfile(String(m.id));
        case 'removeProfile': {
            const id=String(m.id), all=await profiles(), selected=all.find(p=>p.id===id);
            if(!selected) fail('Unknown destination profile.');
            const pending=await get<Pending>(session,'pending');
            if(pending && (pending.profileId??'default')===id)
                fail('Resolve pending capture before removing its profile.');
            const remaining=all.filter(p=>p.id!==id);
            await clearConnection(id);
            if(await activeProfile()===id)
                await local.set({activeProfile:remaining[0]?.id??'default'});
            await local.set({profiles:remaining});
            if(id==='default') await local.remove('options');
            if(!remaining.some(p=>permissionPattern(p.options.base)===permissionPattern(selected.options.base)))
                await browser.permissions.remove({origins:[permissionPattern(selected.options.base)]}).catch(()=>false);
            return state();
        }
        case 'disconnect': {
            const all = await profiles(), o = await options();
            if (await get<Pending>(session, 'pending') && m.discard !== true)
                fail('Explicitly discard pending data before disconnecting.');
            await session.clear();
            for(const base of new Set([...all.map(p=>p.options.base),...(o?[o.base]:[])]))
                await browser.permissions.remove({ origins: [permissionPattern(base)] }).catch(() => false);
            if (m.clear === true)
                await local.clear();
            return state();
        }
        case 'logout': {
            await clearConnection();
            return state();
        }
        case 'target': {
            if (m.context) {
                const id = uuid(m.context);
                const c = await get<{
                    id: string;
                    target: Target;
                    expires: number;
                }>(session, 'context');
                if (!c || c.id !== id || Date.now() > c.expires)
                    fail('Context capture expired. Reinvoke the context menu.');
                await session.remove('context');
                return c.target;
            }
            return targetForPopup();
        }
        case 'extract': {
            const { a } = await requireConnection();
            const target = obj(m.target);
            if (typeof target.tabId !== 'number' || !Number.isInteger(target.tabId) || typeof target.url !== 'string')
                fail('Invalid tab target.');
            const mode = m.mode;
            if (mode !== 'auto' && mode !== 'page' && mode !== 'selection')
                fail('Invalid extraction mode.');
            const s = m.sensitivity;
            if (s !== 'public' && s !== 'restricted' && s !== 'unknown')
                fail('Invalid sensitivity.');
            return extract(target as unknown as Target, mode, s, a.capabilities.limits);
        }
        case 'submit': {
            const id=await activeProfile(), a=await auth();
            // Multiple popup/options tabs may coexist. A stale view cannot
            // submit to a different profile even when collection names match.
            if(id!=='default' && (m.profileId!==id || !a || m.viewBinding!==a.binding))
                fail('Destination changed. Reopen the capture before submitting.');
            return submit(m.draft);
        }
        case 'retry': {
            const p = await get<Pending>(session, 'pending');
            if (!p)
                fail('No pending submission.');
            return attempt(p);
        }
        case 'discard': {
            if (m.confirmed !== true)
                fail('Explicit confirmation required.');
            await session.remove('pending');
            return state();
        }
        case 'refresh': {
            const opts = await options(), a = await auth();
            if (!opts || !a) return state();
            const history = await recentFor(opts, a);
            // At most five GETs, only in response to a trusted popup request. Never replay a capture.
            // Parallel bounded requests keep a single offline timeout from multiplying by five.
            const refreshed = await Promise.allSettled(history.map(async e => {
                const r = await status(opts, a.token, e.receipt.id, e.receipt.destination, e.version, e.version === 2 ? e.clientKey : undefined);
                if (e.version === 1 && r.principal !== e.receipt.principal) throw new ApiError('Receipt principal mismatch.', 401);
                const old = e.receipt.items[0]!, item = r.items[0]!;
                if (old.id !== item.id || old.client_id !== item.client_id || (e.version === 1 && old.kind !== item.kind) || old.handling_intent !== item.handling_intent)
                    fail('Receipt item binding mismatch.');
                return { ...e, receipt: r, checkedAt: Date.now(), stale: false };
            }));
            if (refreshed.some(r => r.status === 'rejected' && r.reason instanceof ApiError && r.reason.status === 401)) {
                await clearConnection();
                return state();
            }
            await saveRecent(refreshed.map((r, i) => r.status === 'fulfilled' ? r.value : { ...history[i]!, stale: true }));
            return state();
        }
        case 'saveDefaults': {
            const { opts, a } = await requireConnection();
            const dest = safeId(m.destination);
            if (!a.capabilities.destinations.some(x => x.id === dest) || typeof m.publicDefault !== 'boolean')
                fail('Invalid defaults.');
            if(opts.installationId&&dest!==opts.destination) fail('Create a separate profile for another collection.');
            await storeOptions({...opts,destination:dest,publicDefault:m.publicDefault});
            return state();
        }
        case 'remember': {
            const { opts, a } = await requireConnection();
            const dest = safeId(m.destination);
            if (!a.capabilities.destinations.some(x => x.id === dest))
                fail('Unauthorized destination.');
            if(opts.installationId&&dest!==opts.destination) fail('Create a separate profile for another collection.');
            await storeOptions({...opts,destination:dest});
            return state();
        }
        default: fail('Unsupported extension message.');
    }
}
const trusted = new Set([browser.runtime.getURL('popup.html'), browser.runtime.getURL('options.html')]);
browser.runtime.onMessage.addListener((m, sender) => { if (sender.id !== browser.runtime.id || !sender.url || !trusted.has(sender.url.split('#')[0]!) || sender.tab?.incognito || sender.frameId && sender.frameId !== 0)
    return undefined; return locked(async () => { try {
    return { ok: true, value: await dispatch(m, sender) };
}
catch (e) {
    return { ok: false, error: e instanceof Error ? e.message : 'Extension operation failed.' };
} }); });
browser.runtime.onInstalled.addListener(() => { void browser.menus.removeAll().then(() => { browser.menus.create({ id: 'capture-page', title: 'Capture page', contexts: ['page'] }); browser.menus.create({ id: 'capture-selection', title: 'Capture selected text', contexts: ['selection'] }); browser.menus.create({ id: 'capture-link', title: 'Capture this link', contexts: ['link'] }); }); });
browser.menus.onClicked.addListener((i, t) => { void locked(async () => { await init; await contextAction(i, t); }).catch(() => { }); });
browser.permissions.onRemoved.addListener(() => { void locked(async () => {
    for(const p of await profiles()) {
        try { await checkPermissions(p.options.base); }
        catch { await clearConnection(p.id); }
    }
}); });
