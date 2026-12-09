import { baseUrl, permissionPattern, validateOptions, validateToken, DATA_TYPES, type Options } from './contracts.js';
import { $, val, checked, notice, action, call, setOptions, type ViewState } from './ui.js';
let state: ViewState = { connected: false };
function show(s: ViewState) { state = s; if (s.options) {
    $<HTMLInputElement>('base').value = s.options.base;
    $<HTMLInputElement>('dev').checked = s.options.development;
    $<HTMLInputElement>('dashboard').value = s.options.dashboardPath;
} setOptions('destination', (s.capabilities?.destinations || []).map(d => ({ value: d.id, label: d.label })), s.options?.destination); notice(s.connected ? `Connected · protocol v${s.capabilities?.version} · ${s.capabilities?.destinations.length} reference destination(s)${s.capabilities?.version === 1 ? ' · Bookmark and standalone text only' : ''}` : 'Disconnected / locked'); }
function form(): Options { return validateOptions({ base: baseUrl(val('base'), checked('dev')), development: checked('dev'), dashboardPath: val('dashboard'), destination: val('destination'), publicDefault: true }); }
action('connect', async () => { const o = form(), token = validateToken(val('token')); const pattern = permissionPattern(o.base); const granted = await browser.permissions.request({ origins: [pattern] }); if (!granted)
    throw Error('Host permission denied.'); try {
    show(await call<ViewState>('connect', { options: o, token }));
    $<HTMLInputElement>('token').value = '';
}
catch (e) {
    if (state.options && permissionPattern(state.options.base) !== pattern || !state.options)
        await browser.permissions.remove({ origins: [pattern] }).catch(() => false);
    throw e;
} });
action('save', async () => { if (!state.connected || !state.options)
    throw Error('Connect first.'); const o = form(); if (o.base !== state.options.base || o.development !== state.options.development || o.dashboardPath !== state.options.dashboardPath)
    throw Error('Reconnect to change server or dashboard path.'); show(await call<ViewState>('saveDefaults', { destination: o.destination, publicDefault: o.publicDefault })); });
action('logout', async () => { show(await call<ViewState>('logout')); $<HTMLInputElement>('token').value = ''; });
for (const id of ['disconnect', 'clear'])
    action(id, async () => { if (!confirm('Disconnect and discard all unsent session data? A capture may already have been accepted; this does not delete server records.'))
        return; show(await call<ViewState>('disconnect', { discard: true, clear: id === 'clear' })); if (id === 'clear') {
        for (const k of ['base', 'dashboard', 'token'])
            $<HTMLInputElement>(k).value = '';
        $<HTMLInputElement>('dev').checked = false;
    } });
void call<ViewState>('state').then(show).catch(e => notice(e.message, true));
