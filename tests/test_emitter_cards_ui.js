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

const emitterSource = between(
  'function configuredBssidInventory(',
  'function receiverMeasurementRouteStatus(');

class Element {
  constructor(tagName, ownerDocument) {
    this.tagName = tagName;
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.style = {};
    this.className = '';
    this.open = false;
    this.checked = false;
    this.disabled = false;
    this._text = '';
  }

  append(...children) {
    this.children.push(...children);
  }

  appendChild(child) {
    this.children.push(child);
    return child;
  }

  addEventListener(name, listener) {
    this.listeners[name] = listener;
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  get textContent() {
    return this._text + this.children.map(child => child.textContent).join('');
  }

  set textContent(value) {
    this._text = String(value ?? '');
    this.children = [];
  }

  set innerHTML(value) {
    this._text = '';
    this.children = [];
    this._innerHTML = value;
  }

  get innerHTML() {
    return this._innerHTML || '';
  }

  contains(target) {
    return this === target || this.children.some(child => child.contains(target));
  }

  querySelectorAll(selector) {
    const matches = [];
    const isMatch = element => {
      if (selector === 'details[data-bssid-key]') {
        return element.tagName === 'details' &&
          Object.hasOwn(element.dataset, 'bssidKey');
      }
      if (selector === '[data-bssid-route-toggle]') {
        return element.dataset.bssidRouteToggle === 'true';
      }
      if (selector === '[data-bssid-preference-control]') {
        return element.dataset.bssidPreferenceControl === 'true';
      }
      return false;
    };
    const visit = element => {
      for (const child of element.children) {
        if (isMatch(child)) matches.push(child);
        visit(child);
      }
    };
    visit(this);
    return matches;
  }

  focus() {
    this.ownerDocument.activeElement = this;
  }

  scrollIntoView() {}
}

const freshBssid = '02:7F:FD:00:01:07';
const quietBssid = '02:7F:FD:00:01:01';
const staleBssid = '02:7F:FD:00:01:02';
const disabledBssid = '02:7F:FD:00:01:03';
const unmonitoredBssid = '02:7F:FD:00:01:04';
const esp32ASourceBssid = '02:7F:FD:00:01:06';
const esp32BSourceBssid = '02:7F:FD:00:01:05';

function route({
  id,
  receiver,
  receiverName = receiver,
  bssid,
  status,
  communication = 'unknown',
  effective = true,
  receiverEnabled = true,
  emitterEnabled = true,
  bssidEnabled = true,
  configuredEnabled = true,
  measurementEnabled = true,
  eligible = effective,
  contributing = false,
  receiverType = 'linux_wifi',
  sourceScope = 'bssid',
  effectiveSourceBssid = null,
  sampleAge = status === 'fresh' ? 0.2 : status === 'stale' ? 12 : null,
  suspendedBy = [],
}) {
  return {
    link_id: id,
    receiver_id: receiver,
    receiver_name: receiverName,
    measurement: 'rssi',
    bssid,
    status,
    sample_age: sampleAge,
    effective_enabled: effective,
    enabled: effective,
    configured_enabled: configuredEnabled,
    sensing_link_enabled: configuredEnabled,
    measurement_enabled: measurementEnabled,
    receiver_enabled: receiverEnabled,
    emitter_enabled: emitterEnabled,
    bssid_enabled: bssidEnabled,
    communication_status: communication,
    calibration_status: 'ready',
    eligible_for_detection: eligible,
    contributing,
    disabled_by: [],
    suspended_by: suspendedBy,
    transport: 'linux_wifi_capture',
    receiver_type: receiverType,
    source_scope: sourceScope,
    effective_source_bssid: effectiveSourceBssid,
  };
}

function snapshot() {
  const links = [
    {
      id: 'linux-receiver-rssi', receiver: 'linux-receiver',
      receiver_name: 'Linux receiver',
      measurement: 'rssi', configured_enabled: true, enabled: true,
      receiver_enabled: true,
    },
    {
      id: 'esp32-a-rssi', receiver: 'esp32-a',
      receiver_name: 'ESP32 receiver A', measurement: 'rssi',
      configured_enabled: true, enabled: true, receiver_enabled: true,
      monitored_source_bssid: esp32ASourceBssid,
    },
    {
      id: 'esp32-b-rssi', receiver: 'esp32-b',
      receiver_name: 'ESP32 receiver B', measurement: 'rssi',
      configured_enabled: true, enabled: true, receiver_enabled: true,
      monitored_source_bssid: esp32BSourceBssid,
    },
    {
      id: 'quiet-link', receiver: 'Receiver B', receiver_name: 'Receiver B',
      measurement: 'rssi', configured_enabled: true, enabled: true,
      receiver_enabled: true,
    },
    {
      id: 'stale-link', receiver: 'Receiver C', receiver_name: 'Receiver C',
      measurement: 'rssi', configured_enabled: true, enabled: true,
      receiver_enabled: true,
    },
    {
      id: 'disabled-link', receiver: 'Linux receiver',
      receiver_name: 'Linux receiver',
      measurement: 'rssi', configured_enabled: true, enabled: true,
      receiver_enabled: true,
    },
    {
      id: 'esp32-a-csi', receiver: 'esp32-a',
      receiver_name: 'ESP32 receiver A', measurement: 'csi',
      configured_enabled: true, enabled: true, receiver_enabled: true,
    },
    {
      id: 'esp32-b-csi', receiver: 'esp32-b',
      receiver_name: 'ESP32 receiver B', measurement: 'csi',
      configured_enabled: true, enabled: true, receiver_enabled: true,
    },
  ];
  return {
    control_enabled: true,
    topology_config_editable: true,
    access_points: [{
       id: 'ap-example',
       name: 'Example AP',
       administrative_enabled: true,
       bssids: [freshBssid, quietBssid, staleBssid],
       bssid_metadata: {
         [freshBssid]: {label: 'Example 5 GHz', band: '5 GHz'},
         [quietBssid]: {label: 'Example 2.4 GHz', band: '2.4 GHz', channel: 6},
         [staleBssid]: {label: 'Example guest', band: '2.4 GHz', channel: 11},
      },
    }, {
      id: 'ap-disabled',
      name: 'Disabled emitter',
      administrative_enabled: false,
      bssids: [disabledBssid],
      bssid_metadata: {[disabledBssid]: {label: 'Disabled AP BSSID'}},
    }, {
      id: 'ap-no-routes',
      name: 'Enabled without routes',
      administrative_enabled: true,
      bssids: [unmonitoredBssid],
      bssid_metadata: {[unmonitoredBssid]: {label: 'Unmonitored BSSID'}},
    }],
    sensing_links: links,
    sensing_routes: [
      route({
        id: 'linux-receiver-rssi', receiver: 'linux-receiver',
        receiverName: 'Linux receiver', bssid: freshBssid,
        status: 'fresh', communication: 'communicating',
      }),
      route({
        id: 'esp32-a-rssi', receiver: 'esp32-a',
        receiverName: 'ESP32 receiver A', bssid: freshBssid,
        status: 'no_sample', communication: 'communicating',
        receiverType: 'esp32_csi', sourceScope: 'receiver',
        effectiveSourceBssid: esp32ASourceBssid,
      }),
      route({
        id: 'esp32-b-rssi', receiver: 'esp32-b',
        receiverName: 'ESP32 receiver B',
        bssid: freshBssid, status: 'no_sample',
        communication: 'communicating', receiverType: 'esp32_csi',
        sourceScope: 'receiver', effectiveSourceBssid: esp32BSourceBssid,
      }),
      route({
        id: 'quiet-link', receiver: 'Receiver B', bssid: quietBssid,
        status: 'no_sample', communication: 'no_recent_communication',
      }),
      route({
        id: 'stale-link', receiver: 'Receiver C', bssid: staleBssid,
        status: 'stale', communication: 'unknown',
      }),
      route({
        id: 'disabled-link', receiver: 'linux-receiver',
        receiverName: 'Linux receiver', bssid: disabledBssid,
        status: 'suspended', communication: 'communicating',
        effective: false, emitterEnabled: false,
        suspendedBy: ['access_point_disabled'],
      }),
      {
        link_id: 'esp32-a-csi',
        receiver_id: 'esp32-a',
        receiver_name: 'ESP32 receiver A',
        measurement: 'csi',
        bssid: null,
        status: 'fresh',
        sample_age: 0.001,
        effective_enabled: true,
        enabled: true,
        configured_enabled: true,
        receiver_enabled: true,
        measurement_enabled: true,
        sensing_link_enabled: true,
        calibration_status: 'ready',
        eligible_for_detection: true,
        contributing: true,
        source_scope: 'receiver',
        effective_source_bssid: esp32ASourceBssid,
        value: 0.32,
        unit: 'score (0–1)',
      },
      {
        link_id: 'esp32-b-csi',
        receiver_id: 'esp32-b',
        receiver_name: 'ESP32 receiver B',
        measurement: 'csi',
        bssid: null,
        status: 'fresh',
        sample_age: 0.002,
        effective_enabled: true,
        enabled: true,
        configured_enabled: true,
        receiver_enabled: true,
        measurement_enabled: true,
        sensing_link_enabled: true,
        calibration_status: 'ready',
        eligible_for_detection: true,
        contributing: true,
        source_scope: 'receiver',
        effective_source_bssid: esp32BSourceBssid,
        value: 0.18,
        unit: 'score (0–1)',
      },
    ],
    sensing_measurements: [{
      receiver_id: 'linux-receiver',
      signal_type: 'rssi',
      bssid: freshBssid,
      value: -80,
      unit: 'pseudo-dBm (NetworkManager SIGNAL %)',
      band: '5 GHz',
      frequency_mhz: 5180,
      ts: 100,
      calibrated: true,
    }, {
      receiver_id: 'Receiver C',
      signal_type: 'rssi',
      bssid: staleBssid,
      value: -68,
      unit: 'dBm',
      band: '2.4 GHz',
      frequency_mhz: 2462,
      ts: 90,
      calibrated: false,
    }, {
      receiver_id: 'esp32-a',
      signal_type: 'csi',
      bssid: esp32ASourceBssid,
      value: 0.32,
      unit: 'score (0–1)',
      quality: 0.725,
      frequency_mhz: 2437,
      ts: 101,
      calibrated: true,
      source_context_id: 'esp32-a-context',
    }, {
      receiver_id: 'esp32-b',
      signal_type: 'csi',
      bssid: esp32BSourceBssid,
      value: 0.18,
      unit: 'score (0–1)',
      quality: 0.64,
      frequency_mhz: 2462,
      ts: 102,
      calibrated: true,
      source_context_id: 'esp32-b-context',
    }],
    sensor_health: {},
    links: [],
  };
}

function findByClass(root, className) {
  if (root.className === className) return root;
  for (const child of root.children) {
    const match = findByClass(child, className);
    if (match) return match;
  }
  return null;
}

function allByClass(root, className) {
  const matches = [];
  const visit = element => {
    if (element.className === className) matches.push(element);
    element.children.forEach(visit);
  };
  visit(root);
  return matches;
}

function makeRenderer(data = snapshot()) {
  const document = {
    activeElement: null,
    createElement: tagName => new Element(tagName, document),
  };
  const elements = new Map([
    ['#links', document.createElement('div')],
    ['#scope-bssid-summary', document.createElement('div')],
    ['#scope-bssid-status', document.createElement('div')],
    ['#radio-link-preferences', document.createElement('details')],
    ['#radio-link-bssid-preference-list', document.createElement('div')],
  ]);
  const context = {
    document,
    lastSnap: data,
    bssidStatusText: {
      fresh: 'Fresh',
      live: 'Fresh',
      stale: 'Stale',
      cached: 'Cached',
      unavailable: 'Unavailable',
      'not-seen': 'No sample observed',
      disabled: 'Preference disabled',
      suspended: 'Administratively suspended',
      unconfigured: 'Unconfigured',
    },
    accessPointPending: new Set(),
    bssidLabelByMac: new Map(),
    $: selector => elements.get(selector),
    requestAnimationFrame: callback => callback(),
    validFrequencyMhz(value) {
      const parsed = Number(value);
      return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
    },
    channelFrequencyMhz(channel) {
      return ({6: 2437, 11: 2462, 36: 5180})[channel] ?? null;
    },
    frequencyDescription: frequency => `frequency ${frequency}`,
    createBssidGauge(label, value, unavailableText, ariaLabel) {
      const gauge = document.createElement('div');
      gauge.className = 'bssid-energy';
      gauge.setAttribute('aria-label', ariaLabel);
      gauge.textContent = `${label} · ${value ?? unavailableText}`;
      return gauge;
    },
    saveAccessPointEnabled() {},
    activateMainTab() {},
    activateSettingsTab() {},
    activateReceiverView() {},
  };
  vm.createContext(context);
  vm.runInContext(emitterSource, context);
  context.renderRadioLinkMatrixWorkspace = () => {};
  context.renderRadioMethods = () => {};
  context.renderReceiverLevelCsiMeasurements = (panel, current) => {
    if (!(current.sensing_links || []).some(link =>
      link.measurement === 'csi')) return;
    const receiverCard = document.createElement('section');
    receiverCard.className = 'receiver-coverage-card';
    receiverCard.textContent =
      'Receiver-level CSI · separate from emitter routes · not per-frame identity';
    panel.appendChild(receiverCard);
  };
  return {context, document, elements, panel: elements.get('#links')};
}

test('one compact emitter card per AP separates admin, coverage, availability, and freshness', () => {
  const {context, panel} = makeRenderer();
  context.renderBssidStatuses(context.lastSnap);

  const grid = findByClass(panel, 'emitter-card-grid');
  assert.ok(grid);
  assert.deepEqual(
    grid.children.map(card => card.dataset.accessPointId),
    ['ap-example', 'ap-disabled', 'ap-no-routes']);

  const office = grid.children[0];
  const officeFacts = allByClass(office, 'emitter-card-fact');
  assert.match(officeFacts[0].textContent,
    /3 configured BSSIDs · 5 routes configured · 5 preference-permitted · 5 effective routes enabled/);
  assert.match(officeFacts[1].textContent,
    /3 reporting · 1 no recent communication · 1 unknown/);
  assert.match(officeFacts[2].textContent, /2 observed · 1 fresh · 1 stale .*3 no sample/);

  const disabled = grid.children[1];
  const disabledToggle = allByClass(disabled, 'access-point-admin-toggle')[0]
    .children[0];
  assert.equal(disabledToggle.checked, false);
  assert.match(disabled.textContent, /Administratively disabled/);
  assert.match(disabled.textContent, /administratively suspended/);
  assert.match(disabled.textContent, /access point disabled/);
  assert.match(disabled.textContent, /BSSID on · emitter admin off/);

  const enabledWithoutRoutes = grid.children[2];
  const enabledToggle = allByClass(
    enabledWithoutRoutes, 'access-point-admin-toggle')[0].children[0];
  assert.equal(enabledToggle.checked, true);
  assert.match(enabledWithoutRoutes.textContent, /no receiver routes/);
  assert.match(enabledWithoutRoutes.textContent, /No receiver\/BSSID route is configured/);
});

test('BSSID details retain each receiver status and link to the existing preference control', () => {
  const {context, panel} = makeRenderer();
  context.renderBssidStatuses(context.lastSnap);

  const details = allByClass(panel, 'bssid-details');
  assert.equal(details.length, 5);
  assert.ok(details.some(item => item.textContent.includes('Fresh')));
  assert.ok(details.some(item => item.textContent.includes('Stale')));
  assert.ok(details.some(item => item.textContent.includes('No sample observed')));
  assert.ok(details.some(item =>
    item.textContent.includes('Administratively suspended')));
  assert.ok(details.some(item =>
    item.textContent.includes('Receiver B · RSSI · No sample observed')));
  assert.ok(details.some(item =>
    item.textContent.includes('ESP32 receiver A · RSSI · No sample observed')));
  assert.ok(details.some(item =>
    item.textContent.includes('ESP32 receiver B · RSSI · No sample observed')));
  assert.ok(details.some(item =>
    item.textContent.includes('Receiver C · RSSI · Stale')));
  const freshDetails = details.find(item =>
    item.dataset.bssidKey.includes(freshBssid));
  assert.match(freshDetails.textContent, /5 GHz · 5180 MHz/);
  assert.match(freshDetails.textContent, /AP admin enabled/);
  assert.match(freshDetails.textContent,
    /Configured 3 · permitted 3 · enabled 3 · observed 1 · fresh 1 · no sample 2/);
  assert.match(freshDetails.textContent, /eligible for detection/);
  assert.match(freshDetails.textContent, /not contributing to active update/);
  assert.match(freshDetails.textContent, /sample row BSSID matched/);
  assert.match(freshDetails.textContent,
    /CSI status · receiver-level, not attributed to this BSSID/);
  assert.match(freshDetails.textContent, /ESP32 receiver A · CSI · Fresh/);
  assert.match(freshDetails.textContent, /ESP32 receiver B · CSI · Fresh/);
  assert.match(freshDetails.textContent, /not per-frame identity/);
  assert.match(freshDetails.textContent, new RegExp(esp32ASourceBssid));
  assert.match(freshDetails.textContent, new RegExp(esp32BSourceBssid));

  const disabledDetails = details.find(item =>
    item.dataset.bssidKey.includes('ap-disabled'));
  assert.match(disabledDetails.textContent, /access point disabled/);
  assert.equal(allByClass(disabledDetails, 'bssid-route-control').length, 1);
  assert.equal(allByClass(disabledDetails, 'access-point-admin-toggle').length, 0);
  assert.equal(allByClass(disabledDetails, 'emitter-card').length, 0);
});

test('open BSSID disclosures and focused AP controls survive telemetry refresh', () => {
  const {context, document, panel} = makeRenderer();
  context.renderBssidStatuses(context.lastSnap);
  const bssidDetails = allByClass(panel, 'bssid-details')[0];
  bssidDetails.open = true;
  context.renderBssidStatuses(context.lastSnap);

  const refreshedDetails = allByClass(panel, 'bssid-details').find(item =>
    item.dataset.bssidKey === bssidDetails.dataset.bssidKey);
  assert.equal(refreshedDetails.open, true);

  const toggle = allByClass(panel, 'access-point-admin-toggle')[0].children[0];
  toggle.checked = false;
  document.activeElement = toggle;
  const beforeRefresh = panel.children[1];
  context.renderBssidStatuses(context.lastSnap);
  assert.equal(panel.children[1], beforeRefresh);
  assert.equal(toggle.checked, false);
});

test('BSSID disclosures are native, independently expandable, focusable, and reversible', () => {
  const {context, document, panel} = makeRenderer();
  context.renderBssidStatuses(context.lastSnap);
  const details = allByClass(panel, 'bssid-details');
  assert.equal(details.length, 5);
  assert.ok(details.every(item => !item.open));
  assert.ok(details.every(item => item.tagName === 'details'));
  const summaries = details.map(item => item.children[0]);
  assert.ok(summaries.every(item => item.tagName === 'summary'));
  assert.match(html, /\.bssid-details>summary::after\{content:'Expand details/);
  assert.match(html, /\.bssid-details\[open\]>summary::after\{content:'Collapse details/);

  summaries[0].focus();
  assert.equal(document.activeElement, summaries[0]);
  details[0].open = true;
  assert.equal(details[0].open, true);
  assert.ok(details.slice(1).every(item => !item.open));
  details[1].open = true;
  assert.equal(details[0].open, true);
  assert.equal(details[1].open, true);
  details[0].open = false;
  assert.equal(details[0].open, false);
  assert.equal(details[1].open, true);
  assert.match(html, /\.bssid-details>summary:focus-visible\{outline:2px solid/);
});

test('BSSID disclosures retain independent open state, order, and focused summary through refresh', () => {
  const {context, document, panel} = makeRenderer();
  context.renderBssidStatuses(context.lastSnap);
  const before = allByClass(panel, 'bssid-details');
  before[0].open = true;
  before[1].open = true;
  const keysBefore = before.map(item => item.dataset.bssidKey);
  before[0].children[0].focus();
  context.renderBssidStatuses(context.lastSnap);
  assert.equal(document.activeElement, before[0].children[0]);
  assert.equal(allByClass(panel, 'bssid-details')[0], before[0]);
  document.activeElement = null;
  context.renderBssidStatuses(context.lastSnap);
  const refreshed = allByClass(panel, 'bssid-details');
  assert.equal(refreshed[0].open, true);
  assert.equal(refreshed[1].open, true);
  assert.ok(refreshed.slice(2).every(item => !item.open));
  assert.deepEqual(refreshed.map(item => item.dataset.bssidKey), keysBefore);
});

function setPrimaryBssidRouteStates(
  data, statuses, {contributing = [], eligible = []} = {}) {
  const ids = new Set(['linux-receiver-rssi', 'esp32-a-rssi', 'esp32-b-rssi']);
  data.sensing_routes = data.sensing_routes.filter(route =>
    !ids.has(route.link_id));
  data.sensing_links = data.sensing_links.filter(link => !ids.has(link.id));
  data.sensing_measurements = data.sensing_measurements.filter(measurement =>
    !(measurement.signal_type === 'rssi' &&
      String(measurement.bssid || '').toUpperCase() === freshBssid));
  const receivers = [
    ['linux-receiver', 'Linux receiver', 'linux_wifi'],
    ['esp32-a', 'ESP32 receiver A', 'esp32_csi'],
    ['esp32-b', 'ESP32 receiver B', 'esp32_csi'],
  ];
  statuses.forEach((status, index) => {
    const [receiver, receiverName, receiverType] = receivers[index];
    const linkId = ['linux-receiver-rssi', 'esp32-a-rssi', 'esp32-b-rssi'][index];
    data.sensing_links.push({
      id: linkId,
      receiver,
      receiver_name: receiverName,
      measurement: 'rssi',
      configured_enabled: true,
      enabled: true,
      receiver_enabled: true,
      monitored_source_bssid: receiverType === 'esp32_csi'
        ? index === 1 ? esp32ASourceBssid : esp32BSourceBssid
        : undefined,
    });
    data.sensing_routes.push(route({
      id: linkId,
      receiver,
      receiverName,
      bssid: freshBssid,
      status,
      communication: 'communicating',
      contributing: contributing.includes(index),
      eligible: eligible.length ? eligible.includes(index) : true,
      receiverType,
    }));
    if (status !== 'no_sample') {
      data.sensing_measurements.push({
        receiver_id: receiver,
        signal_type: 'rssi',
        bssid: freshBssid,
        value: receiverType === 'linux_wifi' ? -80 : 0,
        unit: receiverType === 'linux_wifi'
          ? 'pseudo-dBm (NetworkManager SIGNAL %)' : 'score (0–1)',
        band: '5 GHz',
        frequency_mhz: 5180,
        ts: 101 + index,
        freshness: status,
        fresh: status === 'fresh',
        calibrated: status === 'fresh',
      });
    }
  });
}

test('fresh-route label covers one, two, three, and zero fresh routes of three enabled', () => {
  const cases = [
    [['fresh', 'no_sample', 'no_sample'], 'Fresh on 1 of 3 enabled routes'],
    [['fresh', 'fresh', 'no_sample'], 'Fresh on 2 of 3 enabled routes'],
    [['fresh', 'fresh', 'fresh'], 'Fresh on 3 of 3 enabled routes'],
    [['no_sample', 'no_sample', 'no_sample'], 'Fresh on 0 of 3 enabled routes'],
  ];
  for (const [statuses, expected] of cases) {
    const data = snapshot();
    setPrimaryBssidRouteStates(data, statuses);
    const {context} = makeRenderer(data);
    const item = context.configuredBssidInventory(data).find(
      entry => entry.bssid === freshBssid);
    assert.equal(context.bssidAggregateLabel(item), expected);
    const freshCount = statuses.filter(status => status === 'fresh').length;
    const observedCount = statuses.filter(status => status !== 'no_sample').length;
    const noSampleCount = statuses.filter(status => status === 'no_sample').length;
    assert.equal(context.bssidCoverageSummary(item),
      `Configured 3 · permitted 3 · enabled 3 · observed ${observedCount} · `+
      `fresh ${freshCount} · no sample ${noSampleCount}`);
    assert.ok(item.routes.every(route => route.enabled));
  }
});

test('configured no-sample routes may be eligible but are never fresh or contributing', () => {
  const data = snapshot();
  setPrimaryBssidRouteStates(data, ['no_sample', 'no_sample', 'no_sample']);
  const {context} = makeRenderer(data);
  const item = context.configuredBssidInventory(data).find(
    entry => entry.bssid === freshBssid);
  assert.equal(context.bssidRouteCounts(item).configuredRoutes, 3);
  assert.equal(context.bssidRouteCounts(item).preferencePermittedRoutes, 3);
  assert.equal(context.bssidRouteCounts(item).enabledRoutes, 3);
  assert.equal(context.bssidRouteCounts(item).observedRoutes, 0);
  assert.equal(context.bssidRouteCounts(item).freshRoutes, 0);
  assert.equal(context.bssidRouteCounts(item).noSampleRoutes, 3);
  assert.ok(item.routes.every(route => route.eligibleForDetection));
  assert.ok(item.routes.every(route => !route.contributing));
});

test('stale sample is observed but not fresh; eligibility remains an independent route fact', () => {
  const data = snapshot();
  setPrimaryBssidRouteStates(
    data, ['stale', 'no_sample', 'no_sample'], {eligible: [1, 2]});
  const {context} = makeRenderer(data);
  const item = context.configuredBssidInventory(data).find(
    entry => entry.bssid === freshBssid);
  const counts = context.bssidRouteCounts(item);
  assert.equal(counts.observedRoutes, 1);
  assert.equal(counts.freshRoutes, 0);
  assert.equal(counts.noSampleRoutes, 2);
  assert.equal(item.routes[0].eligibleForDetection, false);
  assert.equal(item.routes[1].eligibleForDetection, true);
  assert.equal(item.routes[1].canonicalStatus, 'no_sample');
  assert.equal(item.routes[1].contributing, false);
  assert.equal(context.bssidAggregateLabel(item),
    'Fresh on 0 of 3 enabled routes');
});

test('Hybrid mode does not promote missing RSSI samples or attribute CSI to a BSSID', () => {
  const data = snapshot();
  data.active_technology = 'hybrid';
  data.sensing_mode = 'hybrid';
  setPrimaryBssidRouteStates(data, ['fresh', 'no_sample', 'no_sample']);
  const {context, panel} = makeRenderer(data);
  context.renderBssidStatuses(data);
  const item = context.configuredBssidInventory(data).find(
    entry => entry.bssid === freshBssid);
  assert.match(context.bssidAggregateLabel(item),
    /Fresh on 1 of 3 enabled routes/);
  assert.match(context.bssidCoverageSummary(item),
    /Configured 3 · permitted 3 · enabled 3 · observed 1 · fresh 1 · no sample 2/);
  const bssidDetails = allByClass(panel, 'bssid-details').find(details =>
    details.dataset.bssidKey.includes(freshBssid));
  assert.match(bssidDetails.textContent, /ESP32 receiver A · CSI · Fresh/);
  assert.match(bssidDetails.textContent, /ESP32 receiver B · CSI · Fresh/);
  assert.match(bssidDetails.textContent, /not attributed to this BSSID/);
  const grid = findByClass(panel, 'emitter-card-grid');
  assert.equal(allByClass(grid, 'receiver-coverage-card').length, 0);
  assert.ok(panel.children.some(child =>
    child.className === 'receiver-coverage-card'));
});

test('receiver-level CSI stays outside AP cards and is not assigned by source or channel', () => {
  const {context, panel} = makeRenderer();
  context.renderBssidStatuses(context.lastSnap);
  const grid = findByClass(panel, 'emitter-card-grid');
  const receiverCard = panel.children.find(child =>
    child.className === 'receiver-coverage-card');
  assert.ok(receiverCard);
  assert.match(receiverCard.textContent, /Receiver-level CSI/);
  assert.match(receiverCard.textContent, /not per-frame identity/);
  assert.equal(allByClass(grid, 'receiver-coverage-card').length, 0);
});

test('emitter route link opens the canonical Radio links BSSID preference', () => {
  const {context, elements} = makeRenderer();
  const receiverToggle = context.document.createElement('input');
  receiverToggle.dataset.bssidPreferenceControl = 'true';
  receiverToggle.dataset.receiverId = 'Linux receiver';
  receiverToggle.dataset.bssid = freshBssid;
  elements.get('#radio-link-bssid-preference-list').appendChild(receiverToggle);
  const activations = [];
  context.activateMainTab = name => activations.push(`main:${name}`);
  context.activateSettingsTab = name => activations.push(`settings:${name}`);
  context.activateReceiverView = name => activations.push(`view:${name}`);

  context.openBssidRouteControls('Linux receiver', freshBssid.toLowerCase());

  assert.deepEqual(activations, [
    'main:settings', 'settings:receivers', 'view:radio-links',
  ]);
  assert.equal(elements.get('#radio-link-preferences').open, true);
  assert.equal(context.document.activeElement, receiverToggle);
  assert.equal(vm.runInContext('radioLinkViewState.receiverId',
    context), 'Linux receiver');
  assert.equal(vm.runInContext('radioLinkViewState.emitterId',
    context), 'ap-example');
});

test('emitter route rows replace the duplicate flat route list', () => {
  assert.doesNotMatch(html, /id="measurement-list"/);
  assert.match(html, /id="links"/);
  assert.match(html, /control\.textContent='Edit in Radio links'/);
  assert.doesNotMatch(html, /dataset\.bssidRouteToggle='true'/);
  assert.match(html, /Receiver reporting is sensor communication evidence/);
});
