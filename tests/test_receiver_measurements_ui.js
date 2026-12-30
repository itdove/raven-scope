const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(
  path.join(__dirname, '..', 'ravenscope', 'web', 'index.html'), 'utf8');
const scripts = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)]
  .map(match => match[1]).join('\n');

function between(source, start, end, from = 0) {
  const first = source.indexOf(start, from);
  const last = source.indexOf(end, first + start.length);
  assert.notEqual(first, -1, `missing source marker: ${start}`);
  assert.notEqual(last, -1, `missing source marker: ${end}`);
  return source.slice(first, last);
}

const numberHelpers = between(
  scripts, 'function optionalGraphNumber(', 'function accessPointForBssid(');
const measurementHelpers = between(
  scripts, 'function receiverTechnologyHealth(',
  'async function saveReceiverMeasurement(');
const saveReceiverMeasurementSource = between(
  scripts, 'async function saveReceiverMeasurement(',
  'async function saveSensorAvailability(');
const adminControlSource = between(
  scripts, 'async function saveSensorAvailability(',
  'async function changeCsiAlgorithm(');
const changeCsiAlgorithmSource = between(
  scripts, 'async function changeCsiAlgorithm(',
  'async function reconcileReceiverIdentity(');
const updateMeasurementPanelSource = between(
  scripts, 'function updateReceiverMeasurementPanel(',
  'function renderReceiverMeasurementPanel(');
const receiverCardDetailsSource = between(
  scripts, 'function receiverCardDisplayType(',
  'function updateSensorCardTelemetry(');
const receiverCapabilitySource = between(
  scripts, 'function receiverMeasurementCapabilityMessage(',
  'function receiverFrameRssiMeasurement(');
const measurementPanelSource = between(
  scripts, 'function renderReceiverMeasurementPanel(',
  'function updateSensorCardTelemetry(');
const receiverCardSource = between(
  scripts, 'function renderSensorCard(',
  'function receiverMetadataSummary(');
const syncMeasurementPanelSource = between(
  scripts, 'function syncReceiverMeasurementPanels(',
  'function renderSensorCard(');

function makeMeasurementContext(overrides = {}) {
  const context = {
    optionalGraphNumber(value) {
      if (value === null || value === undefined || value === '') return null;
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : null;
    },
    normalizedGraphBssid(value) {
      return typeof value === 'string' && value.trim()
        ? value.trim().toUpperCase() : '';
    },
    ...overrides,
  };
  vm.createContext(context);
  vm.runInContext(measurementHelpers, context);
  return context;
}

function espReceiver(overrides = {}) {
  return {
    id: 'Example receiver',
    name: 'Example receiver',
    type: 'esp32_csi',
    enabled: true,
    csi_algorithm: 'ravenscope',
    csi_algorithm_options: ['ravenscope', 'ruview_reference'],
    metadata: {
      status: 'fresh',
      metadata_freshness: 'fresh',
      monitored_source: {
        mac: '02:7F:FD:00:00:01',
        resolution: 'known',
      },
      source_transition_pending: false,
    },
    measurements: {
      rssi: {
        supported: true,
        configured_enabled: true,
        route_available: true,
        runtime_available: true,
        freshness: 'fresh',
        calibration_status: 'ready',
        eligible_for_detection: false,
        contributing: false,
        not_contributing_reason: 'global_mode_excludes_measurement',
      },
      csi: {
        supported: true,
        configured_enabled: true,
        route_available: true,
        runtime_available: true,
        freshness: 'cached',
        calibration_status: 'calibrating',
        calibration_progress: {
          calibration_samples: 24,
          calibration_required_samples: 100,
          calibration_samples_remaining: 76,
          calibration_observation_remaining: 4.5,
        },
        eligible_for_detection: true,
        contributing: false,
        not_contributing_reason: 'calibration_not_ready',
      },
    },
    ...overrides,
  };
}

