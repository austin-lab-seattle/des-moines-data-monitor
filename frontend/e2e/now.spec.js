import { expect, test } from '@playwright/test';
import { readFile } from 'node:fs/promises';

const HOUR = 3600000;
const NOW = new Date('2026-10-07T07:30:00Z'); // 12:30 AM Pacific; last full hour 06:00 to 07:00 UTC
const columns = {
  'BC-MA200': 'IR BCc', 'CO2-LICOR': 'CO2_(umol_mol-1)', 'NEPH-PM25': 'PM2.5 (µg/m³)', 'NO2-CAPS': 'Concentration', SMPS: 'Total Concentration (#/cm³)',
};

// Hourly means 100, 101, ... for every hour in the request, except the last full hour.
const ramp = (query, last = 105) => {
  const out = [];
  const start = Date.parse(query.get('start'));
  const end = Math.floor(Date.parse(query.get('end')) / HOUR) * HOUR;
  for (let t = start, i = 0; t < end; t += HOUR, i++) out.push({ t: new Date(t).toISOString().replace('.000Z', 'Z'), v: t === end - HOUR ? last : 100 + i, n: 60 });
  return out;
};

async function mockNow(page, { series = q => ramp(q), latest = () => '2026-10-07T07:06:59+00:00', seriesStatus = () => 200, freshness = () => 'ready' } = {}) {
  const errors = [];
  const requests = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/air-quality/**', async route => {
    const url = new URL(route.request().url());
    const id = url.searchParams.get('instrument');
    requests.push(url);
    if (url.pathname.endsWith('/timeseries') && columns[id]) {
      const status = seriesStatus(id, url.searchParams);
      if (status !== 200) return route.fulfill({ status, json: { error: 'CI-only failure' } });
      return route.fulfill({
        json: { instrument_id: id, measurement: url.searchParams.get('measurement'), measurements: [columns[id]], bucket_minutes: 60, series: series(url.searchParams, id) },
        headers: { 'X-Data-Freshness': freshness(id), 'X-Data-Generated-At': '2026-10-07T06:52:00+00:00' },
      });
    }
    if (url.pathname.endsWith('/observations') && columns[id]) {
      const stamp = latest(id);
      if (!stamp) return route.fulfill({ status: 404, json: { error: 'Records not found' } });
      return route.fulfill({ json: { instrument_id: id, columns: [columns[id]], rows: [{ row_key: `${id}-0`, timestamp_iso: stamp, values: { [columns[id]]: '1' } }] } });
    }
    return route.fulfill({ status: 503, json: { error: 'Unexpected API route' } });
  });
  return { errors, requests };
}

test('the last full hour is ranked against earlier hours and stated plainly', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { errors, requests } = await mockNow(page);
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await expect(page.locator('.an-eyebrow')).toHaveText('SMPS · 11 PM to 12 AM');
  await expect(page.locator('.an-lede')).toHaveText('Particle number averaged 105 per cm³ from 11 PM to 12 AM, lower than 98 percent of the 334 hourly averages since September 23.');
  const row = name => page.locator('.an-b-row').filter({ has: page.getByRole('heading', { name, exact: true }) });
  await expect(row('Fine particles')).toContainText('105.0');
  await expect(page.locator('.an-meta')).toContainText('Compared with previous two weeks');
  await expect(page.locator('body')).not.toContainText(/higher than usual|within usual|lower than usual|near Sea-Tac Airport/i);
  await expect(row('Carbon dioxide').locator('.an-num')).toHaveText('105');
  await expect(page.locator('.an-stamp')).toHaveText('Latest reading 12:06 AM');
  await expect(page.locator('.an-inst tbody tr')).toHaveCount(5);
  await expect(page.locator('.an-inst tbody')).not.toContainText('No data');
  const series = requests.filter(url => url.pathname.endsWith('/timeseries'));
  expect(series).toHaveLength(5);
  for (const url of series) {
    expect(url.searchParams.get('bucket_minutes')).toBe('60');
    expect(url.searchParams.get('start')).toBe('2026-09-23T08:00:00.000Z');
    expect(url.searchParams.get('measurement')).toBe(columns[url.searchParams.get('instrument')]);
  }
  expect(requests.some(url => url.pathname.endsWith('/summary'))).toBe(false);
  await expect(page.locator('body')).not.toContainText(/healthy|unhealthy|safe|dangerous|cleaner|dirtier/i);
  expect(errors).toEqual([]);
});

test('the pollutant heading stays the same at different percentile ranks', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page, { series: q => ramp(q, 10000) });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await expect(page.locator('.an-lede')).toContainText('higher than all 334 hourly averages');
  await page.unrouteAll();
  await mockNow(page, { series: q => ramp(q, 267) });
  await page.reload();
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await expect(page.locator('.an-lede')).toContainText('in the middle half of the 334 hourly averages');
});

test('CSV holds the API hourly means unrounded with blank missing hours', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page, { series: (q, id) => ramp(q, id === 'NO2-CAPS' ? 2.123456789 : 105).filter((_, i) => id !== 'SMPS' || i !== 3) });
  await page.goto('/');
  await expect(page.locator('.an-inst tbody')).not.toContainText('Loading');
  await expect(page.locator('.an-lede')).toContainText('averaged');
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download hourly averages (CSV)' }).click();
  const csv = (await readFile(await (await download).path(), 'utf8')).trim().split('\n');
  expect(csv[0]).toBe('hour_start_utc,hour_start_pacific,SMPS Total Concentration (#/cm³) (particles/cm³) hourly mean,NEPH-PM25 PM2.5 (µg/m³) (µg/m³) hourly mean,NO2-CAPS Concentration (ppb) hourly mean,BC-MA200 IR BCc (ng/m³) hourly mean,CO2-LICOR CO2_(umol_mol-1) (ppm) hourly mean');
  expect(csv).toHaveLength(336);
  expect(csv[4]).toBe('2026-09-23T11:00:00Z,"09/23/2026, 04:00",,103,103,103,103');
  expect(csv.at(-1)).toBe('2026-10-07T06:00:00Z,"10/06/2026, 23:00",105,105,2.123456789,105,105');
});

test('a stopped instrument and a failed request do not blank the page', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { errors } = await mockNow(page, {
    series: (q, id) => id === 'BC-MA200' ? ramp(q).filter(p => Date.parse(p.t) < Date.parse('2026-10-05T00:00:00Z')) : ramp(q),
    latest: id => id === 'BC-MA200' ? '2026-10-04T23:56:00+00:00' : '2026-10-07T07:06:59+00:00',
    seriesStatus: id => id === 'NO2-CAPS' ? 503 : 200,
  });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  const row = name => page.locator('.an-b-row').filter({ has: page.getByRole('heading', { name, exact: true }) });
  await expect(row('Black carbon')).toContainText('Not reporting');
  await expect(row('Black carbon')).toContainText('Latest reading Oct 4, 4:56 PM');
  await expect(row('Nitrogen dioxide')).toContainText('Could not load');
  await expect(row('Carbon dioxide').locator('.an-num')).toHaveText('105');
  await expect(page.locator('.an-inst tbody tr').filter({ hasText: 'NO2-CAPS' })).toContainText('Could not load');
  await expect(page.locator('.an-inst tbody tr').filter({ hasText: 'BC-MA200' })).toContainText('No data since Oct 4');
  expect(errors).toEqual([]);
});

test('a slow instrument does not hold back the others', async ({ page }) => {
  await page.clock.install({ time: NOW });
  let release;
  const waiting = new Promise(resolve => { release = resolve; });
  await mockNow(page);
  await page.route('**/air-quality/v1/timeseries?**', async route => {
    if (new URL(route.request().url()).searchParams.get('instrument') === 'SMPS') await waiting;
    return route.fallback();
  });
  await page.goto('/');
  const row = name => page.locator('.an-b-row').filter({ has: page.getByRole('heading', { name, exact: true }) });
  await expect(row('Carbon dioxide').locator('.an-num')).toHaveText('105');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await expect(page.locator('.an-lede')).toHaveText('Loading the latest hourly averages.');
  release();
  await expect(page.locator('.an-lede')).toContainText('averaged');
});

