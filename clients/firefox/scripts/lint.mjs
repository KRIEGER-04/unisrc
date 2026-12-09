import assert from 'node:assert/strict';
import {readFileSync,readdirSync} from 'node:fs';
const m=JSON.parse(readFileSync('static/manifest.json','utf8'));
assert.equal(m.manifest_version,3);assert.equal(m.incognito,'not_allowed');
assert.deepEqual(m.permissions,['activeTab','scripting','storage','menus']);assert.ok(!m.host_permissions&&!m.content_scripts&&!m.externally_connectable);
assert.ok(!m.browser_specific_settings.gecko.data_collection_permissions.required.includes('none'));
for(const f of readdirSync('src').filter(f=>f.endsWith('.ts'))){const src=readFileSync('src/'+f,'utf8');assert.ok(!/\b(?:eval|new Function)\s*\(|\.innerHTML\s*=|storage\.sync|\bconsole\.(?:log|debug)\(/.test(src),f+' unsafe construct');}
console.log('Static policy checks passed (not Mozilla web-ext lint).');
