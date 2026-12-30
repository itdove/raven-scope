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

const graphRangeSource = between('function localDay(', 'function stableColor(');
const graphDataSource = between(
  'function graphSeriesKey(', 'const GRAPH_EVENT_COLORS=');
const technologyFilterSource = between(
  'function seriesHasObservedPoint(', 'function graphValue(');
const chartSource = between(
  'function drawReceiverSignalChart(', 'function drawReceiverSignalCharts(');
const globalScoreChartSource = between(
  'function drawGlobalHybridScoreChart(', 'function receiverSourceLabel(');
const eventChartSource = between(
  'const GRAPH_EVENT_COLORS=', 'function receiverSourceLabel(');
const tooltipSource = between(
  'function showReceiverGraphTooltip(', 'function bindReceiverGraphCanvas(');
const receiverPathEntriesSource = between(
  'function receiverPathEntries(', 'function updateReceiverPaths(');
const bssidInventorySource = between(
  'function configuredBssidInventory(', 'function calibrationPairKey(');
const graphControlSource = between(
  "document.querySelectorAll('[data-graph-mode]')",
  'function navigateGraphDay(');
const graphRefreshSource = between(
  'async function refreshGraph()', '/* ---------- illuminator scope ---------- */');
const receiverPanelSource = between(
  'function ensureReceiverGraph(', 'function receiverPathEntries(');
const seriesControlSource = between(
  'function createSeriesControl(', 'function graphSectionLabel(');
const seriesLabelSource = between(
  'function receiverSeriesLabel(', 'function seriesTechnicalText(');
const receiverRenderSource = between(
  'function renderReceiverPanels(', 'function showReceiverGraphTooltip(');
const scoreRenderSource = between(
  'function latestScore(', 'function renderGlobalMotionScore(');
const calibrationHelpers = between(
  'function calibrationPairKey(', 'function renderCalibrationPairs(');
const sensingLinkDescriptionSource = between(
  'function sensingLinkDescription(', 'function updateSensingLinkDetailLines(');

function makeGraphContext(overrides = {}) {
  const context = {
    graphMode: 'absolute',
    graphShowEvents: true,
    graphShowInactivePaths: false,
    graphVisibility: {},
    graphDay: new Date(2026, 11, 27),
    graphViewEnd: new Date(2026, 11, 27, 12).getTime() / 1000,
    graphFollowLive: false,
    graphZoomMinutes: 60,
    graphOldestTs: null,
    ...overrides,
  };
  vm.createContext(context);
  vm.runInContext(graphRangeSource, context);
  vm.runInContext(graphDataSource, context);
  return context;
}

const bssidA = '02:00:00:00:01:04';
const bssidB = '02:00:00:00:01:05';
const bssidOld = '60:38:E0:9A:F7:12';

function espLink(receiver, bssid, contextId, name) {
  return {
    id: `${receiver}-${name}`,
    receiver,
    measurement: 'csi',
    active_measurements: ['rssi'],
    receiver_sensing_mode: 'rssi',
    configured_enabled: true,
    receiver_enabled: true,
    metadata_status: 'fresh',
    metadata_freshness: 'fresh',
    source_transition_pending: false,
    monitored_source_bssid: bssid,
    radio_link_context_id: contextId,
    monitored_source: {ap_name: name, resolution: 'known'},
  };
}

function rssiHistoryRow(receiver, bssid, contextId, ts, value) {
  const identity = bssid || 'receiver-level';
  return {
    link_id: `${receiver}|${identity}|rssi|${contextId}`,
    receiver_id: receiver,
    receiver_name: receiver,
    receiver_location: 'Test room',
    signal_type: 'rssi',
    protocol: 'ADR-018',
    attribution_level: bssid ? 'effective_monitored_source' : 'receiver',
    metric: 'motion_score',
    value: 0.31,
    rssi_dbm: value,
    rssi_baseline_dbm: value + 2,
    rssi_deviation_db: -2,
    ts,
    bssid,
  };
}

function makeChartContextRecorder() {
  return {
    path: [],
    strokes: [],
    labels: [],
    clearRect() {
      this.path = [];
      this.strokes = [];
      this.labels = [];
    },
    beginPath() { this.path = []; },
    moveTo(x, y) { this.path.push(['move', x, y]); },
    lineTo(x, y) { this.path.push(['line', x, y]); },
    stroke() {
      this.strokes.push({
        style: this.strokeStyle,
        path: this.path.slice(),
      });
    },
    fillText(text, x, y) { this.labels.push({text, x, y}); },
    save() {},
    restore() {},
    setLineDash() {},
    arc() {},
    fill() {},
    fillRect() {},
  };
}

test('RSSI absolute and signed deviation stay physical and baseline-specific', () => {
  const context = makeGraphContext();
  const point = {
    value: -61,
    deviation: -2.5,
    mean_rssi_dbm: -61,
    mean_rssi_baseline_dbm: -58.5,
    mean_rssi_deviation_db: -2.5,
  };
  const rawSeries = {metric: 'raw_rssi_dbm'};
  assert.equal(context.graphValue(point, 'rssi', rawSeries), -61);
  context.graphMode = 'deviation';
  assert.equal(context.graphValue(point, 'rssi', rawSeries), -2.5);
  assert.deepEqual(
    Array.from(context.graphExtent([{...rawSeries, points: [point]}], 'rssi')),
    [-4, 4]);

  const noBaseline = {...point, mean_rssi_deviation_db: null};
  assert.equal(context.graphValue(noBaseline, 'rssi', rawSeries), null);
  context.graphMode = 'absolute';
  assert.equal(context.graphValue(noBaseline, 'rssi', rawSeries), -61);
  assert.match(tooltipSource, /mean_rssi_baseline_dbm/);
});

test('normalized motion score remains separate from physical RSSI', () => {
  const context = makeGraphContext({graphMode: 'deviation'});
  assert.equal(context.graphValue(
    {value: 0.37, deviation: -2.5}, 'rssi', {metric: 'motion_score'}), 0.37);
  assert.equal(context.graphValue(
    {value: 0.42}, 'csi', {metric: 'motion_score'}), 0.42);
  assert.notEqual(context.graphSeriesKey('receiver|link-a', 'raw_rssi_dbm'),
    context.graphSeriesKey('receiver|link-b', 'raw_rssi_dbm'));
});

test('Linux RSSI history keeps normalized score separate, including zero and gaps', () => {
  const context = makeGraphContext();
  const receiver = {
    id: 'linux-a', name: 'Linux receiver', type: 'linux_wifi', enabled: true,
  };
  const link = {
    receiver: receiver.id, measurement: 'rssi',
    configured_enabled: true, receiver_enabled: true,
  };
  const rows = [
    {
      link_id: `linux-a|${bssidA}|rssi`, receiver_id: receiver.id,
      receiver_name: receiver.name, signal_type: 'rssi', metric: 'rssi',
      unit: 'dBm', value: -61, min_value: -63, max_value: -59,
      motion_score: 0, min_motion_score: 0, max_motion_score: 0,
      ts: 10, bssid: bssidA,
    },
    {
      link_id: `linux-a|${bssidA}|rssi`, receiver_id: receiver.id,
      receiver_name: receiver.name, signal_type: 'rssi', metric: 'rssi',
      unit: 'dBm', value: -62, min_value: -64, max_value: -60,
      motion_score: null, min_motion_score: null, max_motion_score: null,
      ts: 11, bssid: bssidA,
    },
  ];
  const series = context.buildGraphSeries(rows, [link], [], [receiver]);
  const physical = series.find(item => item.metric === 'rssi');
  const score = series.find(item => item.metric === 'motion_score');
  assert.deepEqual(Array.from(physical.points, point => point.value), [-61, -62]);
  assert.deepEqual(
    Array.from(score.points, point => point.value), [0, null]);
  assert.equal(score.points[0].min_value, 0);
  assert.equal(score.points[0].max_value, 0);
  assert.equal(context.graphValue(score.points[0], 'rssi', score), 0);
  assert.equal(context.graphValue(score.points[1], 'rssi', score), null);
});

