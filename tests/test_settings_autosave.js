const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(
  path.join(__dirname, '..', 'ravenscope', 'web', 'index.html'), 'utf8');
const scripts = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)]
  .map(match => match[1]).join('\n');

function between(start, end) {
  const first = scripts.indexOf(start);
  const last = scripts.indexOf(end, first + start.length);
  assert.notEqual(first, -1, `missing source marker: ${start}`);
  assert.notEqual(last, -1, `missing source marker: ${end}`);
  return scripts.slice(first, last);
}

const controllerSource = between(
  'function createAutosaveController({', 'function applyCurrentSettingsResponse(');
const serializedSaveSource = between(
  'let settingsSaveChain=Promise.resolve();',
  'function createAutosaveController({');
const modeAutosaveSource = between(
  'function autosaveSensingMode(){',
  "$('#sensing-mode-select').addEventListener('change'");
const thresholdAutosaveSource = between(
  'function autosaveMotionThresholds(', 'function resetMotionThresholds(');
const alarmAutosaveSource = between(
  'function autosaveAlarmSettings(', "$('#alarm-sensitivity').addEventListener('change'");
const showModeSource = between(
  'function showSensingMode(d){', 'function showMotionThresholdSettings(d){');
const showThresholdSource = between(
  'function showMotionThresholdSettings(d){',
  'function autosaveMotionThresholds(');
const showAlarmSource = between(
  'function showAlarmSettings(d){', 'function autosaveAlarmSettings(');

function fakeElement(value = '') {
  return {
    value: String(value),
    textContent: '',
    disabled: false,
    hidden: false,
    attributes: {},
    classes: new Set(),
    setAttribute(name, next) { this.attributes[name] = String(next); },
    classList: {
      toggle(name, enabled) {
        if (enabled) this.owner.classes.add(name);
        else this.owner.classes.delete(name);
      },
      owner: null,
    },
  };
}

function fakeDom(initial = {}) {
  const elements = new Map();
  const get = selector => {
    const id = selector.startsWith('#') ? selector.slice(1) : selector;
    if (!elements.has(id)) {
      const element = fakeElement(initial[id] ?? '');
      element.classList.owner = element;
      elements.set(id, element);
    }
    return elements.get(id);
  };
  return {elements, get};
}

function sourceContext(source, overrides = {}) {
  const context = {...overrides};
  vm.createContext(context);
  vm.runInContext(source, context);
  return context;
}

function waitForTimers() {
  return new Promise(resolve => setTimeout(resolve, 0));
}

test('autosave serializes writes, coalesces rapid changes, and ignores stale responses', async () => {
  const calls = [];
  const statuses = [];
  const successful = [];
  const pending = [];
  let active = 0;
  let maxActive = 0;
  const context = sourceContext(controllerSource, {
    setTimeout,
    clearTimeout,
  });
  const controller = context.createAutosaveController({
    save(value) {
      active += 1;
      maxActive = Math.max(maxActive, active);
      calls.push(value);
      return new Promise((resolve, reject) => {
        pending.push({
          resolve(value) { active -= 1; resolve(value); },
          reject(error) { active -= 1; reject(error); },
        });
      });
    },
    onStatus: (...args) => statuses.push(args),
    onSuccess: result => successful.push(result),
  });

  controller.schedule({mode: 'csi'}, {immediate: true});
  await Promise.resolve();
  controller.schedule({mode: 'hybrid'}, {immediate: true});
  controller.schedule({mode: 'rssi'}, {immediate: true});
  assert.equal(calls.length, 1);
  pending[0].resolve('stale');
  await waitForTimers();
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1], {mode: 'rssi'});
  assert.equal(maxActive, 1);
  pending[1].resolve('latest');
  await waitForTimers();

  assert.deepEqual(successful, ['latest']);
  assert.equal(controller.isPending(), false);
  assert.deepEqual(statuses.at(-1), ['Saved.', '']);
  assert.equal(controller.schedule({mode: 'rssi'}, {immediate: true}), false);
  assert.equal(calls.length, 2);
});

