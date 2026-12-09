import { baseUrl, permissionPattern, validateOptions, validateToken, type Options } from './contracts.js';
import { $, val, checked, notice, action, call, setOptions, hide, type ViewState } from './ui.js';
let state: ViewState = {connected:false};
function show(s: ViewState) {
    state=s;
    const profiles=s.profiles??[], current=profiles.find(p=>p.id===s.activeProfile);
    setOptions('profiles',[{value:'',label:'New destination'},...profiles.map(p=>({
        value:p.id,label:p.label+' · '+p.destination+' · '+p.base
    }))],current?.id??'');
    $('removeProfile').hidden=!current;
    $<HTMLInputElement>('profile-name').value=current?.label??'';
    $<HTMLInputElement>('base').value=s.options?.base??'http://127.0.0.1:8765';
    $<HTMLInputElement>('dev').checked=s.options?.development??true;
    $<HTMLInputElement>('dashboard').value=s.options?.dashboardPath??'/';
    $<HTMLInputElement>('collection').value=s.options?.destination??'';
    $<HTMLInputElement>('token').value='';
    notice(s.connected?'Connected · '+(s.options?.destination??'')+' · '+s.options?.base:'Disconnected / locked');
}
$('profiles').addEventListener('change',async()=>{
    try {
        if(val('profiles')) show(await call<ViewState>('switchProfile',{id:val('profiles')}));
        else {
            // Draft setup only. Existing destination stays active until a
            // newly verified profile has been successfully connected.
            for(const id of ['profile-name','collection','token']) $<HTMLInputElement>(id).value='';
            $<HTMLInputElement>('base').value='http://127.0.0.1:8765';
            $<HTMLInputElement>('dev').checked=true;
            $<HTMLInputElement>('dashboard').value='/';
            hide('removeProfile',true);
        }
    } catch(e) { show(state); notice((e as Error).message,true); }
});
function form(): Options {
    return validateOptions({base:baseUrl(val('base'),checked('dev')),development:checked('dev'),
        dashboardPath:val('dashboard'),destination:val('collection').trim(),publicDefault:true});
}
async function connect(replace=false) {
    const o=form(), profile=val('profile-name').trim();
    if(!profile) throw Error('Enter a name for this destination.');
    const token=val('token') ? validateToken(val('token')) : '';
    const pattern=permissionPattern(o.base);
    const alreadyGranted=await browser.permissions.contains({origins:[pattern]});
    // Request only the selected host grant in this user gesture.
    const granted=alreadyGranted||await browser.permissions.request({origins:[pattern]});
    if(!granted) throw Error('Host permission denied.');
    try {
        show(await call<ViewState>('connect',{options:o,token,profile,replace}));
    } catch(e) {
        if(!alreadyGranted&&!(state.profiles??[]).some(p=>permissionPattern(p.base)===pattern))
            await browser.permissions.remove({origins:[pattern]}).catch(()=>false);
        throw e;
    }
}
action('connect',()=>connect());
action('replaceProfile',async()=>{
    if(!confirm('Replace the named destination after reconciling its old captures? Old receipt history will not follow the new endpoint.'))
        return;
    await connect(true);
});
action('removeProfile',async()=>{
    const id=val('profiles');
    if(id&&confirm('Remove this destination and its local session? Server records are retained.'))
        show(await call<ViewState>('removeProfile',{id}));
});
action('logout',async()=>show(await call<ViewState>('logout')));
for(const id of ['disconnect','clear']) action(id,async()=>{
    if(!confirm('Disconnect all profiles and discard all unsent session data? Server records are retained.'))
        return;
    show(await call<ViewState>('disconnect',{discard:true,clear:id==='clear'}));
});
void call<ViewState>('state').then(show).catch(e=>notice(e.message,true));