test('global Hybrid score chart uses the shared range and preserves gap segments', () => {
  const context = makeGraphContext({graphSignalFilter: 'hybrid'});
  const recorder = makeChartContextRecorder();
  const canvas = {getContext: () => recorder};
  context.globalHybridScores = [
    {ts: 10, motion_score: 0, segment_id: 1},
    {ts: 11, motion_score: 0.4, segment_id: 1},
    {ts: 18, motion_score: 0.8, segment_id: 2},
  ];
  context.$ = selector => selector === '#signal-global-score'
    ? {hidden: false} : canvas;
  context.graphRange = () => ({start: 0, end: 20});
  context.sizeCanvas = () => ({w: 900, h: 190});
  context.graphTimeLabel = () => 'time';
  context.drawEventOverlay = () => {};
  vm.runInContext(globalScoreChartSource, context);
  context.drawGlobalHybridScoreChart();
  const scoreStroke = recorder.strokes.find(item => item.style === '#53d7cf');
  assert.ok(scoreStroke);
  assert.deepEqual(
    Array.from(scoreStroke.path, item => item[0]), ['move', 'line', 'move']);
  assert.match(globalScoreChartSource, /graphRange\(\)/);
});

test('history preserves independent radio-link identities under receiver grouping', () => {
  const context = makeGraphContext();
  const start = context.graphRange().start;
  const receivers = [{
    id: 'esp-room', name: 'ESP32 CSI receiver', location: 'Test room B',
    type: 'esp32_csi', enabled: true, sensing_mode: 'rssi',
  }];
  const links = [
    espLink('esp-room', bssidA, 'ctx-a', 'AP A'),
    espLink('esp-room', bssidB, 'ctx-b', 'AP B'),
  ];
  const accessPoints = [
    {name: 'AP A', location: 'Test area', bssids: [bssidA]},
    {name: 'AP B', location: 'Test area', bssids: [bssidB]},
    {name: 'Former AP', location: 'Hall', bssids: [bssidOld]},
  ];
  const rows = [
    rssiHistoryRow('esp-room', null, 'unknown-context', start + 5, -74),
    rssiHistoryRow('esp-room', bssidA, 'ctx-a', start + 10, -60),
    rssiHistoryRow('esp-room', bssidB, 'ctx-b', start + 20, -64),
    rssiHistoryRow('esp-room', bssidOld, 'old-context', start + 30, -71),
  ];
  const series = context.buildGraphSeries(rows, links, accessPoints, receivers);
  const scores = series.filter(item => item.metric === 'motion_score');
  const a = scores.find(item => item.bssid === bssidA);
  const b = scores.find(item => item.bssid === bssidB);
  const old = scores.find(item => item.bssid === bssidOld);
  const unknown = scores.find(item => !item.bssid);
  assert.ok(a && b && old && unknown);
  assert.notEqual(a.key, b.key);
  assert.equal(a.points[0].ts, start + 10);
  assert.equal(b.points[0].ts, start + 20);
  assert.equal(a.receiverId, b.receiverId);
  assert.equal(unknown.attributionLevel, 'receiver');
  assert.equal(unknown.points[0].ts, start + 5);
  assert.equal(unknown.inactiveHistorical, true);
  assert.equal(old.inactiveHistorical, true);
  assert.equal(context.seriesEligibleForPanel(old), false);
  context.graphShowInactivePaths = true;
  assert.equal(context.seriesEligibleForPanel(old), true);

  const models = context.receiverModels(receivers, links, series, {});
  assert.equal(models.length, 1);
  assert.equal(models[0].receiver.id, 'esp-room');
  assert.equal(models[0].series.filter(item => item.metric === 'motion_score').length, 4);
});

test('RSSI graph contains observed routes only while path status keeps no-sample routes', () => {
  const context = makeGraphContext();
  const start = context.graphRange().start;
  const receiver = {
    id: 'linux-room', name: 'Linux Wi-Fi receiver', type: 'linux_wifi',
    enabled: true, sensing_mode: 'rssi',
  };
  const links = [bssidA, bssidB, bssidOld].map(bssid => ({
    id: `${receiver.id}-${bssid}`,
    receiver: receiver.id,
    measurement: 'rssi',
    configured_enabled: true,
    receiver_enabled: true,
  }));
  const route = (bssid, status) => ({
    link_id: `${receiver.id}-${bssid}`,
    receiver_id: receiver.id,
    receiver_name: receiver.name,
    measurement: 'rssi',
    bssid,
    access_point_name: `AP ${bssid}`,
    enabled: true,
    status,
    sample_age: status === 'fresh' ? 0.1 : null,
  });
  const snapshot = {
    sensing_routes: [
      route(bssidA, 'fresh'),
      route(bssidB, 'no_sample'),
      route(bssidOld, 'no_sample'),
    ],
  };
  const row = {
    link_id: `${receiver.id}|${bssidA}|rssi`,
    receiver_id: receiver.id,
    receiver_name: receiver.name,
    signal_type: 'rssi',
    metric: 'rssi',
    value: -60,
    ts: start + 10,
    bssid: bssidA,
    attribution_level: 'transmitter',
  };
  const series = context.buildGraphSeries(
    [row], links, [], [receiver], snapshot);
  const observed = series.filter(item => item.type === 'rssi' &&
    context.seriesEligibleForPanel(item));
  assert.equal(observed.length, 1);
  assert.deepEqual(Array.from(new Set(observed.map(item => item.bssid))),
    [bssidA]);
  assert.equal(observed[0].points.length, 1);
  assert.equal(observed[0].points[0].value, -60);
  assert.equal(observed[0].points.some(point => point.value === 0), false);
  assert.equal(context.seriesEligibleForPanel(observed[0]), true);

  const noneObserved = context.buildGraphSeries(
    [], links, [], [receiver], snapshot);
  assert.deepEqual(Array.from(noneObserved), []);

  vm.runInContext(receiverPathEntriesSource, context);
  const record = {
    id: receiver.id,
    model: {receiver, links, series},
  };
  const entries = context.receiverPathEntries(record, snapshot);
  assert.equal(entries.length, 3);
  assert.equal(entries.filter(item => item.status === 'not-seen').length, 2);
  assert.ok(entries.filter(item => item.status === 'not-seen').every(
    item => item.detail.includes('No sample observed')));
});

test('empty configured ESP32 RSSI routes do not become zero or legend series', () => {
  const context = makeGraphContext();
  const receiver = {
    id: 'esp-empty', name: 'ESP32 receiver', type: 'esp32_csi',
    enabled: true, sensing_mode: 'rssi',
  };
  const links = [
    espLink(receiver.id, bssidA, 'ctx-a', 'AP A'),
    espLink(receiver.id, bssidB, 'ctx-b', 'AP B'),
  ];
  const series = context.buildGraphSeries([], links, [], [receiver]);
  assert.ok(series.length > 0, 'configuration may seed internal graph entries');
  assert.ok(series.every(item => item.points.length === 0));
  assert.ok(series.every(item => !context.seriesEligibleForPanel(item)));
  assert.ok(series.every(item => !item.points.some(point =>
    point.value === 0 || point.rssi_dbm === 0)));
});

test('series eligibility requires a selected-range measurement and keeps real zero scores', () => {
  const context = makeGraphContext();
  const range = context.graphRange();
  const series = {
    type: 'rssi', metric: 'motion_score', pathEnabled: true,
    inactiveHistorical: false,
    points: [{ts: range.start - 1, value: 0.4}],
  };
  assert.equal(context.seriesEligibleForPanel(series), false);
  series.points.push({ts: range.start + 1, value: 0});
  assert.equal(context.seriesEligibleForPanel(series), true);
});

test('disabled RSSI history is hidden until historical paths are enabled', () => {
  const context = makeGraphContext();
  const start = context.graphRange().start;
  const receiver = {
    id: 'linux-disabled', name: 'Disabled RSSI route',
    type: 'linux_wifi', enabled: true, sensing_mode: 'rssi',
  };
  const link = {
    receiver: receiver.id, measurement: 'rssi',
    configured_enabled: false, receiver_enabled: true,
  };
  const row = {
    link_id: `${receiver.id}|${bssidA}|rssi`,
    receiver_id: receiver.id, receiver_name: receiver.name,
    signal_type: 'rssi', metric: 'rssi', value: -67,
    ts: start + 12, bssid: bssidA,
  };
  const series = context.buildGraphSeries([row], [link], [], [receiver], {
    sensing_routes: [{
      receiver_id: receiver.id, measurement: 'rssi', bssid: bssidA,
      enabled: false, status: 'disabled',
    }],
  });
  const physical = series.find(item => item.metric === 'rssi');
  assert.ok(physical);
  assert.equal(physical.points.length, 1);
  assert.equal(physical.pathEnabled, false);
  assert.equal(context.seriesEligibleForPanel(physical), false);
  context.graphShowInactivePaths = true;
  assert.equal(context.seriesEligibleForPanel(physical), true);
});