test('refresh runs every five minutes, pauses while hidden and keeps values after a failure', async ({ page }) => {
  await page.clock.install({ time: NOW });
  let reads = 0, fail = false;
  await mockNow(page, { seriesStatus: id => { if (id === 'NO2-CAPS') reads++; return id === 'NO2-CAPS' && fail ? 503 : 200; } });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await expect.poll(() => reads).toBe(1);
  await page.clock.fastForward(60000);
  expect(reads).toBe(1);
  fail = true;
  await page.clock.fastForward(240001);
  const no2Status = page.locator('.an-inst tbody tr').filter({ hasText: 'NO2-CAPS' });
  await expect(no2Status).toContainText('Refresh failed');
  const row = page.locator('.an-b-row').filter({ has: page.getByRole('heading', { name: 'Nitrogen dioxide', exact: true }) });
  await expect(row.locator('.an-num')).toHaveText('105.0');
  const afterFailure = reads;
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.clock.fastForward(900000);
  expect(reads).toBe(afterFailure);
  fail = false;
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await expect(no2Status).toContainText('Reporting');
});

test('one transient error recovers on retry without a notice', async ({ page }) => {
  await page.clock.install({ time: NOW });
  let failures = 0;
  await mockNow(page, { seriesStatus: id => id === 'NO2-CAPS' && failures++ === 0 ? 503 : 200 });
  await page.goto('/');
  const row = page.locator('.an-b-row').filter({ has: page.getByRole('heading', { name: 'Nitrogen dioxide', exact: true }) });
  await expect(row.locator('.an-num')).toHaveText('105.0');
  await expect(page.locator('.an-inst tbody tr').filter({ hasText: 'NO2-CAPS' })).toContainText('Reporting');
  expect(failures).toBe(2);
});