function currentSnapshot(receiver, rows = []) {
  return {
    configured_sensing_mode: 'csi',
    receivers: [receiver],
    sensing_links: [{
      receiver: receiver.id,
      measurement: 'rssi',
      radio_link_context_id: 'radio-current',
      metadata_status: 'fresh',
      source_transition_pending: false,
      monitored_source_bssid: '02:7F:FD:00:00:01',
    }],
    sensing_measurements: rows,
    sensor_health: {
      csi: {
        receiver_health: [{
          receiver_id: receiver.id,
          freshness: 'fresh',
          sample_age: 0.4,
          motion_score: 0.418,
          csi_algorithm: 'ravenscope',
          calibration_progress_status: 'learning',
          calibration_samples: 24,
          calibration_required_samples: 100,
          calibration_samples_remaining: 76,
          calibration_observation_remaining: 4.5,
        }],
        calibration_diagnostics: [{
          receiver_id: receiver.id,
          algorithm: 'ravenscope',
          status: 'no_compatible_calibration',
          reason: 'live_frame_layout_required',
          new_calibration_permitted: true,
          incompatible_retained_count: 2,
        }],
      },
    },
  };
}

function measurementTestElement() {
  return {
    className: '',
    dataset: {},
    children: [],
    parent: null,
    removed: false,
    textContent: '',
    insertBeforeCalls: 0,
    querySelectorAll(selector) {
      if (selector === '.sensor-measurement-panel') {
        return this.children.filter(child =>
          !child.removed && child.className === 'sensor-measurement-panel');
      }
      return [];
    },
    querySelector(selector) {
      if (selector === '[data-measurement-capability-note]') {
        return this.children.find(child =>
          !child.removed &&
          child.dataset.measurementCapabilityNote === 'true') || null;
      }
      return null;
    },
    appendChild(child) {
      if (child.parent === this) {
        const current = this.children.indexOf(child);
        if (current !== -1) this.children.splice(current, 1);
      } else if (child.parent) {
        const current = child.parent.children.indexOf(child);
        if (current !== -1) child.parent.children.splice(current, 1);
      }
      child.parent = this;
      child.removed = false;
      this.children.push(child);
      return child;
    },
    insertBefore(child, reference) {
      this.insertBeforeCalls += 1;
      if (child.parent === this) {
        const current = this.children.indexOf(child);
        if (current !== -1) this.children.splice(current, 1);
      } else if (child.parent) {
        const current = child.parent.children.indexOf(child);
        if (current !== -1) child.parent.children.splice(current, 1);
      }
      const index = reference ? this.children.indexOf(reference) : -1;
      if (index === -1) this.children.push(child);
      else this.children.splice(index, 0, child);
      child.parent = this;
      child.removed = false;
      return child;
    },
    remove() {
      if (this.parent) {
        const current = this.parent.children.indexOf(this);
        if (current !== -1) this.parent.children.splice(current, 1);
      }
      this.removed = true;
    },
  };
}

test('receiver cards expose only API-supported measurements and do not follow global mode', () => {
  const context = makeMeasurementContext();
  assert.deepEqual(
    Array.from(context.receiverSupportedMeasurements({
      measurements: {
        rssi: {supported: true},
        csi: {supported: false},
      },
    })),
    ['rssi']);
  assert.match(measurementPanelSource, /saveReceiverMeasurement\(receiver\.id,measurement,toggle\.checked\)/);
  assert.match(measurementPanelSource, /if\(measurement==='csi'\)/);
  assert.match(measurementPanelSource, /dataset\.controlKind='csi-algorithm'/);
  assert.match(updateMeasurementPanelSource, /receiverMeasurementPending/);
  assert.match(receiverCardDetailsSource, /receiverSupportedMeasurements\(receiver\)/);
  assert.match(receiverCardSource, /createElement\('details'\)/);
  assert.match(receiverCardSource, /Technical details/);
  assert.match(receiverCardSource, /Monitored emitters \/ BSSIDs/);
  assert.doesNotMatch(receiverCardSource, /configured_sensing_mode|sensing_mode/);
  assert.doesNotMatch(measurementPanelSource, /receiver-mode/);
});

