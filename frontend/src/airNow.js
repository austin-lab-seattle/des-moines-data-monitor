// Pure helpers for the public "Now" page. Everything here is computed from the
// API's hourly sample means; nothing rounds or rewrites stored observations.

export const HOUR_MS = 3600000;
export const HISTORY_DAYS = 14;
const MIN_HISTORY_HOURS = 24;
const GAP_LABEL_HOURS = 6;
const NOT_REPORTING_HOURS = 3;
const TZ = 'America/Los_Angeles';

export const POLLUTANTS = [
  { id: 'SMPS', name: 'Particle number', column: 'Total Concentration (#/cm³)', unit: 'particles/cm³',
    unitShort: 'per cm³', decimals: 0, about: 'All particles the SMPS counts in each cubic centimeter of air.',
    instrument: 'Scanning mobility particle sizer', measures: 'Particle number concentration' },
  { id: 'NEPH-PM25', name: 'Fine particles', column: 'PM2.5 (µg/m³)', unit: 'µg/m³', decimals: 1,
    about: 'PM2.5, particles smaller than 2.5 micrometers.',
    instrument: 'Nephelometer', measures: 'PM2.5, estimated from light scattering' },
  { id: 'NO2-CAPS', name: 'Nitrogen dioxide', column: 'Concentration', unit: 'ppb', decimals: 1,
    about: 'NO2, a gas produced when fuel burns.',
    instrument: 'CAPS NO2 monitor', measures: 'Nitrogen dioxide' },
  { id: 'BC-MA200', name: 'Black carbon', column: 'IR BCc', unit: 'ng/m³', decimals: 0,
    about: 'Soot from burning fuel, measured by light absorption.',
    instrument: 'MA200 aethalometer', measures: 'Black carbon (infrared)' },
  { id: 'CO2-LICOR', name: 'Carbon dioxide', column: 'CO2_(umol_mol-1)', unit: 'ppm', decimals: 0,
    about: 'CO2, released by combustion and by living things.',
    instrument: 'LI-COR CO2 analyzer', measures: 'Carbon dioxide' },
];

export const floorHour = ms => Math.floor(ms / HOUR_MS) * HOUR_MS;

// The public API serves the latest 14 days, starting at the next whole hour.
export function historyWindow(nowMs) {
  const end = floorHour(nowMs);
  return { start: end - HISTORY_DAYS * 24 * HOUR_MS + HOUR_MS, end, now: nowMs };
}

// One slot per completed hour in [start, end). The hour in progress is left out:
// a partial average would be compared with complete ones.
export function hourlyGrid(series, start, end) {
  const byHour = new Map();
  for (const point of series || []) {
    const t = Date.parse(point?.t);
    const v = typeof point?.v === 'number' ? point.v : Number(point?.v);
    if (Number.isFinite(t) && Number.isFinite(v) && t >= start && t < end) byHour.set(floorHour(t), v);
  }
  const values = [];
  for (let t = start; t < end; t += HOUR_MS) values.push(byHour.has(t) ? byHour.get(t) : null);
  return values;
}

const quantile = (sorted, p) => sorted[Math.round(p * (sorted.length - 1))];

export function summarize(values, start) {
  const n = values.length;
  const lastIndex = n - 1;
  let lastReported = -1;
  for (let i = n - 1; i >= 0; i--) if (values[i] !== null) { lastReported = i; break; }
  const value = n ? values[lastIndex] : null;
  const history = values.slice(0, -1).filter(v => v !== null).sort((a, b) => a - b);
  const hourStart = start + lastIndex * HOUR_MS;
  const base = { value, hourStart, history: history.length, lastReported,
    lastReportedHour: lastReported >= 0 ? start + lastReported * HOUR_MS : null };
  if (value === null) {
    const quiet = lastReported < 0 || lastIndex - lastReported >= NOT_REPORTING_HOURS;
    return { ...base, status: quiet ? 'not-reporting' : 'no-reading' };
  }
  if (history.length < MIN_HISTORY_HOURS) return { ...base, status: 'short-history' };
  const below = history.filter(v => v < value).length;
  const equal = history.filter(v => v === value).length;
  const above = history.length - below - equal;
  const p25 = quantile(history, 0.25), p75 = quantile(history, 0.75);
  const min = history[0], max = history.at(-1);
  const status = value < min ? 'lowest' : value > max ? 'highest'
    : value < p25 ? 'lower' : value > p75 ? 'higher' : 'usual';
  return { ...base, status, below, above, min, max, p25, p75,
    rank: Math.min(1, Math.max(0, (below + equal / 2) / history.length)) };
}

