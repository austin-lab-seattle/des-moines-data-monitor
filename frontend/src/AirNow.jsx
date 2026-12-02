import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { fetchApiRead } from './apiFetch.js';
import { DASHBOARD_REFRESH_MS, startVisiblePolling } from './visiblePolling.js';
import { observationTime } from './dataPresentation.js';
import {
  HEADLINE, HOUR_MS, POLLUTANTS, STATUS_TEXT, dayLabel, formatValue, gaps, historyWindow, hourLabel, hourRange,
  hourlyCsv, hourlyGrid, lede, longDay, peakIndex, readingStamp, summarize,
} from './airNow.js';
import './AirNow.css';

const NOT_REPORTING_MS = 3 * HOUR_MS;

// Subscripts are set in markup because Barlow has no subscript glyphs.
function Chem({ text }) {
  const parts = String(text).split(/(NO2|CO2|PM2\.5)/);
  return parts.map((part, i) => part === 'NO2' ? <span key={i}>NO<sub>2</sub></span>
    : part === 'CO2' ? <span key={i}>CO<sub>2</sub></span>
      : part === 'PM2.5' ? <span key={i}>PM<sub>2.5</sub></span> : part);
}

async function loadInstrument(pollutant, window, signal) {
  const series = async (startMs) => {
    const params = new URLSearchParams({
      instrument: pollutant.id, measurement: pollutant.column, bucket_minutes: '60',
      start: new Date(startMs).toISOString(), end: new Date(window.now).toISOString(),
    });
    return fetchApiRead(`/air-quality/v1/timeseries?${params}`, { signal });
  };
  let response = await series(window.start);
  if (response.status === 400) {
    // A client clock behind the server can ask for one hour too many.
    const body = await response.json().catch(() => ({}));
    const allowed = Date.parse(body.allowed_start);
    if (!Number.isFinite(allowed)) throw new Error(body.error || 'Request rejected');
    response = await series(Math.ceil(allowed / HOUR_MS) * HOUR_MS);
  }
  if (!response.ok) throw new Error(`Hourly averages returned ${response.status}`);
  const body = await response.json();
  if (body.instrument_id !== pollutant.id || !Array.isArray(body.series)) throw new Error('Response does not match the instrument');
  const latest = await fetchApiRead(`/air-quality/v1/observations?${new URLSearchParams({ instrument: pollutant.id, limit: '1', order: 'desc' })}`, { signal })
    .then(async r => r.ok ? r.json() : null).catch(() => null);
  const latestRow = latest?.instrument_id === pollutant.id ? latest.rows?.[0] : null;
  const stamp = Date.parse(observationTime(latestRow));
  return {
    series: body.series,
    freshness: response.headers.get('X-Data-Freshness') || 'ready',
    publishedAt: response.headers.get('X-Data-Generated-At'),
    latestAt: Number.isFinite(stamp) ? stamp : null,
  };
}

function useWidth(ref) {
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    setWidth(el.clientWidth);
    const observer = new ResizeObserver(([entry]) => setWidth(Math.round(entry.contentRect.width)));
    observer.observe(el);
    return () => observer.disconnect();
  }, [ref]);
  return width;
}

function FittedHeadline({ text }) {
  const box = useRef(null);
  const line = useRef(null);
  const width = useWidth(box);
  const [size, setSize] = useState(null);
  const fit = useCallback(() => {
    if (!box.current || !line.current) return;
    const w = box.current.clientWidth;
    if (w <= 760) { setSize({ px: Math.min(112, Math.max(56, w * 0.2)), wrap: true }); return; }
    line.current.style.fontSize = '100px';
    const natural = line.current.getBoundingClientRect().width;
    line.current.style.fontSize = '';
    if (natural) setSize({ px: Math.min(240, Math.floor((100 * w) / natural * 0.985)), wrap: false });
  }, []);
  useLayoutEffect(fit, [fit, text, width]);
  useEffect(() => {
    const fonts = document.fonts;
    if (!fonts) return undefined;
    fonts.load('700 100px "Barlow Condensed"').then(fit, () => {});
    fonts.addEventListener?.('loadingdone', fit);
    return () => fonts.removeEventListener?.('loadingdone', fit);
  }, [fit]);
  return (
    <h1 className={`an-big ${size?.wrap ? 'an-big-wrap' : ''}`} ref={box} style={size ? { fontSize: `${size.px}px` } : undefined}>
      <span ref={line}>{text}</span>
    </h1>
  );
}

