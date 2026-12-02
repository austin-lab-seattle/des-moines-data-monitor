import test from 'node:test';
import assert from 'node:assert/strict';
import { HOUR_MS, gaps, historyWindow, hourRange, hourlyCsv, hourlyGrid, formatValue, lede, peakIndex, POLLUTANTS, summarize } from './airNow.js';

const start = Date.parse('2026-11-18T02:00:00Z');
const hours = (values) => values.map((v, i) => v === null ? null : { t: new Date(start + i * HOUR_MS).toISOString(), v, n: 60 });

test('history window matches the public API limit and ends at the last whole hour', () => {
  const w = historyWindow(Date.parse('2026-12-02T01:34:32Z'));
  assert.equal(new Date(w.start).toISOString(), '2026-11-18T02:00:00.000Z');
  assert.equal(new Date(w.end).toISOString(), '2026-12-02T01:00:00.000Z');
});

test('grid drops the hour in progress and keeps missing hours as null', () => {
  const series = [{ t: '2026-11-18T02:00:00Z', v: 1 }, { t: '2026-11-18T04:00:00Z', v: 3 }, { t: '2026-11-18T05:00:00Z', v: 9 }];
  assert.deepEqual(hourlyGrid(series, start, start + 3 * HOUR_MS), [1, null, 3]);
});

test('status compares the latest complete hour with earlier hours only', () => {
  const values = [...Array.from({ length: 40 }, (_, i) => i + 10), 12];
  const s = summarize(values, start);
  assert.equal(s.status, 'lower');
  assert.equal(s.history, 40);
  assert.equal(s.below, 2);
  assert.equal(s.above, 37);
  assert.ok(s.rank > 0 && s.rank < 0.1);
  assert.equal(summarize([...values.slice(0, -1), 5], start).status, 'lowest');
  assert.equal(summarize([...values.slice(0, -1), 99], start).status, 'highest');
  assert.equal(summarize([...values.slice(0, -1), 30], start).status, 'usual');
});

test('missing latest hour distinguishes a short delay from an instrument that stopped', () => {
  const base = Array.from({ length: 40 }, () => 5);
  assert.equal(summarize([...base, null], start).status, 'no-reading');
  assert.equal(summarize([...base, null, null, null], start).status, 'not-reporting');
  assert.equal(summarize([1, 2, 3], start).status, 'short-history');
});

test('lede states the share of hours and never rounds it up', () => {
  const values = [...Array.from({ length: 30 }, (_, i) => i + 10), 12];
  const s = summarize(values, start);
  const text = lede(POLLUTANTS[0], s, start);
  assert.match(text, /^Particle number averaged 12 per cm³ from /);
  assert.match(text, /lower than 90 percent of the 30 hourly averages since November 17\./);
});

test('values keep sign, use a true minus and never show negative zero', () => {
  assert.equal(formatValue(-1.446, 1), '−1.4');
  assert.equal(formatValue(-0.04, 1), '0.0');
  assert.equal(formatValue(41290.4, 0), '41,290');
});

test('hour ranges read naturally across noon', () => {
  assert.equal(hourRange(Date.parse('2026-12-01T21:00:00Z')), '1 to 2 PM');
  assert.equal(hourRange(Date.parse('2026-12-01T19:00:00Z')), '11 AM to 12 PM');
});

test('gaps and peaks ignore missing hours', () => {
  const values = [1, null, null, null, null, null, null, 4, 2];
  assert.deepEqual(gaps(values), [[1, 6]]);
  assert.equal(peakIndex(values), 7);
});

test('CSV keeps API means unrounded and leaves missing hours blank', () => {
  const csv = hourlyCsv([{ pollutant: POLLUTANTS[2], values: hourlyGrid(hours([2.12345, null]), start, start + 2 * HOUR_MS) }], start);
  const lines = csv.trim().split('\n');
  assert.equal(lines[0], 'hour_start_utc,hour_start_pacific,NO2-CAPS Concentration (ppb) hourly mean');
  assert.equal(lines[1], '2026-11-18T02:00:00Z,"11/17/2026, 18:00",2.12345');
  assert.equal(lines[2], '2026-11-18T03:00:00Z,"11/17/2026, 19:00",');
});