test('ESP32 RSSI history matches only its current effective source and context', () => {
  const context = makeGraphContext();
  const start = context.graphRange().start;
  const receiver = {
    id: 'esp-context', name: 'ESP32 context receiver',
    type: 'esp32_csi', enabled: true, sensing_mode: 'rssi',
  };
  const currentLink = espLink(receiver.id, bssidA, 'current-context', 'AP A');
  currentLink.connected_bssid = bssidOld;
  currentLink.persisted_filter_mac = bssidOld;
  const rows = [
    rssiHistoryRow(receiver.id, bssidA, 'current-context', start + 10, -61),
    rssiHistoryRow(receiver.id, bssidA, 'old-context', start + 20, -65),
    rssiHistoryRow(receiver.id, bssidOld, 'former-source', start + 30, -72),
    rssiHistoryRow(receiver.id, null, 'unknown-context', start + 40, -77),
  ];
  const series = context.buildGraphSeries(
    rows, [currentLink], [], [receiver]);
  const scoreSeries = series.filter(item => item.metric === 'motion_score');
  const current = scoreSeries.find(item =>
    item.linkId === `${receiver.id}|${bssidA}|rssi|current-context`);
  const oldContext = scoreSeries.find(item =>
    item.linkId === `${receiver.id}|${bssidA}|rssi|old-context`);
  const formerSource = scoreSeries.find(item => item.bssid === bssidOld);
  const unknown = scoreSeries.find(item => !item.bssid);
  assert.ok(current && oldContext && formerSource && unknown);
  assert.equal(current.inactiveHistorical, false);
  assert.equal(current.configured, true);
  assert.equal(oldContext.inactiveHistorical, true);
  assert.equal(formerSource.inactiveHistorical, true);
  assert.equal(unknown.inactiveHistorical, true);
  assert.equal(unknown.attributionLevel, 'receiver');
  assert.equal(unknown.apName, 'Receiver-level · emitter unknown');
  assert.equal(current.points[0].bssid, bssidA);
  assert.equal(formerSource.points[0].bssid, bssidOld);
  assert.equal(unknown.points[0].bssid, null);
  assert.equal(context.seriesEligibleForPanel(current), true);
  assert.equal(context.seriesEligibleForPanel(oldContext), false);
  assert.equal(context.seriesEligibleForPanel(formerSource), false);
  assert.equal(context.seriesEligibleForPanel(unknown), false);
  context.graphShowInactivePaths = true;
  assert.equal(context.seriesEligibleForPanel(oldContext), true);
  assert.equal(context.seriesEligibleForPanel(formerSource), true);
  assert.equal(context.seriesEligibleForPanel(unknown), true);
});

test('raw-only RSSI history joins its one physical link series', () => {
  const context = makeGraphContext();
  const receiver = {
    id: 'esp-room', name: 'ESP32 CSI receiver', type: 'esp32_csi',
    enabled: true, sensing_mode: 'rssi',
  };
  const link = espLink('esp-room', bssidA, 'radio-context', 'AP A');
  const row = {
    ...rssiHistoryRow('esp-room', bssidA, 'radio-context', 42, -61),
    metric: 'raw_rssi_dbm', value: -61,
    rssi_baseline_dbm: null, rssi_deviation_db: null,
  };
  const series = context.buildGraphSeries([row], [link], [], [receiver]);
  const physical = series.filter(item => item.metric === 'raw_rssi_dbm');
  assert.equal(physical.length, 1);
  assert.equal(physical[0].points.length, 1);
  assert.equal(physical[0].points[0].rssi_dbm, -61);
});

test('aggregated ESP32 history renders real physical RSSI and signed deviation', () => {
  const context = makeGraphContext({graphMode: 'absolute'});
  const receiver = {
    id: 'esp-room', name: 'ESP32 CSI receiver', node_id: 7,
    location: 'Test room B', type: 'esp32_csi', enabled: true,
    sensing_mode: 'rssi',
  };
  const link = espLink(receiver.id, bssidA, 'test-esp32-context', 'AP D');
  const ts = context.graphRange().start + 90;
  const history = {
    link_id: `${receiver.id}|${bssidA}|rssi|test-esp32-context`,
    receiver_id: receiver.id, receiver_name: receiver.name,
    receiver_location: receiver.location, node_id: 7,
    signal_type: 'rssi', metric: 'motion_score', value: 0.27,
    bssid: bssidA, attribution_level: 'effective_monitored_source',
    ts, mean_rssi_dbm: -74, min_rssi_dbm: -76, max_rssi_dbm: -72,
    mean_rssi_baseline_dbm: -70.5, mean_rssi_deviation_db: -3.5,
    min_rssi_deviation_db: -5.5, max_rssi_deviation_db: -1.5,
  };
  const series = context.buildGraphSeries(
    [history], [link], [{name: 'AP D', location: 'Test area', bssids: [bssidA]}],
    [receiver]);
  const physical = series.find(item => item.metric === 'raw_rssi_dbm');
  assert.ok(physical, 'an explicit physical RSSI series is created');
  assert.equal(physical.receiverId, receiver.id);
  assert.equal(physical.linkId,
    `${receiver.id}|${bssidA}|rssi|test-esp32-context|raw-rssi`);
  assert.equal(physical.points.length, 1);
  assert.equal(context.graphValue(physical.points[0], 'rssi', physical), -74);
  context.graphMode = 'deviation';
  assert.equal(context.graphValue(physical.points[0], 'rssi', physical), -3.5);

  const noBaseline = {
    ...history, ts: ts + 1, mean_rssi_dbm: -75,
    mean_rssi_baseline_dbm: null, mean_rssi_deviation_db: null,
    min_rssi_deviation_db: null, max_rssi_deviation_db: null,
  };
  const uncalibrated = context.buildGraphSeries(
    [noBaseline], [link], [], [receiver]);
  const rawWithoutBaseline = uncalibrated.find(
    item => item.metric === 'raw_rssi_dbm');
  assert.equal(rawWithoutBaseline.points.length, 1);
  assert.equal(context.graphValue(
    rawWithoutBaseline.points[0], 'rssi', rawWithoutBaseline), null);
  context.graphMode = 'absolute';
  assert.equal(context.graphValue(
    rawWithoutBaseline.points[0], 'rssi', rawWithoutBaseline), -75);

  const liveRssi = {
    link_id: `${receiver.id}|${bssidA}|rssi|test-esp32-context`,
    receiver_id: receiver.id, receiver_name: receiver.name, node_id: 7,
    signal_type: 'rssi', metric: 'motion_score', value: 0.18,
    rssi_dbm: -73, rssi_baseline_dbm: -70, rssi_deviation_db: -3,
    bssid: bssidA, attribution_level: 'effective_monitored_source',
    ts: ts + 2, calibrated: true, fresh: true,
  };
  const liveSeries = context.buildGraphSeries(
    [], [link], [], [receiver], {sensing_measurements: [liveRssi]});
  const livePhysical = liveSeries.find(item => item.metric === 'raw_rssi_dbm');
  assert.equal(livePhysical.points.length, 1);
  assert.equal(context.graphValue(
    livePhysical.points[0], 'rssi', livePhysical), -73);
  context.graphMode = 'deviation';
  assert.equal(context.graphValue(
    livePhysical.points[0], 'rssi', livePhysical), -3);

  const chartContext = {
    clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
    fillText() {}, save() {}, restore() {}, setLineDash() {}, arc() {}, fill() {},
  };
  context.graphMode = 'absolute';
  context.graphSeries = series;
  context.graphEvents = [];
  context.sizeCanvas = () => ({w: 400, h: 200});
  context.receiverChartHits = new WeakMap();
  context.drawEventOverlay = () => {};
  context.stableColor = () => '#fff';
  context.document = {};
  vm.runInContext(eventChartSource, context);
  const canvas = {
    dataset: {receiverId: receiver.id, technology: 'rssi', kind: 'physical'},
    closest: selector => selector === '.receiver-motion-details'
      ? null : {hidden: false},
    getContext: () => chartContext,
  };
  const absoluteHits = context.drawReceiverSignalChart(canvas);
  assert.deepEqual(Array.from(absoluteHits, hit => hit.value), [-74]);
  context.graphMode = 'deviation';
  const deviationHits = context.drawReceiverSignalChart(canvas);
  assert.deepEqual(Array.from(deviationHits, hit => hit.value), [-3.5]);
});

