const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const html = fs.readFileSync(
  path.join(__dirname, '..', 'ravenscope', 'web', 'index.html'), 'utf8');
const css = html.match(/<style>([\s\S]*?)<\/style>/)?.[1] || '';

function rule(selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const matches = [...css.matchAll(
    new RegExp(`${escaped}\\s*\\{([^}]*)\\}`, 'g'))];
  assert.ok(matches.length, `missing CSS rule for ${selector}`);
  return matches.map(match => match[1]).join('\n');
}

test('header, navigation, and main content share one responsive container', () => {
  const wrap = html.indexOf('<div class="wrap">');
  const chrome = html.indexOf('<div class="app-chrome">', wrap);
  const main = html.indexOf('<main id="dashboard-main">', chrome);
  const closingShell = html.indexOf('</main>', main);
  assert.ok(wrap >= 0 && chrome > wrap && main > chrome);
  assert.match(html.slice(closingShell, closingShell + 30), /^<\/main>\s*<\/div>/);

  assert.match(rule('.wrap'), /width:\s*100%/);
  assert.match(rule('.wrap'), /max-width:\s*1600px/);
  assert.match(rule('.wrap'), /margin-inline:\s*auto/);
  assert.match(rule('.app-chrome'), /width:\s*100%/);
  assert.match(rule('#dashboard-main'), /width:\s*100%/);
  assert.match(rule('.bar'), /min-width:\s*0/);
  assert.match(rule('.tab-nav'), /min-width:\s*0/);
});

