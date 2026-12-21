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