test('combined receiver mode exposes independent RSSI and CSI graph series', () => {
  const context = makeGraphContext();
  const receiver = {
    id: 'esp-combined', name: 'Combined receiver', type: 'esp32_csi',
    enabled: true, sensing_mode: 'combined',
  };
  const link = {
    ...espLink(receiver.id, bssidA, 'combined-context', 'AP A'),
    active_measurements: ['combined'],
    receiver_sensing_mode: 'combined',
  };
  const rows = [
    {...rssiHistoryRow(receiver.id, bssidA, 'combined-context', 10, -61),
      link_id: `${receiver.id}|${bssidA}|rssi|combined-context`},
    {
      link_id: `${receiver.id}|${bssidA}|csi|combined-context`,
      receiver_id: receiver.id, signal_type: 'csi',
      attribution_level: 'effective_monitored_source', bssid: bssidA,
      metric: 'motion_score', value: 0.4, ts: 11,
    },
  ];
  const series = context.buildGraphSeries(rows, [link], [], [receiver]);
  const model = context.receiverModels([receiver], [link], series, {})[0];
  assert.deepEqual(Array.from(model.types), ['csi', 'rssi']);
  assert.equal(series.filter(item => item.metric === 'motion_score').length, 2);
  assert.equal(series.filter(item => item.metric === 'raw_rssi_dbm').length, 1);
});

test('Hybrid keeps ESP32 physical RSSI beside CSI and Linux Wi-Fi series', () => {
  const context = makeGraphContext({graphMode: 'absolute'});
  const esp = {
    id: 'esp-room', name: 'ESP32 CSI receiver', node_id: 7,
    location: 'Test room B', type: 'esp32_csi', enabled: true,
    sensing_mode: 'combined',
  };
  const linux = {
    id: 'linux-test', name: 'Linux Wi-Fi receiver', location: 'Test area',
    type: 'linux_wifi', enabled: true, sensing_mode: 'rssi',
  };
  const espSource = espLink(esp.id, bssidA, 'hybrid-context', 'AP D');
  espSource.active_measurements = ['combined'];
  espSource.receiver_sensing_mode = 'combined';
  const linuxLink = {
    receiver: linux.id, measurement: 'rssi', configured_enabled: true,
    receiver_enabled: true,
  };
  const start = context.graphRange().start;
  const rows = [
    {
      ...rssiHistoryRow(esp.id, bssidA, 'hybrid-context', start + 30, -74),
      link_id: `${esp.id}|${bssidA}|rssi|hybrid-context`,
      mean_rssi_dbm: -74, mean_rssi_baseline_dbm: -70,
      mean_rssi_deviation_db: -4,
    },
    {
      link_id: `${esp.id}|${bssidA}|csi|hybrid-context`,
      receiver_id: esp.id, receiver_name: esp.name,
      signal_type: 'csi', metric: 'motion_score', value: 0.42,
      ts: start + 31, bssid: bssidA,
      attribution_level: 'effective_monitored_source',
    },
    {
      link_id: `${linux.id}|${bssidB}|rssi`,
      receiver_id: linux.id, receiver_name: linux.name,
      receiver_location: linux.location, signal_type: 'rssi',
      metric: 'rssi', value: -61, baseline: -59, deviation: -2,
      ts: start + 32, bssid: bssidB,
      attribution_level: 'transmitter',
    },
  ];
  const series = context.buildGraphSeries(rows, [espSource, linuxLink], [
    {name: 'AP D', location: 'Test area', bssids: [bssidA]},
    {name: 'AP B', location: 'Test area', bssids: [bssidB]},
  ], [esp, linux]);
  const espRssi = series.find(item =>
    item.receiverId === esp.id && item.metric === 'raw_rssi_dbm');
  const espCsi = series.find(item =>
    item.receiverId === esp.id && item.type === 'csi' &&
    item.metric === 'motion_score');
  const linuxRssi = series.find(item =>
    item.receiverId === linux.id && item.type === 'rssi' &&
    item.metric === 'rssi' && item.bssid === bssidB);
  assert.equal(espRssi.points.length, 1);
  assert.equal(context.graphValue(espRssi.points[0], 'rssi', espRssi), -74);
  assert.equal(espCsi.points.length, 1);
  assert.equal(context.graphValue(espCsi.points[0], 'csi', espCsi), 0.42);
  assert.equal(linuxRssi.points.length, 1);
  assert.equal(context.graphValue(linuxRssi.points[0], 'rssi', linuxRssi), -61);

  context.graphSeries = series;
  context.graphVisibility[espRssi.key] = false;
  const refreshed = context.buildGraphSeries(rows, [espSource, linuxLink], [
    {name: 'AP D', location: 'Test area', bssids: [bssidA]},
    {name: 'AP B', location: 'Test area', bssids: [bssidB]},
  ], [esp, linux]);
  context.graphSeries = refreshed;
  assert.equal(refreshed.find(item => item.metric === 'raw_rssi_dbm').key,
    espRssi.key);
  assert.equal(context.graphSeriesForReceiver(
    esp.id, 'rssi', 'physical').length, 1);
  assert.equal(context.visibleGraphSeries(esp.id, 'rssi').length, 0);
  assert.equal(context.receiverModels([esp, linux], [espSource, linuxLink],
    refreshed, {}).length, 2);
});

test('receiver-level CSI history renders with either CSI or Hybrid filter', () => {
  const context = makeGraphContext({graphSignalFilter: 'csi'});
  const receiver = {
    id: 'esp-room', name: 'ESP32 CSI receiver', node_id: 7,
    type: 'esp32_csi', enabled: true, sensing_mode: 'csi',
  };
  const link = espLink(receiver.id, bssidA, 'test-esp32-csi-context', 'AP A');
  link.active_measurements = ['csi'];
  link.receiver_sensing_mode = 'csi';
  const ts = context.graphRange().start + 45;
  const history = {
    link_id: `${receiver.id}|${bssidA}|csi|test-esp32-csi-context`,
    receiver_id: receiver.id, receiver_name: receiver.name, node_id: 7,
    signal_type: 'csi', metric: 'motion_score', value: 0.031,
    signal_quality: 0.4, bssid: bssidA,
    attribution_level: 'effective_monitored_source', ts,
  };
  const series = context.buildGraphSeries(
    [history], [link], [], [receiver], {});
  const csi = series.find(item =>
    item.receiverId === receiver.id && item.type === 'csi');
  assert.ok(csi);
  assert.equal(csi.points.length, 1);
  assert.equal(csi.points[0].value, 0.031);

  context.graphSeries = series;
  context.graphEvents = [];
  context.sizeCanvas = () => ({w: 400, h: 200});
  context.receiverChartHits = new WeakMap();
  context.stableColor = () => '#fff';
  context.document = {};
  vm.runInContext(technologyFilterSource, context);
  vm.runInContext(eventChartSource, context);
  const canvas = {
    dataset: {
      receiverId: receiver.id, technology: 'csi', kind: 'score',
    },
    closest: selector => selector === '.receiver-motion-details'
      ? null : {hidden: false},
    getContext: () => makeChartContextRecorder(),
  };
  for (const filter of ['csi', 'hybrid']) {
    context.graphSignalFilter = filter;
    assert.equal(context.graphTechnologyVisible('csi'), true);
    assert.equal(context.visibleGraphSeries(
      receiver.id, 'csi', 'score').length, 1);
    const hits = context.drawReceiverSignalChart(canvas);
    assert.equal(hits.length, 1);
    assert.equal(hits[0].value, 0.031);
  }
});

test('an older in-flight history page cannot replace a newer graph response', async () => {
  const pending = [];
  const status = {textContent: ''};
  const context = {
    URLSearchParams,
    graphRequestId: 0,
    graphOldestTs: null,
    graphNewestTs: null,
    graphLastFetch: 0,
    graphEvents: [],
    graphSeries: [],
    graphLinks: [],
    graphReceivers: [],
    graphAccessPoints: [],
    lastSnap: {
      sensing_links: [], receivers: [], access_points: [],
      topology_config_editable: true,
    },
    graphRange: () => ({start: 0, end: 100}),
    $: () => status,
    fetch: url => new Promise(resolve => pending.push({url, resolve})),
    buildGraphSeries: signals => signals,
    updateGraphControls() {},
    renderReceiverPanels() {},
    drawReceiverSignalCharts() {},
  };
  vm.createContext(context);
  vm.runInContext(graphRefreshSource, context);

  const stale = context.refreshGraph();
  const current = context.refreshGraph();
  assert.equal(pending.length, 2);
  const response = marker => ({
    ok: true,
    json: async () => ({
      signals: [{ts: marker}],
      events: [{kind: `request-${marker}`}],
      sensing_links: [],
      access_points: [],
      receivers: [],
      oldest_ts: 0,
      newest_ts: marker,
      next_offset: null,
    }),
  });
  pending[1].resolve(response(2));
  await current;
  pending[0].resolve(response(1));
  await stale;

  assert.deepEqual(Array.from(context.graphSeries, row => row.ts), [2]);
  assert.equal(context.graphEvents[0].kind, 'request-2');
  assert.equal(context.graphNewestTs, 2);
});

