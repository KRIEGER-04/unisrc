import { type Capabilities, type Options, type Receipt, baseUrl, legacyCapabilities, richCapabilities, receipt, permissionPattern, DATA_TYPES, fail, uuid, byteLength } from './contracts.js';
export class ApiError extends Error {
    constructor(message: string, public status = 0, public retryAfter = 0) { super(message); }
}
export function retryDelay(header: string | null, now = Date.now()): number { if (!header)
    return 0; const t = /^\d+$/.test(header) ? Number(header) * 1000 : Date.parse(header) - now; return Number.isFinite(t) ? Math.max(0, t) : 0; }
export async function checkPermissions(base: string) { const p = await browser.permissions.getAll(); if (!Array.isArray(p.data_collection) || DATA_TYPES.some(d => !p.data_collection!.includes(d)))
    fail('Required Firefox data consent is missing or revoked.'); if (!await browser.permissions.contains({ origins: [permissionPattern(base)] }))
    fail('Server host permission is missing or revoked. Reconnect in settings.'); }
export const ROUTES = { capabilities: '/api/v2/capabilities', capabilitiesAlias: '/api/v1/client/capabilities', legacy: '/api/v1/client', v1: '/api/v1/captures', v2: '/api/v2/captures' } as const;
export async function request(options: Options, token: string, path: string, body?: string): Promise<{
    status: number;
    data: unknown;
}> {
    if (!Object.values(ROUTES).includes(path as typeof ROUTES[keyof typeof ROUTES]) && !/^\/api\/v[12]\/captures\/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(path) && !/^\/api\/v2\/captures\/by-request\/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(path))
        fail('Disallowed API route.');
    if (body !== undefined && (![ROUTES.v1, ROUTES.v2].includes(path as typeof ROUTES.v1 | typeof ROUTES.v2) || byteLength(body) > 2097152))
        fail('Disallowed submission route or body limit.');
    if (baseUrl(options.base,options.development)!==options.base)
        fail("Invalid configured server origin.");
    await checkPermissions(options.base);
    const base = new URL(options.base);
    // Current Docsrc servers expose a collection path. Keep old fixture
    // protocol routes only for clients without a discovered identity.
    const boundPath = options.installationId && options.destination && path.startsWith(ROUTES.v2)
        ? '/api/v2/collections/' + encodeURIComponent(options.destination) + path.slice('/api/v2'.length) : path;
    const url = new URL(options.base + boundPath);
    if (url.origin !== base.origin || url.href !== options.base + boundPath)
        fail('API origin or base path mismatch.');
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 20000);
    try {
        let r: Response;
        try {
            r = await fetch(url.href, { method: body === undefined ? 'GET' : 'POST', headers: { ...(token ? {Authorization: 'Bearer ' + token} : {'X-Docsrc-Client':'1'}), ...(options.installationId && options.principalId ? {'X-Docsrc-Installation': options.installationId, 'X-Docsrc-Principal': options.principalId} : {}), Accept: 'application/json', ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}) }, body, credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer', signal: controller.signal });
        }
        catch {
            throw new ApiError('Network, TLS, redirect or timeout error. Outcome may be unknown.');
        }
        if (!r.ok) {
            const messages: Record<number, string> = { 401: 'Credential expired or rejected. Reconnect.', 403: 'Server denied this operation.', 404: 'Route or scope unavailable.', 409: 'Capture ID conflict; reconcile on server. Do not automatically resubmit.', 413: 'Payload too large; reduce input or use an authorized CLI route.', 422: 'Server rejected the request contract.', 429: 'Server rate limit/backlog; retry later.', 503: 'Server unavailable; retry later.' };
            throw new ApiError(messages[r.status] || `Server returned HTTP ${r.status}.`, r.status, retryDelay(r.headers.get('Retry-After')));
        }
        if (!r.headers.get('Content-Type')?.toLowerCase().includes('application/json'))
            throw new ApiError('Unexpected server response; receipt not confirmed.');
        const reader = r.body?.getReader();
        if (!reader)
            throw new ApiError('Missing response body.');
        let size = 0;
        const decoder = new TextDecoder('utf-8', { fatal: true });
        let text = '';
        try {
            while (true) {
                const { value, done } = await reader.read();
                if (done)
                    break;
                size += value.byteLength;
                if (size > 262144) {
                    await reader.cancel();
                    throw Error();
                }
                text += decoder.decode(value, { stream: true });
            }
            text += decoder.decode();
            return { status: r.status, data: JSON.parse(text) };
        }
        catch {
            throw new ApiError('Invalid or oversized server response; receipt not confirmed.');
        }
    }
    finally {
        clearTimeout(timer);
    }
}
export async function discover(options: Options, token: string): Promise<Capabilities> {
    for (const route of [ROUTES.capabilities, ROUTES.capabilitiesAlias]) {
        try { return richCapabilities((await request(options, token, route)).data); }
        catch (e) { if (!(e instanceof ApiError) || ![404,405].includes(e.status)) throw e; }
    }
    return legacyCapabilities((await request(options, token, ROUTES.legacy)).data);
}
export async function send(options: Options, token: string, body: string, version: 1 | 2, dest: string): Promise<Receipt> {
    const r = await request(options, token, version === 1 ? ROUTES.v1 : ROUTES.v2, body);
    if (r.status !== 202) throw new ApiError('No durable HTTP 202 receipt; reconcile before retry.');
    return receipt(r.data, dest, version, undefined, version === 2 ? uuid(JSON.parse(body).capture_id) : undefined);
}
export async function status(options: Options, token: string, id: string, dest: string, version: 1 | 2, key?: string): Promise<Receipt> {
    const r = await request(options, token, (version === 1 ? ROUTES.v1 : ROUTES.v2) + '/' + uuid(id));
    return receipt(r.data, dest, version, id, key);
}
export async function byRequest(options: Options, token: string, key: string, dest: string): Promise<Receipt | undefined> {
    try { const r = await request(options, token, ROUTES.v2 + '/by-request/' + uuid(key)); return receipt(r.data, dest, 2, undefined, key); }
    catch (e) { if (e instanceof ApiError && e.status === 404) return undefined; throw e; }
}
