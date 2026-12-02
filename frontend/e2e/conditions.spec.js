import { expect, test } from '@playwright/test';
import { readFile } from 'node:fs/promises';
import { Buffer } from 'node:buffer';

const instruments = {
  'BC-MA200': { name: 'Black carbon', columns: ['IR BCc', 'IR BC1'], value: '120' },
  'CO2-LICOR': { name: 'Carbon dioxide', columns: ['CO2_(umol_mol-1)', 'H2O_(mmol_mol-1)', 'CO2_Absorption'], value: '420' },
  'NEPH-PM25': { name: 'Fine particles', columns: ['PM2.5 (µg/m³)', 'BScat (10^-4 m^-1)'], value: '5.123' },
  'NO2-CAPS': { name: 'Nitrogen dioxide', columns: ['Concentration', 'Loss', 'Span', 'LastBaseline', 'HHMMSS'], value: '10.255' },
  SMPS: { name: 'Particle number', columns: ['Total Concentration (#/cm³)', 'Geo. Std. Dev'], value: '5497.34' },
};

async function mockApi(page, { missingBlackCarbon = false, no2Error = false, uploadError = false, siteWeather = null, readingValues = {}, readingWait = {}, seriesWait, chartSeries } = {}) {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/air-quality/**', async route => {
    const url = new URL(route.request().url());
    const id = url.searchParams.get('instrument');
    const instrument = instruments[id];
    if (url.pathname.endsWith('/summary') && url.searchParams.get('view') === 'weather') {
      await route.fulfill({ json: { weather: siteWeather, source: 'Open-Meteo' } });
      return;
    }
    if (url.pathname.endsWith('/summary') && url.searchParams.get('view') === 'latest-upload') {
      await route.fulfill(uploadError ? { status: 503, json: { error: 'Upload information unavailable' } }
        : { json: { instrument_id: 'NO2-CAPS', uploaded_at: '2026-10-07T07:10:00+00:00', upload_rows: 128, upload_bytes: 2048 } });
      return;
    }
    if (url.pathname.endsWith('/observations') && instrument) {
      if (url.searchParams.get('limit') === '1' && readingWait[id]) await (typeof readingWait[id] === 'function' ? readingWait[id]() : readingWait[id]);
      if (id === 'BC-MA200' && missingBlackCarbon) {
        await route.fulfill({ status: 404, json: { error: 'Records not found' } });
        return;
      }
      if (id === 'NO2-CAPS' && no2Error) {
        await route.fulfill({ status: 503, json: { error: 'Temporarily unavailable' } });
        return;
      }
      const count = Number(url.searchParams.get('limit'));
      const rows = Array.from({ length: count }, (_, index) => ({
        row_key: `${id}-${index}`,
        timestamp: `2026-10-07 00:06:${String(59 - index).padStart(2, '0')}`,
        timestamp_iso: `2026-10-07T07:06:${String(59 - index).padStart(2, '0')}${id === 'NO2-CAPS' ? '' : '+00:00'}`,
        values: { [instrument.columns[0]]: readingValues[id] ?? instrument.value, HHMMSS: '000659' },
        status: 'normal',
      }));
      await route.fulfill({ json: { instrument_id: id, columns: instrument.columns, rows } });
      return;
    }
    if (url.pathname.endsWith('/timeseries') && instrument) {
      if (seriesWait) await seriesWait();
      // Include a legacy HHMMSS option: the public UI must still hide it.
      await route.fulfill({ json: {
        instrument_id: id,
        measurement: url.searchParams.get('measurement') || instrument.columns[0], measurements: instrument.columns,
        bucket_minutes: Number(url.searchParams.get('bucket_minutes') || 60),
        series: chartSeries?.(url.searchParams) ?? [{ t: '2026-10-07T07:00:00Z', v: 9000 }],
      } });
      return;
    }
    // The public page must not depend on the slow inventory summary.
    await route.fulfill({ status: 503, json: { error: 'Unexpected API route' } });
  });
  return errors;
}

test('chart defaults to 14 days and zoom requests 15-minute aggregates before resetting', async ({ page }) => {
  const requests = [];
  await page.clock.install({ time: new Date('2026-11-15T21:35:00Z') });
  await mockApi(page);
  await page.route('**/air-quality/v1/timeseries?**', route => {
    requests.push(new URL(route.request().url()).searchParams);
    return route.fallback();
  });
  await page.goto('/observations');
  await expect(page.getByText('Last 14 days', { exact: true })).toBeVisible();
  expect(Date.parse(requests[0].get('end')) + 1 - Date.parse(requests[0].get('start'))).toBe(14 * 86400000);
  await page.getByRole('button', { name: 'Zoom in' }).click();
  await page.locator('.chart-plot').dispatchEvent('wheel', { ctrlKey: true, deltaY: -90, clientX: 450 });
  await expect(page.getByText('15-minute averages', { exact: true })).toBeVisible();
  const query = requests.at(-1);
  expect(query.get('bucket_minutes')).toBe('15');
  expect(Date.parse(query.get('end')) - Date.parse(query.get('start'))).toBeLessThan(4 * 86400000);
  await page.getByRole('button', { name: 'Reset zoom' }).click();
  await expect(page.getByText('Hourly averages', { exact: true })).toBeVisible();
  expect(requests.at(-1).get('start')).toBe(requests[0].get('start'));
});