test('each receiver chart draws only its own independent radio-link series', () => {
  const context = makeGraphContext();
  const draws = [];
  const ctx = {
    clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
    fillText() {}, save() {}, restore() {}, setLineDash() {}, arc() {}, fill() {},
  };
  context.graphSeries = [
    {key: 'r1-a', receiverId: 'r1', bssid: bssidA, type: 'rssi',
      metric: 'raw_rssi_dbm', pathEnabled: true, points: [
        {ts: context.graphRange().start + 60, mean_rssi_dbm: -60},
      ]},
    {key: 'r1-b', receiverId: 'r1', bssid: bssidB, type: 'rssi',
      metric: 'raw_rssi_dbm', pathEnabled: true, points: [
        {ts: context.graphRange().start + 120, mean_rssi_dbm: -65},
      ]},
    {key: 'r2-c', receiverId: 'r2', bssid: bssidOld, type: 'rssi',
      metric: 'raw_rssi_dbm', pathEnabled: true, points: [
        {ts: context.graphRange().start + 180, mean_rssi_dbm: -70},
      ]},
  ];
  context.graphEvents = [];
  context.sizeCanvas = () => ({w: 400, h: 200});
  context.receiverChartHits = new WeakMap();
  context.drawEventOverlay = () => {};
  context.stableColor = () => '#fff';
  context.document = {};
  vm.runInContext(eventChartSource, context);
  const draw = receiverId => {
    const canvas = {
      dataset: {receiverId, technology: 'rssi', kind: 'physical'},
      closest: selector => selector === '.receiver-motion-details'
        ? null : {hidden: false},
      getContext: () => ctx,
    };
    const hits = context.drawReceiverSignalChart(canvas);
    draws.push({receiverId, bssids: Array.from(hits, hit => hit.series.bssid)});
  };
  draw('r1');
  draw('r2');
  assert.deepEqual(draws[0].bssids.sort(), [bssidA, bssidB].sort());
  assert.deepEqual(draws[1].bssids, [bssidOld]);
});

test('graph event overlays exclude routine events, deduplicate, and respect receiver scope', () => {
  const context = makeGraphContext({graphShowEvents: true});
  context.graphEvents = [
    {id: 10, kind: 'transition', ts: 5, detail: 'EMPTY->MOTION'},
    {id: 10, kind: 'transition', ts: 5, detail: 'EMPTY->MOTION'},
    {
      kind: 'calibration_started', ts: 6,
      detail: JSON.stringify({
        receiver_identity: {receiver_id: 'receiver-a'},
      }),
    },
    {
      kind: 'calibration_completed', ts: 7, receiver_id: 'receiver-b',
      detail: 'CSI baseline ready',
    },
    {kind: 'alarm_trigger', ts: 8, receiver_id: 'receiver-a'},
    {kind: 'calibration_persisted', ts: 4, receiver_id: 'receiver-a'},
    {kind: 'calibration_restore_accepted', ts: 4.5,
      receiver_id: 'receiver-a'},
    {kind: 'sensing_mode_changed', ts: 5.5},
    {kind: 'metadata_refreshed', ts: 6.5},
  ];
  vm.runInContext(eventChartSource, context);
  const recorder = makeChartContextRecorder();
  const range = {start: 0, end: 10};
  const plot = {
    top: 2,
    bottom: 100,
    right: 100,
    xOf: timestamp => timestamp * 10,
  };

  context.drawEventOverlay(recorder, range, plot, 'receiver-a');
  assert.deepEqual(
    recorder.strokes.map(stroke => [stroke.style, stroke.path[0][1]]),
    [
      ['#ffc24a', 50],
      ['#6aa8ff', 60],
      ['#ff6b85', 80],
    ]);
  assert.equal(context.graphEventsForReceiver('receiver-a').length, 3);
  assert.equal(context.graphEventsForReceiver('receiver-b').length, 2);
  assert.equal(context.eventColor('calibration_persisted'), null);

  context.graphShowEvents = false;
  recorder.clearRect();
  context.drawEventOverlay(recorder, range, plot, 'receiver-a');
  assert.equal(recorder.strokes.length, 0);
});

test('mode changes never become graph event markers, even when repeated', () => {
  const context = makeGraphContext({graphShowEvents: true});
  context.graphEvents = Array.from({length: 8}, (_, index) => ({
    id: index + 1,
    kind: 'sensing_mode_changed',
    ts: index + 1,
    detail: 'global mode changed',
  }));
  vm.runInContext(eventChartSource, context);
  const recorder = makeChartContextRecorder();
  context.drawEventOverlay(
    recorder, {start: 0, end: 10},
    {top: 0, bottom: 100, right: 100, xOf: value => value}, 'receiver-a');
  assert.equal(recorder.strokes.length, 0);
});

test('signal and score charts connect valid points but preserve missing and segment gaps', () => {
  const context = makeGraphContext({graphSignalFilter: 'rssi'});
  const start = context.graphRange().start;
  const first = {
    key: 'rssi-a-score', receiverId: 'r1', bssid: bssidA,
    type: 'rssi', metric: 'motion_score', pathEnabled: true,
    points: [
      {ts: start + 20, value: 0.2, segment_id: 1},
      {ts: start + 30, value: 0.3, segment_id: 1},
      {ts: start + 40, value: null, segment_id: 1},
      {ts: start + 50, value: 0.4, segment_id: 1},
      {ts: start + 60, value: 0.5, segment_id: 2},
      {ts: start + 70, value: 0.6, segment_id: 2},
    ],
  };
  const second = {
    key: 'rssi-b-score', receiverId: 'r1', bssid: bssidB,
    type: 'rssi', metric: 'motion_score', pathEnabled: true,
    points: [
      {ts: start + 25, value: 0.7, segment_id: 1},
      {ts: start + 35, value: 0.8, segment_id: 1},
    ],
  };
  const drawing = makeChartContextRecorder();
  context.graphSeries = [first, second];
  context.graphEvents = [];
  context.sizeCanvas = () => ({w: 400, h: 200});
  context.receiverChartHits = new WeakMap();
  context.stableColor = value => value;
  context.document = {};
  vm.runInContext(eventChartSource, context);
  const canvas = {
    dataset: {receiverId: 'r1', technology: 'rssi', kind: 'score'},
    closest: selector => selector === '.receiver-motion-details'
      ? null : {hidden: false},
    getContext: () => drawing,
  };
  const hits = context.drawReceiverSignalChart(canvas);
  assert.equal(hits.length, 7);
  assert.deepEqual(
    [...new Set(Array.from(hits, hit => hit.series.bssid))].sort(),
    [bssidA, bssidB].sort());
  const firstLine = drawing.strokes.find(item => item.style === bssidA);
  assert.deepEqual(firstLine.path.map(point => point[0]),
    ['move', 'line', 'move', 'move', 'line']);
  const secondLine = drawing.strokes.find(item => item.style === bssidB);
  assert.deepEqual(secondLine.path.map(point => point[0]), ['move', 'line']);
});

test('live measurements join recent history but start a new segment after a gap', () => {
  const context = makeGraphContext();
  const series = {
    points: [{ts: 100, value: 0.2, segment_id: 7}],
  };
  assert.equal(context.liveGraphSegmentId(series, 102), 7);
  series.points.push({ts: 102, value: 0.3, segment_id: 7});
  const afterGap = context.liveGraphSegmentId(series, 106);
  assert.equal(afterGap, 'live-gap-106');
  series.points.push({ts: 106, value: 0.4, segment_id: afterGap});
  assert.equal(context.liveGraphSegmentId(series, 107), afterGap);
});

