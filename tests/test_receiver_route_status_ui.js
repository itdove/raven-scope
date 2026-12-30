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

const routeStatusSource = between(
  'function receiverMeasurementRouteStatus(',
  'function renderReceiverLevelCsiMeasurements(');
const receiverLevelSource = between(
  'function renderReceiverLevelCsiMeasurements(',
  'function createBssidGauge(');
const measurementRenderSource = between(
  'function renderMeasurements(',
  'async function requestPairRecalibration(');

const bssidStatusText = {
  fresh: 'Fresh',
  live: 'Fresh',
  stale: 'Stale',
  cached: 'Cached',
  unavailable: 'Unavailable',
  'not-seen': 'No sample observed',
  disabled: 'Disabled',
  suspended: 'Administratively suspended',
};
const sourceBssid = '02:7F:FD:00:00:01';

function element() {
  return {
    className: '',
    textContent: '',
    children: [],
    style: {},
    attributes: {},
    append(...children) {
      this.children.push(...children);
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    setAttribute(name, value) {
      this.attributes[name] = value;
    },
  };
}

function statusSnapshot({
  metadataFreshness = 'fresh',
  rssi = {},
  csi = {},
  globalMode = 'hybrid',
} = {}) {
  const rssiRoute = {
    receiver_id: 'example-receiver',
    receiver_name: 'Example receiver',
    measurement: 'rssi',
    bssid: sourceBssid,
    source_scope: 'effective_monitored_source',
    enabled: true,
    status: 'fresh',
    sample_age: 0.2,
    communication_status: 'communicating',
    calibration_status: 'ready',
    eligible_for_detection: true,
    contributing: true,
    ...rssi,
  };
  const csiRoute = {
    receiver_id: 'example-receiver',
    receiver_name: 'Example receiver',
    measurement: 'csi',
    bssid: null,
    source_scope: 'receiver',
    enabled: true,
    status: 'fresh',
    sample_age: 0.1,
    communication_status: 'communicating',
    calibration_status: 'ready',
    eligible_for_detection: true,
    contributing: true,
    ...csi,
  };
  return {
    configured_sensing_mode: globalMode,
    receivers: [{
      id: 'example-receiver',
      name: 'Example receiver',
      node_id: 42,
      location: 'Example room B',
      enabled: true,
      sensing_mode: 'combined',
      csi_algorithm: 'ravenscope',
      metadata: {
        status: metadataFreshness,
        metadata_freshness: metadataFreshness,
        channel: 6,
        monitored_source: {
          mac: sourceBssid,
          ap_name: 'Example AP D',
          ap_location: 'Example room C',
          resolution: 'known',
        },
        effective_source_filter: {mac: sourceBssid},
        persisted_source_filter: {mac: sourceBssid, resolution: 'known'},
      },
    }],
    sensing_links: [{
      id: 'example-receiver-csi',
      receiver: 'example-receiver',
      receiver_name: 'Example receiver',
      receiver_location: 'Example room B',
      node_id: 42,
      measurement: 'csi',
      enabled: true,
      receiver_enabled: true,
      emitter_gate_suspended: false,
    }],
    sensing_measurements: [{
      receiver_id: 'example-receiver',
      signal_type: 'rssi',
      bssid: sourceBssid,
      rssi_dbm: -64,
      value: 0.3,
      calibrated: true,
      quality: 0.7,
      protocol: 'ADR-018',
    }, {
      receiver_id: 'example-receiver',
      signal_type: 'csi',
      bssid: null,
      value: 0.2,
      calibrated: true,
      quality: 0.7,
      protocol: 'ADR-018',
    }],
    sensor_health: {rssi: {receiver_health: []}, csi: {receiver_health: []}},
    sensing_routes: [rssiRoute, csiRoute],
  };
}

function renderReceiverSnapshot(snapshot) {
  const panel = element();
  const context = {
    bssidStatusText,
    document: {createElement: element},
    frequencyDescription: frequency => `ch ${Math.round(frequency / 5)}`,
    createBssidGauge: () => element(),
  };
  vm.createContext(context);
  vm.runInContext(routeStatusSource, context);
  vm.runInContext(receiverLevelSource, context);
  context.renderReceiverLevelCsiMeasurements(panel, snapshot);
  const row = panel.children[0].children[1];
  return {
    label: row.children[0].children[0].textContent,
    source: row.children[0].children[1].textContent,
    statuses: row.children[1].children.map(child => child.textContent),
    details: row.children[2].textContent,
  };
}

test('fresh metadata and fresh RSSI/CSI remain separate visible statuses', () => {
  const rendered = renderReceiverSnapshot(statusSnapshot());
  assert.equal(rendered.label, 'Example receiver · Node 42');
  assert.match(rendered.details, /Receiver setting: enabled/);
  assert.match(rendered.details, /Metadata freshness: fresh/);
  assert.match(rendered.statuses[0], /^RSSI: Fresh/);
  assert.match(rendered.statuses[1], /^CSI: Fresh/);
  assert.match(rendered.statuses[0], /calibration ready · eligible/);
  assert.match(rendered.statuses[1], /calibration ready · eligible/);
});

test('fresh metadata cannot mask stale RSSI or a distinct fresh CSI route', () => {
  const rendered = renderReceiverSnapshot(statusSnapshot({
    metadataFreshness: 'fresh',
    rssi: {status: 'stale', sample_age: 8},
    csi: {status: 'fresh', calibration_status: 'calibrating'},
  }));
  assert.match(rendered.details, /Metadata freshness: fresh/);
  assert.match(rendered.statuses[0], /^RSSI: Stale/);
  assert.match(rendered.statuses[1], /^CSI: Fresh/);
  assert.match(rendered.statuses[1], /calibration calibrating/);
});

test('stale CSI does not downgrade an independent fresh RSSI route', () => {
  const rendered = renderReceiverSnapshot(statusSnapshot({
    rssi: {status: 'fresh'},
    csi: {status: 'stale', sample_age: 8},
  }));
  assert.match(rendered.statuses[0], /^RSSI: Fresh/);
  assert.match(rendered.statuses[1], /^CSI: Stale/);
});

test('stale metadata cannot turn fresh RSSI and CSI into a reachability failure', () => {
  const rendered = renderReceiverSnapshot(statusSnapshot({
    metadataFreshness: 'stale',
    rssi: {status: 'fresh'},
    csi: {status: 'fresh'},
  }));
  assert.match(rendered.details, /Metadata freshness: stale/);
  assert.match(rendered.statuses[0], /^RSSI: Fresh/);
  assert.match(rendered.statuses[1], /^CSI: Fresh/);
  assert.doesNotMatch(rendered.statuses.join(' '), /reachable/i);
});

test('administratively suspended CSI stays receiver-level with its AP gate reason', () => {
  const snapshot = statusSnapshot({
    csi: {
      status: 'suspended',
      enabled: false,
      effective_enabled: false,
      emitter_gate_reason: 'effective_source_access_point_disabled',
      eligible_for_detection: false,
      contributing: false,
    },
  });
  snapshot.sensing_links[0].emitter_gate_suspended = true;
  snapshot.sensing_links[0].emitter_gate_access_point_id = 'ap-one';
  const rendered = renderReceiverSnapshot(snapshot);
  assert.match(rendered.statuses[1], /^CSI: Administratively suspended/);
  assert.match(rendered.statuses[1], /effective source access point disabled/);
  assert.match(rendered.source, /CSI processing suspended by AP administration/);
  assert.match(rendered.source, /source context only, not per-frame identity/);
});

test('global mode exclusion is shown per technology without hiding fresh routes', () => {
  const rendered = renderReceiverSnapshot(statusSnapshot({
    globalMode: 'csi',
    rssi: {
      status: 'fresh',
      eligible_for_detection: false,
      contributing: false,
      not_contributing_reason: 'global_mode_excludes_measurement',
    },
    csi: {
      status: 'fresh',
      eligible_for_detection: true,
      contributing: true,
    },
  }));
  assert.match(rendered.statuses[0],
    /RSSI: Fresh.*not eligible \(global mode excludes measurement\)/);
  assert.match(rendered.statuses[1], /CSI: Fresh.*eligible/);
  assert.doesNotMatch(rendered.statuses[0], /active update input/);
});

test('receiver row selects the RSSI route for its effective monitored source', () => {
  const snapshot = statusSnapshot();
  snapshot.sensing_routes.unshift({
    ...snapshot.sensing_routes[0],
    bssid: '00:11:22:33:44:55',
    source_scope: 'bssid',
    status: 'stale',
    sample_age: 10,
  });
  const rendered = renderReceiverSnapshot(snapshot);
  assert.match(rendered.statuses[0], /^RSSI: Fresh/);
});

test('emitter route rows retain each receiver and measurement status', () => {
  const list = element();
  const context = {
    bssidStatusText,
    document: {createElement: element},
    $: selector => selector === '#measurement-list' ? list : element(),
    monitoringTechnologies: () => ['rssi', 'csi'],
    configuredBssidInventory: () => [{
      label: 'Example AP D',
      bssid: sourceBssid,
      routes: [{
        policy: {
          receiver: 'Linux receiver',
          receiver_name: 'Linux receiver',
          measurement: 'rssi',
        },
        status: 'fresh',
      }, {
        policy: {
          receiver: 'example-receiver',
          receiver_name: 'Example receiver',
          measurement: 'rssi',
        },
        status: 'stale',
      }],
    }],
    frequencyDescription: () => 'ch 6',
    renderReceiverPanels() {},
  };
  vm.createContext(context);
  vm.runInContext(measurementRenderSource, context);
  context.renderMeasurements({
    sensing_routes: [{
      link_id: 'example-receiver-csi',
      receiver_id: 'example-receiver',
      receiver_name: 'Example receiver',
      measurement: 'csi',
      bssid: null,
      status: 'fresh',
      calibration_status: 'ready',
      communication_status: 'communicating',
    }],
    sensing_links: [{
      id: 'example-receiver-csi',
      receiver: 'example-receiver',
      node_id: 42,
      measurement: 'csi',
    }],
    sensing_measurements: [{
      receiver_id: 'example-receiver',
      signal_type: 'csi',
      value: 0.2,
      frequency_mhz: 2437,
    }],
    sensor_health: {},
    calibration_paths: [],
  });

  assert.equal(list.children.length, 3);
  assert.equal(list.children[0].children[0].textContent,
    'Example AP D · RSSI');
  assert.equal(list.children[0].children[0].children[0].textContent,
    'Linux receiver → ' + sourceBssid);
  assert.equal(list.children[0].children[1].textContent, 'Fresh');
  assert.equal(list.children[1].children[0].children[0].textContent,
    'Example receiver → ' + sourceBssid);
  assert.equal(list.children[1].children[1].textContent, 'Stale');
  assert.equal(list.children[2].children[0].textContent,
    'Example receiver · CSI · receiver-level');
  assert.equal(list.children[2].children[1].textContent, 'Fresh');
});

test('served frontend has no measurement-based Not reachable label', () => {
  assert.doesNotMatch(html, /not reachable/i);
});
