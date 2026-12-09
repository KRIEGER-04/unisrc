import { type Options, type Capabilities, type Receipt, type Target, type Mode, type Observation, validateOptions, validateToken, permissionPattern, dashboardUrl, uuid, MODES, obj, envelope, safeId, fail, LIMITS } from './contracts.js';
import { discover, send, status, byRequest, ApiError, checkPermissions } from './api.js';
import { inspectTab, extract, locatorObservation } from './extraction.js';
import { RECENT_LIMIT, outcome, redactReceipt, type ReceiptEntry } from './receipt-status.js';
type Auth = {
    contractRevision: 2;
    token: string;
    binding: string;
    capabilities: Capabilities;
};
type Pending = {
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
async function options() { const v = await get<Options>(local, 'options'); return v ? validateOptions(v) : undefined; }
async function auth() { const a = await get<Auth>(session, 'auth'); return a?.contractRevision === 2 ? a : undefined; }
async function sha(s: string) { const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(s)); return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join(''); }
async function requireConnection() { const opts = await options(), a = await auth(); if (!opts || !a)
    fail('Connect to the server in Settings.'); await checkPermissions(opts.base); return { opts, a }; }
function publicPending(p: Pending) { return { destination: p.destination, id: p.id, attempts: p.attempts, nextAt: p.nextAt, blocked: p.blocked, message: p.message }; }
function publicReceipt(entry: ReceiptEntry) {
    const r = entry.receipt;
    return { id: r.id, destination: r.destination, checkedAt: entry.checkedAt, stale: entry.stale === true || !entry.checkedAt,
        outcome: outcome(r.items[0]!, entry.version, entry.requestedRetrieval),
        items: r.items.map(i => ({ id: i.id, client_id: i.client_id, state: i.state, kind: i.kind, reason: i.reason, version_id: i.version_id, handling_intent: i.handling_intent, confidence: i.user_assessment?.confidence, coverage: i.coverage, retrieval_state: i.retrieval_state, delivery_state: i.delivery_state, reference_state: i.reference_state, disposition: i.disposition, retention: i.retention, accepted_scope: i.accepted_scope, native_commit_verified: i.native_commit_verified, retryable: i.retryable, payload_available: i.payload_available })) };
}
async function recentFor(opts: Options, a: Auth): Promise<ReceiptEntry[]> {
    const existing = await get<ReceiptEntry[]>(session, 'recent');
    const legacy = existing === undefined ? await get<ReceiptEntry>(session, 'last') : undefined;
    return (existing ?? (legacy ? [legacy] : [])).filter(e => e.base === opts.base && e.binding === a.binding && (e.version === 1 || e.receipt.request_key === e.clientKey) && a.capabilities.destinations.some(d => d.id === e.receipt.destination)).slice(0, RECENT_LIMIT);
}
async function saveRecent(entries: ReceiptEntry[]) {
    await session.set({ recent: entries.slice(0, RECENT_LIMIT).map(e => ({ ...e, receipt: redactReceipt(e.receipt) })) });
    await session.remove('last'); // migrate the previous single-receipt session key
}
async function state() {
    const opts = await options(), a = await auth(), p = await get<Pending>(session, 'pending');
    const recent = opts && a ? (await recentFor(opts, a)).map(publicReceipt) : [];
    return { options: opts, connected: !!(opts && a), capabilities: a?.capabilities, pending: p ? publicPending(p) : undefined, last: recent[0], recent, dashboard: opts ? dashboardUrl(opts.base, opts.dashboardPath) : undefined };
}
async function connect(raw: unknown, rawToken: unknown) { const opts = validateOptions(raw), token = validateToken(rawToken), old = await options(), p = await get<Pending>(session, 'pending'); const binding = await sha(opts.base + '\n' + token); if (p && (p.base !== opts.base || p.binding !== binding))
    fail('Pending capture belongs to another server/credential. Explicitly discard it or reconnect with the original credential.'); const caps = await discover(opts, token); if (!caps.destinations.length)
    fail('Credential has no reference destinations.'); if (!caps.destinations.some(d => d.id === opts.destination))
    opts.destination = caps.destinations[0]!.id; const prev = await auth(); if (!prev || prev.binding !== binding)
    await session.remove(['last', 'recent']); if (caps.version === 2 && !opts.dashboardPath && caps.dashboardPath) opts.dashboardPath = caps.dashboardPath; await local.set({ options: opts }); await session.set({ auth: { contractRevision: 2, token, binding, capabilities: caps } }); if (old && permissionPattern(old.base) !== permissionPattern(opts.base))
    await browser.permissions.remove({ origins: [permissionPattern(old.base)] }).catch(() => false); return state(); }
async function attempt(p: Pending) {
    const { opts, a } = await requireConnection();
    if (p.base !== opts.base || p.binding !== a.binding)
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
            await session.remove(['auth', 'last', 'recent']);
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
        base: opts.base, binding: a.binding, destination: payload.requested_destination,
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
        case 'connect': return connect(m.options, m.token);
        case 'disconnect': {
            const o = await options();
            if (await get<Pending>(session, 'pending') && m.discard !== true)
                fail('Explicitly discard pending data before disconnecting.');
            await session.clear();
            if (o)
                await browser.permissions.remove({ origins: [permissionPattern(o.base)] }).catch(() => false);
            if (m.clear === true)
                await local.clear();
            return state();
        }
        case 'logout': {
            await session.remove(['auth', 'last', 'recent']);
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
        case 'submit': return submit(m.draft);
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
                await session.remove(['auth', 'last', 'recent']);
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
            await local.set({ options: { ...opts, destination: dest, publicDefault: m.publicDefault } });
            return state();
        }
        case 'remember': {
            const { opts, a } = await requireConnection();
            const dest = safeId(m.destination);
            if (!a.capabilities.destinations.some(x => x.id === dest))
                fail('Unauthorized destination.');
            await local.set({ options: { ...opts, destination: dest } });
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
browser.permissions.onRemoved.addListener(() => { void locked(async () => { const o = await options(); if (!o)
    return; try {
    await checkPermissions(o.base);
}
catch {
    await session.remove(['auth', 'last', 'recent']);
} }); });