test('phone width keeps everything on screen and the headline wraps', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const lines = await page.getByRole('heading', { level: 1 }).evaluate(el => Math.round(el.getBoundingClientRect().height / parseFloat(getComputedStyle(el).fontSize)));
  expect(lines).toBeGreaterThanOrEqual(2);
});

test('the desktop headline fills the width without overflowing', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await page.evaluate(() => document.fonts.ready);
  await expect.poll(() => page.getByRole('heading', { level: 1 }).evaluate(h => {
    const span = h.firstElementChild.getBoundingClientRect().width;
    return span <= h.clientWidth && span > h.clientWidth * 0.95;
  })).toBe(true);
});

test('navigation reaches Observations and Developers, and aircraft URLs stay closed', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { errors } = await mockNow(page);
  await page.goto('/');
  await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Observations' }).click();
  await expect(page).toHaveURL(/\/observations$/);
  await expect(page.getByRole('heading', { level: 1, name: 'Observations' })).toBeVisible();
  await expect(page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Observations' })).toHaveAttribute('aria-current', 'page');
  await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Now' }).click();
  await expect(page).toHaveURL(/\/$/);
  await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Developers' }).click();
  await expect(page).toHaveURL(/\/developers$/);
  for (const path of ['/aircraft', '/lab/aircraft']) {
    await page.goto(path);
    await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
    await expect(page.locator('.flights-map')).toHaveCount(0);
    await expect(page.getByRole('navigation', { name: 'Main' })).not.toContainText('Aircraft');
  }
  expect(errors).toEqual([]);
});

test('tabs switch the two-week chart by keyboard', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.goto('/');
  const tab = page.getByRole('tab', { name: 'Particle number' });
  await expect(tab).toHaveAttribute('aria-selected', 'true');
  await tab.focus();
  await page.keyboard.press('ArrowRight');
  await expect(page.getByRole('tab', { name: 'Fine particles' })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByRole('tab', { name: 'Fine particles' })).toBeFocused();
  await expect(page.locator('.an-c-title')).toContainText('Fine particles, hourly average');
  await page.locator('.an-chart').focus();
  await page.keyboard.press('End');
  await expect(page.locator('.an-tip')).toContainText('105.0 µg/m³');
});

test('Observations and Developers share the masthead and fit a phone screen', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.setViewportSize({ width: 390, height: 844 });
  for (const [path, label] of [['/observations', 'Observations'], ['/developers', 'Developers']]) {
    await page.goto(path);
    const nav = page.getByRole('navigation', { name: 'Main' });
    await expect(nav.getByRole('link', { name: label })).toHaveAttribute('aria-current', 'page');
    await expect(page.getByRole('button', { name: /dark theme/i })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }
});

