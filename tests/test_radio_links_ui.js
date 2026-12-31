const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(
  path.join(__dirname, '..', 'ravenscope', 'web', 'index.html'), 'utf8');
const scripts = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)]
  .map(match => match[1]).join('\n');
const sourceStart = scripts.indexOf('const radioLinkViewState={');
const sourceEnd = scripts.indexOf(
  'function receiverMeasurementRouteStatus(', sourceStart);
assert.notEqual(sourceStart, -1);
assert.notEqual(sourceEnd, -1);
const radioLinkSource = scripts.slice(sourceStart, sourceEnd);

function dataName(attribute) {
  return attribute.replace(/^data-/, '').replace(/-([a-z])/g, (_, letter) =>
    letter.toUpperCase());
}

class Element {
  constructor(tagName, ownerDocument) {
    this.tagName = tagName;
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.open = false;
    this.disabled = false;
    this.value = '';
    this._text = '';
    this._html = '';
    this.classList = {
      add: name => {
        const names = new Set(this.className.split(/\s+/).filter(Boolean));
        names.add(name);
        this.className = [...names].join(' ');
      },
      remove: name => {
        this.className = this.className.split(/\s+/)
          .filter(value => value && value !== name).join(' ');
      },
      contains: name => this.className.split(/\s+/).includes(name),
      toggle: (name, force) => {
        const shouldAdd = force === undefined
          ? !this.classList.contains(name) : Boolean(force);
        if (shouldAdd) this.classList.add(name);
        else this.classList.remove(name);
        return shouldAdd;
      },
    };
  }

