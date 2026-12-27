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