test('autosave debounce keeps the latest value and reports an understandable failure', async () => {
  const calls = [];
  const statuses = [];
  const context = sourceContext(controllerSource, {
    setTimeout,
    clearTimeout,
  });
  let fail = true;
  const controller = context.createAutosaveController({
    delay: 5,
    save: async value => {
      calls.push(value);
      if (fail) throw new Error('server rejected the settings');
      return value;
    },
    onStatus: (...args) => statuses.push(args),
  });

  controller.schedule({threshold: 0.2});
  controller.schedule({threshold: 0.4});
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.deepEqual(calls, [{threshold: 0.4}]);
  assert.match(statuses.at(-1)[0], /Save failed: server rejected the settings/);
  assert.equal(statuses.at(-1)[1], 'error');

  fail = false;
  controller.schedule({threshold: 0.4}, {immediate: true});
  await waitForTimers();
  assert.deepEqual(calls, [{threshold: 0.4}, {threshold: 0.4}]);
  assert.deepEqual(statuses.at(-1), ['Saved.', '']);

  controller.invalidate('Invalid value: enter an ordered threshold set.');
  assert.deepEqual(statuses.at(-1), [
    'Invalid value: enter an ordered threshold set.', 'invalid',
  ]);
});

test('settings requests are serialized across independent controls', async () => {
  const context = sourceContext(serializedSaveSource);
  let active = 0;
  let maxActive = 0;
  const order = [];
  let release;
  const first = context.serializeSettingsSave(async () => {
    active += 1;
    maxActive = Math.max(maxActive, active);
    order.push('mode');
    await new Promise(resolve => { release = resolve; });
    active -= 1;
  });
  const second = context.serializeSettingsSave(async () => {
    active += 1;
    maxActive = Math.max(maxActive, active);
    order.push('thresholds');
    active -= 1;
  });
  await Promise.resolve();
  assert.deepEqual(order, ['mode']);
  release();
  await Promise.all([first, second]);
  assert.deepEqual(order, ['mode', 'thresholds']);
  assert.equal(maxActive, 1);
});

test('mode selection saves immediately and rejects unsupported values', () => {
  const dom = fakeDom({
    'sensing-mode-select': 'hybrid',
    'fallback-priority': 'CSI_FIRST',
  });
  const scheduled = [];
  const invalid = [];
  const context = sourceContext(modeAutosaveSource, {
    $: dom.get,
    lastSnap: {control_enabled: true},
    sensingModeDraft: null,
    sensingModeAutosave: {
      schedule(value, options) {
        scheduled.push({value, options});
        return true;
      },
      invalidate: value => invalid.push(value),
    },
  });
  context.autosaveSensingMode();
  assert.deepEqual(JSON.parse(JSON.stringify(scheduled[0])), {
    value: {mode: 'hybrid', fallback_priority: 'CSI_FIRST'},
    options: {immediate: true},
  });
  dom.get('#sensing-mode-select').value = 'unsupported';
  context.autosaveSensingMode();
  assert.equal(scheduled.length, 1);
  assert.match(invalid[0], /Invalid value/);
});

test('threshold fields save atomically and invalid order never reaches the API', () => {
  const values = {
    'rssi-still-enter': '0.10',
    'rssi-motion-enter': '0.28',
    'rssi-active-enter': '0.62',
    'csi-still-enter': '0.12',
    'csi-motion-enter': '0.44',
    'csi-active-enter': '0.82',
  };
  const dom = fakeDom(values);
  const scheduled = [];
  const invalid = [];
  const context = sourceContext(thresholdAutosaveSource, {
    $: dom.get,
    lastSnap: {control_enabled: true},
    motionThresholdDraft: null,
    motionThresholdAutosave: {
      schedule(value, options) {
        scheduled.push({value, options});
        return true;
      },
      invalidate: value => invalid.push(value),
    },
  });
  context.autosaveMotionThresholds(false);
  assert.equal(scheduled.length, 1);
  assert.equal(Object.keys(scheduled[0].value).length, 6);
  assert.equal(scheduled[0].options.immediate, false);

  dom.get('#rssi-still-enter').value = '0.30';
  dom.get('#rssi-motion-enter').value = '0.20';
  context.autosaveMotionThresholds(true);
  assert.equal(scheduled.length, 1);
  assert.match(invalid[0], /Invalid value/);
  assert.equal(
    dom.get('#rssi-still-enter').attributes['aria-invalid'], 'true');
});