export const STATUS_TEXT = {
  lowest: 'Lowest in two weeks', lower: 'Lower than usual', usual: 'Within usual range',
  higher: 'Higher than usual', highest: 'Highest in two weeks',
  'no-reading': 'No reading this hour', 'not-reporting': 'Not reporting', 'short-history': 'Too little history to compare',
};

export const HEADLINE = {
  lowest: 'Lowest in two weeks.', lower: 'Lower than usual.', usual: 'About usual.',
  higher: 'Higher than usual.', highest: 'Highest in two weeks.',
  'no-reading': 'No reading this hour.', 'not-reporting': 'Not reporting.', 'short-history': 'Still collecting.',
};

export function formatValue(value, decimals) {
  if (value === null || !Number.isFinite(value)) return '';
  const text = value.toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
  return text.replace(/^-(?=[\d.,]*[1-9])/, '−').replace(/^-/, '');
}

const pacific = (ms, options) => new Date(ms).toLocaleString('en-US', { timeZone: TZ, ...options });
export const dayLabel = ms => pacific(ms, { month: 'short', day: 'numeric' });
export const longDay = ms => pacific(ms, { weekday: 'long', month: 'long', day: 'numeric' });
export const hourLabel = ms => pacific(ms, { hour: 'numeric' });
export const clockLabel = ms => pacific(ms, { hour: 'numeric', minute: '2-digit' });

// "1 to 2 PM", "11 AM to 12 PM"
export function hourRange(startMs) {
  const [a, am] = hourLabel(startMs).split(' ');
  const [b, bm] = hourLabel(startMs + HOUR_MS).split(' ');
  return am === bm ? `${a} to ${b} ${bm}` : `${a} ${am} to ${b} ${bm}`;
}

export function sameDay(a, b) {
  return pacific(a, { year: 'numeric', month: 'numeric', day: 'numeric' }) === pacific(b, { year: 'numeric', month: 'numeric', day: 'numeric' });
}

export function readingStamp(ms, nowMs) {
  return sameDay(ms, nowMs) ? clockLabel(ms) : `${dayLabel(ms)}, ${clockLabel(ms)}`;
}

export function gaps(values, minHours = GAP_LABEL_HOURS) {
  const out = [];
  let from = null;
  values.forEach((v, i) => {
    if (v === null && from === null) from = i;
    if (v !== null && from !== null) { if (i - from >= minHours) out.push([from, i - 1]); from = null; }
  });
  if (from !== null && values.length - from >= minHours) out.push([from, values.length - 1]);
  return out;
}

export function peakIndex(values) {
  let peak = -1;
  values.forEach((v, i) => { if (v !== null && (peak < 0 || v > values[peak])) peak = i; });
  return peak;
}

export function lede(pollutant, summary, start) {
  const since = pacific(start, { month: 'long', day: 'numeric' });
  if (summary.value === null) return `${pollutant.name} has no hourly average for ${hourRange(summary.hourStart)}.`;
  const opening = `${pollutant.name} averaged ${formatValue(summary.value, pollutant.decimals)} ${pollutant.unitShort || pollutant.unit} from ${hourRange(summary.hourStart)}`;
  const hours = `${summary.history.toLocaleString('en-US')} hourly averages since ${since}`;
  const share = count => Math.floor((100 * count) / summary.history);
  switch (summary.status) {
    case 'lowest': return `${opening}, lower than all ${hours}.`;
    case 'highest': return `${opening}, higher than all ${hours}.`;
    case 'lower': return `${opening}, lower than ${share(summary.above)} percent of the ${hours}.`;
    case 'higher': return `${opening}, higher than ${share(summary.below)} percent of the ${hours}.`;
    case 'usual': return `${opening}, in the middle half of the ${hours}.`;
    default: return `${opening}. There is not yet enough history to compare it.`;
  }
}

const csvCell = value => /[",\n]/.test(value) ? `"${value.replaceAll('"', '""')}"` : value;

// Hourly means exactly as the API returned them, one column per pollutant.
export function hourlyCsv(rows, start) {
  const header = ['hour_start_utc', 'hour_start_pacific', ...rows.map(r => `${r.pollutant.id} ${r.pollutant.column} (${r.pollutant.unit}) hourly mean`)];
  const length = Math.max(0, ...rows.map(r => r.values.length));
  const lines = [header.map(csvCell).join(',')];
  for (let i = 0; i < length; i++) {
    const t = start + i * HOUR_MS;
    const local = pacific(t, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    lines.push([new Date(t).toISOString().replace('.000Z', 'Z'), local, ...rows.map(r => r.values[i] === null || r.values[i] === undefined ? '' : String(r.values[i]))].map(csvCell).join(','));
  }
  return `${lines.join('\n')}\n`;
}
