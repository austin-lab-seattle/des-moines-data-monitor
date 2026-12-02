// Pacific-time helpers shared by the Observations page (from the supplied design).
export const TZ = 'America/Los_Angeles';
export const MINUTE = 60000;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;

const formatter = options => {
  const f = new Intl.DateTimeFormat('en-US', { timeZone: TZ, ...options });
  return { format: t => f.format(t).replace(/[\s\u202f](AM|PM)/g, ' $1'), formatToParts: t => f.formatToParts(t) };
};
export const F = {
  h: formatter({ hour: 'numeric' }),
  hm: formatter({ hour: 'numeric', minute: '2-digit' }),
  hms: formatter({ hour: 'numeric', minute: '2-digit', second: '2-digit' }),
  md: formatter({ month: 'short', day: 'numeric' }),
  wmd: formatter({ weekday: 'short', month: 'short', day: 'numeric' }),
  tz: formatter({ timeZoneName: 'short' }),
  parts: formatter({ year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' }),
};

export const tzAbbr = t => F.tz.formatToParts(t).find(p => p.type === 'timeZoneName').value;
export function zparts(t) {
  const o = {};
  for (const p of F.parts.formatToParts(t)) if (p.type !== 'literal') o[p.type] = Number(p.value);
  return o;
}
export const localHour = t => zparts(t).hour;
export function sameDay(a, b) {
  const x = zparts(a), y = zparts(b);
  return x.year === y.year && x.month === y.month && x.day === y.day;
}
export const when = (t, ref) => (ref && sameDay(t, ref) ? F.hm.format(t) : `${F.wmd.format(t)}, ${F.hm.format(t)}`);

function offset(t) {
  const p = zparts(t);
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - Math.floor(t / 1000) * 1000;
}
// "2026-11-19T22:10" read as Pacific wall-clock time.
export function fromLocalInput(s) {
  const m = /^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)/.exec(s || '');
  if (!m) return NaN;
  const guess = Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5]);
  return guess - offset(guess - offset(guess));
}
export function toLocalInput(t) {
  const p = zparts(t), z = n => String(n).padStart(2, '0');
  return `${p.year}-${z(p.month)}-${z(p.day)}T${z(p.hour)}:${z(p.minute)}`;
}

export function fmtNum(v, d) {
  const s = Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  return (v < 0 && /[1-9]/.test(s) ? '−' : '') + s;
}
function quantile(s, p) {
  if (!s.length) return NaN;
  const h = (s.length - 1) * p, lo = Math.floor(h), hi = Math.ceil(h);
  return s[lo] + (h - lo) * (s[hi] - s[lo]);
}
export function describe(values) {
  const s = values.filter(v => v !== null && Number.isFinite(v)).sort((a, b) => a - b);
  if (!s.length) return null;
  return { n: s.length, min: s[0], max: s.at(-1), p25: quantile(s, 0.25), p50: quantile(s, 0.5), p75: quantile(s, 0.75) };
}
export function niceStep(raw) {
  const e = 10 ** Math.floor(Math.log10(raw)), f = raw / e;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * e;
}
// Runs of empty periods, as [firstIndex, lastIndex].
export function emptyRuns(grid) {
  const out = [];
  let a = null;
  grid.forEach((p, i) => {
    if (p.v === null) { if (a === null) a = i; } else if (a !== null) { out.push([a, i - 1]); a = null; }
  });
  if (a !== null) out.push([a, grid.length - 1]);
  return out;
}
// One slot per period in [start, end); periods without a mean stay null.
export function toGrid(series, start, end, stepMinutes) {
  const step = stepMinutes * MINUTE;
  const byTime = new Map();
  for (const p of series || []) {
    const t = Date.parse(p?.t);
    const v = p?.v === null || p?.v === undefined || p?.v === '' ? NaN : Number(p.v);
    if (Number.isFinite(t)) byTime.set(Math.floor(t / step) * step, { v: Number.isFinite(v) ? v : null, raw: p.v, n: Number(p.n) || 0 });
  }
  const grid = [];
  for (let t = Math.floor(start / step) * step; t < end; t += step) {
    const hit = byTime.get(t);
    grid.push({ t, v: hit ? hit.v : null, raw: hit ? hit.raw : null, n: hit ? hit.n : 0 });
  }
  return grid;
}