function Ridge({ pollutant, values, summary, start }) {
  const box = useRef(null);
  const W = useWidth(box);
  const narrow = W < 760;
  const H = narrow ? 180 : 280;
  const G = 34;
  const n = values.length;
  const svg = useMemo(() => {
    if (!W || !n) return null;
    const peak = peakIndex(values);
    if (peak < 0) return null;
    const present = values.filter(v => v !== null);
    const min = Math.min(...present);
    // CO2 never nears zero; start its ridge just under the lowest hour so changes stay visible.
    const floor = min > values[peak] * 0.4 ? min - (values[peak] - min) * 0.15 : 0;
    const max = floor + (values[peak] - floor) * 1.08;
    const x = i => (n === 1 ? 0 : (i / (n - 1)) * W);
    const y = v => (H - G) - ((Math.max(v, floor) - floor) / (max - floor)) * (H - G - 10);
    const segments = [];
    let cur = null;
    values.forEach((v, i) => {
      if (v === null) { if (cur) segments.push(cur); cur = null; return; }
      (cur ||= []).push([x(i), y(v)]);
    });
    if (cur) segments.push(cur);
    const area = segments.map(s => `M${s[0][0].toFixed(1)},${H - G}${s.map(([a, b]) => `L${a.toFixed(1)},${b.toFixed(1)}`).join('')}L${s.at(-1)[0].toFixed(1)},${H - G}Z`).join('');
    const days = [];
    for (let i = 0; i < n; i++) {
      const t = start + i * HOUR_MS;
      if (hourLabel(t) !== '12 AM') continue;
      const day = Math.round((t - start) / 86400000);
      if (narrow && day % 3) continue;
      if (x(i) < 24 || x(i) > W - 40) continue;
      days.push(<text key={i} x={x(i)} y={H - 12} className="an-ridge-day">{dayLabel(t)}</text>);
    }
    const gapMarks = gaps(values).map(([a, b]) => (
      <g key={a}>
        <text x={(x(a) + x(b)) / 2} y={H - G - 14} textAnchor="middle" className="an-ridge-note">
          {narrow || x(b) - x(a) < 220 ? 'No readings' : `No readings, ${dayLabel(start + a * HOUR_MS)} to ${dayLabel(start + b * HOUR_MS)}`}
        </text>
      </g>
    ));
    const peakT = start + peak * HOUR_MS;
    const peakRight = x(peak) > W * 0.55;
    const last = n - 1;
    return (
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${pollutant.name}, hourly averages for the past two weeks. Highest ${formatValue(values[peak], pollutant.decimals)} at ${hourLabel(peakT)} on ${dayLabel(peakT)}.`}>
        {gapMarks}
        <path d={area} className="an-ridge-area" />
        <rect x="0" y={H - G} width={W} height={G} className="an-ground" />
        {days}
        <text x={x(peak) + (peakRight ? -10 : 10)} y={y(values[peak]) + 14} textAnchor={peakRight ? 'end' : 'start'} className="an-ridge-label">
          <tspan className="an-strong">{formatValue(values[peak], pollutant.decimals)}</tspan> at {hourLabel(peakT)}, {dayLabel(peakT)}
        </text>
        {summary.value !== null && <>
          <circle cx={x(last) - 7} cy={y(summary.value)} r="6" className="an-now-dot" />
          {!narrow && <text x={x(last) - 20} y={y(summary.value) - 14} textAnchor="end" className="an-ridge-label">
            <tspan className="an-strong">{formatValue(summary.value, pollutant.decimals)}</tspan> at {hourLabel(summary.hourStart)}
          </text>}
        </>}
      </svg>
    );
  }, [W, H, n, values, start, narrow, pollutant, summary]);
  return <figure className="an-ridge" ref={box}><figcaption className="an-ridge-cap an-pad">{pollutant.name} ({pollutant.unit}), hourly averages for the past two weeks</figcaption>{svg}</figure>;
}

function Gauge({ pollutant, summary, showLabel }) {
  if (summary.rank === undefined) {
    return <div className="an-gauge an-gauge-off" aria-hidden="true"><div className="an-gauge-line" /></div>;
  }
  const d = pollutant.decimals;
  return (
    <div className="an-gauge" role="img"
      aria-label={`${STATUS_TEXT[summary.status]}. Past two weeks ranged from ${formatValue(summary.min, d)} to ${formatValue(summary.max, d)}; the usual range is ${formatValue(summary.p25, d)} to ${formatValue(summary.p75, d)}.`}>
      {showLabel && <span className="an-gauge-usual-label">Usual</span>}
      <div className="an-gauge-usual" />
      <div className="an-gauge-line" />
      <div className="an-gauge-dot" style={{ '--p': summary.rank.toFixed(3) }} />
      <span className="an-gauge-lo">{formatValue(summary.min, d)}</span>
      <span className="an-gauge-hi">{formatValue(summary.max, d)}</span>
    </div>
  );
}

function DetailChart({ pollutant, values, summary, start }) {
  const box = useRef(null);
  const W = useWidth(box);
  const [hover, setHover] = useState(null);
  const narrow = W < 600;
  const H = narrow ? 250 : 340;
  const m = { l: 56, r: narrow ? 14 : 96, t: 26, b: 34 };
  const n = values.length;
  const geometry = useMemo(() => {
    const present = values.filter(v => v !== null);
    if (!W || !present.length) return null;
    const lo0 = Math.min(...present), hi0 = Math.max(...present);
    const floorAtZero = lo0 >= 0 && pollutant.id !== 'CO2-LICOR';
    const span = hi0 - (floorAtZero ? 0 : lo0) || Math.abs(hi0) || 1;
    const raw = span / 5, e = 10 ** Math.floor(Math.log10(raw)), f = raw / e;
    const step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * e;
    const bottom = floorAtZero ? 0 : Math.floor(lo0 / step) * step;
    const top = Math.max(bottom + step, Math.ceil((hi0 * 1.02) / step) * step);
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const x = i => m.l + (n === 1 ? 0 : (i / (n - 1)) * iw);
    const y = v => m.t + (1 - (v - bottom) / (top - bottom)) * ih;
    return { step, bottom, top, iw, ih, x, y };
  }, [W, H, values, n, pollutant.id, m.l, m.r, m.t, m.b]);

  if (!geometry) return <div className="an-chart" ref={box}><p className="an-empty">No hourly averages in the past two weeks.</p></div>;
  const { step, bottom, top, iw, ih, x, y } = geometry;
  const grid = [];
  const digits = step < 1 ? (step < 0.1 ? 2 : 1) : 0;
  for (let v = bottom; v <= top + step / 1e6; v += step) {
    grid.push(<g key={v.toFixed(6)}>
      <line x1={m.l} x2={W - m.r} y1={y(v)} y2={y(v)} className={Math.abs(v) < step / 1e6 ? 'an-axis-zero' : 'an-grid'} />
      <text x={m.l - 10} y={y(v) + 5} textAnchor="end" className="an-tick">{formatValue(v, digits)}</text>
    </g>);
  }
  const days = [];
  for (let i = 0; i < n; i++) {
    const t = start + i * HOUR_MS;
    if (hourLabel(t) !== '12 AM') continue;
    const day = Math.round((t - start) / 86400000);
    if (narrow && day % 3) continue;
    days.push(<text key={i} x={x(i)} y={H - 8} textAnchor="middle" className="an-tick">{dayLabel(t)}</text>);
  }
  let path = '';
  values.forEach((v, i) => { if (v !== null) path += `${i === 0 || values[i - 1] === null ? 'M' : 'L'}${x(i).toFixed(1)},${y(v).toFixed(1)}`; });
  const single = values.map((v, i) => v !== null && values[i - 1] == null && values[i + 1] == null ? i : -1).filter(i => i >= 0);
  const peak = peakIndex(values);
  const peakT = start + peak * HOUR_MS;
  const peakRight = narrow ? x(peak) > W * 0.55 : x(peak) > W - 280;
  const last = n - 1;
  const band = summary.p25 !== undefined;

  const pick = clientX => {
    const r = box.current.getBoundingClientRect();
    const px = (clientX - r.left) * (W / r.width);
    return Math.max(0, Math.min(n - 1, Math.round(((px - m.l) / iw) * (n - 1))));
  };
  const onKey = event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    setHover(h => {
      const cur = h ?? last;
      return event.key === 'Home' ? 0 : event.key === 'End' ? last : Math.max(0, Math.min(last, cur + (event.key === 'ArrowLeft' ? -1 : 1)));
    });
  };
  const hv = hover === null ? null : values[hover];
  const ht = hover === null ? null : start + hover * HOUR_MS;

  return (
    <div className="an-chart" ref={box} tabIndex={0} onKeyDown={onKey} onBlur={() => setHover(null)}
      aria-label={`${pollutant.name} hourly averages chart. Use the left and right arrow keys to read individual hours.`}>
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${pollutant.name}, hourly averages, past two weeks`}
        onPointerMove={e => setHover(pick(e.clientX))} onPointerLeave={() => setHover(null)}>
        <defs>
          <pattern id="an-hatch-chart" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <line x1="0" y1="0" x2="0" y2="8" className="an-hatch-line-chart" />
          </pattern>
        </defs>
        {band && <rect x={m.l} width={iw} y={y(summary.p75)} height={Math.max(1, y(summary.p25) - y(summary.p75))} className="an-band" />}
        {grid}
        {days}
        {gaps(values).map(([a, b]) => (
          <g key={a}>
            <rect x={x(a)} y={m.t} width={Math.max(2, x(b) - x(a))} height={ih} fill="url(#an-hatch-chart)" />
            {x(b) - x(a) > 90 && <text x={(x(a) + x(b)) / 2} y={m.t + ih / 2} textAnchor="middle" className="an-tick">No readings</text>}
          </g>
        ))}
        <path d={path} className="an-line" />
        {single.map(i => <circle key={i} cx={x(i)} cy={y(values[i])} r="2.5" className="an-line-point" />)}
        {peak >= 0 && <>
          <circle cx={x(peak)} cy={y(values[peak])} r="5" className="an-point" />
          <text x={x(peak) + (peakRight ? -12 : 12)} y={y(values[peak]) + 5} textAnchor={peakRight ? 'end' : 'start'} className="an-chart-label">
            <tspan className="an-strong">Highest {formatValue(values[peak], pollutant.decimals)}</tspan>{narrow ? '' : ` at ${hourLabel(peakT)}`}, {dayLabel(peakT)}
          </text>
        </>}
        {summary.value !== null && !narrow && <>
          <circle cx={x(last)} cy={y(summary.value)} r="6" className="an-point" />
          <text x={x(last) + 14} y={y(summary.value) - 2} className="an-chart-label an-strong">{formatValue(summary.value, pollutant.decimals)}</text>
          <text x={x(last) + 14} y={y(summary.value) + 16} className="an-tick">{hourLabel(summary.hourStart)}</text>
        </>}
        {hover !== null && <line x1={x(hover)} x2={x(hover)} y1={m.t} y2={m.t + ih} className="an-crosshair" />}
      </svg>
      {hover !== null && (
        <div className="an-tip" style={{ left: `${(x(hover) / W) * 100}%` }} role="status">
          {dayLabel(ht)}, {hourRange(ht)}<br />
          <strong>{hv === null ? 'No reading' : `${formatValue(hv, pollutant.decimals)} ${pollutant.unit}`}</strong>
        </div>
      )}
    </div>
  );
}

const VIEW_PATHS = { overview: '/', review: '/observations', api: '/developers' };

// Shared masthead for every public page; `children` fills the right-hand slot.
export function SiteBar({ active, onNavigate, children }) {
  const go = (event, view) => { event.preventDefault(); onNavigate(view); };
  const link = (view, label) => (
    <a href={VIEW_PATHS[view]} aria-current={active === view ? 'page' : undefined} onClick={e => go(e, view)}>{label}</a>
  );
  return (
    <header className="an-bar an-pad">
      <a className="an-mark" href="/" onClick={e => go(e, 'overview')}>Des Moines Air</a>
      <nav aria-label="Main">
        {link('overview', 'Now')}
        {active === 'overview' && <a href="#weeks" className="an-nav-anchor">Past two weeks</a>}
        {link('review', 'Observations')}
        {link('api', 'Developers')}
      </nav>
      <div className="an-bar-end">{children}</div>
    </header>
  );
}

export default function AirNow({ onNavigate }) {
  const [state, setState] = useState({ loading: true });
  const request = useRef(0);

  const load = useCallback(async () => {
    const id = ++request.current;
    const win = historyWindow(Date.now());
    const controller = new AbortController();
    setState(previous => ({ ...previous, window: previous.window || win, pending: true }));
    const settled = POLLUTANTS.map(p => loadInstrument(p, win, controller.signal).then(
      value => {
        if (id !== request.current) return true;
        setState(previous => ({ ...previous, loading: false, window: win, byId: { ...previous.byId, [p.id]: value } }));
        return true;
      },
      () => {
        if (id !== request.current) return false;
        setState(previous => {
          const old = previous.byId?.[p.id];
          return { ...previous, loading: false, window: win, byId: { ...previous.byId, [p.id]: old && !old.failed ? { ...old, stale: true } : { failed: true } } };
        });
        return false;
      },
    ));
    const outcome = await Promise.all(settled);
    if (id !== request.current) return;
    setState(previous => ({ ...previous, pending: false, failed: outcome.every(ok => !ok) && !Object.values(previous.byId || {}).some(item => !item.failed) }));
  }, []);

  useEffect(() => {
    const first = setTimeout(load, 0);
    const stop = startVisiblePolling(load, DASHBOARD_REFRESH_MS);
    const pending = request;
    return () => { clearTimeout(first); stop(); pending.current++; };
  }, [load]);

  const win = state.window;
  const rows = useMemo(() => {
    if (!win) return [];
    return POLLUTANTS.map(p => {
      const item = state.byId?.[p.id] || (state.pending ? { loadingRow: true, failed: true } : { failed: true });
      const values = item.failed ? [] : hourlyGrid(item.series, win.start, win.end);
      const summary = item.failed ? { status: 'unavailable', value: null, hourStart: win.end - HOUR_MS } : summarize(values, win.start);
      const quiet = item.latestAt === null || item.latestAt === undefined || win.now - item.latestAt > NOT_REPORTING_MS;
      return { pollutant: p, item, values, summary, quiet };
    });
  }, [state.byId, state.pending, win]);

  const [slideId, setSlideId] = useState('SMPS');
  const [fading, setFading] = useState(false);
  // Reduced motion starts paused; Play still lets the reader turn rotation on.
  const [paused, setPaused] = useState(() => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false);
  const [held, setHeld] = useState({ hover: false, focus: false });
  const [reduced, setReduced] = useState(() => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false);
  useEffect(() => {
    const media = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (!media) return undefined;
    const change = () => setReduced(media.matches);
    media.addEventListener('change', change);
    return () => media.removeEventListener('change', change);
  }, []);
  // Slides are the measurements that loaded; failed requests are skipped.
  const slides = rows.filter(r => !r.item.failed);
  const hero = rows.find(r => r.pollutant.id === slideId) || rows[0];
  const showSlide = useCallback((id, animate = true) => {
    if (!animate) { setSlideId(id); return; }
    setFading(true);
    setTimeout(() => { setSlideId(id); setFading(false); }, 350);
  }, []);
  const step = useCallback(dir => {
    if (!slides.length) return;
    const i = slides.findIndex(r => r.pollutant.id === slideId);
    const next = slides[(i + dir + slides.length) % slides.length].pollutant.id;
    if (next !== slideId) showSlide(next, !reduced);
  }, [slides, slideId, showSlide, reduced]);
  const rotating = slides.length > 1 && !paused && !held.hover && !held.focus && !state.loading;
  useEffect(() => {
    if (!rotating) return undefined;
    const timer = setTimeout(() => { if (!document.hidden) step(1); }, 5000);
    return () => clearTimeout(timer);
  }, [rotating, step, slideId]);
  const latestAt = rows.reduce((acc, r) => Math.max(acc, r.item.latestAt || 0), 0);
  const delayed = rows.filter(r => r.item.freshness && r.item.freshness !== 'ready');
  const unavailable = rows.filter(r => (r.item.failed && !r.item.loadingRow) || r.item.stale);
  const negative = rows.some(r => r.summary.value !== null && r.summary.value < 0);
  const hourText = win ? hourRange(win.end - HOUR_MS) : '';
  const heroState = !hero || hero.item.loadingRow || state.loading ? 'loading' : hero.item.failed ? 'failed' : 'ready';
  const headline = heroState === 'ready' ? HEADLINE[hero.summary.status] : 'Air near Sea-Tac.';
  const [current, setCurrent] = useState('SMPS');
  const selected = rows.find(r => r.pollutant.id === current) || rows[0];

  const go = (event, view) => { event.preventDefault(); onNavigate(view); };
  const download = () => {
    const csv = hourlyCsv(rows.filter(r => !r.item.failed), win.start);
    const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
    const a = Object.assign(document.createElement('a'), { href: url, download: `des-moines-hourly-averages-${new Date(win.end).toISOString().slice(0, 13).replace('T', '-')}h.csv` });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const onTabKey = event => {
    const i = POLLUTANTS.findIndex(p => p.id === current);
    const next = event.key === 'ArrowRight' ? (i + 1) % POLLUTANTS.length : event.key === 'ArrowLeft' ? (i + POLLUTANTS.length - 1) % POLLUTANTS.length : null;
    if (next === null) return;
    event.preventDefault();
    setCurrent(POLLUTANTS[next].id);
    document.getElementById(`an-tab-${POLLUTANTS[next].id}`)?.focus();
  };

  return (
    <div className="airnow">
      <section className="an-hero" aria-labelledby="an-headline">
        <SiteBar active="overview" onNavigate={onNavigate}>
          <button className="an-bar-action" type="button" onClick={load} disabled={!!state.pending} aria-busy={!!state.pending}>{state.pending ? 'Refreshing' : 'Refresh'}</button>
          <p className="an-stamp">{latestAt ? `Latest reading ${readingStamp(latestAt, win.now)}` : state.loading ? 'Loading readings' : ''}</p>
        </SiteBar>
        <div className="an-carousel" aria-roledescription="carousel" aria-label="Latest hour by measurement"
          onMouseEnter={() => setHeld(h => ({ ...h, hover: true }))} onMouseLeave={() => setHeld(h => ({ ...h, hover: false }))}
          onFocus={() => setHeld(h => ({ ...h, focus: true }))} onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget)) setHeld(h => ({ ...h, focus: false })); }}>
          <div className={`an-slide ${fading ? 'an-fade' : ''}`} role="group" aria-roledescription="slide"
            aria-label={hero ? `${hero.pollutant.name}, ${Math.max(1, slides.findIndex(r => r.pollutant.id === hero.pollutant.id) + 1)} of ${Math.max(1, slides.length)}` : undefined} aria-live={rotating ? 'off' : 'polite'}>
        <div className="an-pad" id="an-headline">
          <p className="an-eyebrow">{heroState === 'ready' ? `${hero.pollutant.name}, ${hourText}` : 'Des Moines, Washington'}</p>
          <FittedHeadline text={headline} />
          <div className="an-sub">
            <p className="an-lede" aria-live="polite">
              {state.failed ? 'Readings are temporarily unavailable. The page will try again in a few minutes.'
                : heroState === 'loading' ? 'Loading the latest hourly averages.'
                  : heroState === 'failed' ? `${hero.pollutant.name} could not be loaded.`
                    : lede(hero.pollutant, hero.summary, win.start)}
            </p>
            {win && <dl className="an-meta">
              <dt>Hour</dt><dd>{longDay(win.end - HOUR_MS)}, {hourText}</dd>
              <dt>Monitor</dt><dd>Des Moines, Washington, near <span className="an-nowrap">Sea-Tac Airport</span></dd>
              <dt>Compared with</dt><dd>Every full hour since {dayLabel(win.start)}</dd>
            </dl>}
          </div>
        </div>
        {hero && !hero.item.failed && hero.values.some(v => v !== null) && <Ridge pollutant={hero.pollutant} values={hero.values} summary={hero.summary} start={win.start} />}
        {(!hero || hero.item.failed || !hero.values.some(v => v !== null)) && <div className="an-ridge-placeholder" aria-hidden="true" />}
          </div>
          {slides.length > 1 && (
            <div className="an-dots an-pad">
              <button type="button" className="an-dot-toggle" onClick={() => setPaused(p => !p)} aria-pressed={paused}>{paused ? 'Play' : 'Pause'}</button>
              <div className="an-dot-list" role="group" aria-label="Choose a measurement">
                {slides.map(r => (
                  <button key={r.pollutant.id} type="button" className="an-dot" aria-label={r.pollutant.name} aria-current={r.pollutant.id === hero?.pollutant.id ? 'true' : undefined}
                    onClick={() => { setPaused(true); showSlide(r.pollutant.id, !reduced); }} />
                ))}
              </div>
              <span className="an-dot-name">{hero?.pollutant.name}</span>
            </div>
          )}
        </div>
        <div className="an-pad">
          {(delayed.length > 0 || (unavailable.length > 0 && !state.failed)) && (
            <p className="an-notice" role="status">
              {delayed.length > 0 && `Showing the last published data for ${delayed.map(r => r.pollutant.name.toLowerCase()).join(', ')}; new data is still being prepared. `}
              {unavailable.length > 0 && `Could not refresh ${unavailable.map(r => r.pollutant.name.toLowerCase()).join(', ')}.${unavailable.some(r => r.item.stale) ? ' Showing the previous values.' : ''}`}
            </p>
          )}
        </div>
      </section>

      <main>
        <section className="an-hour an-pad" aria-labelledby="an-hour-h">
          <div className="an-sec-head">
            <h2 id="an-hour-h">The last full hour</h2>
          </div>
          <div className="an-board">
            <div className="an-b-head" aria-hidden="true"><span>Measurement</span><span>Average, {hourText || 'last full hour'}</span><span>Past two weeks, lowest to highest hour; shaded, the middle half</span><span>Compared with usual</span></div>
            {rows.length === 0 && <p className="an-board-loading">Loading…</p>}
            {rows.map((r, k) => {
              const p = r.pollutant, s = r.summary;
              const off = s.value === null;
              return (
                <div className="an-b-row" key={p.id}>
                  <div className="an-b-name"><h3>{p.name}</h3><p className="an-desc"><Chem text={p.about} /></p></div>
                  <div className="an-b-val">
                    {off ? <p className="an-num an-num-none">{r.item.loadingRow ? '…' : 'No reading'}</p> : <p className="an-num">{formatValue(s.value, p.decimals)}</p>}
                    {!off && <p className="an-unit">{p.unit}</p>}
                  </div>
                  <Gauge pollutant={p} summary={s} showLabel={k === 0} />
                  <div className="an-b-status">
                    <p className={`an-st ${['not-reporting', 'unavailable'].includes(s.status) ? 'an-warn' : ''}`}>
                      {r.item.loadingRow ? 'Loading' : s.status === 'unavailable' ? 'Could not load' : STATUS_TEXT[s.status]}
                    </p>
                    <p className="an-st-sub">
                      {s.p25 !== undefined ? `Usual ${formatValue(s.p25, p.decimals)} to ${formatValue(s.p75, p.decimals)}`
                        : r.item.latestAt ? `Latest reading ${readingStamp(r.item.latestAt, win.now)}` : ''}
                    </p>
                  </div>
                </div>
              );
            })}
          </div>
          {negative && <p className="an-foot-note">Values below zero are shown as recorded.</p>}
        </section>

        <section className="an-weeks an-pad" id="weeks" aria-labelledby="an-weeks-h">
          <div className="an-sec-head">
            <h2 id="an-weeks-h">Past two weeks</h2>
            <button type="button" className="an-link" onClick={download} disabled={!win || rows.every(r => r.item.failed)}>Download hourly averages (CSV)</button>
          </div>
          <div className="an-tabs" role="tablist" aria-label="Measurement" onKeyDown={onTabKey}>
            {POLLUTANTS.map(p => (
              <button key={p.id} id={`an-tab-${p.id}`} type="button" role="tab" aria-selected={p.id === current} aria-controls="an-weeks-panel"
                tabIndex={p.id === current ? 0 : -1} onClick={() => setCurrent(p.id)}>{p.name}</button>
            ))}
          </div>
          <div id="an-weeks-panel" role="tabpanel" aria-labelledby={`an-tab-${current}`}>
            <div className="an-c-meta">
              <p className="an-c-title">{selected ? <>{selected.pollutant.name}, hourly average <span>({selected.pollutant.unit})</span></> : ''}</p>
              <p className="an-legend"><span><i className="an-legend-line" />Hourly average</span><span><i />Usual range</span></p>
            </div>
            {selected && !selected.item.failed && win && <DetailChart pollutant={selected.pollutant} values={selected.values} summary={selected.summary} start={win.start} />}
            {selected?.item.failed && <p className="an-empty">This measurement could not be loaded.</p>}
          </div>
        </section>
      </main>

      <section className="an-inst an-pad" id="instruments" aria-labelledby="an-inst-h">
        <div className="an-sec-head">
          <h2 id="an-inst-h">Instruments</h2>
        </div>
        <table>
          <thead><tr><th>Instrument</th><th>Measures</th><th>Latest reading</th><th>Status</th></tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.pollutant.id}>
                <td><Chem text={r.pollutant.instrument} /><small>{r.pollutant.id}</small></td>
                <td><Chem text={r.pollutant.measures} /></td>
                <td>{r.item.latestAt ? readingStamp(r.item.latestAt, win.now) : '—'}</td>
                <td className={!r.item.loadingRow && (r.quiet || r.item.failed) ? 'an-bad' : ''}>
                  {r.item.loadingRow ? '…' : r.item.failed ? 'Could not load' : r.quiet ? (r.item.latestAt ? `No data since ${dayLabel(r.item.latestAt)}` : 'No recent data') : 'Reporting'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="an-links">
          <a href="/observations" onClick={e => go(e, 'review')}>Observations and downloads</a>
          <a href="/developers" onClick={e => go(e, 'api')}>API documentation</a>
        </div>
        <footer>
          <p>Preliminary data. Times are Pacific.</p>
        </footer>
      </section>
    </div>
  );
}
