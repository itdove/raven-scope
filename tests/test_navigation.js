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

const navigationSource = between(scripts, 'const mainTabs=', 'const reduce =');
const expectedMainTabs = ['overview', 'signals', 'rooms', 'history', 'settings'];
const expectedSettingsTabs = [
  'detection', 'receivers', 'calibration', 'alarms', 'diagnostics',
];
const expectedReceiverViews = ['receivers', 'emitters', 'radio-links'];

function makeButton(id, data = {}) {
  return {
    id,
    dataset: data,
    attributes: {},
    listeners: {},
    tabIndex: -1,
    setAttribute(name, value) { this.attributes[name] = value; },
    addEventListener(name, listener) {
      this.listeners[name] = (this.listeners[name] || 0) + 1;
      this[`${name}Handler`] = listener;
    },
    focus() { this.focused = true; },
  };
}

function makeNavigationEnv(saved = {}) {
  const elements = new Map();
  const mainButtons = expectedMainTabs.map(tab =>
    makeButton(`tab-button-${tab}`, {tab}));
  const settingsButtons = expectedSettingsTabs.map(tab =>
    makeButton(`settings-tab-button-${tab}`, {settingsTab: tab}));
  const receiverViewButtons = expectedReceiverViews.map(view =>
    makeButton(`receiver-view-button-${view}`, {receiverView: view}));
  for (const button of [
    ...mainButtons, ...settingsButtons, ...receiverViewButtons,
  ]) {
    elements.set(button.id, button);
  }
  for (const tab of expectedMainTabs) {
    elements.set(`tab-${tab}`, {hidden: tab !== 'overview'});
  }
  for (const tab of expectedSettingsTabs) {
    elements.set(`settings-tab-${tab}`, {hidden: tab !== 'detection'});
  }
  for (const view of expectedReceiverViews) {
    elements.set(`receiver-view-${view}`, {hidden: view !== 'receivers'});
  }
  elements.set('settings-tab-nav', {hidden: true});

  const values = new Map(Object.entries(saved));
  const counts = {draw: 0, refresh: 0, history: 0, overviewResize: 0};
  const context = {
    $: selector => {
      const element = elements.get(selector.replace(/^#/, ''));
      assert.ok(element, `missing navigation element: ${selector}`);
      return element;
    },
    document: {
      querySelectorAll(selector) {
        if (selector === '#main-tab-nav [role="tab"]') return mainButtons;
        if (selector === '#settings-tab-nav [role="tab"]') {
          return settingsButtons;
        }
        if (selector === '#receiver-view-nav [role="tab"]') {
          return receiverViewButtons;
        }
        return [];
      },
    },
    localStorage: {
      getItem: key => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, String(value)),
    },
    requestAnimationFrame: callback => callback(),
    resizeOverviewCanvases: () => { counts.overviewResize++; },
    drawReceiverSignalCharts: () => { counts.draw++; },
    refreshGraph: () => { counts.refresh++; },
    loadAlertHistory: () => { counts.history++; },
  };
  vm.createContext(context);
  vm.runInContext(navigationSource, context);
  return {
    context, elements, values, counts, mainButtons, settingsButtons,
    receiverViewButtons,
  };
}

function navLabels(navId, attribute) {
  const nav = between(html, `id="${navId}"`, '</nav>');
  return [...nav.matchAll(new RegExp(`${attribute}="([^"]+)"`, 'g'))]
    .map(match => match[1]);
}

test('main and Settings navigation expose the requested five sections', () => {
  assert.deepEqual(navLabels('main-tab-nav', 'data-tab'), expectedMainTabs);
  assert.deepEqual(
    navLabels('settings-tab-nav', 'data-settings-tab'), expectedSettingsTabs);
  assert.match(html, /\.app-chrome\{position:sticky/);
  assert.match(html, /id="settings-tab-nav"[^>]*hidden/);
  assert.deepEqual(
    navLabels('receiver-view-nav', 'data-receiver-view'),
    expectedReceiverViews);
  assert.match(html, /id="receiver-view-receivers"[^>]*role="tabpanel"/);
});

test('inline JavaScript parses and component IDs remain unique', () => {
  assert.doesNotThrow(() => new vm.Script(scripts));
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  const duplicates = ids.filter((id, index) => ids.indexOf(id) !== index);
  assert.deepEqual(duplicates, []);
});

test('existing components remain in their mapped navigation panels', () => {
  const panelRanges = {
    overview: between(html, 'id="tab-overview"', 'id="tab-signals"'),
    signals: between(html, 'id="tab-signals"', 'id="tab-rooms"'),
    rooms: between(html, 'id="tab-rooms"', 'id="tab-history"'),
    history: between(html, 'id="tab-history"', 'id="tab-settings"'),
    detection: between(
      html, 'id="settings-tab-detection"', 'id="settings-tab-receivers"'),
    receivers: between(
      html, 'id="settings-tab-receivers"', 'id="settings-tab-calibration"'),
    calibration: between(
      html, 'id="settings-tab-calibration"', 'id="settings-tab-alarms"'),
    alarms: between(
      html, 'id="settings-tab-alarms"', 'id="settings-tab-diagnostics"'),
    diagnostics: between(
      html, 'id="settings-tab-diagnostics"', '</main>'),
  };
  const requiredIds = {
    overview: ['hero-card', 'radar'],
    signals: [
      'graph-section', 'signal-receiver-panels', 'signal-global-score',
      'graph-show-events', 'graph-show-disabled-receivers',
      'graph-show-inactive-paths',
    ],
    rooms: ['room-current-result', 'fingerprint-start', 'fingerprint-stop'],
    history: ['alert-history-list', 'alert-history-refresh', 'heat'],
    detection: [
      'sensing-mode-select', 'sensing-mode-save-status',
      'motion-threshold-save-status', 'motion-threshold-reset',
    ],
    receivers: [
      'receiver-view-nav', 'sensor-cards', 'radio-link-preferences',
      'radio-method-list', 'radio-link-bssid-preference-list', 'links',
    ],
    calibration: ['recalibrate-button', 'calibration-pair-list'],
    alarms: ['alarm-settings-save-status', 'motion-confirmation-seconds'],
    diagnostics: [
      'technology-comparison', 'simulate-failure', 'm-backend',
      'ruview-note', 'diagnostic-events',
    ],
  };
  for (const [panel, ids] of Object.entries(requiredIds)) {
    for (const id of ids) {
      assert.match(panelRanges[panel], new RegExp(`id="${id}"`),
        `${id} should remain available in ${panel}`);
    }
  }
  assert.match(html, /id="arm-toggle"/);
  assert.doesNotMatch(html, /id="sensing-mode-save"|id="motion-threshold-save"|id="alarm-settings-save"/);
  assert.doesNotMatch(panelRanges.overview, /id="live-sensing-mode"/);
  assert.doesNotMatch(panelRanges.receivers,
    /id="advanced-sensor-config"|id="receiver-list"/);
  assert.match(panelRanges.history, /Activity history/);
  assert.match(scripts, /7-day average motion energy/);
});

test('receiver cards use the approved responsive ranges and reconcile in place', () => {
  const renderRadioMethods = between(
    scripts, 'function renderRadioMethods(',
    "$('#sensor-cards').addEventListener('focusout'");
  assert.match(html, /@media\(max-width:700px\)/);
  assert.match(html, /@media\(min-width:701px\) and \(max-width:1199px\)/);
  assert.match(html, /@media\(min-width:1200px\)/);
  assert.match(html, /minmax\(min\(100%,360px\),1fr\)/);
  assert.match(html,
    /<\/nav>\s*<div class="radio-method-error" id="radio-method-error"\s+role="status"><\/div>\s*<section class="receiver-view-panel" id="receiver-view-receivers"/);
  assert.match(renderRadioMethods,
    /const existing=new Map\(\[\.\.\.sensorCards\.querySelectorAll\(/);
  assert.match(renderRadioMethods, /existing\.delete\(receiver\.id\)/);
  assert.match(renderRadioMethods, /sensorCards\.appendChild\(card\)/);
  assert.doesNotMatch(renderRadioMethods, /sensorCards\.innerHTML='';/);
  assert.match(scripts, /technical\.className='sensor-card-technical'/);
});

test('main and Settings selections persist and restore across refresh', () => {
  const first = makeNavigationEnv();
  first.context.activateMainTab('settings');
  first.context.activateSettingsTab('receivers');
  first.context.activateReceiverView('emitters');
  first.context.activateMainTab('history');

  assert.equal(first.values.get('ravenscope.activeTab'), 'history');
  assert.equal(first.values.get('ravenscope.activeSettingsTab'), 'receivers');
  assert.equal(first.values.get('ravenscope.activeReceiverView'), 'emitters');

  const refreshed = makeNavigationEnv(Object.fromEntries(first.values));
  assert.equal(vm.runInContext('initialMainTab', refreshed.context), 'history');
  assert.equal(vm.runInContext('activeSettingsTab', refreshed.context), 'receivers');
  refreshed.context.activateMainTab('settings');
  assert.equal(refreshed.elements.get('settings-tab-receivers').hidden, false);
  assert.equal(refreshed.elements.get('settings-tab-detection').hidden, true);
  assert.equal(
    refreshed.elements.get('settings-tab-button-receivers')
      .attributes['aria-selected'],
    'true');
  assert.equal(
    refreshed.elements.get('receiver-view-emitters').hidden, false);
  assert.equal(
    refreshed.elements.get('receiver-view-receivers').hidden, true);
  assert.equal(
    refreshed.elements.get('receiver-view-button-emitters')
      .attributes['aria-selected'],
    'true');
});

test('legacy navigation preferences migrate to their mapped Settings sections', () => {
  const cases = [
    ['live', 'overview', 'detection'],
    ['sensors', 'settings', 'detection'],
    ['calibration', 'settings', 'calibration'],
    ['settings', 'settings', 'alarms'],
    ['diagnostics', 'settings', 'diagnostics'],
  ];
  for (const [legacy, main, settings] of cases) {
    const env = makeNavigationEnv({'ravenscope.activeTab': legacy});
    assert.equal(vm.runInContext('initialMainTab', env.context), main);
    assert.equal(vm.runInContext('activeSettingsTab', env.context), settings);
  }
});

test('main, Settings, and receiver navigation retain tab keyboard behavior', () => {
  const env = makeNavigationEnv();
  const event = {key: 'ArrowRight', preventDefault() { this.prevented = true; }};
  env.mainButtons[0].keydownHandler(event);
  assert.equal(event.prevented, true);
  assert.equal(env.elements.get('tab-button-signals').attributes['aria-selected'],
    'true');
  assert.equal(env.elements.get('tab-button-signals').focused, true);

  env.context.activateMainTab('settings');
  const settingsEvent = {
    key: 'End',
    preventDefault() { this.prevented = true; },
  };
  env.settingsButtons[0].keydownHandler(settingsEvent);
  assert.equal(settingsEvent.prevented, true);
  assert.equal(
    env.elements.get('settings-tab-button-diagnostics')
      .attributes['aria-selected'],
    'true');
  assert.equal(env.elements.get('settings-tab-diagnostics').hidden, false);

  env.context.activateReceiverView('receivers');
  const receiverEvent = {
    key: 'End',
    preventDefault() { this.prevented = true; },
  };
  env.receiverViewButtons[0].keydownHandler(receiverEvent);
  assert.equal(receiverEvent.prevented, true);
  assert.equal(
    env.elements.get('receiver-view-radio-links').hidden, false);
  assert.equal(
    env.elements.get('receiver-view-button-radio-links')
      .attributes['aria-selected'],
    'true');
  assert.equal(
    env.elements.get('receiver-view-button-radio-links').focused, true);
});

test('navigation reuses one set of handlers and resumes existing graph refreshes', () => {
  const env = makeNavigationEnv();
  const handlersBefore = [
    ...env.mainButtons, ...env.settingsButtons, ...env.receiverViewButtons,
  ]
    .reduce((total, button) =>
      total + Object.values(button.listeners)
        .reduce((sum, count) => sum + count, 0), 0);
  env.context.activateMainTab('signals');
  env.context.activateMainTab('rooms');
  env.context.activateMainTab('signals');
  env.context.activateSettingsTab('diagnostics');
  env.context.activateSettingsTab('receivers');
  const handlersAfter = [
    ...env.mainButtons, ...env.settingsButtons, ...env.receiverViewButtons,
  ]
    .reduce((total, button) =>
      total + Object.values(button.listeners)
        .reduce((sum, count) => sum + count, 0), 0);

  assert.equal(handlersAfter, handlersBefore);
  assert.equal(env.counts.draw, 2);
  assert.equal(env.counts.refresh, 2);
  assert.equal((html.match(/new EventSource\(/g) || []).length, 1);
  assert.equal((html.match(/setInterval\(/g) || []).length, 2);
  assert.equal((html.match(/\bconnect\(\);/g) || []).length, 1);
});

test('history loads on entry and sensing remains connected outside navigation', () => {
  const env = makeNavigationEnv();
  env.context.activateMainTab('history');
  env.context.activateMainTab('settings');
  assert.equal(env.counts.history, 1);
  assert.doesNotMatch(navigationSource, /\bconnect\(|setInterval\(/);
  assert.match(html, /function connect\(\)[\s\S]*?new EventSource\('\/api\/stream'\)/);
});

test('Overview remeasures its mounted canvas after becoming visible', () => {
  const env = makeNavigationEnv();
  env.context.activateMainTab('signals');
  env.context.activateMainTab('overview');
  env.context.activateMainTab('rooms');
  env.context.activateMainTab('overview');

  assert.equal(env.counts.overviewResize, 2);
  assert.equal(env.elements.get('tab-overview').hidden, false);
  assert.equal(env.elements.get('tab-signals').hidden, true);
});
