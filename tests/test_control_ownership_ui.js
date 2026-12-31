const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(
  path.join(__dirname, '..', 'ravenscope', 'web', 'index.html'), 'utf8');
const scripts = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)]
  .map(match => match[1]).join('\n');

function between(source, start, end) {
  const first = source.indexOf(start);
  const last = source.indexOf(end, first + start.length);
  assert.notEqual(first, -1, `missing source marker: ${start}`);
  assert.notEqual(last, -1, `missing source marker: ${end}`);
  return source.slice(first, last);
}

const receiverPanel = between(
  html, 'id="settings-tab-receivers"', 'id="settings-tab-calibration"');
const calibrationPanel = between(
  html, 'id="settings-tab-calibration"', 'id="settings-tab-alarms"');
const receiverCardSource = between(
  scripts, 'function renderSensorCard(', 'function receiverMetadataSummary(');
const measurementControlSource = between(
  scripts, 'function renderReceiverMeasurementPanel(',
  'function receiverCardDisplayType(');
const emitterRendererSource = between(
  scripts, 'function renderBssidStatuses(', 'function renderReceiverLevelCsiMeasurements(');
const bssidPreferenceSource = between(
  scripts, 'function renderReceiverBssidPreferences(',
  'function renderRadioMethods(');
const bssidSaveSource = between(
  scripts, 'async function saveBssidEnabled(', '/* ---------- snapshot ---------- */');
const openBssidRouteControlsSource = between(
  scripts, 'function openBssidRouteControls(', 'function renderBssidStatuses(');
const controlledWriteSource = between(
  scripts, 'async function fetchControlled(', 'let settingsSaveChain=');
const calibrationRendererSource = between(
  scripts, 'function renderCalibrationPairs(', 'function calibrationMeta(');

class Element {
  constructor(tagName, ownerDocument) {
    this.tagName = tagName;
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this._text = '';
    this._innerHTML = '';
  }

  append(...children) {
    children.forEach(child => this.appendChild(child));
  }

  appendChild(child) {
    if (child.parentNode) child.remove();
    child.parentNode = this;
    this.children.push(child);
    return child;
  }

  addEventListener(name, listener) {
    (this.listeners[name] ||= []).push(listener);
  }