test('chart zoom stays under the pointer, keeps gaps, and exports only real averages', async ({ page }) => {
  const hour = 3600000;
  const week = 7 * 24 * hour;
  const start = Date.parse('2026-11-01T22:00:00Z');
  const sample = (offset, v) => ({ t: new Date(start + offset * hour).toISOString(), v });
  const hourly = [sample(72, 2001.2345), sample(73, 2002), sample(150, 2010), sample(151, 2020), sample(192, 12)];
  const quarterHourly = [sample(150, 2010.123456), sample(150.25, 2011.654321), sample(151.25, 2020.987654)];
  const queries = [];
  let releaseZoom;
  const pendingZoom = new Promise(resolve => { releaseZoom = resolve; });
  await page.clock.install({ time: new Date('2026-11-15T21:35:00Z') });
  const errors = await mockApi(page, {
    seriesWait: () => queries.length === 2 ? pendingZoom : undefined,
    chartSeries: query => (query.get('bucket_minutes') === '15' ? quarterHourly : hourly)
      .filter(({ t }) => Date.parse(t) >= Date.parse(query.get('start')) && Date.parse(t) <= Date.parse(query.get('end'))),
  });
  await page.route('**/air-quality/v1/timeseries?**', route => {
    queries.push(new URL(route.request().url()).searchParams);
    return route.fallback();
  });

  await page.goto('/observations');
  const zoomOut = page.getByRole('button', { name: 'Zoom out' });
  const zoomIn = page.getByRole('button', { name: 'Zoom in' });
  const chartCsv = page.getByRole('button', { name: 'Chart CSV', exact: true });
  const plot = page.locator('.chart-plot');
  const bounds = plot.locator('[data-chart-plot-bounds]');
  await expect(bounds).toBeAttached();
  await expect(plot.getByText('11-13 00:00', { exact: true })).toBeVisible();
  await plot.scrollIntoViewIfNeeded();
  await expect(zoomOut).toBeDisabled();
  expect((await zoomOut.boundingBox()).x).toBeLessThan((await zoomIn.boundingBox()).x);
  await expect(plot.locator('.chart-isolated-point')).toHaveCount(1);
  const renderedPath = await plot.locator('.recharts-line-curve').getAttribute('d');
  expect(renderedPath.match(/M/g)).toHaveLength(3);
  const before = await plot.boundingBox();
  const area = await bounds.boundingBox();
  const marker = await plot.locator('.chart-isolated-point').boundingBox();
  // Even though the final observation is on day eight, the axis spans 14 days.
  expect((marker.x + marker.width / 2 - area.x) / area.width).toBeCloseTo(192 / 336, 2);

  const wheel = (box, fraction, deltaY) => plot.dispatchEvent('wheel', {
    ctrlKey: true, deltaY, clientX: box.x + box.width * fraction, clientY: box.y + box.height / 2,
  });
  await wheel(area, 0.75, -90);
  await expect.poll(() => queries.length).toBe(2);
  await expect(page.getByRole('status').filter({ hasText: 'Refreshing measurements' })).toBeVisible();
  await expect(chartCsv).toBeDisabled();
  expect(await plot.boundingBox()).toEqual(before);
  expect(Math.abs(Date.parse(queries[1].get('start')) - (start + 0.75 * week))).toBeLessThanOrEqual(hour);
  releaseZoom();
  await expect(chartCsv).toBeEnabled();

  const zoomedArea = await bounds.boundingBox();
  await plot.dispatchEvent('wheel', { deltaY: -100, clientX: zoomedArea.x, clientY: zoomedArea.y });
  for (let i = 0; i < 8; i++) await wheel(zoomedArea, 0.25, -10);
  await expect(page.getByText('15-minute averages', { exact: true })).toBeVisible();
  expect(queries).toHaveLength(3);
  const quarterSpan = Date.parse(queries[2].get('end')) + 1 - Date.parse(queries[2].get('start'));
  expect(quarterSpan).toBeGreaterThanOrEqual(week / 2);
  expect(quarterSpan).toBeLessThanOrEqual(week / 2 + hour / 4);
  await expect(chartCsv).toBeEnabled();
  const dot = await plot.locator('.chart-isolated-point').boundingBox();
  await page.mouse.move(dot.x + dot.width / 2, dot.y + dot.height / 2);
  await expect(plot.getByText('2026-11-08 05:15 UTC', { exact: true })).toBeVisible();
  await expect(plot.getByText('2,020.987654', { exact: true })).toBeVisible();
  const download = page.waitForEvent('download');
  await chartCsv.click();
  expect(await readFile(await (await download).path(), 'utf8'))
    .toBe(['time,' + instruments.SMPS.columns[0], ...quarterHourly.map(({ t, v }) => t + ',' + v), ''].join('\n'));

  await zoomOut.click();
  await expect(page.getByText('Hourly averages', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Reset zoom' }).click();
  await expect(page.getByText('Last 14 days', { exact: true })).toBeVisible();
  for (const param of ['instrument', 'start', 'end', 'bucket_minutes']) {
    expect(queries.at(-1).get(param)).toBe(queries[0].get(param));
  }
  await page.setViewportSize({ width: 390, height: 844 });
  const toolbar = page.getByRole('group', { name: 'Chart zoom' });
  expect(await toolbar.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await zoomIn.click();
  await expect(zoomOut).toBeEnabled();
  await expect(chartCsv).toBeEnabled();
  expect(errors).toEqual([]);
});

test('time labels change from 30 to 15 minutes and back without changing average resolution', async ({ page }) => {
  const instant = Date.parse('2026-11-08T12:00:00Z');
  const requests = [];
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.clock.install({ time: new Date('2026-11-15T21:35:00Z') });
  await mockApi(page, {
    chartSeries: query => {
      const interval = Number(query.get('bucket_minutes') || 60);
      return Array.from({ length: 24 * 60 / interval }, (_, i) => ({
        t: new Date(instant + i * interval * 60000).toISOString(), v: 4000 + i / 100,
      })).filter(p => Date.parse(p.t) >= Date.parse(query.get('start')) && Date.parse(p.t) <= Date.parse(query.get('end')));
    },
  });
  await page.route('**/air-quality/v1/timeseries?**', route => {
    requests.push(new URL(route.request().url()).searchParams);
    return route.fallback();
  });

  await page.goto('/observations');
  const plot = page.locator('.chart-plot');
  const axis = plot.locator('.recharts-cartesian-axis-tick-value').filter({ hasText: /^\d{2}:\d{2}$/ });
  const plus = page.getByRole('button', { name: 'Zoom in', exact: true });
  const minus = page.getByRole('button', { name: 'Zoom out', exact: true });
  const csv = page.getByRole('button', { name: 'Chart CSV', exact: true });
  const zoom = async control => {
    await control.click();
    await expect(csv).toBeEnabled();
  };
  const clockSteps = async () => {
    const minutes = (await axis.allTextContents()).map(label => {
      const [hours, mins] = label.split(':').map(Number);
      return hours * 60 + mins;
    });
    return [...new Set(minutes.slice(1).map((m, i) => (m - minutes[i] + 1440) % 1440))];
  };

  for (let i = 0; i < 5; i++) await zoom(plus);
  await expect.poll(clockSteps).toEqual([30]);
  await expect(plot.getByText('00:00', { exact: true })).toBeVisible();
  await expect(page.locator('.chart-caption')).toContainText(/Nov 8.*9, 2026 \(UTC\)/);
  expect(requests.at(-1).get('bucket_minutes')).toBe('15');

  await zoom(plus);
  await expect.poll(clockSteps).toEqual([15]);
  await expect(page.getByText('15-minute averages', { exact: true })).toBeVisible();
  expect(requests.at(-1).get('bucket_minutes')).toBe('15');

  await zoom(minus);
  await expect.poll(clockSteps).toEqual([30]);
  expect(requests.at(-1).get('bucket_minutes')).toBe('15');

  const requestCount = requests.length;
  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(async () => Math.min(...await clockSteps()) >= 60 && (await axis.count()) > 1).toBe(true);
  expect(requests).toHaveLength(requestCount);
  for (let i = 0; i < 4; i++) await zoom(plus);
  await expect(plus).toBeDisabled();
  await expect.poll(clockSteps).toEqual([15]);
  expect(requests.slice(2).every(query => query.get('bucket_minutes') === '15')).toBe(true);
});

test('NO2 aggregation selects concentration and hides the clock field', async ({ page }) => {
  const errors = await mockApi(page);
  await page.goto('/observations');
  await page.locator('.chart-controls select').nth(0).selectOption('NO2-CAPS');
  const selector = page.locator('.chart-controls select').nth(1);
  await expect(selector).toHaveValue('Concentration');
  await expect(selector.locator('option')).toHaveText(['NO₂ concentration (ppb)', 'Loss', 'Span', 'LastBaseline']);
  expect(errors).toEqual([]);
});

test('secondary aggregation choices survive the public dashboard cleanup', async ({ page }) => {
  const errors = await mockApi(page);
  await page.goto('/observations');
  for (const id of ['CO2-LICOR', 'NEPH-PM25', 'SMPS']) {
    await page.locator('.chart-controls select').nth(0).selectOption(id);
    const selector = page.locator('.chart-controls select').nth(1);
    await expect(selector).toHaveValue(instruments[id].columns[0]);
    for (const column of instruments[id].columns) {
      await expect(selector.locator(`option[value="${column}"]`)).toHaveCount(1);
    }
    await selector.selectOption(instruments[id].columns[1]);
    await expect.poll(() => page.locator('.chart-controls select').nth(1).inputValue())
      .toBe(instruments[id].columns[1]);
  }
  expect(errors).toEqual([]);
});

test('public API rewrites use canonical endpoints instead of retired aliases', async () => {
  const config = JSON.parse(await readFile(new URL('../vercel.json', import.meta.url), 'utf8'));
  const rewrites = config.rewrites.filter(rule => rule.source.startsWith('/air-quality/'));
  expect(rewrites.length).toBeGreaterThan(0);
  for (const rule of rewrites) {
    const target = new URL(rule.destination);
    expect(target.protocol).toBe('https:');
    expect(target.pathname).toBe(rule.source);
  }
});

test('Observations pagination uses a forward arrow and the applied filters', async ({ page }) => {
  const errors = await mockApi(page);
  const observationRequests = [];
  await page.route('**/air-quality/v1/observations?**', async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('limit') !== '100') return route.fallback();
    observationRequests.push(url);
    const cursor = Number(url.searchParams.get('cursor'));
    await route.fulfill({ json: {
      instrument_id: 'NO2-CAPS', columns: ['Concentration'], next_cursor: cursor === 0 ? 1 : null,
      rows: [{ row_key: `row-${cursor}`, timestamp: '2026-10-07 00:00:00', values: { Concentration: cursor ? '9.87654321' : '10.123456789' }, status: 'normal' }],
    } });
  });
  await page.goto('/');
  await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Observations', exact: true }).click();
  const nextPage = page.getByRole('button', { name: 'Next Page', exact: true });
  await expect(nextPage).toBeVisible();
  await expect(nextPage.locator('.lucide-arrow-right')).toHaveCount(1);
  await expect(nextPage.locator('.lucide-refresh-cw')).toHaveCount(0);
  // Edited-but-not-applied filter controls must not change a paginated query.
  await page.getByLabel('Start Time (filter)', { exact: true }).fill('2026-10-06T00:00');
  await nextPage.click();
  await expect(page.locator('.review-table tbody')).toContainText('9.87654321');
  expect(observationRequests.at(-1).searchParams.get('cursor')).toBe('1');
  expect(observationRequests.at(-1).searchParams.has('start')).toBe(false);
  expect(errors).toEqual([]);
});

test('changing the Observations instrument clears old rows before the next response', async ({ page }) => {
  await mockApi(page);
  let completeCo2;
  const gate = new Promise(resolve => { completeCo2 = resolve; });
  await page.route('**/air-quality/v1/observations?**', async route => {
    const url = new URL(route.request().url());
    if (url.searchParams.get('instrument') === 'CO2-LICOR' && url.searchParams.get('limit') === '100') await gate;
    return route.fallback();
  });
  await page.goto('/');
  await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Observations', exact: true }).click();
  await expect(page.locator('.review-table tbody')).toContainText('10.255');
  await page.locator('.filter-card select').selectOption('CO2-LICOR');
  await expect(page.locator('.review-table tbody')).not.toContainText('10.255');
  completeCo2();
  await expect(page.locator('.review-table tbody')).toContainText('420');
});

test('Observations refresh only checks the active query and keeps rows visible', async ({ page }) => {
  const requests = [];
  let finishRefresh;
  const pendingRefresh = new Promise(resolve => { finishRefresh = resolve; });
  await mockApi(page);
  // The page also holds the custom chart, which refreshes with it; this test follows the observation rows.
  await page.route('**/air-quality/v1/observations?**', async route => {
    requests.push(new URL(route.request().url()));
    if (requests.length === 2) await pendingRefresh;
    return route.fallback();
  });
  await page.goto('/observations');
  const table = page.locator('.review-table tbody');
  await expect(table).toContainText('10.255');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Refreshing', exact: true })).toBeDisabled();
  await expect(table).toContainText('10.255');
  finishRefresh();
  await expect(page.getByRole('button', { name: 'Refresh', exact: true })).toBeEnabled();
  expect(requests.map(url => [url.pathname, url.searchParams.get('limit')])).toEqual([
    ['/air-quality/v1/observations', '100'], ['/air-quality/v1/observations', '100'],
  ]);
});

test('Observation date filters persist and reach the API with exact UTC boundaries', async ({ page }) => {
  const requests = [];
  await mockApi(page);
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith('/observations')) requests.push(url);
  });
  await page.goto('/observations');
  await expect(page.locator('.review-table tbody')).toContainText('10.255');
  const start = page.getByLabel('Start Time (filter)', { exact: true });
  const end = page.getByLabel('End Time (filter)', { exact: true });
  await start.fill('2026-11-19T22:00');
  await end.fill('2026-11-19T22:10');
  const loaded = page.waitForResponse(response => new URL(response.url()).searchParams.has('start'));
  await page.getByRole('button', { name: 'Load Records', exact: true }).click();
  await loaded;
  await expect(page.getByRole('button', { name: 'Load Records', exact: true })).toBeEnabled();
  await expect(start).toHaveValue('2026-11-19T22:00');
  await expect(end).toHaveValue('2026-11-19T22:10');
  const query = requests.at(-1).searchParams;
  expect(query.get('start')).toBe('2026-11-20T06:00:00.000Z');
  expect(query.get('end')).toBe('2026-11-20T06:10:00.000Z');
  expect(query.get('order')).toBe('asc');
  expect(query.get('cursor')).toBe('0');
});