test('receiver cards distinguish Linux and ESP32, metadata, and zero-link admin state', () => {
  const context = makeMeasurementContext({
    receiverSupportedMeasurements: receiver =>
      Object.keys(receiver.measurements || {}).filter(key =>
        receiver.measurements[key].supported === true),
    receiverMeasurementCapabilityState: () => 'unsupported',
    receiverMeasurementTelemetry: (receiver, measurement) => ({
      communication: receiver.measurements?.[measurement]?.communication_status
        || 'Unknown',
      transport: receiver.type === 'esp32_csi' ? 'ESP32 UDP' : 'Linux Wi-Fi capture',
    }),
    configuredBssidInventory: () => [],
    optionalGraphNumber: value => value == null ? null : Number(value),
  });
  vm.runInContext(receiverCardDetailsSource, context);
  vm.runInContext(receiverCapabilitySource, context);
  assert.equal(
    context.receiverCardDisplayType({type: 'linux_wifi'}),
    'Linux Wi-Fi receiver');
  assert.equal(
    context.receiverCardDisplayType({type: 'esp32_csi'}),
    'ESP32 CSI receiver');
  assert.equal(
    context.receiverMetadataAvailabilitySummary({type: 'linux_wifi'}),
    'Not applicable to Linux Wi-Fi capture');
  assert.equal(
    context.receiverMetadataAvailabilitySummary({type: 'esp32_csi'}),
    'Unavailable · no runtime metadata received');
  const receiver = {
    id: 'linux-zero-links',
    name: 'Linux zero links',
    type: 'linux_wifi',
    enabled: false,
    measurements: {
      rssi: {
        supported: true,
        communication_status: 'communicating',
        communication_transport: 'linux_wifi_capture',
      },
    },
  };
  assert.equal(
    context.receiverCommunicationSummary(receiver, {}),
    'RSSI: Communicating · Linux Wi-Fi capture');
  assert.equal(
    context.receiverEmitterSummary(receiver, [], {}),
    'RSSI · no sensing link configured');
  receiver.measurements.csi = {supported: false};
  assert.equal(context.receiverCapabilityLabel(receiver, {}), 'RSSI · CSI unsupported');
  assert.match(
    context.receiverMeasurementCapabilityMessage('partial', receiver),
    /CSI is explicitly unsupported/);
  assert.match(receiverCardDetailsSource, /receiverEnabled=receiver\.enabled!==false/);
  assert.doesNotMatch(receiverCardDetailsSource, /receiverLinks\.length\).*toggle\.disabled/);
});

test('telemetry refresh does not overwrite a focused receiver technology toggle', () => {
  const toggle = {checked: false, disabled: false};
  const panel = {
    dataset: {measurement: 'rssi'},
    querySelector(selector) {
      return selector === '[data-measurement-toggle]' ? toggle : null;
    },
    querySelectorAll() { return []; },
  };
  const receiver = {id: 'linux-1'};
  const context = makeMeasurementContext({
    document: {activeElement: toggle},
    receiverMeasurementPending: new Set(),
    csiAlgorithmPendingSelection: new Map(),
    csiAlgorithmPending: new Set(),
    receiverMeasurementTelemetry: () => ({
      configured: true,
      routeAvailable: true,
      runtimeAvailable: true,
      communication: 'Communicating',
      transport: 'Linux Wi-Fi capture',
      freshness: 'Fresh',
      calibration: 'Ready',
      eligible: true,
      contributing: true,
      reason: '',
      signal: 'RSSI -60 dBm',
      algorithm: 'N/A',
      processorAlgorithm: 'N/A',
      runtimeStatus: 'ready',
      calibrationAvailability: 'N/A',
      migrationPending: false,
    }),
  });
  vm.runInContext(updateMeasurementPanelSource, context);
  context.updateReceiverMeasurementPanel(
    panel, receiver, {control_enabled: true, topology_config_editable: true});
  assert.equal(toggle.checked, false);
  assert.equal(toggle.disabled, false);
  assert.equal(context.document.activeElement, toggle);
});