  dispatch(name, extra = {}) {
    for (const listener of this.listeners[name] || []) {
      listener({target: this, ...extra});
    }
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  set textContent(value) {
    this._text = String(value ?? '');
    this.children.forEach(child => { child.parentNode = null; });
    this.children = [];
  }

  get textContent() {
    return this._text + this.children.map(child => child.textContent).join('');
  }

  set innerHTML(value) {
    this._innerHTML = String(value ?? '');
    this._text = '';
    this.children.forEach(child => { child.parentNode = null; });
    this.children = [];
  }

  get innerHTML() {
    return this._innerHTML;
  }

  contains(target) {
    return this === target || this.children.some(child => child.contains(target));
  }

  querySelectorAll(selector) {
    const matches = [];
    const visit = element => {
      for (const child of element.children) {
        if (selector === '[data-bssid-preference-control]' &&
            child.dataset.bssidPreferenceControl === 'true') {
          matches.push(child);
        }
        visit(child);
      }
    };
    visit(this);
    return matches;
  }

  focus() {
    this.ownerDocument.activeElement = this;
  }

  remove() {
    if (!this.parentNode) return;
    const index = this.parentNode.children.indexOf(this);
    if (index >= 0) this.parentNode.children.splice(index, 1);
    this.parentNode = null;
  }
}

function makePreferenceEnvironment() {
  const document = {
    activeElement: null,
    createElement: tagName => new Element(tagName, document),
  };
  const panel = document.createElement('div');
  const context = {
    document,
    lastSnap: null,
    bssidTogglePending: new Set(),
    sensingLinksRenderKey: '',
    requestAnimationFrame: callback => callback(),
    renderRadioMethods() {},
  };
  vm.createContext(context);
  vm.runInContext(bssidPreferenceSource, context);
  return {context, document, panel};
}

function preferenceInventory() {
  const bssid = '02:00:00:00:00:11';
  return [{
    bssid,
    label: 'Example radio',
    routes: [
      {policy: {
        receiver: 'receiver-a',
        receiver_name: 'Receiver A',
        measurement: 'rssi',
        bssid_enabled: true,
      }},
      {policy: {
        receiver: 'receiver-a',
        receiver_name: 'Receiver A',
        measurement: 'rssi',
        bssid_enabled: true,
      }},
      {policy: {
        receiver: 'receiver-b',
        receiver_name: 'Receiver B',
        measurement: 'rssi',
        bssid_enabled: true,
      }},
    ],
  }];
}

test('each editable control has one canonical owner and the legacy duplicate is gone', () => {
  assert.equal((receiverPanel.match(/id="sensor-cards"/g) || []).length, 1);
  assert.equal(
    (receiverPanel.match(/id="radio-link-bssid-preference-list"/g) || []).length,
    1);
  assert.equal((receiverPanel.match(/id="radio-method-list"/g) || []).length, 1);
  assert.doesNotMatch(receiverPanel,
    /id="advanced-sensor-config"|id="receiver-list"/);
  assert.doesNotMatch(scripts, /data-bssid-route-toggle/);
  assert.doesNotMatch(scripts, /data-radio-link-bssid-preference/);
  assert.match(receiverCardSource,
    /saveSensorAvailability\(\s*receiver,links,toggle\.checked\)/);
  assert.match(measurementControlSource, /saveReceiverMeasurement\(receiver\.id,measurement,toggle\.checked\)/);
  assert.match(measurementControlSource, /dataset\.controlKind='csi-algorithm'/);
  assert.match(scripts, /postControlledJson\('\/api\/receiver',/);
  assert.match(scripts, /postControlledJson\('\/api\/receiver-measurements',/);
  assert.match(scripts, /postControlledJson\('\/api\/csi-algorithm',/);
  assert.match(scripts, /fetchControlled\('\/api\/sensing-link',/);
  assert.match(scripts, /fetchControlled\('\/api\/recalibrate',/);
  assert.match(scripts, /textContent='Edit BSSID preference'/);
  assert.match(openBssidRouteControlsSource, /renderRadioMethods\(lastSnap\)/);
  assert.match(openBssidRouteControlsSource,
    /'\[data-bssid-preference-control\]'/);
  assert.match(calibrationPanel, /id="recalibrate-button"/);
  assert.match(calibrationPanel, /id="calibration-pair-list"/);
  assert.match(calibrationPanel, /id="calibration-show-all-technologies"/);
  assert.match(calibrationRendererSource,
    /showAll\?\['rssi','csi'\]:monitoringTechnologies\(d\)/);
  assert.doesNotMatch(receiverPanel, /id="recalibrate-button"|Recalibrate pair/);
  assert.doesNotMatch(receiverPanel, /calibration-show-all-technologies/);
});

test('emitter presentation links to Radio links and does not own receiver/BSSID writes', () => {
  assert.match(emitterRendererSource, /control\.textContent='Edit in Radio links'/);
  assert.match(emitterRendererSource, /saveAccessPointEnabled\(/);
  assert.doesNotMatch(emitterRendererSource,
    /saveBssidEnabled|saveSensorAvailability|saveReceiverMeasurement/);
  assert.doesNotMatch(emitterRendererSource, /data-bssid-preference-control/);
  assert.match(scripts, /postControlledJson\('\/api\/access-point',/);
});

test('receiver/BSSID controls are unique, receiver-specific, and preserve focused state on refresh', () => {
  const {context, document, panel} = makePreferenceEnvironment();
  const d = {
    control_enabled: true,
    topology_config_editable: true,
    disabled_bssids_by_receiver: {'receiver-b': ['02:00:00:00:00:11']},
  };
  const inventory = preferenceInventory();
  context.renderReceiverBssidPreferences(panel, d, inventory);

  let toggles = panel.querySelectorAll('[data-bssid-preference-control]');
  assert.equal(toggles.length, 2);
  assert.deepEqual(
    toggles.map(toggle => `${toggle.dataset.receiverId}|${toggle.dataset.bssid}`),
    ['receiver-a|02:00:00:00:00:11', 'receiver-b|02:00:00:00:00:11']);
  assert.equal(toggles[0].checked, true);
  assert.equal(toggles[1].checked, false);

  context.renderReceiverBssidPreferences(panel, {
    ...d, control_enabled: false,
  }, inventory);
  assert.equal(toggles.every(toggle => toggle.disabled), true);
  context.renderReceiverBssidPreferences(panel, d, inventory);
  assert.equal(toggles.every(toggle => toggle.disabled), false);

  document.activeElement = toggles[0];
  toggles[0].checked = false;
  inventory[0].routes[0].policy.bssid_enabled = true;
  context.renderReceiverBssidPreferences(panel, d, inventory);
  assert.equal(toggles[0].checked, false);
  assert.equal(document.activeElement, toggles[0]);

  const writes = [];
  context.saveBssidEnabled = (...args) => writes.push(args);
  toggles[0].dispatch('change');
  assert.deepEqual(writes, [['receiver-a', '02:00:00:00:00:11', false]]);
});

test('BSSID writes retain the shared authorization flow and visible errors', async () => {
  const {context} = makePreferenceEnvironment();
  const writes = [];
  context.lastSnap = {};
  context.postControlledJson = async (...args) => {
    writes.push(args);
    throw new Error('mocked BSSID failure');
  };
  context.renderBssidStatuses = () => {};
  context.bssidToggleError = '';
  vm.runInContext(bssidSaveSource, context);
  await context.saveBssidEnabled('receiver-a', '02:00:00:00:00:11', false);
  assert.deepEqual(JSON.parse(JSON.stringify(writes)), [[
    '/api/bssid',
    {receiver_id: 'receiver-a', bssid: '02:00:00:00:00:11', enabled: false},
  ]]);
  assert.equal(context.bssidToggleError, 'mocked BSSID failure');
  assert.equal(context.bssidTogglePending.size, 0);
  assert.match(bssidSaveSource, /bssidToggleError=error\.message/);
  assert.match(scripts, /bssidToggleError\|\|\s*Object\.values/);
  assert.match(controlledWriteSource, /Authorization='Bearer '\+password/);
  assert.match(scripts, /async function postControlledJson[\s\S]*fetchControlled\(path/);
});