test('developer menu opens and closes on desktop and mobile, with friendly API URLs', async ({ page }) => {
  await mockApi(page);
  await page.goto('/developers');
  const sidebar = page.locator('#api-docs-nav');
  await expect(sidebar).toBeVisible();
  await page.getByRole('button', { name: 'Hide documentation navigation' }).click();
  await expect(sidebar).not.toBeVisible();
  await page.getByRole('button', { name: 'Open documentation navigation' }).click();
  await expect(sidebar).toBeVisible();
  const origin = new URL(page.url()).origin;
  await expect(page.locator('.api-base-url-row code')).toHaveText(origin);
  await expect(page.locator('.api-portal')).not.toContainText('execute-api');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(sidebar).not.toBeVisible();
  await page.getByRole('button', { name: 'Open documentation navigation' }).click();
  await expect(sidebar).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(sidebar).not.toBeVisible();
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Air Quality Data API', exact: true })).toBeVisible();
});

test('full export explains its actual rows columns and bytes rather than implying chart averages', async ({ page }) => {
  await mockApi(page);
  const csv = Array.from({ length: 146 }, (_, i) => `column_${i}`).join(',') + '\n' + (Array(146).fill('123.45').join(',') + '\n').repeat(3000);
  const size = Buffer.byteLength(csv);
  await page.route('**/air-quality/v1/observations/export?**', route => route.fulfill({ json: {
    instrument_id: 'SMPS', url: 'http://127.0.0.1:4175/ci-only-wide.csv', filename: 'ci-only-wide.csv', rows: 3000, columns: 146, bytes: size,
  } }));
  await page.route('**/ci-only-wide.csv', route => route.fulfill({ body: csv, contentType: 'text/csv', headers: { 'Content-Disposition': 'attachment; filename="ci-only-wide.csv"' } }));
  await page.goto('/observations');
  await expect(page.getByRole('button', { name: 'Refresh', exact: true })).toBeEnabled();
  const downloaded = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Export CSV', exact: true }).click();
  await downloaded;
  await expect(page.getByText(/Prepared 3,000 rows × 146 columns/)).toBeVisible();
  await expect(page.getByText(/Includes all instrument columns and individual observations/)).toBeVisible();
});
