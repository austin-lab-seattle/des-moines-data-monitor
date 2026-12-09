import { expect, test } from '@playwright/test';
import { readFile } from 'node:fs/promises';
import { SMPS_BELOW_20_NM } from '../src/observationsMeta.js';

const HOUR = 3600000;
const DAY = 24 * HOUR;
const NOW = new Date('2026-11-15T21:35:00Z');
const measurements = {
  SMPS: ['Total Concentration (#/cm³)', 'Median (nm)', 'Geo. Std. Dev', SMPS_BELOW_20_NM],
  'NEPH-PM25': ['PM2.5 (µg/m³)'],
  'NO2-CAPS': ['Concentration', 'Loss', 'Span', 'LastBaseline', 'HHMMSS'],
  'BC-MA200': ['IR BCc', 'IR BC1'],
  'CO2-LICOR': ['CO2_(umol_mol-1)'],
};
const readings = { SMPS: '4.54308e+3', 'NEPH-PM25': '5.123', 'NO2-CAPS': '10.255', 'BC-MA200': '120', 'CO2-LICOR': '420' };

async function mockApi(page, { series = () => [], rowsFor, exportBody, rowWait } = {}) {
  const errors = [];
  const requests = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/air-quality/**', async route => {
    const url = new URL(route.request().url());
    const id = url.searchParams.get('instrument');
    requests.push(url);
    if (url.pathname.endsWith('/timeseries') && measurements[id]) {
      const measurement = url.searchParams.get('measurement') || measurements[id][0];
      return route.fulfill({ json: { instrument_id: id, measurement, measurements: measurements[id], bucket_minutes: Number(url.searchParams.get('bucket_minutes') || 60), series: series(url.searchParams, id) } });
    }
    if (url.pathname.endsWith('/observations/export')) {
      return route.fulfill(exportBody ? { json: exportBody } : { status: 404, json: { error: 'Not found' } });
    }
    if (url.pathname.endsWith('/observations') && measurements[id]) {
      if (rowWait?.[id] && url.searchParams.get('limit') === '100') await rowWait[id];
      const cursor = Number(url.searchParams.get('cursor') || 0);
      const rows = rowsFor ? rowsFor(id, cursor, url.searchParams) : [{ row_key: `${id}-${cursor}`, timestamp_iso: '2026-11-15T21:06:59Z', status: 'normal', values: { [measurements[id][0]]: readings[id] } }];
      return route.fulfill({ json: { instrument_id: id, columns: measurements[id], rows, next_cursor: cursor === 0 ? 1 : null } });
    }
    if (url.pathname.endsWith('/access-requests')) {
      return route.fulfill({ json: { message: 'Check your email for the verification link.' } });
    }
    return route.fulfill({ status: 503, json: { error: 'Unexpected API route' } });
  });
  return { errors, requests };
}
const seriesRequests = requests => requests.filter(u => u.pathname.endsWith('/timeseries'));
const readingRequests = requests => requests.filter(u => u.pathname.endsWith('/observations') && u.searchParams.get('limit') === '100');

test('Observations opens on the public 14 days, hourly, with the API measurement list', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { errors, requests } = await mockApi(page);
  await page.goto('/observations');
  await expect(page.getByRole('heading', { level: 1, name: 'Observations' })).toBeVisible();
  await expect(page.getByText('Showing hourly averages')).toBeVisible();
  const first = seriesRequests(requests)[0].searchParams;
  expect(first.get('bucket_minutes')).toBe('60');
  expect(first.get('measurement')).toBe('Total Concentration (#/cm³)');
  expect(Date.parse(first.get('end')) + 1 - Date.parse(first.get('start'))).toBe(14 * DAY);
  await page.getByLabel('Instrument', { exact: true }).selectOption('NO2-CAPS');
  const measurement = page.getByLabel('Measurement', { exact: true });
  await expect(measurement).toHaveValue('Concentration');
  await expect(measurement.locator('option')).toHaveText(['NO₂ concentration (ppb)', 'Loss', 'Span', 'LastBaseline']);
  expect(errors).toEqual([]);
});

test('SMPS can chart the aggregated concentration below 20 nm', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { requests } = await mockApi(page, {
    series: q => q.get('measurement') === SMPS_BELOW_20_NM
      ? [{ t: '2026-11-14T12:00:00Z', v: 12.345, n: 60 }]
      : [],
  });
  await page.goto('/observations');
  const measurement = page.getByLabel('Measurement', { exact: true });
  await expect(measurement).toHaveValue('Total Concentration (#/cm³)');
  await measurement.selectOption(SMPS_BELOW_20_NM);
  await expect(page.getByText('Estimated over the measured size range.', { exact: false })).toBeVisible();
  await expect(page.locator('.isolated-point')).toHaveCount(1);
  expect(seriesRequests(requests).at(-1).searchParams.get('measurement')).toBe(SMPS_BELOW_20_NM);
});

test('zoom fetches 15-minute averages and reset restores the full window', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { requests } = await mockApi(page);
  await page.goto('/observations');
  await expect(page.getByText('Showing hourly averages')).toBeVisible();
  const zoomIn = page.getByRole('button', { name: 'Zoom in' });
  await zoomIn.click();
  await expect(page.getByRole('button', { name: 'Zoom out' })).toBeEnabled();
  await zoomIn.click();
  await expect(page.getByText('Showing 15-minute averages')).toBeVisible();
  const zoomed = seriesRequests(requests).at(-1).searchParams;
  expect(zoomed.get('bucket_minutes')).toBe('15');
  expect(Date.parse(zoomed.get('end')) - Date.parse(zoomed.get('start'))).toBeLessThanOrEqual(4 * DAY);
  await page.getByRole('button', { name: 'Reset zoom' }).click();
  await expect(page.getByText('Showing hourly averages')).toBeVisible();
  const first = seriesRequests(requests)[0].searchParams, last = seriesRequests(requests).at(-1).searchParams;
  for (const param of ['instrument', 'measurement', 'start', 'end', 'bucket_minutes']) expect(last.get(param)).toBe(first.get(param));
});

test('chart CSV keeps the API means unrounded and lists empty periods', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const start = Date.parse('2026-11-08T05:00:00Z');
  await mockApi(page, { series: () => [{ t: new Date(start).toISOString().replace('.000Z', 'Z'), v: 2001.2345, n: 60 }] });
  await page.goto('/observations');
  await expect(page.locator('.isolated-point')).toHaveCount(1);
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download chart data (CSV)' }).click();
  const csv = (await readFile(await (await download).path(), 'utf8')).trim().split('\n');
  expect(csv[0]).toBe('start_utc,start_pacific,"Total Concentration (#/cm³)",readings');
  expect(csv).toHaveLength(14 * 24 + 1);
  expect(csv).toContain('2026-11-08T05:00:00.000Z,"2026-11-07 21:00 PST",2001.2345,60');
  await expect(page.getByText('Downloaded 336 hourly averages, including empty periods.')).toBeVisible();
});

test('negative black carbon is drawn at zero while the numbers stay signed', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockApi(page, { series: (q, id) => id === 'BC-MA200' ? [{ t: '2026-11-14T05:00:00Z', v: -90, n: 120 }, { t: '2026-11-14T06:00:00Z', v: 30, n: 120 }] : [] });
  await page.goto('/observations');
  await page.getByLabel('Instrument', { exact: true }).selectOption('BC-MA200');
  await expect(page.getByText('Negative black carbon averages are drawn at zero.')).toBeVisible();
  await page.getByText('Show the numbers').click();
  await expect(page.locator('.tbl-scroll tbody')).toContainText('-90');
  await expect(page.locator('.summary')).toContainText('1 is below zero, shown as reported in the numbers and drawn at zero.');
});

test('full export reports readings, columns and size', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockApi(page, { exportBody: { instrument_id: 'SMPS', url: 'http://127.0.0.1:4175/ci-only.csv', filename: 'ci-only.csv', rows: 3000, columns: 146, bytes: 2 * 1048576 } });
  await page.route('**/ci-only.csv', route => route.fulfill({ body: 'a\n1\n', contentType: 'text/csv', headers: { 'Content-Disposition': 'attachment; filename="ci-only.csv"' } }));
  await page.goto('/observations');
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download all columns (CSV)' }).click();
  await download;
  await expect(page.getByText(/Prepared 3,000 readings with 146 columns \(2\.0 MB\)\. Every instrument column and individual reading is included/)).toBeVisible();
});

