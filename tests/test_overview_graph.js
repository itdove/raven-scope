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

const canvasSizingSource = between(
  'function sizeCanvas(c){', 'const wf = $(\'#wf\');');
const overviewLifecycleSource = between(
  'function resizeOverviewCanvas(){',
  'addEventListener(\'resize\', ()=>{');
const waterfallSource = between(
  'function liveMotionThreshold(){', 'function hideWaterfallTooltip(){');

function canvas(width, height) {
  const state = {
    rect: {width, height},
    width: Math.max(1, Math.round(width)),
    height: Math.max(1, Math.round(height)),
    writes: 0,
    transforms: [],
    getBoundingClientRect() { return this.rect; },
    getContext() {
      return {setTransform: (...values) => this.transforms.push(values)};
    },
    set width(value) { this._width = value; this.writes++; },
    get width() { return this._width; },
    set height(value) { this._height = value; this.writes++; },
    get height() { return this._height; },
  };
  state._width = Math.max(1, Math.round(width));
  state._height = Math.max(1, Math.round(height));
  return state;
}

test('hidden Overview resizes do not collapse its canvas; visible return remeasures', () => {
  const wf = canvas(720, 200);
  const radar = canvas(300, 220);
  let sizeCalls = 0;
  let draws = 0;
  const context = {
    wf,
    radar,
    wfDim: {w: 720, h: 200},
    rDim: {w: 300, h: 220},
    window: {devicePixelRatio: 2},
    sizeCanvas(target) {
      sizeCalls++;
      const rect = target.getBoundingClientRect();
      return {w: rect.width, h: rect.height};
    },
    drawLiveCanvases() { draws++; },
  };
  vm.createContext(context);
  vm.runInContext(overviewLifecycleSource, context);

  wf.rect = {width: 0, height: 0};
  assert.equal(context.resizeOverviewCanvas(), false);
  assert.deepEqual({...context.wfDim}, {w: 720, h: 200});
  assert.equal(sizeCalls, 0);

  wf.rect = {width: 390, height: 176};
  assert.equal(context.resizeOverviewCanvas(), true);
  assert.deepEqual({...context.wfDim}, {w: 390, h: 176});
  assert.equal(sizeCalls, 1);

  wf.rect = {width: 0, height: 0};
  radar.rect = {width: 0, height: 0};
  context.resizeOverviewCanvases();
  assert.deepEqual({...context.wfDim}, {w: 390, h: 176});
  assert.deepEqual({...context.rDim}, {w: 300, h: 220});
  assert.equal(draws, 1);

  wf.rect = {width: 820, height: 200};
  radar.rect = {width: 340, height: 240};
  context.resizeOverviewCanvases();
  assert.deepEqual({...context.wfDim}, {w: 820, h: 200});
  assert.deepEqual({...context.rDim}, {w: 340, h: 240});
  assert.equal(draws, 2);
});

test('canvas backing dimensions use DPR and are not reset when unchanged', () => {
  const context = {window: {devicePixelRatio: 1.5}};
  vm.createContext(context);
  vm.runInContext(canvasSizingSource, context);
  const target = canvas(100, 40);

  assert.deepEqual({...context.sizeCanvas(target)}, {w: 100, h: 40});
  assert.equal(target.width, 150);
  assert.equal(target.height, 60);
  assert.deepEqual(target.transforms[0], [1.5, 0, 0, 1.5, 0, 0]);
  const writesAfterFirstResize = target.writes;

  context.sizeCanvas(target);
  assert.equal(target.writes, writesAfterFirstResize);
  assert.equal(target.transforms.length, 2);
});

test('anomaly markers remain sample-aligned without a full-canvas pink flash', () => {
  const markers = [];
  const fills = [];
  let path = [];
  const wctx = {
    strokeStyle: '',
    createLinearGradient() { return {addColorStop() {}}; },
    clearRect() {},
    beginPath() { path = []; },
    moveTo(x, y) { path.push(['move', x, y]); },
    lineTo(x, y) { path.push(['line', x, y]); },
    closePath() {},
    stroke() {
      if (this.strokeStyle === 'rgba(255,107,133,.8)')
        markers.push({path: path.slice(), lineWidth: this.lineWidth});
    },
    fill() {},
    fillRect(...args) { fills.push(args); },
    setLineDash() {},
  };
  const overlay = {style: {}};
  const label = {textContent: ''};
  const count = 600;
  const context = {
    wctx,
    wfDim: {w: 900, h: 200},
    N: count,
    buf: new Array(count).fill(0),
    zbuf: new Array(count).fill(0),
    head: 0,
    lastSnap: null,
    THR: {motion: 0.28},
    reduce: true,
    $: selector => selector === '#live-confirmation-window-overlay'
      ? overlay : label,
  };
  context.zbuf[123] = 4.25;
  context.zbuf[124] = 3.99;
  vm.createContext(context);
  vm.runInContext(waterfallSource, context);

  assert.doesNotMatch(waterfallSource, /anomFlash|fillRect\(0,0,w,h\)/);
  context.drawWaterfall();

  assert.equal(markers.length, 1);
  assert.equal(markers[0].lineWidth, 1.3);
  const markerX = 123 * 900 / (count - 1);
  assert.deepEqual(markers[0].path, [
    ['move', markerX, 6],
    ['line', markerX, 194],
  ]);
  assert.deepEqual(fills, []);
});