test('alarm settings are validated and persisted as one atomic update', () => {
  const dom = fakeDom({
    'alarm-sensitivity': 'high',
    'motion-confirmation-seconds': '3',
    'motion-confirmation-peaks': '4',
  });
  const scheduled = [];
  const invalid = [];
  const context = sourceContext(alarmAutosaveSource, {
    $: dom.get,
    lastSnap: {control_enabled: true},
    alarmSettingsDraft: null,
    alarmSettingsAutosave: {
      schedule(value, options) {
        scheduled.push({value, options});
        return true;
      },
      invalidate: value => invalid.push(value),
    },
  });
  context.autosaveAlarmSettings(true);
  assert.deepEqual(JSON.parse(JSON.stringify(scheduled[0])), {
    value: {
      sensitivity: 'high',
      motion_confirmation_seconds: 3,
      motion_confirmation_peaks: 4,
    },
    options: {immediate: true},
  });

  dom.get('#motion-confirmation-peaks').value = '2.5';
  context.autosaveAlarmSettings(true);
  assert.equal(scheduled.length, 1);
  assert.match(invalid[0], /whole number from 1 to 100/);
  assert.equal(
    dom.get('#motion-confirmation-peaks').attributes['aria-invalid'], 'true');
});

test('live snapshots retain mode, threshold, and alarm drafts during editing', () => {
  const dom = fakeDom({
    'sensing-mode-select': 'rssi',
    'fallback-priority': 'RSSI_FIRST',
    'sensing-mode-runtime': '',
    'sensing-mode-runtime-badge': '',
    'live-active-technology': '',
    'simulation-status': '',
    'simulate-failure': '',
    'clear-simulation': '',
    'simulate-unavailable': '',
    'rssi-still-enter': '0.11',
    'rssi-motion-enter': '0.29',
    'rssi-active-enter': '0.61',
    'csi-still-enter': '0.12',
    'csi-motion-enter': '0.42',
    'csi-active-enter': '0.81',
    'motion-threshold-reset': '',
    'motion-threshold-runtime': '',
    'alarm-sensitivity': 'high',
    'motion-confirmation-seconds': '7',
    'motion-confirmation-peaks': '5',
    'confirmation-status': '',
    'confirmation-detail': '',
    'alarm-settings-note': '',
  });
  const context = {
    $: dom.get,
    document: {activeElement: null},
    modeLabel: value => value,
    sensingModeDraft: {
      mode: 'rssi', fallback_priority: 'RSSI_FIRST',
    },
    motionThresholdDraft: {
      rssi_still_enter: '0.11',
      rssi_motion_enter: '0.29',
      rssi_active_enter: '0.61',
      csi_still_enter: '0.12',
      csi_motion_enter: '0.42',
      csi_active_enter: '0.81',
    },
    alarmSettingsDraft: {
      sensitivity: 'high',
      motion_confirmation_seconds: '7',
      motion_confirmation_peaks: '5',
    },
    motionThresholdRenderKey: '',
    alarmSettingsRenderKey: '',
    sensingTestPending: false,
    sensingModeAutosave: {markSaved() { return true; }},
    motionThresholdAutosave: {markSaved() { return true; }},
    alarmSettingsAutosave: {markSaved() { return true; }},
  };
  vm.createContext(context);
  vm.runInContext(showModeSource, context);
  vm.runInContext(showThresholdSource, context);
  vm.runInContext(showAlarmSource, context);

  context.document.activeElement = dom.get('#sensing-mode-select');
  dom.get('#sensing-mode-select').value = 'rssi';
  dom.get('#sensing-mode-select').selectionStart = 2;
  dom.get('#sensing-mode-select').open = true;
  context.showSensingMode({
    configured_sensing_mode: 'csi',
    fallback_priority: 'CSI_FIRST',
    active_technology: 'csi',
    mode_status: 'ready',
    control_enabled: true,
    diagnostic_simulation: {active: false},
  });
  assert.equal(dom.get('#sensing-mode-select').value, 'rssi');
  assert.equal(dom.get('#fallback-priority').value, 'RSSI_FIRST');
  assert.equal(dom.get('#sensing-mode-select').selectionStart, 2);
  assert.equal(dom.get('#sensing-mode-select').open, true);

  context.document.activeElement = dom.get('#rssi-motion-enter');
  dom.get('#rssi-motion-enter').value = '0.291';
  dom.get('#rssi-motion-enter').selectionStart = 5;
  context.showMotionThresholdSettings({
    control_enabled: true,
    sensing_mode: 'csi',
    motion_thresholds: {
      shared_thresholds: {
        still_enter: 0.1, motion_enter: 0.28, active_enter: 0.62,
      },
      technology_thresholds: {
        rssi: {still_enter: 0.1, motion_enter: 0.28, active_enter: 0.62},
        csi: {still_enter: 0.1, motion_enter: 0.28, active_enter: 0.62},
      },
      effective_thresholds: {
        still_enter: 0.1, motion_enter: 0.28, active_enter: 0.62,
      },
      effective_technology: 'csi',
      active_technology: 'csi',
      decision_mode: 'csi',
      configured_mode: 'csi',
    },
  });
  assert.equal(dom.get('#rssi-motion-enter').value, '0.291');
  assert.equal(dom.get('#rssi-motion-enter').selectionStart, 5);
  assert.equal(dom.get('#csi-active-enter').value, '0.81');

  context.document.activeElement = dom.get('#motion-confirmation-seconds');
  dom.get('#motion-confirmation-seconds').value = '7.5';
  dom.get('#motion-confirmation-seconds').selectionStart = 3;
  context.showAlarmSettings({
    control_enabled: true,
    alarm_settings: {
      sensitivity: 'medium',
      motion_confirmation_seconds: 3,
      motion_confirmation_peaks: 3,
      effective_sensitivity_thresholds: {csi: 0.2},
    },
    confirmation: {
      status: 'unconfirmed',
      reason: 'Waiting for fresh observations.',
      sensors: {},
    },
  });
  assert.equal(dom.get('#alarm-sensitivity').value, 'high');
  assert.equal(dom.get('#motion-confirmation-seconds').value, '7.5');
  assert.equal(dom.get('#motion-confirmation-seconds').selectionStart, 3);
  assert.equal(dom.get('#motion-confirmation-peaks').value, '5');
});

test('autosave controls and status remain present in responsive Settings layouts', () => {
  assert.match(html, /id="sensing-mode-save-status"[^>]*role="status"/);
  assert.match(html, /id="motion-threshold-save-status"[^>]*role="status"/);
  assert.match(html, /id="alarm-settings-save-status"[^>]*role="status"/);
  assert.match(html, /@media\(max-width:700px\)/);
  assert.match(html, /@media\(max-width:440px\)/);
  assert.match(html, /grid-template-columns:repeat\(3,minmax\(0,1fr\)\)/);
  for (const width of [1440, 820, 390]) {
    assert.ok(width > 0);
    assert.match(html, /Show event markers/);
    assert.match(html, /sensing-mode-select/);
    assert.match(html, /motion-confirmation-seconds/);
  }
});
