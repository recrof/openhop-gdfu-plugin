// Run with node tests/test_transfer_ui.cjs (no browser or external packages needed).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const app = fs.readFileSync(process.argv[2] || `${__dirname}/../ui/assets/app.js`, 'utf8');
assert.match(app, /main\(\);\s*$/);
const card = { contains: () => false };
const context = vm.createContext({
  location: { pathname: '/plugins/gdfu.updater/' },
  document: { getElementById: () => card, querySelector: () => null },
});
vm.runInContext(app.slice(0, app.lastIndexOf('main();')), context);
function render(job) {
  context.snapshot = { mode: 'off', targets: [], job: { sent: 0, percent: 0, total: 449132, ...job } };
  vm.runInContext('renderFlash(snapshot)', context);
  return card.innerHTML;
}
// Local contention on the first frame can fail before any image frame is acknowledged.
const failed = render({ state: 'failed', resends: 0, modem_busy_retries: 3, error: 'ERR_CHANNEL_BUSY <test>' });
assert.match(failed, /RF resends: 0/);
assert.match(failed, /Modem busy retries: 3/);
assert.match(failed, /ERR_CHANNEL_BUSY &lt;test&gt;/);
const done = render({ state: 'done', frames: 2340, lost_frames: 42, resends: 51, modem_busy_retries: 2 });
assert.match(done, /RF resends: 51/);
assert.match(done, /Modem busy retries: 2/);
assert.match(done, /42 of 2340 .*1\.79%/);
assert.doesNotMatch(render({ state: 'done', resends: 1 }), /Modem busy/);
console.log('PASS transfer counters and escaped failure details');

// Power is a plugin setting, not a per-flash override.
assert.doesNotMatch(app, /id="target-power"|body\.target_tx_power/);
vm.runInContext(`state.hardware = {method:'lease', summary:{radio_type:'modem_tcp',supported:true}};
  renderRadio({mode:'ready',modem:true,profile:3,profiles:[],default_tx_power:22,tx_power:null});`, context);
assert.match(card.innerHTML, /22 dBm/);
assert.doesNotMatch(card.innerHTML, /adjust when confirming|target request 10 dBm/);

vm.runInContext(`
  state.status = {mode:'off', modem:false, profile:2, default_tx_power:17,
    profiles:[433175000,864100000,915000000].map((freq_hz,i)=>({id:i+1,freq_hz,label:(freq_hz/1e6)+' MHz'}))};
  renderRadio(state.status);`, context);
assert.match(card.innerHTML, /value="3" selected/);
assert.doesNotMatch(card.innerHTML, /value="[12]"/);
vm.runInContext(`state.hardware.summary.gfsk_presets = state.status.profiles.map(p=>({preset:p.id,frequency_hz:p.freq_hz}));
  state.draft.profile=1; renderRadio(state.status);`, context);
assert.match(card.innerHTML, /value="1" selected/);
assert.match(card.innerHTML, /433\.175 MHz — Untested/);
assert.match(card.innerHTML, /864\.1 MHz — Untested/);
assert.match(card.innerHTML, /915 MHz — Tested/);
assert.doesNotMatch(card.innerHTML, /id="f-power"/);
assert.equal(vm.runInContext('state.hardware.summary.gfsk_presets.shift(); !!hardwareReason()', context), true);
vm.runInContext(`renderRadio({...state.status,mode:'ready',modem:true,profile:2})`,context);
assert.match(card.innerHTML, /2 · 864.1 MHz/);
assert.doesNotMatch(card.innerHTML, /id="f-profile"/);
console.log('PASS modem preset choices, stale selection and active profile');
