import { expect, test } from '@playwright/test';
import { readFile } from 'node:fs/promises';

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