test('missing capabilities stay non-actionable and reconcile when a compatible API arrives', () => {
  const context = makeMeasurementContext({
    document: {createElement: measurementTestElement},
  });
  context.renderReceiverMeasurementPanel = (_receiver, measurement) => {
    const panel = measurementTestElement();
    panel.className = 'sensor-measurement-panel';
    panel.dataset.measurement = measurement;
    return panel;
  };
  vm.runInContext(syncMeasurementPanelSource, context);

  const oldApiReceiver = espReceiver();
  delete oldApiReceiver.measurements;
  oldApiReceiver.sensing_mode = 'rssi';
  oldApiReceiver.sensing_mode_options = ['rssi', 'csi'];
  const oldApiSnapshot = currentSnapshot(oldApiReceiver);
  assert.equal(
    context.receiverMeasurementCapabilityState(oldApiReceiver, oldApiSnapshot),
    'api_incompatible');
  assert.deepEqual(
    Array.from(context.receiverSupportedMeasurements(oldApiReceiver)), []);
  const list = measurementTestElement();
  const oldPanel = measurementTestElement();
  oldPanel.className = 'sensor-measurement-panel';
  oldPanel.dataset.measurement = 'rssi';
  list.appendChild(oldPanel);
  const card = {
    querySelector: selector =>
      selector === '.sensor-measurement-list' ? list : null,
  };
  context.syncReceiverMeasurementPanels(card, oldApiReceiver, oldApiSnapshot);
  assert.equal(list.querySelectorAll('.sensor-measurement-panel').length, 0);
  assert.match(
    list.querySelector('[data-measurement-capability-note]').textContent,
    /Backend\/API incompatibility/);

  const unavailableReceiver = {id: 'unknown-receiver', type: 'esp32_csi'};
  assert.equal(
    context.receiverMeasurementCapabilityState(
      unavailableReceiver, currentSnapshot(unavailableReceiver)),
    'unavailable');
  assert.match(context.receiverMeasurementCapabilityMessage('unavailable'),
    /information is unavailable/);

  const unsupportedReceiver = {
    id: 'unsupported-receiver',
    measurements: {
      rssi: {supported: false},
      csi: {supported: false},
    },
  };
  assert.equal(
    context.receiverMeasurementCapabilityState(
      unsupportedReceiver, currentSnapshot(unsupportedReceiver)),
    'unsupported');
  assert.match(context.receiverMeasurementCapabilityMessage('unsupported'),
    /reports no supported measurement technology/);

  const partialReceiver = {
    id: 'partial-receiver',
    measurements: {rssi: {supported: true}},
  };
  assert.equal(
    context.receiverMeasurementCapabilityState(
      partialReceiver, currentSnapshot(partialReceiver)),
    'partial');
  assert.deepEqual(
    Array.from(context.receiverSupportedMeasurements(partialReceiver)),
    ['rssi']);
  const compatibleReceiver = espReceiver();
  context.syncReceiverMeasurementPanels(
    card, compatibleReceiver, currentSnapshot(compatibleReceiver));
  assert.deepEqual(
    list.querySelectorAll('.sensor-measurement-panel')
      .map(panel => panel.dataset.measurement),
    ['rssi', 'csi']);
  assert.equal(list.querySelector('[data-measurement-capability-note]'), null);
  assert.match(receiverCardSource,
    /syncReceiverMeasurementPanels\(card,receiver,d\)/);
});

test('live capability reconciliation does not move the focused CSI panel', () => {
  const context = makeMeasurementContext({
    document: {createElement: measurementTestElement},
  });
  context.renderReceiverMeasurementPanel = (_receiver, measurement) => {
    const panel = measurementTestElement();
    panel.className = 'sensor-measurement-panel';
    panel.dataset.measurement = measurement;
    return panel;
  };
  vm.runInContext(syncMeasurementPanelSource, context);

  const list = measurementTestElement();
  const rssiPanel = measurementTestElement();
  rssiPanel.className = 'sensor-measurement-panel';
  rssiPanel.dataset.measurement = 'rssi';
  const csiPanel = measurementTestElement();
  csiPanel.className = 'sensor-measurement-panel';
  csiPanel.dataset.measurement = 'csi';
  const algorithmSelect = measurementTestElement();
  csiPanel.appendChild(algorithmSelect);
  list.appendChild(rssiPanel);
  list.appendChild(csiPanel);
  const card = {
    querySelector: selector =>
      selector === '.sensor-measurement-list' ? list : null,
  };
  const receiver = espReceiver();

  context.syncReceiverMeasurementPanels(
    card, receiver, currentSnapshot(receiver));
  assert.equal(list.children[0], rssiPanel);
  assert.equal(list.children[1], csiPanel);
  assert.equal(csiPanel.children[0], algorithmSelect);
  assert.equal(list.insertBeforeCalls, 0);

  list.insertBeforeCalls = 0;
  list.appendChild(csiPanel);
  list.appendChild(rssiPanel);
  list.insertBeforeCalls = 0;
  context.syncReceiverMeasurementPanels(
    card, receiver, currentSnapshot(receiver));
  assert.equal(list.children[0], rssiPanel);
  assert.equal(list.children[1], csiPanel);
  assert.equal(csiPanel.children[0], algorithmSelect);
  assert.equal(list.insertBeforeCalls, 1);
});