test('readings page, change order and use the exact filter times', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { requests } = await mockApi(page);
  await page.goto('/observations');
  await expect(page.locator('.readings tbody')).toContainText('4,543.08');
  let q = readingRequests(requests).at(-1).searchParams;
  expect([q.get('order'), q.get('cursor'), q.has('start')]).toEqual(['desc', '0', false]);
  await page.getByRole('button', { name: 'Older readings' }).click();
  await expect.poll(() => readingRequests(requests).at(-1).searchParams.get('cursor')).toBe('1');
  await page.getByLabel('Order').selectOption('asc');
  await expect.poll(() => readingRequests(requests).at(-1).searchParams.get('order')).toBe('asc');
  expect(readingRequests(requests).at(-1).searchParams.get('cursor')).toBe('0');
  await page.getByLabel('From (Pacific)').fill('2026-11-14T22:00');
  await page.getByLabel('To (Pacific)').fill('2026-11-14T22:10');
  await page.getByRole('button', { name: 'Show', exact: true }).click();
  await expect.poll(() => readingRequests(requests).at(-1).searchParams.get('start')).toBe('2026-11-15T06:00:00.000Z');
  q = readingRequests(requests).at(-1).searchParams;
  expect([q.get('end'), q.get('order'), q.get('cursor')]).toEqual(['2026-11-15T06:10:00.000Z', 'asc', '0']);
  await expect(page.getByLabel('From (Pacific)')).toHaveValue('2026-11-14T22:00');
});