test('empty deviation state is readable and does not mask a real zero value', () => {
  const context = makeGraphContext({
    graphMode: 'deviation', graphSignalFilter: 'rssi',
  });
  const series = {
    key: 'rssi-empty', receiverId: 'r1', bssid: bssidA,
    type: 'rssi', metric: 'raw_rssi_dbm', pathEnabled: true, points: [],
  };
  context.graphSeries = [series];
  context.graphEvents = [];
  context.sizeCanvas = () => ({w: 400, h: 200});
  context.receiverChartHits = new WeakMap();
  context.stableColor = () => '#fff';
  context.document = {};
  vm.runInContext(eventChartSource, context);
  const drawing = makeChartContextRecorder();
  const canvas = {
    dataset: {receiverId: 'r1', technology: 'rssi', kind: 'physical'},
    closest: selector => selector === '.receiver-motion-details'
      ? null : {hidden: false},
    getContext: () => drawing,
  };

  assert.deepEqual(Array.from(context.drawReceiverSignalChart(canvas)), []);
  assert.deepEqual(drawing.labels.map(item => item.text).filter(text =>
    text === 'No measurements' || text === 'in this time range'),
  ['No measurements', 'in this time range']);
  assert.equal(drawing.strokes.some(item =>
    item.style === 'rgba(255,194,74,.8)'), false);

  series.points = [{
    ts: context.graphRange().start + 120,
    rssi_dbm: -70, rssi_deviation_db: 0,
  }];
  const zeroHits = context.drawReceiverSignalChart(canvas);
  assert.equal(zeroHits.length, 1);
  assert.equal(zeroHits[0].value, 0);
  assert.equal(drawing.labels.some(item => item.text === 'No measurements'),
    false);
  assert.equal(drawing.strokes.some(item =>
    item.style === 'rgba(255,194,74,.8)'), true);
});

test('ADR-018 effective source and unknown receiver attribution are not inferred', () => {
  const context = makeGraphContext();
  const receivers = [
    {id: 'esp-known', name: 'Known source', type: 'esp32_csi', enabled: true},
    {id: 'esp-unknown', name: 'Unknown source', type: 'esp32_csi', enabled: true},
  ];
  const knownLink = espLink('esp-known', bssidA, 'known-context', 'AP A');
  const unknownLink = {
    ...espLink('esp-unknown', null, 'unknown-context', 'Old AP'),
    metadata_status: 'stale', metadata_freshness: 'stale',
    monitored_source: {mac: bssidA, ap_name: 'Old AP', resolution: 'stale'},
  };
  const rows = [
    rssiHistoryRow('esp-known', bssidA, 'known-context', 10, -62),
    rssiHistoryRow('esp-unknown', null, 'unknown-context', 20, -68),
  ];
  const series = context.buildGraphSeries(rows, [knownLink, unknownLink], [
    {name: 'AP A', location: 'Test area', bssids: [bssidA]},
  ], receivers);
  const known = series.find(item =>
    item.receiverId === 'esp-known' && item.metric === 'motion_score');
  const unknown = series.find(item =>
    item.receiverId === 'esp-unknown' && item.metric === 'motion_score');
  assert.equal(known.attributionLevel, 'effective_monitored_source');
  assert.match(known.sourceMethod, /not per-frame/);
  assert.equal(context.currentGraphSourceBssid(knownLink), bssidA);
  assert.equal(unknown.attributionLevel, 'receiver');
  assert.equal(unknown.bssid, '');
  assert.match(unknown.apName, /emitter unknown/);
  assert.match(unknown.sourceMethod, /no per-frame source MAC/);
  assert.doesNotMatch(unknown.apName, /Old AP|02:00:00:00:01:04/);
  assert.equal(context.currentGraphSourceBssid(unknownLink), '');
  assert.equal(context.currentGraphSourceBssid({
    ...knownLink, source_transition_pending: true,
  }), '');
});

test('receiver model keeps administration separate from measurement freshness', () => {
  const context = makeGraphContext();
  const receivers = [
    {id: 'ready', name: 'Ready', type: 'linux_wifi', enabled: true},
    {id: 'off', name: 'Disabled', type: 'esp32_csi', enabled: false},
    {
      id: 'lost', name: 'Receiver', type: 'linux_wifi', enabled: true,
      measurements: {
        rssi: {
          supported: true, configured_enabled: true, freshness: 'stale',
          calibration_status: 'ready',
        },
      },
    },
  ];
  const links = receivers.map(receiver => ({
    receiver: receiver.id, measurement: receiver.type === 'linux_wifi' ? 'rssi' : 'csi',
    active_measurements: ['rssi'], configured_enabled: true,
    receiver_enabled: receiver.enabled,
  }));
  const snapshot = {
    sensing_measurements: [{
      receiver_id: 'lost', signal_type: 'rssi', connected: false,
      fresh: false, freshness: 'stale',
    }],
  };
  const models = context.receiverModels(receivers, links, [], snapshot);
  assert.equal(models.length, 3);
  assert.equal(models.find(item => item.receiver.id === 'off').disabled, true);
  assert.equal(context.receiverRuntimeStatus(
    models.find(item => item.receiver.id === 'off').receiver, snapshot).label,
  'Disabled');
  assert.equal(context.receiverRuntimeStatus(
    models.find(item => item.receiver.id === 'lost').receiver, snapshot).label,
  'Enabled · RSSI stale');
  const staleMetadataReceiver = {
    id: 'esp-fresh-udp', name: 'ESP fresh UDP', type: 'esp32_csi',
    enabled: true,
    metadata: {metadata_freshness: 'stale'},
    measurements: {
      rssi: {
        supported: true, configured_enabled: true, freshness: 'fresh',
      },
      csi: {
        supported: true, configured_enabled: false, freshness: 'unavailable',
      },
    },
  };
  const independentStatus=context.receiverRuntimeStatus(
    staleMetadataReceiver, snapshot);
  assert.match(independentStatus.label, /Enabled · RSSI fresh/);
  assert.match(independentStatus.label, /CSI disabled/);
  assert.match(independentStatus.label, /Metadata stale/);
  const enabledWithoutMeasurements=context.receiverRuntimeStatus({
    id:'idle',name:'Idle receiver',type:'linux_wifi',enabled:true,
    measurements:{
      rssi:{supported:true,configured_enabled:false,freshness:'unavailable'},
      csi:{supported:false,configured_enabled:false,freshness:'unavailable'},
    },
  },snapshot);
  assert.equal(enabledWithoutMeasurements.label,'Enabled · RSSI disabled');
  const mixedEspStatus=context.receiverRuntimeStatus({
    id:'mixed-esp',name:'Mixed ESP',type:'esp32_csi',enabled:true,
    metadata:{metadata_freshness:'stale'},
    measurements:{
      rssi:{
        supported:true,configured_enabled:true,freshness:'fresh',
        calibration_status:'ready',
      },
      csi:{
        supported:true,configured_enabled:true,freshness:'stale',
        calibration_status:'ready',
      },
    },
  },snapshot);
  assert.match(mixedEspStatus.label,/RSSI fresh/);
  assert.match(mixedEspStatus.label,/CSI stale/);
  assert.match(mixedEspStatus.label,/Metadata stale/);
  const freshMetadataStatus=context.receiverRuntimeStatus({
    id:'metadata-first',name:'Metadata First',type:'esp32_csi',enabled:true,
    metadata:{metadata_freshness:'fresh'},
    measurements:{
      rssi:{
        supported:true,configured_enabled:false,freshness:'unavailable',
      },
      csi:{
        supported:true,configured_enabled:true,freshness:'stale',
        calibration_status:'ready',
      },
    },
  },snapshot);
  assert.match(freshMetadataStatus.label,/CSI stale/);
  assert.match(freshMetadataStatus.label,/Metadata fresh/);
  const csiOnlyStatus=context.receiverRuntimeStatus({
    id:'csi-only',name:'CSI only',type:'esp32_csi',enabled:true,
    metadata:{metadata_freshness:'fresh'},
    measurements:{
      rssi:{
        supported:true,configured_enabled:false,freshness:'unavailable',
      },
      csi:{
        supported:true,configured_enabled:true,freshness:'fresh',
        calibration_status:'ready',
      },
    },
  },snapshot);
  assert.match(csiOnlyStatus.label,/RSSI disabled/);
  assert.match(csiOnlyStatus.label,/CSI fresh/);
  const calibratingStatus=context.receiverRuntimeStatus({
    id:'calibrating-esp',name:'Calibrating ESP',type:'esp32_csi',enabled:true,
    metadata:{metadata_freshness:'fresh'},
    measurements:{
      csi:{
        supported:true,configured_enabled:true,freshness:'fresh',
        calibration_status:'calibrating',
      },
    },
  },snapshot);
  assert.match(calibratingStatus.label,/CSI fresh · calibrating/);
  const disabledWithHistory=context.receiverRuntimeStatus({
    id:'disabled-history',name:'Disabled History',type:'linux_wifi',
    enabled:false,
    measurements:{
      rssi:{
        supported:true,configured_enabled:true,freshness:'stale',
      },
    },
  },{sensing_measurements:[{
    receiver_id:'disabled-history',signal_type:'rssi',
    connected:true,fresh:false,freshness:'stale',
  }]});
  assert.equal(disabledWithHistory.label,'Disabled');
});