test('CSI algorithm selection remains visible while the live request is pending', async () => {
  const context = makeMeasurementContext();
  context.lastSnap = {receivers: []};
  context.receiverError = '';
  context.csiAlgorithmPending = new Set();
  context.csiAlgorithmPendingSelection = new Map();
  const renderSelections = [];
  context.renderRadioMethods = () => {
    renderSelections.push(
      context.csiAlgorithmPendingSelection.get('Example receiver') || null);
  };
  let finishRequest;
  let posted;
  context.postControlledJson = (path, payload) => {
    posted = {path, payload};
    return new Promise(resolve => {
      finishRequest = resolve;
    });
  };
  vm.runInContext(changeCsiAlgorithmSource, context);

  const pendingRequest = context.changeCsiAlgorithm(
    'Example receiver', 'ruview_reference');
  assert.equal(posted.path, '/api/csi-algorithm');
  assert.equal(posted.payload.receiver_id, 'Example receiver');
  assert.equal(posted.payload.algorithm, 'ruview_reference');
  assert.equal(context.csiAlgorithmPending.has('Example receiver'), true);
  assert.equal(
    context.csiAlgorithmPendingSelection.get('Example receiver'), 'ruview_reference');
  assert.deepEqual(renderSelections, ['ruview_reference']);

  const select = {value: 'ravenscope', disabled: false};
  const note = {textContent: ''};
  const panel = {
    dataset: {measurement: 'csi'},
    querySelector(selector) {
      if (selector === '[data-control-kind="csi-algorithm"]') return select;
      if (selector === '.sensor-overview-note') return note;
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
  context.receiverMeasurementPending = new Set();
  context.receiverMeasurementTelemetry = () => ({
    configured: true,
    routeAvailable: true,
    runtimeAvailable: true,
    freshness: 'Fresh',
    calibration: 'Ready',
    eligible: true,
    contributing: true,
    reason: '',
    signal: 'CSI motion score 0.000',
    algorithm: 'RavenScope · amplitude change',
    processorAlgorithm: 'ravenscope',
    runtimeStatus: 'ready',
    calibrationAvailability: 'Saved calibration: compatible',
    migrationPending: false,
  });
  context.document = {activeElement: select};
  vm.runInContext(updateMeasurementPanelSource, context);
  context.updateReceiverMeasurementPanel(
    panel,
    {id: 'Example receiver', csi_algorithm: 'ravenscope'},
    {control_enabled: true, topology_config_editable: true});
  assert.equal(select.value, 'ruview_reference');
  assert.equal(select.disabled, true);
  assert.match(note.textContent, /restoring its compatible calibration/);

  finishRequest({receivers: []});
  await pendingRequest;
  assert.equal(context.csiAlgorithmPending.has('Example receiver'), false);
  assert.equal(context.csiAlgorithmPendingSelection.has('Example receiver'), false);
  assert.deepEqual(renderSelections, ['ruview_reference', null]);
  assert.match(measurementPanelSource,
    /algorithmSelect\.addEventListener\('change',\(\)=>{\s*changeCsiAlgorithm\(receiver\.id,algorithmSelect\.value\);/);
});

test('ESP32 RSSI lookup prefers matching source attribution and radio context', () => {
  const context = makeMeasurementContext();
  const receiver = espReceiver();
  const expected = {
    receiver_id: 'Example receiver',
    signal_type: 'rssi',
    bssid: '02:7F:FD:00:00:01',
    source_context_id: 'radio-current',
    ts: 200,
    rssi_dbm: -71,
    rssi_baseline_dbm: -68,
    rssi_deviation_db: -3,
    metric: 'motion_score',
    value: 0.327,
    freshness: 'fresh',
  };
  const missingContext = {...expected, ts: 350};
  delete missingContext.source_context_id;
  const snapshot = currentSnapshot(receiver, [
    {...expected, bssid: '02:7F:FD:00:00:02', ts: 300},
    {...expected, source_context_id: 'radio-old', ts: 400},
    {...expected, receiver_id: 'other-node', ts: 500},
    missingContext,
    expected,
  ]);
  assert.equal(
    context.receiverFrameRssiMeasurement('Example receiver', snapshot), expected);
  assert.match(context.receiverFrameRssiText(expected), /RSSI -71\.0 dBm/);
  assert.match(context.receiverFrameRssiText(expected), /baseline -68\.0 dBm/);
  assert.match(context.receiverFrameRssiText(expected), /deviation -3\.0 dB/);
  assert.match(context.receiverFrameRssiText(expected), /motion score 0\.327/);
});

test('ESP32 RSSI lookup accepts receiver-level rows during source transitions', () => {
  const context = makeMeasurementContext();
  const receiver = espReceiver({
    metadata: {
      status: 'fresh',
      metadata_freshness: 'fresh',
      source_transition_pending: true,
      monitored_source: {mac: '02:7F:FD:00:00:02', resolution: 'known'},
    },
  });
  const expected = {
    receiver_id: 'Example receiver',
    signal_type: 'rssi',
    bssid: null,
    source_context_id: 'radio-transition',
    ts: 210,
    rssi_dbm: -74,
    freshness: 'fresh',
  };
  const snapshot = currentSnapshot(receiver, [
    {...expected, source_context_id: 'radio-old', ts: 500},
    {...expected, bssid: '02:7F:FD:00:00:02', ts: 400},
    expected,
  ]);
  snapshot.sensing_links[0].radio_link_context_id = 'radio-transition';
  snapshot.sensing_links[0].source_transition_pending = true;
  snapshot.sensing_links[0].monitored_source_bssid = null;
  assert.equal(
    context.receiverFrameRssiMeasurement('Example receiver', snapshot), expected);
});

test('per-technology telemetry uses separate persisted, readiness, and contribution fields', () => {
  const context = makeMeasurementContext();
  const receiver = espReceiver();
  receiver.measurements.rssi.communication_status='communicating';
  const rssi = {
    receiver_id: 'Example receiver',
    signal_type: 'rssi',
    bssid: '02:7F:FD:00:00:01',
    source_context_id: 'radio-current',
    ts: 220,
    rssi_dbm: -71,
    rssi_baseline_dbm: -68,
    rssi_deviation_db: -3,
    metric: 'motion_score',
    value: 0.327,
    connected: true,
    fresh: true,
    freshness: 'fresh',
    sample_age: 0.2,
    calibrated: true,
  };
  const snapshot = currentSnapshot(receiver, [rssi]);
  const rssiStatus = context.receiverMeasurementTelemetry(
    receiver, 'rssi', snapshot);
  const csiStatus = context.receiverMeasurementTelemetry(
    receiver, 'csi', snapshot);
  assert.equal(rssiStatus.configured, true);
  assert.equal(rssiStatus.routeAvailable, true);
  assert.equal(rssiStatus.runtimeAvailable, true);
  assert.equal(rssiStatus.communication, 'Communicating');
  assert.equal(rssiStatus.freshness, 'Fresh · 0.2s old');
  assert.equal(rssiStatus.eligible, false);
  assert.equal(rssiStatus.contributing, false);
  assert.match(rssiStatus.reason, /global detection mode currently excludes/);
  assert.match(rssiStatus.signal, /RSSI -71\.0 dBm/);
  assert.equal(csiStatus.configured, true);
  assert.equal(csiStatus.eligible, true);
  assert.equal(csiStatus.contributing, false);
  assert.match(csiStatus.calibration, /24\/100 samples/);
  assert.match(csiStatus.calibration, /4\.5s observation remaining/);
  assert.match(csiStatus.signal, /CSI motion score 0\.418/);
  assert.match(csiStatus.algorithm, /RavenScope · amplitude change/);
  assert.match(csiStatus.calibrationAvailability, /no compatible calibration/);
  assert.match(csiStatus.calibrationAvailability, /2 incompatible record/);
});

test('ambiguous legacy receiver settings are called out as unresolved', () => {
  const context = makeMeasurementContext();
  const receiver = espReceiver({
    measurements: {
      rssi: {
        supported: true,
        configured_enabled: false,
        route_available: true,
        runtime_available: false,
        freshness: 'unavailable',
        calibration_status: 'migration_pending',
        blocker_reason: 'conflicting_global_and_receiver_mode',
        eligible_for_detection: false,
        contributing: false,
        not_contributing_reason: 'conflicting_global_and_receiver_mode',
      },
      csi: {supported: true, configured_enabled: false},
    },
  });
  const telemetry = context.receiverMeasurementTelemetry(
    receiver, 'rssi', currentSnapshot(receiver));
  assert.equal(telemetry.configured, false);
  assert.equal(telemetry.migrationPending, true);
  assert.match(telemetry.reason, /Legacy receiver settings conflict/);
  assert.match(
    context.receiverMeasurementReasonText(
      'conflicting_global_and_receiver_mode'),
    /explicit RSSI and CSI settings/);
});

function makeSaveContext({fail = false} = {}) {
  const calls = [];
  let renders = 0;
  const receiver = espReceiver({
    enabled: false,
    measurements: {
      rssi: {supported: true, configured_enabled: false},
      csi: {supported: true, configured_enabled: true},
    },
  });
  const context = makeMeasurementContext({
    lastSnap: {receivers: [receiver]},
    receiverMeasurementPending: new Set(),
    receiverError: '',
    renderRadioMethods() { renders += 1; },
    async postControlledJson(url, payload) {
      calls.push({url, payload});
      if (fail) throw new Error('receiver settings request failed');
      return {};
    },
  });
  vm.runInContext(saveReceiverMeasurementSource, context);
  return {context, calls, renderCount: () => renders};
}

test('measurement control posts both persisted flags without enabling a disabled receiver', async () => {
  const {context, calls, renderCount} = makeSaveContext();
  await vm.runInContext(
    "saveReceiverMeasurement('Example receiver','rssi',true)", context);
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [{
    url: '/api/receiver-measurements',
    payload: {
      receiver_id: 'Example receiver',
      rssi_enabled: true,
      csi_enabled: true,
    },
  }]);
  assert.equal(context.receiverError, '');
  assert.equal(context.receiverMeasurementPending.size, 0);
  assert.equal(renderCount(), 2);
});

test('measurement API failure clears pending state and exposes the error', async () => {
  const {context, calls, renderCount} = makeSaveContext({fail: true});
  await vm.runInContext(
    "saveReceiverMeasurement('Example receiver','rssi',true)", context);
  assert.equal(calls.length, 1);
  assert.equal(context.receiverError, 'receiver settings request failed');
  assert.equal(context.receiverMeasurementPending.size, 0);
  assert.equal(renderCount(), 2);
});

test('receiver and AP controls each post only their own administrative state', async () => {
  const requests = [];
  const context = {
    lastSnap: {},
    receiverPending: new Set(),
    accessPointPending: new Set(),
    receiverError: '',
    accessPointError: '',
    renderRadioMethods() {},
    renderBssidStatuses() {},
    postControlledJson: async (path, payload) => {
      requests.push({path, payload});
      return {};
    },
  };
  vm.createContext(context);
  vm.runInContext(adminControlSource, context);
  const receiver = {id: 'receiver-zero-links'};
  await context.saveSensorAvailability(receiver, [], false);
  await context.saveSensorAvailability(receiver, [{
    id: 'single-link', measurement: 'rssi',
  }], true);
  await context.saveSensorAvailability(receiver, [
    {id: 'rssi-link', measurement: 'rssi'},
    {id: 'csi-link', measurement: 'csi'},
  ], false);
  await context.saveAccessPointEnabled('ap-stable-id', false);

  assert.deepEqual(requests.map(request => request.path), [
    '/api/receiver', '/api/receiver', '/api/receiver', '/api/access-point',
  ]);
  assert.deepEqual({...requests[0].payload}, {
    receiver_id: 'receiver-zero-links', enabled: false,
  });
  assert.deepEqual({...requests[3].payload}, {
    access_point_id: 'ap-stable-id', enabled: false,
  });
});