test('an out-of-window start is refused with the public limit', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockApi(page);
  await page.goto('/observations');
  await page.getByLabel('From (Pacific)').fill('2026-10-01T00:00');
  await page.getByRole('button', { name: 'Show', exact: true }).click();
  await expect(page.getByText(/Public data starts .* Full history requires approved Team Console access\./)).toBeVisible();
});

test('changing the instrument clears old rows before the next response', async ({ page }) => {
  await page.clock.install({ time: NOW });
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await mockApi(page, { rowWait: { 'CO2-LICOR': gate } });
  await page.goto('/observations');
  await expect(page.locator('.readings tbody')).toContainText('4,543.08');
  await page.getByLabel('Instrument', { exact: true }).selectOption('CO2-LICOR');
  await expect(page.locator('.readings tbody')).not.toContainText('4,543.08');
  release();
  await expect(page.locator('.readings tbody')).toContainText('420');
});

test('Developers lists every endpoint and builds snippets from the chosen options', async ({ page }) => {
  const { errors } = await mockApi(page);
  await page.goto('/developers');
  const origin = new URL(page.url()).origin;
  await expect(page.locator('.baseurl code')).toHaveText(origin);
  await expect(page.locator('main')).not.toContainText('execute-api');
  for (const title of ['Dashboard summary', 'Time series', 'Observations', 'Observation export']) {
    await expect(page.getByRole('heading', { level: 3, name: title })).toBeVisible();
  }
  await expect(page.locator('.limit-grid dd')).toHaveText(['30', '5,000', '20']);
  await page.getByRole('tab', { name: 'Time series' }).click();
  await page.locator('.example-controls').getByLabel('Instrument').selectOption('NO2-CAPS');
  const measurement = page.locator('.example-controls').getByLabel('Measurement');
  await expect(measurement.locator('option')).toHaveText(['NO₂ concentration (ppb)', 'Loss', 'Span', 'LastBaseline']);
  await measurement.selectOption('Loss');
  await expect(page.locator('.example-shell pre')).toContainText('"measurement": "Loss"');
  await page.getByRole('tab', { name: 'R', exact: true }).click();
  await expect(page.locator('.example-shell pre')).toContainText('library(httr)');
  await page.getByRole('link', { name: 'Usage limits' }).click();
  await expect(page).toHaveURL(/#limits$/);
  expect(errors).toEqual([]);
});

test('an API key request posts the existing contract', async ({ page }) => {
  await mockApi(page);
  await page.goto('/developers');
  const posted = page.waitForRequest(r => r.url().endsWith('/air-quality/v1/access-requests') && r.method() === 'POST');
  await page.getByLabel('Name').fill('Ada Researcher');
  await page.getByLabel('Work email').fill('ada@example.edu');
  await page.getByLabel('Organization').fill('UW');
  await page.getByLabel('How you will use the data').fill('Compare with traffic counts.');
  await page.getByRole('button', { name: 'Send request' }).click();
  expect(JSON.parse((await posted).postData())).toEqual({ name: 'Ada Researcher', email: 'ada@example.edu', organization: 'UW', use_case: 'Compare with traffic counts.' });
  await expect(page.getByText('Check your email for the verification link.')).toBeVisible();
});

test('Observations and Developers fit tablet and phone widths', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockApi(page);
  for (const width of [768, 390]) {
    await page.setViewportSize({ width, height: 900 });
    for (const path of ['/observations', '/developers']) {
      await page.goto(path);
      await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      const brand = page.locator('.an-mark');
      expect(await brand.evaluate(el => el.getBoundingClientRect().height)).toBeLessThan(40);
    }
  }
});

test('Observations says nothing during a routine rebuild and names a failed update', async ({ page }) => {
  await page.clock.install({ time: NOW });
  let freshness = 'refreshing';
  await mockApi(page);
  await page.route('**/air-quality/v1/timeseries?**', async route => {
    const url = new URL(route.request().url());
    const id = url.searchParams.get('instrument');
    await route.fulfill({
      json: { instrument_id: id, measurement: url.searchParams.get('measurement'), measurements: measurements[id], bucket_minutes: Number(url.searchParams.get('bucket_minutes')), series: [] },
      headers: { 'X-Data-Freshness': freshness, 'X-Data-Generated-At': '2026-11-15T21:05:00+00:00' },
    });
  });
  await page.goto('/observations');
  await expect(page.getByText('Showing hourly averages')).toBeVisible();
  await expect(page.locator('main')).not.toContainText(/last published|being prepared|update failed/i);
  freshness = 'failed';
  await page.getByRole('button', { name: 'Refresh' }).click();
  await expect(page.getByText('The latest update failed, so this shows data published at 1:05 PM.')).toBeVisible();
});