test('content grids may shrink instead of imposing min-content overflow', () => {
  assert.match(rule('.grid'), /grid-template-columns:\s*minmax\(0,1\.55fr\)\s+minmax\(0,1fr\)/);
  assert.match(rule('.grid>*,.col,.col>*'), /min-width:\s*0/);
  assert.match(
    css,
    /@media\(max-width:880px\)\s*\{\s*\.grid\{grid-template-columns:minmax\(0,1fr\)\}/);
  assert.doesNotMatch(rule('body'), /overflow-x:\s*hidden/);
});

test('receiver measurement controls remain readable at desktop, tablet, and mobile widths', () => {
  assert.match(rule('.sensor-card-grid'),
    /grid-template-columns:\s*repeat\(auto-fit,minmax\(min\(100%,360px\),1fr\)\)/);
  assert.match(rule('.sensor-measurement-panel'), /min-width:\s*0/);
  assert.match(rule('.sensor-measurement-details'),
    /grid-template-columns:\s*repeat\(2,minmax\(0,1fr\)\)/);
  assert.match(css, /@media\(max-width:700px\)/);
  assert.match(css,
    /\.sensor-measurement-details\{grid-template-columns:minmax\(0,1fr\)\}/);
  assert.match(css,
    /@media\(max-width:640px\)\s*\{[^}]*\.wrap\{padding:/);
  assert.match(rule('.sensor-measurement-detail'), /overflow-wrap:\s*anywhere/);
});

test('emitter cards and BSSID summaries shrink and wrap at mobile widths', () => {
  assert.match(rule('.emitter-card-grid'),
    /grid-template-columns:\s*repeat\(auto-fit,minmax\(min\(100%,340px\),1fr\)\)/);
  assert.match(css, /\.emitter-card,\.ap-group\{[^}]*min-width:\s*0/);
  assert.match(rule('.emitter-card-fact span'), /overflow-wrap:\s*anywhere/);
  assert.match(css,
    /@media\(max-width:700px\)\s*\{\s*\.emitter-card-facts\{grid-template-columns:minmax\(0,1fr\)\}/);
  assert.match(css,
    /@media\(max-width:480px\)\s*\{\s*\.bssid-details>summary\{grid-template-columns:minmax\(0,1fr\)\}/);
  assert.match(rule('.bssid-route-detail p'), /overflow-wrap:\s*anywhere/);
});

test('radio links preserve readable matrix minima and fall back to the grouped list', () => {
  assert.match(rule('.radio-link-matrix-wrap'), /overflow:\s*hidden/);
  assert.match(rule('.radio-link-matrix'), /table-layout:\s*fixed/);
  assert.match(rule('.radio-link-matrix th:first-child,.radio-link-matrix td:first-child'),
    /width:\s*190px;\s*min-width:\s*190px/);
  assert.match(rule('.radio-link-matrix th:last-child,.radio-link-matrix td:last-child'),
    /width:\s*280px;\s*min-width:\s*280px/);
  assert.match(css,
    /\.radio-link-matrix th\[data-radio-link-emitter-id\],\s*\.radio-link-matrix td\[data-radio-link-emitter-id\]\{\s*width:205px;min-width:205px\}/);
  assert.match(rule('.radio-link-matrix th,.radio-link-matrix td'),
    /overflow-wrap:\s*anywhere/);
  assert.match(rule('.radio-link-bssid-name'),
    /overflow-wrap:\s*normal;[\s\S]*word-break:\s*normal/);
  assert.match(css,
    /\.radio-link-bssid-details>summary,.radio-link-tech-details>summary,\s*\.radio-link-unassigned-details>summary\{[^}]*grid-template-columns:minmax\(0,1fr\)/);
  assert.match(rule('.radio-link-route-state'),
    /display:\s*grid;[\s\S]*overflow-wrap:\s*anywhere/);
  assert.match(rule('.radio-link-route-state-line'),
    /display:\s*block;[\s\S]*word-break:\s*normal/);
  assert.match(css,
    /\.radio-link-bssid-details>summary::after,.radio-link-tech-details>summary::after,\s*\.radio-link-unassigned-details>summary::after\{[^}]*justify-self:start/);
  assert.match(html, /document\.createElement\('wbr'\)/);
  assert.match(html, /radioLinkMatrixLayoutForWidth\(\s*measuredWidth,\s*visibleMatrixEmitterIds\.size,\s*Number\(window\?\.innerWidth\)/);
  assert.match(css,
    /#radio-link-matrix-layout\[data-layout="matrix"\] \.radio-link-list-view\{display:none\}/);
  assert.match(css,
    /#radio-link-matrix-layout\[data-layout="list"\] \.radio-link-matrix-wrap\{display:none\}/);
  assert.match(css, /@media\(max-width:980px\)[\s\S]*?\.radio-link-filter-grid/);
  assert.match(css, /@media\(max-width:700px\)[\s\S]*?\.radio-link-route-facts/);
  assert.match(rule('.radio-link-receiver-card'), /min-width:\s*0/);
  assert.doesNotMatch(rule('.radio-link-matrix-wrap'), /overflow-x:\s*auto/);
});

test('receiver-level technology column has its own readable minimum width', () => {
  assert.match(
    rule('.radio-link-matrix th:last-child,.radio-link-matrix td:last-child'),
    /width:\s*280px;\s*min-width:\s*280px/);
  assert.match(html, /RADIO_LINK_MATRIX_TECH_MIN_WIDTH=280/);
  assert.match(html, /radioLinkMatrixMinimumWidth\(\s*visibleMatrixEmitterIds\.size\)/);
});

test('canonical BSSID preferences wrap and remain touch-sized at narrow widths', () => {
  assert.match(rule('.radio-method-row'),
    /grid-template-columns:\s*minmax\(0,1fr\)\s+auto/);
  assert.match(rule('.radio-link-bssid-preference'), /max-width:\s*100%/);
  assert.match(rule('.radio-link-bssid-preference'), /overflow-wrap:\s*anywhere/);
  assert.match(rule('.radio-link-bssid-preference input'), /width:\s*16px/);
  assert.match(
    rule('.radio-method-controls select,.radio-method-controls input,.radio-method-controls button'),
    /min-height:\s*36px/);
});

test('canvas charts stay within their responsive graph containers', () => {
  assert.match(rule('canvas#wf'), /width:\s*100%/);
  assert.match(rule('canvas#wf'), /max-width:\s*100%/);
  assert.match(rule('canvas.signal-chart'), /width:\s*100%/);
  assert.match(rule('canvas.signal-chart'), /max-width:\s*100%/);
  assert.match(rule('.scope-disc'), /max-width:\s*100%/);
});