test('unobserved measurement paths are not mislabeled as unreachable', () => {
  const context = makeGraphContext();
  vm.runInContext(receiverPathEntriesSource, context);
  const receiver = {
    id: 'esp-room', name: 'ESP32 CSI receiver', type: 'esp32_csi',
    enabled: true, node_id: 7,
  };
  const link = espLink(receiver.id, bssidA, 'radio-context', 'AP A');
  const record = {
    id: receiver.id,
    model: {receiver, links: [link], series: []},
  };
  const snapshot = {
    sensing_routes: [{
      link_id: 'esp-room-rssi',
      receiver_id: receiver.id,
      receiver_name: receiver.name,
      measurement: 'rssi',
      bssid: bssidA,
      access_point_name: 'AP A',
      enabled: true,
      status: 'no_sample',
      sample_age: null,
      calibrated: false,
      calibration_status: 'not_observed',
      eligible_for_detection: true,
      contributing: false,
      source_scope: 'effective_monitored_source',
      attribution_level: 'effective_monitored_source',
      effective_source_bssid: bssidA,
      metadata_freshness: 'fresh',
    }],
  };
  const entries = context.receiverPathEntries(record, snapshot);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].status, 'not-seen');
  assert.match(entries[0].detail, /ESP32 CSI receiver · RSSI · No sample observed/);
  assert.match(entries[0].detail, /not per-frame identity/);
  assert.doesNotMatch(entries[0].detail, /reachable/i);
});

test('active-update input readiness does not claim final score inclusion', () => {
  assert.match(
    receiverPathEntriesSource,
    /fresh calibrated input · active update; final score inclusion unreported/);
  assert.match(
    html,
    /Fresh calibrated input · active update; final score inclusion unreported/);
  assert.doesNotMatch(receiverPathEntriesSource, /feeding detection/i);
});

test('BSSID aggregate reports partial per-receiver coverage from canonical routes', () => {
  const context = makeGraphContext({
    validFrequencyMhz(value) {
      const frequency = Number(value);
      return Number.isFinite(frequency) && frequency > 0
        ? Math.round(frequency) : null;
    },
    channelFrequencyMhz() { return null; },
  });
  vm.runInContext(bssidInventorySource, context);
  const inventory = context.configuredBssidInventory({
    access_points: [{
      id: 'ap-a', name: 'AP A', location: 'Test area', bssids: [bssidA],
    }],
    sensing_links: [
      {id: 'r1-rssi', receiver: 'r1', measurement: 'rssi', enabled: true},
      {id: 'r2-rssi', receiver: 'r2', measurement: 'rssi', enabled: true},
    ],
    sensing_measurements: [{
      receiver_id: 'r1', signal_type: 'rssi', bssid: bssidA,
      fresh: true, freshness: 'fresh', calibrated: true, ts: 10,
      value: -61, unit: 'dBm',
    }],
    sensing_routes: [
      {
        link_id: 'r1-rssi', receiver_id: 'r1', receiver_name: 'Receiver One',
        measurement: 'rssi', bssid: bssidA, enabled: true, status: 'fresh',
        sample_age: 0.2, calibrated: true, contributing: true,
        eligible_for_detection: true,
      },
      {
        link_id: 'r2-rssi', receiver_id: 'r2', receiver_name: 'Receiver Two',
        measurement: 'rssi', bssid: bssidA, enabled: true,
        status: 'no_sample', sample_age: null, calibrated: false,
        contributing: false, eligible_for_detection: true,
      },
    ],
  });
  assert.equal(inventory.length, 1);
  assert.equal(inventory[0].status, 'partial');
  assert.equal(inventory[0].freshRouteCount, 1);
  assert.equal(inventory[0].enabledRouteCount, 2);
  assert.equal(
    context.bssidAggregateLabel(inventory[0]),
    'Observed by 1 of 2 enabled receiver routes');
  assert.deepEqual(
    Array.from(inventory[0].routes, route => route.policy.receiver_name),
    ['Receiver One', 'Receiver Two']);
  assert.deepEqual(
    Array.from(inventory[0].routes, route => route.canonicalStatus),
    ['fresh', 'no_sample']);
});

