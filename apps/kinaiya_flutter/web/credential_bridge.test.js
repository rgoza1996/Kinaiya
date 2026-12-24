const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, 'credential_bridge.js'), 'utf8');
const proof = `kny_refr_${'z'.repeat(48)}`;

/** Loads the bridge over a one-value database whose replies take [delay] ms. */
function bridge({delay = 0, answers = true} = {}) {
  let now = 0, timers = [], stored;
  const later = (run, ms) => {
    const timer = {at: now + ms, run};
    timers.push(timer);
    return timer;
  };
  const database = {
    close() {},
    transaction() {
      const transaction = {
        abort() {},
        objectStore: () => ({
          get: () => ({result: stored}),
          put: value => { stored = value; return {}; },
        }),
      };
      later(() => transaction.oncomplete?.(), 0);
      return transaction;
    },
  };
  const window = {indexedDB: {
    open() {
      const request = {result: database};
      if (answers) later(() => request.onsuccess(), delay);
      return request;
    },
    deleteDatabase() {
      const request = {};
      later(() => { stored = undefined; request.onsuccess(); }, 0);
      return request;
    },
  }};
  vm.runInNewContext(source, {
    window,
    setTimeout: later,
    clearTimeout: timer => { timers = timers.filter(item => item !== timer); },
  });
  const settle = async pending => {
    while (timers.length) {
      timers.sort((a, b) => a.at - b.at);
      const next = timers.shift();
      now = next.at;
      next.run();
      await null;
    }
    return pending;
  };
  return {window, settle, elapsed: () => now};
}

test('a slow start still finds the stored pairing', async () => {
  const {window, settle} = bridge({delay: 4000});
  await settle(window.kinaiyaDeviceProof(proof));
  assert.equal(await settle(window.kinaiyaDeviceProof(null)), proof);
});

test('storage that never answers leaves the page usable', async () => {
  const {window, settle, elapsed} = bridge({answers: false});
  assert.equal(await settle(window.kinaiyaDeviceProof(null)), '');
  assert.ok(elapsed() <= 10000);
});

test('only a device credential is stored, and signing out deletes it', async () => {
  const {window, settle} = bridge();
  await settle(window.kinaiyaDeviceProof('owner-token-must-not-be-stored'));
  assert.equal(await settle(window.kinaiyaDeviceProof(null)), '');
  await settle(window.kinaiyaDeviceProof(proof));
  await settle(window.kinaiyaForgetDeviceProof());
  assert.equal(await settle(window.kinaiyaDeviceProof(null)), '');
});
