import { expect, test } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { POLLUTANTS, formatValue } from '../src/airNow.js';

// Exercise real Python handlers against CI-only Silver data. Independent
// expected values in that script make a wrong backend mean fail this suite.
const contract = JSON.parse(execFileSync('python3', ['../scripts/quality/accuracy_contract.py'], { encoding: 'utf8' }));

test('all five instruments display independently verified hourly means and export them', async ({ page }) => {
  expect(contract.synthetic_ci_only).toBe(true);
  // The contract's hourly mean starts at 07:00 UTC, so it is the last full hour at 08:10 UTC.
  await page.clock.install({ time: new Date('2026-10-07T08:10:00Z') });
  await page.route('**/air-quality/**', async route => {
    const url = new URL(route.request().url());
    const item = contract.instruments[url.searchParams.get('instrument')];
    const json = url.pathname.endsWith('/timeseries') ? item?.timeseries
      : url.pathname.endsWith('/observations') ? (url.searchParams.get('limit') === '1' ? item?.latest : item?.observations) : null;
    await route.fulfill(json ? { json } : { status: 503, json: { error: 'Unexpected route' } });
  });
  await page.goto('/');
  for (const [id, item] of Object.entries(contract.instruments)) {
    const pollutant = POLLUTANTS.find(p => p.id === id);
    const row = page.locator('.an-b-row').filter({ has: page.getByRole('heading', { name: pollutant.name, exact: true }) });
    await expect(row.locator('.an-num')).toHaveText(formatValue(Number(item.expectedMean), pollutant.decimals));
  }
  await page.goto('/observations');
  for (const [id, item] of Object.entries(contract.instruments)) {
    await page.getByLabel('Instrument', { exact: true }).selectOption(id);
    await expect(page.getByLabel('Measurement', { exact: true })).toHaveValue(item.column);
    const button = page.getByRole('button', { name: 'Download chart data (CSV)' });
    await expect(button).toBeEnabled();
    const downloadPromise = page.waitForEvent('download');
    await button.click();
    const csv = await readFile(await (await downloadPromise).path(), 'utf8');
    expect(csv.split('\n').find(line => line.startsWith('2026-10-07T07:00:00.000Z,'))?.split(',')[2]).toBe(String(Number(item.expectedMean)));
  }
});

test('a mismatched backend response never plots values under the selected instrument', async ({ page }) => {
  await page.route('**/air-quality/**', route => route.fulfill({ json: contract.instruments['NO2-CAPS'].timeseries }));
  await page.goto('/observations');
  await expect(page.getByText('The response does not match the selected instrument and measurement.')).toBeVisible();
  await expect(page.locator('.chart svg')).toHaveCount(0);
});