test('receiver graphs share one time range and graph controls do not change sensing configuration', () => {
  const context = makeGraphContext();
  const firstRange = context.graphRange();
  const secondRange = context.graphRange();
  assert.equal(firstRange.start, secondRange.start);
  assert.equal(firstRange.end, secondRange.end);
  assert.match(chartSource, /const range=graphRange\(\)/);
  assert.match(html, /id="signal-receiver-panels"/);
  assert.match(html, /data-graph-filter="rssi"/);
  assert.match(html, /data-graph-filter="csi"/);
  assert.match(html, /data-graph-filter="hybrid"/);
  assert.match(html, /id="graph-show-disabled-receivers"/);
  assert.match(html, /id="graph-show-inactive-paths"/);
  assert.match(graphControlSource, /ravenscopeGraphMode/);
  assert.match(graphControlSource, /ravenscopeGraphFilter/);
  assert.match(graphControlSource, /updateGraphControls\(\);/);
  assert.match(graphRefreshSource, /graphOldestTs=payload\.oldest_ts/);
  assert.match(graphRefreshSource, /updateGraphControls\(\);/);
  assert.match(graphRefreshSource, /graphSeries=buildGraphSeries\(/);
  context.graphViewEnd -= 15 * 60;
  const historicalRange = context.graphRange();
  assert.ok(historicalRange.end < firstRange.end);
  assert.equal(historicalRange.end - historicalRange.start, 60 * 60);
  assert.doesNotMatch(graphControlSource,
    /postControlledJson|saveSensingLink|changeReceiverMode|applySensingMode/);
});

test('technology filters keep RSSI physical and score graphs consistent', () => {
  const context = makeGraphContext({
    graphShowInactivePaths: false,
    graphSignalFilter: 'rssi',
  });
  vm.runInContext(technologyFilterSource, context);
  const ts = context.graphRange().start + 1;
  const rssiScore = {
    type: 'rssi', metric: 'motion_score', pathEnabled: true,
    inactiveHistorical: false, points: [{ts, value: 0}],
  };
  const csiScore = {
    type: 'csi', metric: 'motion_score', pathEnabled: true,
    inactiveHistorical: false, points: [{ts, value: 0.2}],
  };
  assert.equal(context.graphTechnologyVisible('rssi'), true);
  assert.equal(context.graphTechnologyVisible('csi'), false);
  assert.deepEqual(
    Array.from(context.graphScoreSeriesForFilter([rssiScore, csiScore])),
    [rssiScore]);

  context.graphSignalFilter = 'csi';
  assert.equal(context.graphTechnologyVisible('rssi'), false);
  assert.equal(context.graphTechnologyVisible('csi'), true);
  assert.deepEqual(
    Array.from(context.graphScoreSeriesForFilter([rssiScore, csiScore])), []);

  context.graphSignalFilter = 'hybrid';
  assert.equal(context.graphTechnologyVisible('rssi'), true);
  assert.equal(context.graphTechnologyVisible('csi'), true);
  assert.deepEqual(
    Array.from(context.graphScoreSeriesForFilter([rssiScore, csiScore])),
    [rssiScore]);
  assert.match(receiverPanelSource,
    /canvas\.dataset\.kind=type==='csi'\?'score':'physical'/);
  assert.match(receiverPanelSource,
    /motionDetails\.open=receiverScoreOpen\[id\]!==false/);
});

test('CSI hides RSSI mode controls and Hybrid scopes them to RSSI', () => {
  const context = makeGraphContext({
    graphSignalFilter: 'csi',
    graphShowDisabledReceivers: false,
    graphShowInactivePaths: false,
  });
  const makeElement = () => ({
    value: '', hidden: false, disabled: false, checked: false,
    textContent: '', attributes: {},
    classList: {toggle(name, value) { this[name] = value; }},
    setAttribute(name, value) { this.attributes[name] = value; },
  });
  const ids = [
    '#graph-date', '#graph-prev-day', '#graph-next-day', '#graph-live',
    '#graph-follow-status', '#graph-show-disabled-receivers',
    '#graph-show-inactive-paths', '#graph-mode-controls',
    '#graph-mode-scope', '#graph-range-label',
  ];
  const elements = Object.fromEntries(ids.map(id => [id, makeElement()]));
  const modeButtons = ['absolute', 'deviation'].map(graphMode => ({
    dataset: {graphMode}, attributes: {},
    classList: {toggle(name, value) { this[name] = value; }},
    setAttribute(name, value) { this.attributes[name] = value; },
  }));
  const filterButtons = ['rssi', 'csi', 'hybrid'].map(graphFilter => ({
    dataset: {graphFilter}, attributes: {},
    classList: {toggle(name, value) { this[name] = value; }},
    setAttribute(name, value) { this.attributes[name] = value; },
  }));
  context.$ = selector => elements[selector];
  context.document = {
    activeElement: null,
    querySelectorAll(selector) {
      return selector === '[data-graph-mode]' ? modeButtons : filterButtons;
    },
  };
  vm.runInContext(graphRangeSource, context);
  context.updateGraphControls();
  assert.equal(elements['#graph-mode-controls'].hidden, true);
  assert.equal(elements['#graph-mode-scope'].hidden, true);
  context.graphSignalFilter = 'hybrid';
  context.updateGraphControls();
  assert.equal(elements['#graph-mode-controls'].hidden, false);
  assert.equal(elements['#graph-mode-controls'].attributes['aria-label'],
    'RSSI display mode; applies to RSSI only in Hybrid mode');
  assert.equal(elements['#graph-mode-scope'].hidden, false);
  context.graphSignalFilter = 'rssi';
  context.updateGraphControls();
  assert.equal(elements['#graph-mode-controls'].hidden, false);
  assert.equal(elements['#graph-mode-scope'].hidden, true);
});

test('receiver names and visible emitter legends retain per-series selection', () => {
  const context = makeGraphContext();
  vm.runInContext(seriesLabelSource, context);
  assert.equal(context.receiverSeriesLabel({
    apName: 'AP D', apLocation: 'Test area',
    bssid: bssidA, channel: 6,
  }, 2), `AP D · Test area · ${bssidA} · ch 6`);
  assert.match(receiverPanelSource, /panel\.append\(title,wrap,legend\)/);
  assert.doesNotMatch(receiverPanelSource, /Series and technical details/);
  assert.match(receiverPanelSource,
    /receiverNameElement:name/);
  assert.match(receiverRenderSource,
    /record\.receiverNameElement\.textContent=receiver\.name\|\|id/);
  assert.match(html,
    /\.receiver-card-title strong\{color:var\(--text\);font-size:16px/);
  assert.match(receiverRenderSource, /record\.location\.textContent=/);
  assert.match(seriesControlSource, /graphVisibility\[row\.dataset\.seriesKey\]=checkbox\.checked/);
  assert.match(seriesControlSource, /checkbox\.checked=graphVisibility\[series\.key\]!==false/);
  assert.match(seriesControlSource, /series\.forEach\(item=>\{/);
  assert.match(seriesControlSource, /row\.appendChild\(row\)|box\.appendChild\(row\)/);
  assert.match(receiverPanelSource, /panel\.append\(title,wrap,legend\)/);
  assert.match(seriesControlSource, /details\.className='series-technical'/);
  assert.match(scripts, /Emitter BSSID:/);
});

test('normalized RSSI score history draws in the shared window independent of mode', () => {
  const context = makeGraphContext({graphMode: 'absolute'});
  const ts = context.graphRange().start + 120;
  context.graphSeries = [{
    key: 'test-esp32-rssi-score', linkId: 'test-esp32|rssi', receiverId: 'test-esp32',
    bssid: bssidA, type: 'rssi', metric: 'motion_score',
    pathEnabled: true, inactiveHistorical: false,
    points: [{ts, value: 0.63, min_value: 0.55, max_value: 0.71}],
  }];
  context.graphEvents = [];
  context.sizeCanvas = () => ({w: 400, h: 200});
  context.receiverChartHits = new WeakMap();
  context.drawEventOverlay = () => {};
  context.stableColor = () => '#fff';
  context.document = {};
  vm.runInContext(eventChartSource, context);
  const chartContext = {
    clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
    fillText() {}, save() {}, restore() {}, setLineDash() {}, arc() {}, fill() {},
  };
  const canvas = {
    dataset: {receiverId: 'test-esp32', technology: 'rssi', kind: 'score'},
    closest: selector => selector === '.receiver-motion-details'
      ? {open: true} : {hidden: false},
    getContext: () => chartContext,
  };
  const absolute = context.drawReceiverSignalChart(canvas);
  context.graphMode = 'deviation';
  const deviation = context.drawReceiverSignalChart(canvas);
  assert.deepEqual(Array.from(absolute, hit => hit.value), [0.63]);
  assert.deepEqual(Array.from(deviation, hit => hit.value), [0.63]);
  assert.match(scoreRenderSource, /ensureReceiverScoreGraph\(record,type\)/);
  assert.match(scoreRenderSource, /graphScoreSeriesForFilter/);
  assert.match(scoreRenderSource, /no normalized score recorded/);
});

test('short graph windows show distinct local-time ticks with seconds', () => {
  const context = makeGraphContext();
  const start = new Date(2026, 11, 27, 12, 34, 0).getTime() / 1000;
  const shortTicks = [0, 15, 30, 45, 60].map(offset =>
    context.graphTimeLabel(start + offset, 60));
  assert.equal(new Set(shortTicks).size, 5);
  assert.notEqual(
    context.graphTimeLabel(start, 60),
    context.graphTimeLabel(start + 15, 60));
  assert.equal(
    context.graphTimeLabel(start, 3600),
    new Date(start * 1000).toLocaleTimeString([],
      {hour: '2-digit', minute: '2-digit'}));
  assert.equal(
    context.graphTimeLabel(start, 86400),
    new Date(start * 1000).toLocaleString([],
      {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'}));
  assert.match(chartSource, /graphTimeLabel\(ts,range\.end-range\.start\)/);
});

test('receiver calibration card matches the effective-source RSSI path', () => {
  const context = {};
  vm.createContext(context);
  vm.runInContext(calibrationHelpers, context);
  const link = {monitored_source_bssid: bssidA};
  const measurements = [
    {
      receiver_id: 'esp32_receiver', signal_type: 'rssi',
      bssid: null, value: 0.1, calibrated: false,
    },
    {
      receiver_id: 'esp32_receiver', signal_type: 'rssi',
      bssid: bssidA, value: 0, calibrated: true,
    },
  ];
  const calibrationPaths = [{
    receiver_id: 'esp32_receiver', bssid: bssidA,
    measurement: 'rssi', calibrated: true, loaded: true,
  }];
  const sourceBssid = context.receiverCalibrationSourceBssid(link);
  const current = context.receiverCalibrationMeasurement(
    measurements, 'esp32_receiver', 'rssi', sourceBssid);
  const calibration = calibrationPaths.find(item =>
    context.calibrationPairKey(item.receiver_id, item.bssid, item.measurement) ===
    context.calibrationPairKey('esp32_receiver', sourceBssid, 'rssi'));

  assert.equal(sourceBssid, bssidA);
  assert.equal(current.value, 0);
  assert.equal(current.calibrated, true);
  assert.equal(calibration.loaded, true);
  assert.equal(context.receiverCalibrationMeasurement(
    measurements, 'esp32_receiver', 'rssi', null).value, 0.1);
  assert.equal(context.receiverCalibrationSourceBssid({
    monitored_source_bssid: null,
    monitored_source: {mac: bssidA, resolution: 'stale'},
  }), null);
});

test('pending source transitions withhold stale attribution', () => {
  const context = {};
  vm.createContext(context);
  vm.runInContext(sensingLinkDescriptionSource, context);
  const description = context.sensingLinkDescription({
    measurement: 'csi', source_transition_pending: true,
    metadata_status: 'fresh', radio_channel: 11,
    monitored_source_bssid: null,
    monitored_source: {
      resolution: 'known', mac: bssidA, ap_name: 'Old AP',
    },
  }, 0);
  assert.match(description, /transition pending/);
  assert.match(description, /attribution withheld/);
  assert.doesNotMatch(description, /Old AP/);
  assert.doesNotMatch(description, /02:00:00:00:01:04/);
});