test('the hero moves to the next measurement every five seconds, with no Play or Pause button', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.goto('/');
  const eyebrow = page.locator('.an-eyebrow');
  await expect(eyebrow).toHaveText('SMPS · 11 PM to 12 AM');
  await expect(page.getByRole('button', { name: /^(Play|Pause)$/ })).toHaveCount(0);
  await page.mouse.move(5, 890);
  await page.clock.fastForward(5400);
  await expect(eyebrow).toHaveText('NEPH-PM25 · 11 PM to 12 AM');
  await expect(page.locator('.an-slide')).toHaveAttribute('aria-label', 'Fine particles, 2 of 5');
  // Choosing a dot jumps there; rotation carries on from it.
  await page.getByRole('button', { name: 'Carbon dioxide' }).click();
  await expect(eyebrow).toHaveText('CO2-LICOR · 11 PM to 12 AM');
  await page.mouse.move(5, 890);
  await page.clock.fastForward(5400);
  await expect(eyebrow).toHaveText('SMPS · 11 PM to 12 AM');
});

test('keyboard focus in the hero holds the current measurement', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.goto('/');
  await expect(page.locator('.an-eyebrow')).toHaveText('SMPS · 11 PM to 12 AM');
  await page.mouse.move(5, 890);
  await page.getByRole('button', { name: 'Refresh' }).focus();
  await page.keyboard.press('Tab');
  await expect(page.locator('.an-carousel :focus-visible')).toHaveCount(1);
  await page.clock.fastForward(12000);
  await expect(page.locator('.an-eyebrow')).toHaveText('SMPS · 11 PM to 12 AM');
});

test('the pointer over the hero holds the current measurement', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.goto('/');
  const eyebrow = page.locator('.an-eyebrow');
  await expect(eyebrow).toHaveText('SMPS · 11 PM to 12 AM');
  await page.locator('.an-carousel').hover();
  await page.clock.fastForward(12000);
  await expect(eyebrow).toHaveText('SMPS · 11 PM to 12 AM');
  await page.mouse.move(5, 890);
  await page.clock.fastForward(5400);
  await expect(eyebrow).toHaveText('NEPH-PM25 · 11 PM to 12 AM');
});

test('reduced motion still rotates, without the fade', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.clock.install({ time: NOW });
  await mockNow(page);
  await page.goto('/');
  await expect(page.locator('.an-eyebrow')).toHaveText('SMPS · 11 PM to 12 AM');
  await page.mouse.move(5, 890);
  await page.clock.fastForward(5400);
  await expect(page.locator('.an-eyebrow')).toHaveText('NEPH-PM25 · 11 PM to 12 AM');
  await expect(page.locator('.an-slide.an-fade')).toHaveCount(0);
});

test('Refresh reloads every measurement', async ({ page }) => {
  await page.clock.install({ time: NOW });
  const { requests } = await mockNow(page);
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await expect.poll(() => requests.filter(u => u.pathname.endsWith('/timeseries')).length).toBe(5);
  const before = 5;
  await page.getByRole('button', { name: 'Refresh' }).click();
  await expect.poll(() => requests.filter(u => u.pathname.endsWith('/timeseries')).length).toBe(before + 5);
  await expect(page.getByRole('button', { name: 'Refresh' })).toBeEnabled();
});

test('a routine rebuild shows nothing, and only a failed update is noted in the table', async ({ page }) => {
  await page.clock.install({ time: NOW });
  await mockNow(page, { freshness: id => (id === 'NO2-CAPS' ? 'refreshing' : id === 'CO2-LICOR' ? 'failed' : 'ready') });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('Particle number');
  await expect(page.locator('.an-hero')).not.toContainText(/last published|being prepared|could not refresh/i);
  const status = id => page.locator('.an-inst tbody tr').filter({ hasText: id });
  await expect(status('NO2-CAPS')).toContainText('Reporting');
  await expect(status('CO2-LICOR')).toContainText('Update delayed');
});