  get firstChild() {
    return this.children[0] || null;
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

  insertBefore(child, before) {
    if (child.parentNode) child.remove();
    const index = this.children.indexOf(before);
    child.parentNode = this;
    this.children.splice(index < 0 ? this.children.length : index, 0, child);
    return child;
  }

  remove() {
    if (!this.parentNode) return;
    const index = this.parentNode.children.indexOf(this);
    if (index >= 0) this.parentNode.children.splice(index, 1);
    this.parentNode = null;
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

  get textContent() {
    return this._text + this.children.map(child => child.textContent).join('');
  }

  set textContent(value) {
    this._text = String(value ?? '');
    this.children.forEach(child => { child.parentNode = null; });
    this.children = [];
  }

  set innerHTML(value) {
    this._html = String(value ?? '');
    this._text = '';
    this.children.forEach(child => { child.parentNode = null; });
    this.children = [];
  }

  get innerHTML() {
    return this._html;
  }

  matches(selector) {
    if (!selector.startsWith('.') && !selector.startsWith('[')) {
      return this.tagName === selector;
    }
    if (selector.startsWith('.')) {
      return this.classList.contains(selector.slice(1));
    }
    const attribute = selector.match(/^\[(data-[\w-]+)(?:="([^"]*)")?\]$/);
    if (attribute) {
      const value = this.dataset[dataName(attribute[1])];
      return value !== undefined &&
        (attribute[2] === undefined || String(value) === attribute[2]);
    }
    return false;
  }

  querySelectorAll(selector) {
    const matches = [];
    const visit = element => {
      for (const child of element.children) {
        if (child.matches(selector)) matches.push(child);
        visit(child);
      }
    };
    visit(this);
    return matches;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }

  contains(target) {
    return this === target || this.children.some(child => child.contains(target));
  }

  focus() {
    this.ownerDocument.activeElement = this;
  }

  scrollIntoView() {}
}

const bssids = {
  oneA: '02:00:00:00:00:01',
  oneB: '02:00:00:00:00:02',
  twoA: '02:00:00:00:00:03',
  unassigned: '02:00:00:00:00:04',
};

function route({
  id,
  receiver,
  bssid,
  status,
  effective = true,
  receiverEnabled = true,
  emitterEnabled = true,
  linkEnabled = true,
  measurementEnabled = true,
  bssidEnabled = true,
  eligible = effective,
  contributing = false,
  sourceScope = 'bssid',
  ...extra
}) {
  return {
    link_id: id,
    receiver_id: receiver,
    receiver_name: receiver,
    measurement: 'rssi',
    bssid,
    status,
    effective_enabled: effective,
    enabled: effective,
    receiver_enabled: receiverEnabled,
    emitter_enabled: emitterEnabled,
    sensing_link_enabled: linkEnabled,
    configured_enabled: linkEnabled,
    measurement_enabled: measurementEnabled,
    bssid_enabled: bssidEnabled,
    eligible_for_detection: eligible,
    contributing,
    source_scope: sourceScope,
    communication_status: 'communicating',
    calibration_status: 'ready',
    ...extra,
  };
}

function snapshot() {
  return {
    topology_config_editable: true,
    receivers: [
      {id: 'receiver-a', name: 'Receiver A', type: 'linux_wifi', enabled: true},
      {id: 'receiver-b', name: 'Receiver B', type: 'linux_wifi', enabled: true},
      {id: 'receiver-empty', name: 'Receiver Empty', type: 'linux_wifi', enabled: true},
      {id: 'receiver-disabled', name: 'Receiver Disabled', type: 'linux_wifi', enabled: false},
    ],
    access_points: [
      {
        id: 'emitter-one',
        name: 'Example Emitter One',
        administrative_enabled: true,
        bssids: [bssids.oneA, bssids.oneB],
        bssid_metadata: {
          [bssids.oneA]: {label: 'Example Radio A', band: '5 GHz'},
          [bssids.oneB]: {label: 'Example Radio B', band: '2.4 GHz'},
        },
      },
      {
        id: 'emitter-two',
        name: 'Example Emitter Two',
        administrative_enabled: false,
        bssids: [bssids.twoA],
        bssid_metadata: {
          [bssids.twoA]: {label: 'Example Radio C', band: '2.4 GHz'},
        },
      },
      {
        id: 'emitter-empty',
        name: 'Emitter Without BSSIDs',
        administrative_enabled: true,
        bssids: [],
      },
    ],
    sensing_links: [
      {
        id: 'receiver-a-rssi',
        receiver: 'receiver-a',
        measurement: 'rssi',
        configured_enabled: true,
        enabled: true,
      },
      {
        id: 'receiver-a-csi',
        receiver: 'receiver-a',
        measurement: 'csi',
        configured_enabled: true,
        enabled: true,
      },
      {
        id: 'receiver-b-rssi',
        receiver: 'receiver-b',
        measurement: 'rssi',
        configured_enabled: true,
        enabled: true,
      },
      {
        id: 'receiver-disabled-rssi',
        receiver: 'receiver-disabled',
        measurement: 'rssi',
        configured_enabled: false,
        enabled: false,
      },
    ],
    sensing_routes: [
      route({
        id: 'receiver-a-rssi',
        receiver: 'receiver-a',
        bssid: bssids.oneA,
        status: 'fresh',
        eligible: true,
        contributing: false,
        sample_age: 0.4,
        value: -61.2,
        unit: 'dBm',
      }),
      route({
        id: 'receiver-a-rssi',
        receiver: 'receiver-a',
        bssid: bssids.oneB,
        status: 'no_sample',
        eligible: true,
        contributing: false,
      }),
      route({
        id: 'receiver-a-rssi',
        receiver: 'receiver-a',
        bssid: bssids.twoA,
        status: 'suspended',
        effective: false,
        emitterEnabled: false,
        eligible: false,
        suspended_by: ['access_point_disabled'],
      }),
      route({
        id: 'receiver-b-rssi',
        receiver: 'receiver-b',
        bssid: bssids.oneA,
        status: 'fresh',
        contributing: true,
        eligible: true,
        sample_age: 0.3,
        value: -58.4,
      }),
      route({
        id: 'receiver-b-rssi',
        receiver: 'receiver-b',
        bssid: bssids.oneB,
        status: 'disabled',
        effective: false,
        bssidEnabled: false,
        eligible: false,
        disabled_by: ['bssid_preference_disabled'],
      }),
      route({
        id: 'receiver-disabled-rssi',
        receiver: 'receiver-disabled',
        bssid: bssids.oneA,
        status: 'suspended',
        effective: false,
        receiverEnabled: false,
        linkEnabled: false,
        eligible: false,
        suspended_by: ['receiver_disabled', 'sensing_link_disabled'],
      }),
      route({
        id: 'receiver-b-rssi',
        receiver: 'receiver-b',
        bssid: bssids.unassigned,
        status: 'stale',
        eligible: true,
        contributing: false,
        sourceScope: 'bssid',
      }),
      {
        link_id: 'receiver-a-csi',
        receiver_id: 'receiver-a',
        receiver_name: 'Receiver A',
        measurement: 'csi',
        bssid: null,
        status: 'fresh',
        effective_enabled: true,
        enabled: true,
        receiver_enabled: true,
        measurement_enabled: true,
        sensing_link_enabled: true,
        eligible_for_detection: true,
        contributing: true,
        source_scope: 'receiver',
        effective_source_bssid: bssids.oneA,
        sample_age: 0.2,
        value: 0.27,
        unit: 'score',
      },
      {
        link_id: 'receiver-b-csi',
        receiver_id: 'receiver-b',
        receiver_name: 'Receiver B',
        measurement: 'csi',
        bssid: null,
        status: 'stale',
        effective_enabled: true,
        enabled: true,
        receiver_enabled: true,
        measurement_enabled: true,
        sensing_link_enabled: true,
        eligible_for_detection: false,
        contributing: false,
        source_scope: 'receiver',
        sample_age: 10,
      },
    ],
    sensing_measurements: [{
      receiver_id: 'receiver-a',
      signal_type: 'rssi',
      bssid: bssids.oneA,
      value: -61.2,
      unit: 'dBm',
      ts: 100,
    }],
    disabled_bssids_by_receiver: {
      'receiver-b': [bssids.oneB],
    },
  };
}

function esp32Snapshot({
  sourceBssid = bssids.oneA,
  sourceFreshness = 'fresh',
  channel = 6,
  associationBssid = bssids.oneB,
  sourceTransitionPending = false,
  historicalBssid = null,
  routeContextOverride = null,
  sourceResolutionOverride = null,
} = {}) {
  const receiverId = 'esp-node-7';
  const contextId = `radio-${sourceBssid || 'unfiltered'}-ch-${channel}`;
  const sourceResolution = sourceResolutionOverride|| (sourceBssid
    ? sourceBssid === bssids.oneA || sourceBssid === bssids.oneB
      ? 'known' : 'unknown'
    : 'unfiltered');
  const currentSourceBssid = sourceFreshness === 'fresh' &&
    !sourceTransitionPending ? sourceBssid : null;
  const data = snapshot();
  const radioMetadata = {
    status: sourceFreshness,
    metadata_freshness: sourceFreshness,
    source_transition_pending: sourceTransitionPending,
    channel,
    source_context_id: contextId,
    effective_source_filter: {
      mac: sourceBssid,
      resolution: sourceResolution,
    },
    monitored_source: {
      mac: sourceBssid,
      resolution: sourceResolution,
      ssid: 'Example WiFi',
    },
    configured_association: {bssid: associationBssid},
    connected_ap: {bssid: associationBssid},
    wifi_bssid: associationBssid,
  };
  data.receivers = [{
    id: receiverId,
    name: 'RuView Node 7',
    type: 'esp32_csi',
    enabled: true,
    metadata: radioMetadata,
    measurements: {
      rssi: {supported: true, configured_enabled: true},
      csi: {supported: true, configured_enabled: true},
    },
  }];
  data.access_points = [
    {
      id: 'example-ap-ch6',
      name: 'example AP · radio 6',
      administrative_enabled: true,
      bssids: [bssids.oneA],
      bssid_metadata: {
        [bssids.oneA]: {
          label: 'example Wi-Fi radio A',
          ssid: 'Example WiFi',
          band: '2.4 GHz',
          channel: 6,
        },
      },
    },
    {
      id: 'example-ap-ch11',
      name: 'example AP · radio 11',
      administrative_enabled: true,
      bssids: [bssids.oneB],
      bssid_metadata: {
        [bssids.oneB]: {
          label: 'example Wi-Fi radio B',
          ssid: 'Example WiFi',
          band: '2.4 GHz',
          channel: 11,
        },
      },
    },
  ];
  data.sensing_links = [
    {
      id: 'esp-node-7-rssi',
      receiver: receiverId,
      receiver_type: 'esp32_csi',
      measurement: 'rssi',
      configured_enabled: true,
      enabled: true,
      metadata_status: sourceFreshness,
      metadata_freshness: sourceFreshness,
      source_transition_pending: sourceTransitionPending,
      monitored_source_bssid: currentSourceBssid,
      monitored_source: radioMetadata.monitored_source,
      effective_source_filter: radioMetadata.effective_source_filter,
      radio_channel: channel,
      radio_link_context_id: contextId,
      source_context_id: contextId,
    },
    {
      id: 'esp-node-7-csi',
      receiver: receiverId,
      receiver_type: 'esp32_csi',
      measurement: 'csi',
      configured_enabled: true,
      enabled: true,
      metadata_status: sourceFreshness,
      metadata_freshness: sourceFreshness,
      source_transition_pending: sourceTransitionPending,
      monitored_source_bssid: currentSourceBssid,
      monitored_source: radioMetadata.monitored_source,
      effective_source_filter: radioMetadata.effective_source_filter,
      radio_channel: channel,
      radio_link_context_id: contextId,
      source_context_id: contextId,
    },
  ];
  data.sensing_routes = [
    ...[bssids.oneA, bssids.oneB].map(bssid=>{
      const isCurrentSource=sourceFreshness==='fresh'&&
        !sourceTransitionPending&&bssid===sourceBssid;
      const isHistorical=bssid===historicalBssid;
      return route({
        id:'esp-node-7-rssi',
        receiver:receiverId,
        bssid,
        status:isCurrentSource?'fresh':isHistorical?'stale':'no_sample',
        effective:true,
        sourceScope:isCurrentSource
          ?'effective_monitored_source':'receiver',
        receiverType:'esp32_csi',
        source_context_id:isHistorical
          ?'radio-historical-context':contextId,
        radio_link_context_id:isCurrentSource&&routeContextOverride
          ?routeContextOverride:contextId,
        metadata_status:sourceFreshness,
        metadata_freshness:sourceFreshness,
        source_transition_pending:sourceTransitionPending,
        effective_source_bssid:currentSourceBssid,
        sample_ts:isCurrentSource||isHistorical?101:null,
        fresh:isCurrentSource,
        eligible:isCurrentSource,
      });
    }),
    {
      link_id:'esp-node-7-csi',
      receiver_id:receiverId,
      receiver_name:'RuView Node 7',
      receiver_type:'esp32_csi',
      measurement:'csi',
      bssid:null,
      status:'fresh',
      freshness:'fresh',
      fresh:true,
      effective_enabled:true,
      enabled:true,
      receiver_enabled:true,
      measurement_enabled:true,
      sensing_link_enabled:true,
      eligible_for_detection:true,
      contributing:false,
      source_scope:'receiver',
      effective_source_bssid:currentSourceBssid,
      radio_link_context_id:contextId,
      source_context_id:contextId,
    },
  ];
  data.sensing_measurements = [
    ...[bssids.oneA,bssids.oneB].flatMap(bssid=>{
      const isCurrent=sourceFreshness==='fresh'&&
        !sourceTransitionPending&&bssid===sourceBssid;
      const isHistorical=bssid===historicalBssid||
        bssid===sourceBssid&&sourceFreshness!=='fresh';
      if(!isCurrent&&!isHistorical)return [];
      return [{
        receiver_id:receiverId,
        signal_type:'rssi',
        bssid,
        value:bssid===bssids.oneA?-61:-66,
        unit:'dBm',
        ts:isCurrent?101:100,
        fresh:isCurrent,
        freshness:isCurrent?'fresh':'stale',
        source_context_id:isHistorical
          ?'radio-historical-context':contextId,
      }];
    }),
    {
      receiver_id:receiverId,
      signal_type:'csi',
      bssid:null,
      value:0.4,
      unit:'score',
      ts:101,
      fresh:true,
      freshness:'fresh',
      source_context_id:contextId,
    },
  ];
  return data;
}

function makeEnvironment(data = snapshot(), width = 1280) {
  const document = {
    activeElement: null,
    createElement: tagName => new Element(tagName, document),
  };
  const elements = new Map();
  const ids = [
    'radio-link-matrix-layout',
    'radio-link-matrix-head',
    'radio-link-matrix-body',
    'radio-link-matrix',
    'radio-link-list-view',
    'radio-link-filter-receiver',
    'radio-link-filter-emitter',
    'radio-link-filter-scope',
    'radio-link-filter-technology',
    'radio-link-filter-state',
    'radio-link-feedback',
    'radio-link-unassigned',
    'radio-link-unassigned-list',
    'radio-link-preferences',
    'radio-method-list',
  ];
  ids.forEach(id => elements.set(`#${id}`, document.createElement(
    id === 'radio-link-matrix' ? 'table' :
      id.includes('filter-') ? 'select' : 'div')));
  elements.get('#radio-link-matrix-layout').clientWidth=width-100;
  elements.get('#radio-link-matrix').append(
    elements.get('#radio-link-matrix-head'),
    elements.get('#radio-link-matrix-body'));
  const writes = [];
  const windowListeners = {};
  const context = {
    document,
    window: {
      innerWidth: width,
      addEventListener: (name, listener) => {
        (windowListeners[name] ||= []).push(listener);
      },
    },
    lastSnap: data,
    $: selector => elements.get(selector) || null,
    requestAnimationFrame: callback => callback(),
    openBssidRouteControls: (...args) => writes.push(['bssid-navigation', ...args]),
    fetch: (...args) => {
      writes.push(['fetch', ...args]);
      return Promise.resolve();
    },
  };
  vm.createContext(context);
  vm.runInContext(radioLinkSource, context);
  return {context, document, elements, writes, windowListeners};
}

function bssidCell(model, receiverId, emitterId) {
  return model.receivers.find(row => row.receiver.id === receiverId)
    .apCells.find(cell => cell.ap.id === emitterId);
}

function collectDetails(root) {
  return root.querySelectorAll('[data-radio-link-detail-key]');
}

test('receiver-by-emitter model covers one-to-many and many-to-one relationships', () => {
  const {context} = makeEnvironment();
  const model = context.radioLinkModel(context.lastSnap);
  assert.equal(model.receivers.length, 4);
  assert.equal(model.accessPoints.length, 3);
  assert.equal(bssidCell(model, 'receiver-a', 'emitter-one').bssids.length, 2);
  assert.equal(bssidCell(model, 'receiver-b', 'emitter-one').bssids.length, 2);
  assert.equal(bssidCell(model, 'receiver-a', 'emitter-two').bssids.length, 1);
  assert.equal(bssidCell(model, 'receiver-empty', 'emitter-one')
    .bssids.every(item => item.route === null), true);
  assert.equal(bssidCell(model, 'receiver-a', 'emitter-empty').bssids.length, 0);
});

test('route details navigate to the canonical BSSID preference without an inline toggle', () => {
  const {context, writes} = makeEnvironment();
  const lastSnap = context.lastSnap;
  const item = bssidCell(
    context.radioLinkModel(lastSnap), 'receiver-a', 'emitter-one')
    .bssids.find(candidate => candidate.route?.measurement === 'rssi');
  const nodes = context.radioLinkCreateRouteDetails(item, lastSnap, 'rssi');
  context.radioLinkUpdateRouteDetails(nodes, item, lastSnap, 'rssi');

  assert.equal(nodes.bssidControl.tagName, 'button');
  assert.equal(nodes.bssidControl.textContent, 'Edit BSSID preference');
  assert.equal(nodes.bssidControl.hidden, false);
  assert.equal(nodes.details.querySelectorAll('input').length, 0);
  assert.equal(nodes.name.textContent,
    context.radioLinkBssidDisplay(item));
  assert.equal(nodes.name.querySelectorAll('wbr').length, 5);
  nodes.bssidControl.dispatch('click');
  assert.deepEqual(writes, [[
    'bssid-navigation', 'receiver-a', item.bssid,
  ]]);
});

test('configured, enabled, disabled, admin, preference, and measurement states stay separate', () => {
  const {context} = makeEnvironment();
  const model = context.radioLinkModel(context.lastSnap);
  const fresh = bssidCell(model, 'receiver-a', 'emitter-one').bssids[0];
  const noSample = bssidCell(model, 'receiver-a', 'emitter-one').bssids[1];
  const adminDisabled = bssidCell(model, 'receiver-a', 'emitter-two').bssids[0];
  const bssidDisabled = bssidCell(model, 'receiver-b', 'emitter-one').bssids[1];
  const receiverDisabled =
    bssidCell(model, 'receiver-disabled', 'emitter-one').bssids[0];
  const notConfigured =
    bssidCell(model, 'receiver-empty', 'emitter-one').bssids[0];
  const stale = model.unassignedRoutes[0];

  assert.equal(context.radioLinkRouteState(fresh), 'Enabled');
  assert.equal(context.radioLinkMeasurementStatus(fresh.route), 'Fresh');
  assert.equal(fresh.route.eligible_for_detection, true);
  assert.equal(fresh.route.contributing, false);
  assert.equal(context.radioLinkMeasurementStatus(noSample.route),
    'No sample observed');
  assert.notEqual(context.radioLinkMeasurementStatus(noSample.route), 'Fresh');
  assert.equal(context.radioLinkRouteState(adminDisabled),
    'Administratively disabled');
  assert.equal(context.radioLinkRouteState(bssidDisabled), 'Preference disabled');
  assert.equal(context.radioLinkRouteState(receiverDisabled),
    'Administratively disabled');
  assert.equal(context.radioLinkRouteState(notConfigured), 'Not configured');
  assert.equal(context.radioLinkMeasurementStatus(stale.route), 'Stale');
  assert.equal(stale.route.eligible_for_detection, true);
  assert.equal(stale.route.contributing, false);
});

test('route gate state does not overwrite an independently reported sample freshness', () => {
  const data = snapshot();
  const disabledRoute = data.sensing_routes.find(route =>
    route.receiver_id === 'receiver-b' &&
    route.measurement === 'rssi' &&
    route.bssid === bssids.oneB);
  disabledRoute.freshness = 'fresh';
  disabledRoute.fresh = true;
  disabledRoute.sample_ts = 120;
  const {context} = makeEnvironment(data);
  const item = bssidCell(context.radioLinkModel(data),
    'receiver-b', 'emitter-one').bssids[1];
  assert.equal(context.radioLinkRouteState(item), 'Preference disabled');
  assert.equal(context.radioLinkMeasurementStatus(item.route), 'Fresh');
  assert.equal(context.radioLinkRouteMatchesState(item, 'fresh'), true);
});

test('disabled BSSID/link and disabled emitter retain their own gate facts', () => {
  const {context} = makeEnvironment();
  const model = context.radioLinkModel(context.lastSnap);
  const apDisabled = bssidCell(model, 'receiver-a', 'emitter-two').bssids[0];
  const bssidDisabled = bssidCell(model, 'receiver-b', 'emitter-one').bssids[1];
  const receiverDisabled =
    bssidCell(model, 'receiver-disabled', 'emitter-one').bssids[0];
  const apFacts = context.radioLinkRouteFacts(apDisabled)
    .map(([label, value]) => `${label}: ${value}`).join(' · ');
  const bssidFacts = context.radioLinkRouteFacts(bssidDisabled)
    .map(([label, value]) => `${label}: ${value}`).join(' · ');
  const receiverFacts = context.radioLinkRouteFacts(receiverDisabled)
    .map(([label, value]) => `${label}: ${value}`).join(' · ');
  assert.match(apFacts, /Emitter administration: Disabled/);
  assert.match(apFacts, /Effective receiver route: Disabled/);
  assert.match(bssidFacts, /BSSID preference: Off/);
  assert.match(bssidFacts, /Effective receiver route: Disabled/);
  assert.match(receiverFacts, /Receiver administration: Disabled/);
  assert.match(receiverFacts, /Sensing-link preference: Off/);
});

test('CSI stays in receiver-level technology rows, never inside AP cells', () => {
  const {context} = makeEnvironment();
  const model = context.radioLinkModel(context.lastSnap);
  const receiver = model.receivers.find(row =>
    row.receiver.id === 'receiver-a');
  const csi = receiver.technologies.find(item =>
    item.measurement === 'csi').entries[0];
  assert.equal(csi.route.bssid, null);
  assert.equal(csi.route.contributing, true);
  assert.equal(csi.ap, null);
  assert.match(context.radioLinkRouteFacts(csi)
    .map(([label, value]) => `${label}: ${value}`).join(' '),
  /BSSID attribution: Not applicable; CSI remains receiver-level/);
  assert.equal(receiver.apCells.flatMap(cell => cell.bssids)
    .some(item => item.measurement === 'csi'), false);
});

test('ESP32 active view shows one current SSID/BSSID/runtime-channel context on desktop and mobile', () => {
  const data = esp32Snapshot();
  const {context, elements} = makeEnvironment(data);
  const model = context.radioLinkModel(data);
  const current = bssidCell(model,'esp-node-7','example-ap-ch6').bssids[0];
  const sameSsidOtherRadio =
    bssidCell(model,'esp-node-7','example-ap-ch11').bssids[0];
  assert.equal(current.activeRelationship,true,JSON.stringify({
    effective:current.effectiveEnabled,
    route:current.route,
    source:current.currentSource,
    mismatch:current.radioContextMismatch,
    status:context.radioLinkRelationshipMeasurementStatus(current),
  }));
  assert.equal(current.currentSource.bssid,bssids.oneA);
  assert.equal(current.currentSource.channel,6);
  assert.equal(sameSsidOtherRadio.activeRelationship,false);
  assert.equal(current.currentSource.ssid,'Example WiFi');

  context.renderRadioLinkMatrixWorkspace(data);
  const matrixRoutes=collectDetails(elements.get('#radio-link-matrix-body'))
    .filter(item=>item.className==='radio-link-bssid-details');
  assert.equal(matrixRoutes.length,1);
  assert.match(matrixRoutes[0].textContent,/SSID: Example WiFi/);
  assert.match(matrixRoutes[0].textContent,/BSSID: 02:00:00:00:00:01/);
  assert.match(matrixRoutes[0].textContent,/channel: 6 · runtime/);
  assert.match(matrixRoutes[0].textContent,/Runtime radio channel6/);
  assert.match(matrixRoutes[0].textContent,/Configured BSSID channel6/);
  assert.match(matrixRoutes[0].textContent,/Current active monitored source/);
  assert.match(elements.get('#radio-link-matrix-body').children[0]
    .children[0].textContent,/association BSSID \(separate\): 02:00:00:00:00:02/);
  const csiDetails=collectDetails(elements.get('#radio-link-matrix-body'))
    .find(item=>item.className==='radio-link-tech-details');
  assert.ok(csiDetails);
  assert.match(csiDetails.textContent,/CSI · receiver-level/);
  assert.match(csiDetails.textContent,/BSSID attribution.*Not applicable/s);

  context.window.innerWidth=390;
  context.renderRadioLinkMatrixWorkspace(data);
  const mobileRoutes=collectDetails(elements.get('#radio-link-list-view'))
    .filter(item=>item.className==='radio-link-bssid-details');
  assert.equal(mobileRoutes.length,1);
  assert.match(elements.get('#radio-link-list-view').textContent,
    /Active monitored Wi-Fi context.*SSID: Example WiFi.*BSSID: 02:00:00:00:00:01.*channel: 6/);
});

test('long route summaries stack BSSID, relationship, route, measurement, and disclosure rows', () => {
  const data=esp32Snapshot();
  const {context,elements}=makeEnvironment(data,390);
  context.renderRadioLinkMatrixWorkspace(data);
  const scope=elements.get('#radio-link-filter-scope');
  scope.value='configured';
  scope.dispatch('change');
  const detail=collectDetails(elements.get('#radio-link-list-view'))
    .find(item=>item.dataset.radioLinkDetailKey.includes(bssids.oneB));
  assert.ok(detail);
  const summary=detail.children[0];
  const [name,state]=summary.children;
  assert.equal(name.className,'radio-link-bssid-name');
  assert.equal(state.className,'radio-link-route-state enabled');
  assert.equal(state.children.length,3);
  assert.match(state.children[0].textContent,
    /Configured\/inactive · not the current monitored BSSID/);
  assert.match(state.children[1].textContent,/ · Enabled$/);
  assert.match(state.children[2].textContent,
    / · No sample for current monitored source$/);
  assert.match(state.textContent,
    /Configured\/inactive.*Enabled.*No sample for current monitored source/);
});

test('ESP32 configured same-SSID BSSIDs are inactive unless the exact effective source matches', () => {
  const data=esp32Snapshot();
  const currentRoute=data.sensing_routes.find(route=>
    route.measurement==='rssi'&&route.bssid===bssids.oneA);
  const otherRoute=data.sensing_routes.find(route=>
    route.measurement==='rssi'&&route.bssid===bssids.oneB);
  assert.equal(currentRoute.source_scope,'effective_monitored_source');
  assert.equal(otherRoute.source_scope,'receiver');
  assert.equal(otherRoute.status,'no_sample');

  const {context,elements}=makeEnvironment(data);
  context.renderRadioLinkMatrixWorkspace(data);
  assert.equal(collectDetails(elements.get('#radio-link-matrix-body'))
    .filter(item=>item.className==='radio-link-bssid-details').length,1);
  const scope=elements.get('#radio-link-filter-scope');
  scope.value='configured';
  scope.dispatch('change');
  const inactive=collectDetails(elements.get('#radio-link-matrix-body'))
    .find(item=>item.dataset.radioLinkDetailKey.includes(bssids.oneB));
  assert.ok(inactive);
  assert.match(inactive.textContent,/Configured\/inactive · not the current monitored BSSID/);
  assert.match(inactive.textContent,/No sample for current monitored source/);
});

test('ESP32 source BSSID mismatch never activates a route, even when another route claims it', () => {
  const data=esp32Snapshot();
  data.sensing_routes.forEach(route=>{
    if(route.measurement!=='rssi')return;
    route.source_scope=route.bssid===bssids.oneB
      ?'effective_monitored_source':'receiver';
  });
  const {context}=makeEnvironment(data);
  const model=context.radioLinkModel(data);
  assert.equal(bssidCell(model,'esp-node-7','example-ap-ch6')
    .bssids[0].activeRelationship,false);
  assert.equal(bssidCell(model,'esp-node-7','example-ap-ch11')
    .bssids[0].activeRelationship,false);
  assert.equal(model.receivers[0].currentSource.bssid,bssids.oneA);

  const inconsistent=esp32Snapshot();
  inconsistent.sensing_routes.find(route=>
    route.measurement==='rssi'&&route.bssid===bssids.oneA)
    .effective_source_bssid=bssids.oneB;
  const inconsistentModel=makeEnvironment(inconsistent).context
    .radioLinkModel(inconsistent);
  const inconsistentRoute=bssidCell(
    inconsistentModel,'esp-node-7','example-ap-ch6').bssids[0];
  assert.equal(inconsistentRoute.activeRelationship,false);
  assert.match(makeEnvironment(inconsistent).context
    .radioLinkRelationshipLabel(inconsistentRoute),
  /route effective-source attribution mismatch/);
});

test('ESP32 channel/context mismatch prevents an otherwise matching BSSID from being active', () => {
  const data=esp32Snapshot({routeContextOverride:'radio-old-channel-11'});
  const {context}=makeEnvironment(data);
  const current=bssidCell(context.radioLinkModel(data),
    'esp-node-7','example-ap-ch6').bssids[0];
  assert.equal(current.currentSource.channel,6);
  assert.equal(current.radioContextMismatch,true);
  assert.equal(current.activeRelationship,false);
  assert.match(context.radioLinkRelationshipLabel(current),
    /radio context mismatch/);

  const apChannelMismatch=esp32Snapshot();
  apChannelMismatch.access_points[0].bssid_metadata[bssids.oneA].channel=11;
  const second=makeEnvironment(apChannelMismatch).context
    .radioLinkModel(apChannelMismatch).receivers[0].apCells[0].bssids[0];
  assert.equal(second.radioContextMismatch,true);
  assert.equal(second.activeRelationship,false);

  const routeChannelMismatch=esp32Snapshot();
  routeChannelMismatch.sensing_routes.find(route=>
    route.measurement==='rssi'&&route.bssid===bssids.oneA)
    .radio_channel=11;
  const third=makeEnvironment(routeChannelMismatch).context
    .radioLinkModel(routeChannelMismatch).receivers[0].apCells[0].bssids[0];
  assert.equal(third.radioContextMismatch,true);
  assert.equal(third.activeRelationship,false);
});

test('ESP32 unknown, stale, or transitioning source has no active BSSID relationship', () => {
  for(const data of [
    esp32Snapshot({sourceBssid:null}),
    esp32Snapshot({sourceBssid:bssids.oneA,sourceFreshness:'stale'}),
    esp32Snapshot({
      sourceBssid:bssids.oneA,
      sourceTransitionPending:true,
    }),
    esp32Snapshot({
      sourceBssid:bssids.oneA,
      sourceResolutionOverride:'unknown',
    }),
    esp32Snapshot({sourceBssid:bssids.unassigned}),
  ]){
    const {context}=makeEnvironment(data);
    const model=context.radioLinkModel(data);
    assert.equal(model.receivers[0].apCells.flatMap(cell=>cell.bssids)
      .some(item=>item.activeRelationship),false);
  }
  const stale=makeEnvironment(esp32Snapshot({
    sourceFreshness:'stale',
  })).context.radioLinkModel(esp32Snapshot({sourceFreshness:'stale'}));
  assert.equal(stale.receivers[0].currentSource.state,'stale');
  const unknownData=esp32Snapshot({
    sourceBssid:bssids.oneA,
    sourceResolutionOverride:'unknown',
  });
  const unknown=makeEnvironment(unknownData).context.radioLinkModel(unknownData);
  assert.equal(unknown.receivers[0].currentSource.state,'unknown');
});

test('ESP32 historical BSSID/context stays out of active view and is explicit when requested', () => {
  const data=esp32Snapshot({historicalBssid:bssids.oneB});
  const {context,elements}=makeEnvironment(data);
  const model=context.radioLinkModel(data);
  const historical=bssidCell(model,'esp-node-7','example-ap-ch11').bssids[0];
  assert.equal(historical.activeRelationship,false);
  assert.equal(historical.radioContextMismatch,true);
  context.renderRadioLinkMatrixWorkspace(data);
  assert.equal(collectDetails(elements.get('#radio-link-matrix-body'))
    .filter(item=>item.className==='radio-link-bssid-details').length,1);
  const scope=elements.get('#radio-link-filter-scope');
  scope.value='configured';
  scope.dispatch('change');
  const visible=collectDetails(elements.get('#radio-link-matrix-body'))
    .find(item=>item.dataset.radioLinkDetailKey.includes(bssids.oneB));
  assert.ok(visible);
  assert.match(visible.textContent,/Historical\/inactive · not the current monitored BSSID/);
  assert.match(visible.textContent,/Historical sample · not current monitored source/);
});

test('Linux receiver keeps multiple fresh configured RSSI/BSSID relationships active', () => {
  const data=snapshot();
  const second=data.sensing_routes.find(route=>
    route.receiver_id==='receiver-a'&&route.bssid===bssids.oneB);
  second.status='fresh';
  second.freshness='fresh';
  second.fresh=true;
  second.sample_ts=101;
  data.sensing_measurements.push({
    receiver_id:'receiver-a',
    signal_type:'rssi',
    bssid:bssids.oneB,
    value:-66,
    unit:'dBm',
    ts:101,
    fresh:true,
    freshness:'fresh',
  });
  const {context,elements}=makeEnvironment(data);
  const model=context.radioLinkModel(data);
  assert.equal(data.receivers.find(item=>item.id==='receiver-a').type,'linux_wifi');
  assert.equal(bssidCell(model,'receiver-a','emitter-one').bssids
    .filter(item=>item.activeRelationship).length,2);
  context.renderRadioLinkMatrixWorkspace(data);
  const routes=collectDetails(elements.get('#radio-link-matrix-body'))
    .filter(item=>item.className==='radio-link-bssid-details'&&
      item.dataset.radioLinkDetailKey.startsWith('["receiver-a"'));
  assert.equal(routes.length,2);
  assert.match(routes.find(item=>item.textContent.includes(bssids.oneA))
    .textContent,/Example Radio A · 02:00:00:00:00:01/);
  assert.doesNotMatch(routes[0].textContent,/SSID: not reported/);
  context.window.innerWidth=390;
  elements.get('#radio-link-matrix-layout').clientWidth=340;
  context.renderRadioLinkMatrixWorkspace(data);
  assert.equal(elements.get('#radio-link-matrix-layout').dataset.layout,'list');
  const mobileRoutes=collectDetails(elements.get('#radio-link-list-view'))
    .filter(item=>item.className==='radio-link-bssid-details'&&
      item.dataset.radioLinkDetailKey.startsWith('["receiver-a"'));
  assert.equal(mobileRoutes.length,2);
  assert.ok(mobileRoutes.some(item=>item.textContent.includes(bssids.oneA)));
  assert.ok(mobileRoutes.some(item=>item.textContent.includes(bssids.oneB)));
});

test('CSI source-gate suspension stays receiver-level and reports its gate reason', () => {
  const data = snapshot();
  const link = data.sensing_links.find(item => item.id === 'receiver-a-csi');
  link.emitter_gate_suspended = true;
  link.emitter_gate_reason = 'effective_source_access_point_disabled';
  const route = data.sensing_routes.find(item =>
    item.receiver_id === 'receiver-a' && item.measurement === 'csi');
  route.status = 'suspended';
  route.effective_enabled = false;
  route.enabled = false;
  route.emitter_enabled = true;
  route.emitter_gate_status = 'suspended';
  route.emitter_gate_reason = link.emitter_gate_reason;
  route.eligible_for_detection = false;
  route.contributing = false;
  const {context} = makeEnvironment(data);
  const model = context.radioLinkModel(data);
  const item = model.receivers.find(row =>
    row.receiver.id === 'receiver-a').technologies
    .find(technology => technology.measurement === 'csi').entries[0];
  assert.equal(item.ap, null);
  assert.equal(item.sourceGateSuspended, true);
  assert.equal(context.radioLinkRouteMatchesState(item,'admin-disabled'),false);
  assert.equal(context.radioLinkRouteMatchesState(item,'source-gated'),true);
  assert.equal(context.radioLinkRouteState(item),
    'Suspended by effective source gate');
  const facts = context.radioLinkRouteFacts(item)
    .map(([label, value]) => `${label}: ${value}`).join(' · ');
  assert.match(facts,/effective-source gate suspends the receiver path/);
  assert.match(facts,/effective source access point disabled/);
});

test('receiver without links remains present and all AP relationships are not configured', () => {
  const {context} = makeEnvironment();
  const model = context.radioLinkModel(context.lastSnap);
  const receiver = model.receivers.find(row =>
    row.receiver.id === 'receiver-empty');
  assert.equal(receiver.apCells.length, 3);
  assert.equal(receiver.apCells.flatMap(cell => cell.bssids)
    .every(item => item.route === null), true);
  assert.equal(JSON.stringify(
    receiver.technologies.map(item => [item.measurement, item.links.length])),
  JSON.stringify([['rssi', 0], ['csi', 0]]));
});

test('unassigned observations remain separate from configured emitter columns', () => {
  const {context} = makeEnvironment();
  const model = context.radioLinkModel(context.lastSnap);
  assert.equal(model.unassignedRoutes.length, 1);
  assert.equal(model.unassignedRoutes[0].bssid, bssids.unassigned);
  assert.equal(model.unassignedRoutes[0].ap, null);
});

test('RSSI routes without BSSID identity remain visible but unassigned', () => {
  const data = snapshot();
  data.sensing_routes.push(route({
    id: 'receiver-a-rssi',
    receiver: 'receiver-a',
    bssid: null,
    status: 'fresh',
    sourceScope: 'receiver',
    eligible: true,
  }));
  const {context} = makeEnvironment(data);
  const unassigned = context.radioLinkModel(data).unassignedRoutes;
  const withoutBssid = unassigned.find(item => item.bssid === null);
  assert.ok(withoutBssid);
  assert.match(withoutBssid.label, /without BSSID attribution/);
  assert.match(context.radioLinkRouteFacts(withoutBssid)
    .map(([label, value]) => `${label}: ${value}`).join(' '),
  /BSSID attribution: Not reported for this RSSI route/);
});

test('RSSI measurements without a configured route are listed as unassigned observations', () => {
  const data = snapshot();
  data.sensing_measurements.push({
    receiver_id: 'receiver-a',
    signal_type: 'rssi',
    bssid: '02:00:00:00:00:05',
    value: -66.5,
    unit: 'dBm',
    ts: 101,
    fresh: true,
    freshness: 'fresh',
    sample_age: 0.2,
  });
  const {context} = makeEnvironment(data);
  const item = context.radioLinkModel(data).unassignedRoutes.find(route =>
    route.bssid === '02:00:00:00:00:05');
  assert.ok(item);
  assert.equal(item.route, null);
  assert.equal(context.radioLinkRouteState(item), 'Not configured');
  assert.equal(context.radioLinkMeasurementStatus(item.route,item.sample),'Fresh');
  assert.equal(context.radioLinkRouteMatchesState(item,'not-configured'),true);
  assert.equal(context.radioLinkRouteMatchesState(item,'fresh'),true);
});

test('unassigned observation disclosures remain open across telemetry refresh', () => {
  const data = snapshot();
  data.sensing_measurements.push({
    receiver_id: 'receiver-a',
    signal_type: 'rssi',
    bssid: '02:00:00:00:00:05',
    value: -66.5,
    unit: 'dBm',
    ts: 101,
    fresh: true,
    freshness: 'fresh',
    sample_age: 0.2,
  });
  const {context, elements} = makeEnvironment(data);
  context.renderRadioLinkMatrixWorkspace(data);
  const list = elements.get('#radio-link-unassigned-list');
  const key = JSON.stringify([
    'receiver-a', 'receiver-level', '02:00:00:00:00:05',
    'rssi', 'receiver-a-rssi',
  ]);
  const detail = collectDetails(list).find(item =>
    item.dataset.radioLinkDetailKey === key);
  assert.ok(detail);
  detail.open = true;
  detail.dispatch('toggle');
  const next = snapshot();
  next.sensing_measurements.push({
    receiver_id: 'receiver-a',
    signal_type: 'rssi',
    bssid: '02:00:00:00:00:05',
    value: -68.1,
    unit: 'dBm',
    ts: 102,
    fresh: false,
    freshness: 'stale',
    sample_age: 8,
  });
  context.lastSnap = next;
  context.renderRadioLinkMatrixWorkspace(next);
  const refreshed = collectDetails(list).find(item =>
    item.dataset.radioLinkDetailKey === key);
  assert.equal(refreshed, detail);
  assert.equal(refreshed.open, true);
  assert.match(refreshed.textContent, /Stale/);
});

test('matrix and responsive list render the same BSSID route states', () => {
  const {context, elements} = makeEnvironment();
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  assert.equal(collectDetails(elements.get('#radio-link-matrix-body'))
    .filter(item=>item.className==='radio-link-bssid-details').length,2);
  const scope=elements.get('#radio-link-filter-scope');
  scope.value='configured';
  scope.dispatch('change');
  assert.equal(elements.get('#radio-link-matrix-layout').dataset.layout, 'matrix');
  const matrixRoot = elements.get('#radio-link-matrix-body');
  const listRoot = elements.get('#radio-link-list-view');
  const matrix = new Map(collectDetails(matrixRoot).map(details => [
    details.dataset.radioLinkDetailKey,
    details.textContent,
  ]));
  const list = new Map(collectDetails(listRoot).map(details => [
    details.dataset.radioLinkDetailKey,
    details.textContent,
  ]));
  assert.deepEqual([...matrix.keys()].sort(), [...list.keys()].sort());
  for (const [key, text] of matrix) assert.equal(list.get(key), text);
  assert.match(matrix.get(JSON.stringify([
    'receiver-a', 'emitter-one', bssids.oneA, 'rssi', 'receiver-a-rssi',
  ])), /Enabled · Fresh/);
  assert.match(matrix.get(JSON.stringify([
    'receiver-a', 'emitter-one', bssids.oneB, 'rssi', 'receiver-a-rssi',
  ])), /Enabled · No sample observed/);
});

test('responsive layout uses the matrix on wide screens and list cards below desktop', () => {
  const {context, elements} = makeEnvironment();
  const layout = elements.get('#radio-link-matrix-layout');
  for (const width of [1280, 1440]) {
    context.window.innerWidth = width;
    layout.clientWidth = width - 100;
    context.renderRadioLinkMatrixWorkspace(context.lastSnap);
    assert.equal(layout.dataset.layout, 'matrix', `${width}px`);
  }
  for (const width of [1024, 768, 390, 375, 320]) {
    context.window.innerWidth = width;
    layout.clientWidth = width - 100;
    context.renderRadioLinkMatrixWorkspace(context.lastSnap);
    assert.equal(layout.dataset.layout, 'list', `${width}px`);
  }
  const fourEmitterSnapshot = snapshot();
  const scope=elements.get('#radio-link-filter-scope');
  scope.value='configured';
  scope.dispatch('change');
  fourEmitterSnapshot.access_points.push({
    id: 'fourth-emitter',
    name: 'Fourth emitter',
    administrative_enabled: true,
    bssids: [],
  });
  context.window.innerWidth = 1280;
  layout.clientWidth = 1180;
  context.lastSnap = fourEmitterSnapshot;
  context.renderRadioLinkMatrixWorkspace(fourEmitterSnapshot);
  assert.equal(layout.dataset.layout, 'list',
    'four readable emitter columns do not fit the measured 1280px workspace');
  context.window.innerWidth = 1440;
  layout.clientWidth = 1340;
  context.renderRadioLinkMatrixWorkspace(fourEmitterSnapshot);
  assert.equal(layout.dataset.layout, 'matrix',
    '1440px has enough measured space for four minimum-width emitter columns');
  assert.equal(elements.get('#radio-link-matrix').style.minWidth,'1325px');
  const manyEmitters = snapshot();
  for (let index = 0; index < 7; index++) {
    manyEmitters.access_points.push({
      id: `extra-emitter-${index}`,
      name: `Example Emitter ${index}`,
      administrative_enabled: true,
      bssids: [],
    });
  }
  context.lastSnap = manyEmitters;
  for(const width of [1280,1440]){
    context.window.innerWidth=width;
    layout.clientWidth=width-100;
    context.renderRadioLinkMatrixWorkspace(manyEmitters);
    assert.equal(layout.dataset.layout,'list',
      `${manyEmitters.access_points.length} emitter columns at ${width}px`);
  }
});

test('matrix fallback is based on measured workspace width, not viewport guesses', () => {
  const {context,elements}=makeEnvironment(snapshot(),1440);
  const layout=elements.get('#radio-link-matrix-layout');
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  const scope=elements.get('#radio-link-filter-scope');
  scope.value='configured';
  scope.dispatch('change');
  context.lastSnap.access_points.push({
    id:'fourth-emitter',
    name:'Fourth emitter',
    administrative_enabled:true,
    bssids:[],
  });
  layout.clientWidth=1324;
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  assert.equal(layout.dataset.layout,'list');
  layout.clientWidth=1325;
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  assert.equal(layout.dataset.layout,'matrix');
  assert.equal(context.radioLinkMatrixMinimumWidth(3),1115);
  assert.equal(context.radioLinkMatrixLayoutForWidth(1114,3),'list');
  assert.equal(context.radioLinkMatrixLayoutForWidth(1115,3),'matrix');
  assert.equal(context.radioLinkMatrixLayoutForWidth(1400,1,1024),'list');
});

test('presentation filters never call configuration APIs', () => {
  const {context, elements, writes} = makeEnvironment();
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  const technology = elements.get('#radio-link-filter-technology');
  technology.value = 'csi';
  technology.dispatch('change');
  assert.equal(vm.runInContext('radioLinkViewState.technology', context), 'csi');
  assert.equal(writes.length, 0);
  const state = elements.get('#radio-link-filter-state');
  state.value = 'no-sample';
  state.dispatch('change');
  assert.equal(vm.runInContext('radioLinkViewState.state', context), 'no-sample');
  assert.equal(writes.length, 0);
});

test('receiver and emitter selection persists through refresh and filters presentation', () => {
  const {context, elements} = makeEnvironment();
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  const receiverSelect = elements.get('#radio-link-filter-receiver');
  receiverSelect.value = 'receiver-a';
  receiverSelect.dispatch('change');
  assert.equal(elements.get('#radio-link-filter-receiver').value, 'receiver-a');
  assert.equal(elements.get('#radio-link-matrix-body').children[0].hidden, false);
  assert.equal(elements.get('#radio-link-matrix-body').children[1].hidden, true);

  const emitterSelect = elements.get('#radio-link-filter-emitter');
  emitterSelect.value = 'emitter-one';
  emitterSelect.dispatch('change');
  assert.equal(elements.get('#radio-link-filter-emitter').value, 'emitter-one');
  assert.equal(vm.runInContext('radioLinkViewState.receiverId', context),
    'receiver-a');
  assert.equal(vm.runInContext('radioLinkViewState.emitterId', context),
    'emitter-one');
  assert.equal(elements.get('#radio-link-matrix-head').children[1].hidden,false);
  assert.equal(elements.get('#radio-link-matrix-head').children[2].hidden,true);
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  assert.equal(elements.get('#radio-link-filter-receiver').value, 'receiver-a');
  assert.equal(elements.get('#radio-link-filter-emitter').value, 'emitter-one');
});

test('open and selected relationship nodes survive normal telemetry refresh in place', () => {
  const {context, elements} = makeEnvironment();
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  const scope=elements.get('#radio-link-filter-scope');
  scope.value='configured';
  scope.dispatch('change');
  const targetKey = JSON.stringify([
    'receiver-a', 'emitter-one', bssids.oneA, 'rssi', 'receiver-a-rssi',
  ]);
  const matrix = elements.get('#radio-link-matrix');
  const row = elements.get('#radio-link-matrix-body').children[0];
  const detail = collectDetails(elements.get('#radio-link-matrix-body'))
    .find(item => item.dataset.radioLinkDetailKey === targetKey);
  assert.ok(detail);
  detail.open = true;
  detail.dispatch('toggle');
  const next = snapshot();
  next.sensing_routes.find(route =>
    route.receiver_id === 'receiver-a' &&
    route.measurement === 'rssi' &&
    route.bssid === bssids.oneA).status = 'stale';
  context.lastSnap = next;
  context.renderRadioLinkMatrixWorkspace(next);
  const refreshed = collectDetails(elements.get('#radio-link-matrix-body'))
    .find(item => item.dataset.radioLinkDetailKey === targetKey);
  assert.equal(elements.get('#radio-link-matrix'), matrix);
  assert.equal(elements.get('#radio-link-matrix-body').children[0], row);
  assert.equal(refreshed, detail);
  assert.equal(refreshed.open, true);
  assert.match(refreshed.textContent, /Enabled · Stale/);
  assert.equal(refreshed.classList.contains('is-selected'), true);
});

test('native summaries and the single receiver/emitter filter controls are keyboard-focusable', () => {
  const {context, elements, document} = makeEnvironment();
  context.renderRadioLinkMatrixWorkspace(context.lastSnap);
  const receiverSelect = elements.get('#radio-link-filter-receiver');
  const emitterSelect = elements.get('#radio-link-filter-emitter');
  const scopeSelect = elements.get('#radio-link-filter-scope');
  const detail = collectDetails(elements.get('#radio-link-matrix-body'))[0];
  const summary = detail.children[0];
  assert.equal(detail.tagName, 'details');
  assert.equal(summary.tagName, 'summary');
  assert.equal(receiverSelect.tagName, 'select');
  assert.equal(emitterSelect.tagName, 'select');
  assert.equal(scopeSelect.tagName, 'select');
  assert.notEqual(
    elements.get('#radio-link-matrix-body').children[0].children[0].tagName,
    'button');
  assert.notEqual(elements.get('#radio-link-matrix-head').children[1].tagName,
    'button');
  receiverSelect.focus();
  assert.equal(document.activeElement, receiverSelect);
  scopeSelect.focus();
  assert.equal(document.activeElement, scopeSelect);
  summary.focus();
  assert.equal(document.activeElement, summary);
  assert.match(html, /\.radio-link-filter select:focus-visible/);
  assert.match(html, /\.radio-link-list-view summary:focus-visible/);
});

test('BSSID text stays exact and address wrapping is offered only after colons', () => {
  assert.match(html, /class="radio-link-matrix"/);
  assert.match(html, /class="radio-link-list-view"/);
  assert.match(html, /\.radio-link-bssid-name\{[^}]*overflow-wrap:normal/);
  assert.match(html, /\.radio-link-address-segment\{white-space:nowrap\}/);
  assert.match(html, /document\.createElement\('wbr'\)/);
  assert.doesNotMatch(html, /\.radio-link-matrix-wrap\{[^}]*overflow-x:auto/);
  assert.match(html, /CSI is receiver-level and is not placed in this AP\/BSSID cell/);
});
