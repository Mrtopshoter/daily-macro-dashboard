import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const htmlPath = path.resolve(__dirname, '..', 'index.html');
const html = fs.readFileSync(htmlPath, 'utf8');

const match = html.match(/\/\* __WORKBENCH_PURE_START__ \*\/([\s\S]*?)\/\* __WORKBENCH_PURE_END__ \*\//);
assert.ok(match, 'index.html must contain __WORKBENCH_PURE_START__..__WORKBENCH_PURE_END__ markers');

const sandbox = {};
vm.createContext(sandbox);
vm.runInContext(match[1], sandbox);

const {
  sliceHistoryRange,
  splitBaseline,
  indexSeriesTo100,
  resolveActiveContractPair,
  applyLiveQuotesToHistory,
  resolveThemePreference,
  getThemePalette,
  getWorkbenchLayoutMetrics,
  makeLayoutState,
  decideResponsiveLayoutSync,
} = sandbox;

function makeSampleHistory() {
  const dates = [
    '2025-12-29', '2025-12-30', '2025-12-31',
    '2026-01-02', '2026-01-05', '2026-12-23', '2026-12-24',
  ];
  return {
    schemaVersion: 1,
    asOfDate: '2026-12-24',
    dates,
    series: {
      spx:       [6800, 6820, 6850, 6900, 6920, 7378.44, 7430.93],
      dxy:       [100.0, 101.0, 102.0, 103.0, 104.0, 106.365, 106.064],
      us10y:     [4.50, 4.55, 4.60, 4.65, 4.70, 5.028, 5.028],
      us02y:     [4.80, 4.70, 4.60, 4.50, 4.55, 4.865, 4.855],
      cl1:       [70.0, 72.0, 74.0, 75.0, 76.0, 81.29, 80.93],
      cl1_cl2:   [-0.4, -0.1, 0.2, 0.5, null, 0.84, 0.90],
      gc1:       [3000, 3050, 3100, 3200, 3250, 3618.6, 3646.7],
      hg1:       [4.50, 4.60, 4.70, 4.80, 4.90, 5.4715, 5.5135],
      vx1:       [18.0, 19.0, 20.0, 19.5, 18.8, 19.005, 18.5566],
      vx1_vx2:   [-1.0, 1.0, 0.5, -0.5, -0.8, -0.9475, -1.0411],
      pcc:       [0.80, 0.85, 0.90, 0.75, 0.70, 0.6577, 0.6200],
      pcc_ema21: [0.82, 0.825, 0.83, 0.825, 0.82, 0.8389, 0.8190],
    },
  };
}

test('sliceHistoryRange computes YTD slice and exact derived spread & ratios', () => {
  const hist = makeSampleHistory();
  const ytd = sliceHistoryRange(hist, 'YTD');
  assert.equal(ytd.startIdx, 3);
  assert.equal(ytd.dates[0], '2026-01-02');
  assert.equal(ytd.dates[ytd.dates.length - 1], '2026-12-24');
  // 2026-12-24 US10Y-US02Y = 5.028 - 4.855 = 0.173
  assert.equal(ytd.series.us10y_us02y[ytd.series.us10y_us02y.length - 1], 0.173);
  // Oil/Gold & Copper/Gold finite positive
  assert.ok(Math.abs(ytd.series.cl_gc[ytd.series.cl_gc.length - 1] - (80.93 / 3646.7)) < 1e-5);
  assert.ok(Math.abs(ytd.series.hg_gc[ytd.series.hg_gc.length - 1] - (5.5135 / 3646.7)) < 1e-5);
});

test('splitBaseline inserts exact fractional zero crossings, zero sign-bleed, and breaks at null gaps', () => {
  // Crosses 0 at x=0.5 (-1 -> +1), crosses 0 at x=2.5 (+0.5 -> -0.5), then null gap at index 4, then +0.8
  const res = splitBaseline([-1, 1, 0.5, -0.5, null, 0.8], 0);

  // Exact zero crossing at x=0.5 and x=2.5 present in both pos & neg
  const posCrossings = Array.from(res.pos.filter(p => p.synthetic).map(p => p.x));
  const negCrossings = Array.from(res.neg.filter(p => p.synthetic).map(p => p.x));
  assert.deepEqual(posCrossings, [0.5, 2.5]);
  assert.deepEqual(negCrossings, [0.5, 2.5]);

  // Zero sign bleed: pos never < 0, neg never > 0
  for (const p of res.pos) {
    if (p.y !== null) assert.ok(p.y >= 0, `pos leaked negative: ${p.y}`);
  }
  for (const p of res.neg) {
    if (p.y !== null) assert.ok(p.y <= 0, `neg leaked positive: ${p.y}`);
  }

  // Null gap at index 4 emits explicit null separator (never bridges across null)
  const gapPointPos = res.pos.find(p => p.x === 4);
  assert.ok(gapPointPos && gapPointPos.y === null, 'null gap must emit null break point');
});

test('indexSeriesTo100 supports dynamic window-left default and fixed anchor with weekend/null edge cases', () => {
  const fullDates = ['2025-12-29', '2025-12-30', '2025-12-31', '2026-01-02', '2026-01-05'];
  const fullRaw = {
    cl1:   [80, 84, 88, 96, 100],
    dxy:   [100, 101, 102, null, 105],
    us02y: [4.0, 4.2, 4.4, 4.0, 4.8],
  };

  // Mode A: window left (slice starting at index 1 -> 2025-12-30)
  const win = indexSeriesTo100(fullDates, fullRaw, 1, 4, 'window', null);
  assert.equal(win.meta.resolvedDate, '2025-12-30');
  assert.equal(win.indexed.cl1[0], 100);
  assert.equal(win.indexed.dxy[0], 100);
  assert.equal(win.indexed.us02y[0], 100);
  assert.equal(win.indexed.dxy[2], null); // null preserved, zero NaN

  // Mode B: fixed date on weekend (2026-01-03 Sat -> snaps to Fri 2026-01-02);
  // dxy is null on 2026-01-02 so must look back <=3 days to 2025-12-31 (102)
  const fix = indexSeriesTo100(fullDates, fullRaw, 1, 4, 'fixed', '2026-01-03');
  assert.equal(fix.meta.resolvedDate, '2026-01-02');
  assert.equal(fix.meta.perSeriesBaseDate.cl1, '2026-01-02');
  assert.equal(fix.meta.perSeriesBaseDate.dxy, '2025-12-31');
  assert.equal(fix.indexed.cl1[2], 100); // 96/96*100
  assert.equal(fix.indexed.us02y[2], 100);
  assert.ok(Math.abs(fix.indexed.dxy[3] - (105 / 102 * 100)) < 0.02);

  // Mode B: pre-history anchor clamps to fullDates[0] with zero NaN/Inf
  const early = indexSeriesTo100(fullDates, fullRaw, 2, 3, 'fixed', '2020-01-01');
  assert.equal(early.meta.resolvedDate, '2025-12-29');
  assert.equal(early.indexed.cl1[2], 125); // 100/80*100
});

test('resolveActiveContractPair rolls m1/m2 to m2/m3 on expiry date', () => {
  const meta = { m1: 'VXF27', m2: 'VXG27', m3: 'VXH27', m1Expiry: '2027-01-20' };
  assert.deepEqual({ ...resolveActiveContractPair(meta, '2027-01-19') }, { leg1: 'VXF27', leg2: 'VXG27', rolled: false });
  assert.deepEqual({ ...resolveActiveContractPair(meta, '2027-01-20') }, { leg1: 'VXG27', leg2: 'VXH27', rolled: true });
});

test('applyLiveQuotesToHistory defends against stale @VX.2 timestamp and appends valid NYSE day only', () => {
  const hist = makeSampleHistory();
  const ac = {
    cl: { m1: 'CLG27', m2: 'CLH27', m3: 'CLJ27', m1Expiry: '2027-01-20' },
    vx: { m1: 'VXF27', m2: 'VXG27', m3: 'VXH27', m1Expiry: '2027-01-20' },
  };
  const parseNum = v => Number(String(v).replace(/[,%\s]/g, ''));
  const parseTime = raw => ({ date: String(raw).slice(0, 10), iso: String(raw) });
  const isWknd = d => [0, 6].includes(new Date(d + 'T12:00:00Z').getUTCDay());

  // 1. Stale VXG27 (2024-08-05) must NOT corrupt vx1_vx2; valid CLG27/CLH27 on same date patches cleanly
  const q1 = {
    '.SPX': { last: '7440.00', last_time: '2026-12-24T13:00:00-0500', change: '+61.56' },
    'VXF27': { last: '18.40', last_time: '2026-12-24' },
    'VXG27': { last: '19.50', last_time: '2024-08-05T10:08:43-0500' }, // stale!
    'CLG27': { last: '81.10', last_time: '2026-12-24' },
    'CLH27': { last: '80.10', last_time: '2026-12-24' },
  };
  const h1 = applyLiveQuotesToHistory(hist, q1, ac, parseNum, parseTime, isWknd, '2026-12-24');
  assert.equal(h1.dates.length, hist.dates.length);
  assert.equal(h1.series.spx[h1.dates.length - 1], 7440);
  assert.equal(h1.series.vx1_vx2[h1.dates.length - 1], -1.0411); // untouched!
  assert.equal(h1.series.cl1_cl2[h1.dates.length - 1], 1.0);     // updated!

  // 2. Valid newer weekday (Mon 2026-12-28) appends cleanly with synced VX & CL legs
  const q2 = {
    '.SPX': { last: '7460.00', last_time: '2026-12-28T11:00:00-0500', change: '+29.07', previous_day_closing: '7430.93' },
    'VXF27': { last: '18.20', last_time: '2026-12-28' },
    'VXG27': { last: '19.45', last_time: '2026-12-28' },
    'CLG27': { last: '81.50', last_time: '2026-12-28' },
    'CLH27': { last: '80.40', last_time: '2026-12-28' },
  };
  const h2 = applyLiveQuotesToHistory(hist, q2, ac, parseNum, parseTime, isWknd, '2026-12-28');
  assert.equal(h2.dates.length, hist.dates.length + 1);
  assert.equal(h2.dates[h2.dates.length - 1], '2026-12-28');
  assert.equal(h2.series.vx1_vx2[h2.dates.length - 1], -1.25);
  assert.equal(h2.series.cl1_cl2[h2.dates.length - 1], 1.1);
});

function hexToRgb(hex) {
  const m = String(hex).trim().match(/^#([0-9a-f]{6})$/i);
  assert.ok(m, `Expected 6-digit hex color, got ${hex}`);
  return [
    parseInt(m[1].slice(0, 2), 16),
    parseInt(m[1].slice(2, 4), 16),
    parseInt(m[1].slice(4, 6), 16),
  ];
}

function relativeLuminance(hex) {
  const [r, g, b] = hexToRgb(hex).map(v => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(hexA, hexB) {
  const l1 = relativeLuminance(hexA);
  const l2 = relativeLuminance(hexB);
  const hi = Math.max(l1, l2);
  const lo = Math.min(l1, l2);
  return (hi + 0.05) / (lo + 0.05);
}

test('resolveThemePreference handles light, dark, auto, and invalid preferences deterministically', () => {
  assert.equal(resolveThemePreference('light', false), 'light');
  assert.equal(resolveThemePreference('light', true), 'light');
  assert.equal(resolveThemePreference('dark', false), 'dark');
  assert.equal(resolveThemePreference('dark', true), 'dark');
  assert.equal(resolveThemePreference('auto', false), 'light');
  assert.equal(resolveThemePreference('auto', true), 'dark');
  // Unknown/missing preferences safely fall back to auto
  assert.equal(resolveThemePreference(null, true), 'dark');
  assert.equal(resolveThemePreference(undefined, false), 'light');
  assert.equal(resolveThemePreference('invalid', true), 'dark');
});

test('getThemePalette provides complete light & OLED dark palettes with WCAG contrast on primary lines and pills', () => {
  const light = getThemePalette('light');
  const dark = getThemePalette('dark');

  assert.equal(light.theme, 'light');
  assert.equal(dark.theme, 'dark');
  assert.equal(light.metaThemeColor, '#f2f3f5');
  assert.equal(dark.metaThemeColor, '#000000');

  // Identical top-level & Q4 key sets
  assert.deepEqual(Object.keys(light).sort(), Object.keys(dark).sort());
  assert.deepEqual(Object.keys(light.q4).sort(), Object.keys(dark.q4).sort());
  assert.deepEqual(Object.keys(dark.q4).sort(), ['cl1', 'cl_gc', 'dxy', 'hg_gc', 'us02y']);

  // Dark mode primaryLine and Q4 CL1! must be light and high-contrast against dark surface (#0c1017)
  assert.notEqual(dark.primaryLine.toLowerCase(), '#111827');
  assert.notEqual(dark.q4.cl1.toLowerCase(), '#111827');
  assert.ok(contrastRatio(dark.primaryLine, '#0c1017') >= 10, 'dark primaryLine must stand out on #0c1017');
  assert.ok(contrastRatio(dark.q4.cl1, '#0c1017') >= 10, 'dark Q4 cl1 must stand out on #0c1017');

  // Pill text must achieve >= 4.5:1 WCAG AA contrast on every pill background in dark mode
  const darkPillBgs = [
    dark.primaryLine, dark.ema21, dark.pccPill, dark.pos, dark.neg,
    dark.spread, dark.us10y, dark.us02y, ...Object.values(dark.q4),
  ];
  for (const bg of darkPillBgs) {
    const ratio = contrastRatio(bg, dark.pillText);
    assert.ok(ratio >= 4.5, `dark pill contrast too low (${ratio.toFixed(2)}) for ${bg} vs ${dark.pillText}`);
  }
  assert.ok(contrastRatio(light.primaryLine, light.pillText) >= 10, 'light primary pill contrast');
});

test('getWorkbenchLayoutMetrics covers all iPhone Duo & desktop tiers with strict Q3a===Q3b axis parity', () => {
  const cases = [
    { w: 1440, h: 900, expectedTier: 'desktop' },
    { w: 890,  h: 626, expectedTier: 'duo-landscape' },
    { w: 626,  h: 890, expectedTier: 'duo-portrait' },
    { w: 466,  h: 678, expectedTier: 'duo-outer' },
    { w: 420,  h: 626, expectedTier: 'duo-outer' },
    { w: 360,  h: 640, expectedTier: 'split-narrow' },
  ];

  for (const c of cases) {
    for (const expanded of [false, true]) {
      const m = getWorkbenchLayoutMetrics(c.w, c.h, expanded);
      assert.equal(m.tier, c.expectedTier, `${c.w}x${c.h} exp=${expanded}`);
      assert.equal(m.isExpanded, expanded);

      // Strict pixel-alignment invariants across every tier & state
      assert.equal(m.axes.q3bY, m.axes.q3aYA + m.axes.q3aYB, `Q3a===Q3b axis width parity at ${c.w}x${c.h}`);
      assert.equal(m.axes.q2aY, m.axes.q2bY, `Q2a===Q2b axis width parity at ${c.w}x${c.h}`);
      assert.equal(m.axes.q1Total, m.axes.q1YA + m.axes.q1YB, `Q1 combined axis width at ${c.w}x${c.h}`);

      // Positive ticks & heights
      assert.ok(m.ticks.xMaxTicks >= 4);
      assert.ok(m.heights.full > 0 && m.heights.q4 > 0);
      if (expanded) {
        assert.equal(m.heights.top + m.heights.bot, m.heights.full);
        assert.equal(m.heights.q3top + m.heights.q3bot, m.heights.full);
        assert.ok(m.heights.full <= Math.max(260, c.h - 190), `expanded height fits viewport at ${c.w}x${c.h}`);
      }
    }
  }

  // Fallback on invalid viewport values
  const fallback = getWorkbenchLayoutMetrics(0, NaN, false);
  assert.equal(fallback.tier, 'desktop');
  assert.equal(fallback.axes.q3bY, fallback.axes.q3aYA + fallback.axes.q3aYB);
});

test('index.html contains required Dark Mode, iPhone Duo Foldable, Touch, and Embedded Data invariants', () => {
  // Viewport & theme meta
  assert.match(html, /<meta\s+name="viewport"[^>]*viewport-fit=cover/i);
  assert.match(html, /<meta\s+name="color-scheme"\s+content="light dark"/i);
  assert.match(html, /<meta\s+name="theme-color"\s+id="metaThemeColor"/i);

  // Zero-FOUC inline theme boot script appears before <style> and Chart.js CDN script
  const bootIdx = html.indexOf("localStorage.getItem('dmd_theme_v1')");
  const chartIdx = html.indexOf('chart.umd.min.js');
  const styleIdx = html.indexOf('<style>');
  assert.ok(bootIdx > 0 && bootIdx < chartIdx && bootIdx < styleIdx, 'Zero-FOUC theme boot script must precede Chart.js and <style>');

  // Dark theme tokens & safe area insets
  assert.ok(html.includes(':root[data-theme="dark"]'));
  assert.ok(html.includes('env(safe-area-inset-top'));
  assert.ok(html.includes('env(safe-area-inset-right'));
  assert.ok(html.includes('env(safe-area-inset-bottom'));
  assert.ok(html.includes('env(safe-area-inset-left'));

  // Safari 27.1 foldable CSS media queries & viewport-segment env()
  assert.ok(html.includes('@media (horizontal-viewport-segments: 2)'));
  assert.ok(html.includes('@media (vertical-viewport-segments: 2)'));
  assert.ok(html.includes('env(viewport-segment-'));

  // Coarse touch target & pan-y scrubbing rules
  assert.ok(html.includes('@media (pointer: coarse)'));
  assert.ok(html.includes('touch-action: pan-y'));

  // Accessible 3-mode theme switcher
  assert.match(html, /id="themeSwitcher"[^>]*role="radiogroup"/);
  assert.ok(html.includes('data-theme-pref="light"'));
  assert.ok(html.includes('data-theme-pref="auto"'));
  assert.ok(html.includes('data-theme-pref="dark"'));

  // Q4 class migration (no inline height:316px override) & scrollable liquidity table wrapper
  assert.ok(html.includes('<div class="wb-pane-q4">'));
  assert.ok(!html.includes('style="height:316px"'));
  assert.ok(html.includes('<div class="liqtable-wrap"><table class="liqtable">'));

  // Preserved embedded data markers
  const embMatch = html.match(/\/\* __EMBEDDED_DATA_START__ \*\/([\s\S]*?)\/\* __EMBEDDED_DATA_END__ \*\//);
  assert.ok(embMatch, 'index.html must preserve __EMBEDDED_DATA_START__..__EMBEDDED_DATA_END__ markers');
  assert.ok(embMatch[1].includes('window.__EMBEDDED_MACRO_DATA__ = {'));
  assert.ok(embMatch[1].includes('window.__EMBEDDED_MACRO_HISTORY__ = {'));

  // Boot script guards matchMedia() returning null
  assert.match(html, /var mq = window\.matchMedia && window\.matchMedia\('\(prefers-color-scheme: dark\)'\);\s*var sysDark = !!\(mq && mq\.matches\);/);

  // Canvas 2D fallback renderer must NOT re-attach pointer handlers (Defect #1)
  const fallbackFnMatch = html.match(/function renderWorkbenchFallbackCanvases\(\) \{([\s\S]*?)\n\}\n/);
  assert.ok(fallbackFnMatch, 'renderWorkbenchFallbackCanvases must exist');
  assert.ok(!fallbackFnMatch[1].includes('attachWorkbenchPointer'), 'renderWorkbenchFallbackCanvases must not call attachWorkbenchPointer');
});

test('decideResponsiveLayoutSync ignores iOS Safari height-only jitter & pinch-zoom while handling meaningful resizes and rebuilds', () => {
  // 1. iPhone Duo outer (466x678) non-expanded: Safari address-bar hide (+72px height) -> noop
  const outerBase = makeLayoutState(466, 678, getWorkbenchLayoutMetrics(466, 678, false), 'continuous:h1:v1');
  const outerJitter = makeLayoutState(466, 750, getWorkbenchLayoutMetrics(466, 750, false), 'continuous:h1:v1');
  assert.deepEqual(
    { ...decideResponsiveLayoutSync(outerBase, outerJitter, { forceRebuild: false }) },
    { action: 'noop', updateExpandedHeights: false, commitState: false }
  );

  // 2. iPhone Duo landscape (890x626) expanded: Safari address-bar hide (+70px height) -> noop (never destroy charts)
  const duoExpBase = makeLayoutState(890, 626, getWorkbenchLayoutMetrics(890, 626, true), 'continuous:h1:v1');
  const duoExpJitter = makeLayoutState(890, 696, getWorkbenchLayoutMetrics(890, 696, true), 'continuous:h1:v1');
  assert.deepEqual(
    { ...decideResponsiveLayoutSync(duoExpBase, duoExpJitter, { forceRebuild: false }) },
    { action: 'noop', updateExpandedHeights: false, commitState: false }
  );

  // 3. Expanded desktop meaningful height change (>=100px, width unchanged) -> resize-wb in-place (not rebuild!)
  const deskExpTall = makeLayoutState(1440, 900, getWorkbenchLayoutMetrics(1440, 900, true), 'continuous:h1:v1');
  const deskExpShort = makeLayoutState(1440, 540, getWorkbenchLayoutMetrics(1440, 540, true), 'continuous:h1:v1');
  assert.deepEqual(
    { ...decideResponsiveLayoutSync(deskExpTall, deskExpShort, { forceRebuild: false }) },
    { action: 'resize-wb', updateExpandedHeights: true, commitState: true }
  );

  // 4. visualViewport pinch-zoom (scale !== 1) -> noop even if dimensions differ
  const pinched = makeLayoutState(700, 500, getWorkbenchLayoutMetrics(700, 500, false), 'continuous:h1:v1');
  assert.deepEqual(
    { ...decideResponsiveLayoutSync(outerBase, pinched, { forceRebuild: false, fromVisualViewport: true, vvScale: 1.5 }) },
    { action: 'noop', updateExpandedHeights: false, commitState: false }
  );

  // 5. visualViewport height-only change (soft keyboard / date picker) -> noop
  assert.deepEqual(
    { ...decideResponsiveLayoutSync(deskExpTall, deskExpShort, { forceRebuild: false, fromVisualViewport: true, vvScale: 1 }) },
    { action: 'noop', updateExpandedHeights: false, commitState: false }
  );

  // 6. Width change within same tier/orientation/posture -> resize (in-place)
  const deskW1 = makeLayoutState(1440, 900, getWorkbenchLayoutMetrics(1440, 900, false), 'continuous:h1:v1');
  const deskW2 = makeLayoutState(1280, 900, getWorkbenchLayoutMetrics(1280, 900, false), 'continuous:h1:v1');
  assert.deepEqual(
    { ...decideResponsiveLayoutSync(deskW1, deskW2, { forceRebuild: false }) },
    { action: 'resize', updateExpandedHeights: false, commitState: true }
  );

  // 7. Orientation flip, tier crossing, posture change, or forceRebuild -> rebuild
  const duoPort = makeLayoutState(626, 890, getWorkbenchLayoutMetrics(626, 890, false), 'continuous:h1:v1');
  const duoLand = makeLayoutState(890, 626, getWorkbenchLayoutMetrics(890, 626, false), 'continuous:h1:v1');
  assert.equal(decideResponsiveLayoutSync(duoPort, duoLand, { forceRebuild: false }).action, 'rebuild');
  const duoFolded = makeLayoutState(890, 626, getWorkbenchLayoutMetrics(890, 626, false), 'folded:h2:v1');
  assert.equal(decideResponsiveLayoutSync(duoLand, duoFolded, { forceRebuild: false }).action, 'rebuild');
  assert.equal(decideResponsiveLayoutSync(deskW1, deskW1, { forceRebuild: true }).action, 'rebuild');
});

test('attachWorkbenchPointer handles vertical scroll without locking, fallback scrubbing mid-gesture, and Q4 touch dedupe', () => {
  const ptrMatch = html.match(/function resolveIdxFromEvent\([\s\S]*?\n\}\n\nfunction attachWorkbenchPointer\([\s\S]*?\n\}\n/);
  assert.ok(ptrMatch, 'Must find resolveIdxFromEvent and attachWorkbenchPointer in index.html');

  const redraws = [];
  const wbState = {
    currentSlice: { dates: ['2026-01-01', '2026-01-02', '2026-01-03', '2026-01-04', '2026-01-05'] },
    hoverIdx: null,
    pointerLocked: false,
  };
  let nowMs = 1000;
  const ctx = {
    wbState,
    wbCharts: {},
    Date: { now: () => nowMs },
    scheduleCrosshairRedraw: (idx) => {
      wbState.hoverIdx = idx;
      redraws.push(idx);
    },
  };
  vm.createContext(ctx);
  vm.runInContext(ptrMatch[0], ctx);

  function makeCanvas() {
    const captured = new Set();
    return {
      _wbBounds: { pL: 0, pR: 0 },
      getBoundingClientRect: () => ({ left: 0, width: 400 }),
      setPointerCapture: (id) => captured.add(id),
      hasPointerCapture: (id) => captured.has(id),
      releasePointerCapture: (id) => captured.delete(id),
      _captured: captured,
    };
  }

  // A. Vertical scroll (pointercancel) must NOT lock crosshair or trigger redraw
  const c1 = makeCanvas();
  ctx.attachWorkbenchPointer(c1, 'q1');
  c1.onpointerdown({ pointerType: 'touch', pointerId: 1, clientX: 100, clientY: 100 });
  assert.equal(wbState.pointerLocked, false);
  assert.equal(wbState.hoverIdx, null);
  assert.equal(redraws.length, 0);
  c1.onpointermove({ pointerType: 'touch', pointerId: 1, clientX: 102, clientY: 125 });
  assert.equal(wbState.pointerLocked, false);
  assert.equal(redraws.length, 0);
  c1.onpointercancel({ pointerType: 'touch', pointerId: 1, clientX: 102, clientY: 140 });
  assert.equal(wbState.pointerLocked, false);
  assert.equal(wbState.hoverIdx, null);
  assert.equal(redraws.length, 0);

  // B. Vertical swipe ending at scroll edge (pointerup with moved && !scrubbing) must NOT lock crosshair
  c1.onpointerdown({ pointerType: 'touch', pointerId: 2, clientX: 100, clientY: 100 });
  c1.onpointermove({ pointerType: 'touch', pointerId: 2, clientX: 103, clientY: 130 });
  c1.onpointerup({ pointerType: 'touch', pointerId: 2, clientX: 103, clientY: 130 });
  assert.equal(wbState.pointerLocked, false);
  assert.equal(wbState.hoverIdx, null);
  assert.equal(redraws.length, 0);

  // C. Horizontal scrub (Canvas 2D fallback parity) engages capture, updates idx continuously, releases capture
  c1.onpointerdown({ pointerType: 'touch', pointerId: 3, clientX: 100, clientY: 100 });
  assert.equal(wbState.pointerLocked, false);
  c1.onpointermove({ pointerType: 'touch', pointerId: 3, clientX: 200, clientY: 102 });
  assert.equal(wbState.pointerLocked, true);
  assert.equal(wbState.hoverIdx, 2);
  assert.equal(c1._captured.has(3), true);
  // Re-calling attachWorkbenchPointer is a no-op and does NOT break active gesture
  ctx.attachWorkbenchPointer(c1, 'q1');
  c1.onpointermove({ pointerType: 'touch', pointerId: 3, clientX: 300, clientY: 103 });
  assert.equal(wbState.hoverIdx, 3);
  c1.onpointerup({ pointerType: 'touch', pointerId: 3, clientX: 300, clientY: 103 });
  assert.equal(c1._captured.has(3), false);
  assert.equal(wbState.pointerLocked, true);

  // D. Clean tap on locked spot unlocks crosshair
  c1.onpointerdown({ pointerType: 'touch', pointerId: 4, clientX: 300, clientY: 100 });
  c1.onpointerup({ pointerType: 'touch', pointerId: 4, clientX: 301, clientY: 101 });
  assert.equal(wbState.pointerLocked, false);
  assert.equal(wbState.hoverIdx, null);

  // E. Q4 touch tap-to-anchor fires onClickIdx once even when handler re-invokes attachWorkbenchPointer & synthetic click follows
  const c4 = makeCanvas();
  const clicks = [];
  const onQ4Click = (idx) => {
    clicks.push(idx);
    ctx.attachWorkbenchPointer(c4, 'q4', onQ4Click);
  };
  ctx.attachWorkbenchPointer(c4, 'q4', onQ4Click);
  nowMs = 5000;
  c4.onpointerdown({ pointerType: 'touch', pointerId: 5, clientX: 200, clientY: 100 });
  c4.onpointerup({ pointerType: 'touch', pointerId: 5, clientX: 200, clientY: 100 });
  assert.deepEqual(clicks, [2]);
  // Follow-up synthetic browser click 40ms later must be ignored
  nowMs = 5040;
  c4.onclick({ clientX: 200, clientY: 100 });
  assert.deepEqual(clicks, [2]);
  // Genuine mouse click >450ms later fires normally
  nowMs = 5600;
  c4.onclick({ clientX: 300, clientY: 100 });
  assert.deepEqual(clicks, [2, 3]);
});

test('scheduleLayoutSync latches forceRebuild=true across trailing window.resize events', () => {
  const schedMatch = html.match(/let _layoutTimer = null;\nlet _pendingForceRebuild = false;\nlet _pendingNonVvSource = false;[\s\S]*?function scheduleLayoutSync\([\s\S]*?\n\}\n/);
  assert.ok(schedMatch, 'Must find layout sync scheduler in index.html');

  const syncCalls = [];
  let pendingTimerFn = null;
  let timerId = 0;
  const ctx = {
    window: { innerWidth: 890, innerHeight: 626, visualViewport: { scale: 1 } },
    wbState: { lastLayoutState: { width: 626, height: 890, tier: 'duo-portrait', orientation: 'portrait', posture: 'continuous:h1:v1', isExpanded: false, expFull: 0 }, expandedQuad: null },
    wbHistory: null,
    setTimeout: (fn) => { pendingTimerFn = fn; return ++timerId; },
    clearTimeout: () => { pendingTimerFn = null; },
    requestAnimationFrame: (fn) => fn(),
  };
  // Instrument syncResponsiveLayout wrapper after loading
  vm.createContext(ctx);
  vm.runInContext(schedMatch[0], ctx);
  const origSync = ctx.syncResponsiveLayout;
  ctx.syncResponsiveLayout = (force, fromVv) => {
    syncCalls.push({ force: !!force, fromVv: !!fromVv });
    return origSync(force, fromVv);
  };

  // orientationchange sets forceRebuild=true (180ms), then trailing window.resize sets forceRebuild=false (120ms)
  ctx.scheduleLayoutSync(true, 180, 'orientation');
  ctx.scheduleLayoutSync(false, 120, 'window');
  assert.ok(pendingTimerFn, 'timer must be scheduled');
  pendingTimerFn();
  assert.deepEqual(syncCalls, [{ force: true, fromVv: false }]);

  // Subsequent standalone window.resize must NOT stay stuck at force=true
  ctx.scheduleLayoutSync(false, 120, 'window');
  pendingTimerFn();
  assert.deepEqual(syncCalls, [
    { force: true, fromVv: false },
    { force: false, fromVv: false },
  ]);
});
