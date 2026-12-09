import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import PageFrame from './PageFrame.jsx';
import { INSTRUMENTS, SMPS_BELOW_20_NM, measMeta } from './observationsMeta.js';
import { fetchApiRead } from './apiFetch.js';
import { expandExponent, formatReadingValue, observationTime } from './dataPresentation.js';
import { chartBucketMinutes, chartWindowParams, changeChartZoom, defaultChartWindow } from './chartWindow.js';
import {
  DAY, F, HOUR, MINUTE, describe, emptyRuns, fmtNum, fromLocalInput, localHour, niceStep, toGrid, toLocalInput, tzAbbr, when,
} from './pacificTime.js';

// Columns shown in the readings table, when the API returns them.
const READING_COLUMNS = {
  'BC-MA200': ['IR BCc', 'IR BC1', 'IR BC2'],
  'CO2-LICOR': ['CO2_(umol_mol-1)'],
  'NEPH-PM25': ['PM2.5 (µg/m³)'],
  'NO2-CAPS': ['Concentration'],
  SMPS: ['Total Concentration (#/cm³)', 'Median (nm)', 'Mean (nm)', 'Geo. Mean (nm)', 'Mode (nm)'],
};
const PAGE_SIZE = 100;
const isChartMeasurement = name => String(name || '').toUpperCase() !== 'HHMMSS';
const api = (path, params, options) => fetchApiRead(`${path}?${new URLSearchParams(params)}`, options);
const bytesText = b => (b < 1024 ? `${b} B` : b < 1048576 ? `${(b / 1024).toFixed(1)} KB` : `${(b / 1048576).toFixed(1)} MB`);
const cfgOf = id => INSTRUMENTS.find(c => c.id === id);

function Chart({ grid, step, view, name, unit, d, clampAtZero, onZoom, pending }) {
  const box = useRef(null);
  const [W, setW] = useState(0);
  const [cursor, setCursor] = useState(null);
  const [announce, setAnnounce] = useState('');
  const [tableOpen, setTableOpen] = useState(false);
  useEffect(() => {
    const el = box.current;
    if (!el) return undefined;
    setW(el.clientWidth);
    const ro = new ResizeObserver(([e]) => setW(Math.round(e.contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  const g = useMemo(() => grid.filter(p => p.t >= view.start && p.t < view.end), [grid, view]);
  const S = useMemo(() => describe(g.map(p => p.v)), [g]);
  const band = S && S.n >= 8 ? { p25: S.p25, p75: S.p75 } : null;
  const res = step === HOUR ? 'Hourly' : '15-minute';
  const narrow = W < 600;
  const Hc = narrow ? 260 : 340;
  const m = { l: 84, r: 16, t: 20, b: 36 };
  const iw = Math.max(10, W - m.l - m.r), ih = Hc - m.t - m.b;
  const plotV = v => (clampAtZero && v !== null ? Math.max(0, v) : v);

  const geo = useMemo(() => {
    if (!W || !g.length) return null;
    const P = describe(g.map(p => plotV(p.v)));
    let lo = P ? P.min : 0, hi = P ? P.max : 1;
    if (band) { lo = Math.min(lo, plotV(band.p25)); hi = Math.max(hi, plotV(band.p75)); }
    if (lo > 0 && lo < hi * 0.4) lo = 0;
    if (hi === lo) hi = lo + 1;
    const ys = niceStep((hi - lo) / 5), y0 = Math.floor(lo / ys) * ys, y1 = Math.ceil(hi / ys) * ys;
    const x = t => m.l + ((t - view.start) / (view.end - view.start)) * iw;
    const y = v => m.t + (1 - (v - y0) / (y1 - y0)) * ih;
    const xc = t => x(t + step / 2);
    return { ys, y0, y1, x, y, xc };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [W, g, band?.p25, band?.p75, view, step, iw, ih, clampAtZero]);

  const show = useCallback((i, speak) => {
    if (!g.length) return;
    const k = Math.max(0, Math.min(g.length - 1, i));
    setCursor(k);
    if (speak) {
      const p = g[k];
      setAnnounce(`${F.wmd.format(p.t)}, ${F.hm.format(p.t)} ${tzAbbr(p.t)}: ${p.v === null ? 'No data' : `${fmtNum(p.v, d)} ${unit}`}${p.v !== null && p.n > 0 ? `, mean of ${p.n} readings` : ''}.`);
    }
  }, [g, d, unit]);

  const wheel = useRef({ acc: 0, last: 0 });
  useEffect(() => {
    const el = box.current;
    if (!el || !onZoom) return undefined;
    const handler = e => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      if (!geo) return;
      if (e.timeStamp - wheel.current.last > 250) wheel.current.acc = 0;
      wheel.current.last = e.timeStamp;
      wheel.current.acc += e.deltaY;
      if (Math.abs(wheel.current.acc) < 60) return;
      const r = el.getBoundingClientRect();
      const frac = Math.min(1, Math.max(0, ((e.clientX - r.left) * (W / r.width) - m.l) / iw));
      onZoom(wheel.current.acc < 0 ? 'in' : 'out', frac);
      wheel.current.acc = 0;
    };
    el.addEventListener('wheel', handler, { passive: false });
    return () => el.removeEventListener('wheel', handler);
  }, [onZoom, geo, W, iw, m.l]);

  const onMove = e => {
    if (!geo || !g.length) return;
    const r = box.current.getBoundingClientRect(), px = (e.clientX - r.left) * (W / r.width);
    if (px < m.l || px > m.l + iw) { setCursor(null); return; }
    let best = 0, bd = Infinity;
    g.forEach((p, i) => { const dd = Math.abs(geo.xc(p.t) - px); if (dd < bd) { bd = dd; best = i; } });
    show(best, false);
  };
  const onKey = e => {
    if (!g.length) return;
    const i = cursor ?? g.length - 1, perDay = Math.round(DAY / step);
    const go = j => { e.preventDefault(); show(j, true); };
    if (e.key === 'ArrowLeft') go(i - (e.shiftKey ? perDay : 1));
    else if (e.key === 'ArrowRight') go(i + (e.shiftKey ? perDay : 1));
    else if (e.key === 'Home') go(0);
    else if (e.key === 'End') go(g.length - 1);
    else if (e.key === 'Escape') setCursor(null);
    else if (onZoom && (e.key === '+' || e.key === '=')) { e.preventDefault(); onZoom('in', geo ? (geo.xc(g[i].t) - m.l) / iw : 0.5); }
    else if (onZoom && (e.key === '-' || e.key === '_')) { e.preventDefault(); onZoom('out', 0.5); }
  };

  const summary = (() => {
    if (!S) return `${name}: no data in this period.`;
    const lo = g.find(p => p.v === S.min), hi = g.find(p => p.v === S.max);
    const empty = g.filter(p => p.v === null).length, neg = g.filter(p => p.v !== null && p.v < 0).length;
    return `${name} from ${F.wmd.format(g[0].t)}, ${F.h.format(g[0].t)} to ${F.wmd.format(g.at(-1).t)}, ${F.h.format(g.at(-1).t)}: lowest ${fmtNum(S.min, d)} ${unit} at ${when(lo.t)}, highest ${fmtNum(S.max, d)} ${unit} at ${when(hi.t)}, median ${fmtNum(S.p50, d)} ${unit}.`
      + (empty ? ` ${empty} of ${g.length} periods have no data.` : '')
      + (neg ? ` ${neg} ${neg === 1 ? 'is' : 'are'} below zero, shown as reported${clampAtZero ? ' in the numbers and drawn at zero' : ''}.` : '');
  })();

  let svg = null;
  if (geo && S) {
    const { ys, y0, y1, x, y, xc } = geo;
    const td = ys < 1 ? Math.min(3, Math.ceil(-Math.log10(ys))) : 0;
    const grids = [];
    for (let v = y0; v <= y1 + ys / 1e6; v += ys) {
      const vv = +v.toFixed(10);
      grids.push(<g key={vv}><line x1={m.l} x2={W - m.r} y1={y(vv)} y2={y(vv)} stroke={vv === 0 ? 'var(--ink)' : '#DCE3EC'} strokeWidth={vv === 0 ? 1.5 : 1} />
        <text x={m.l - 10} y={y(vv) + 5} textAnchor="end">{fmtNum(vv, td)}</text></g>);
    }
    const span = view.end - view.start;
    const every = span > 4 * DAY ? 24 : span > 2 * DAY ? 12 : span > DAY ? 6 : span > 8 * HOUR ? 3 : 1;
    const ticks = [];
    let lastX = -1e9;
    for (let t = Math.ceil(view.start / HOUR) * HOUR; t <= view.end; t += HOUR) {
      const hr = localHour(t);
      if (hr % every) continue;
      const xx = x(t);
      ticks.push(<line key={`k${t}`} x1={xx} x2={xx} y1={m.t + ih} y2={m.t + ih + 5} stroke="var(--ink)" />);
      if (xx - lastX > (narrow ? 64 : 56) && xx > m.l - 4 && xx < W - m.r + 4) {
        ticks.push(<text key={`l${t}`} x={xx} y={Hc - 10} textAnchor="middle">{hr === 0 ? F.md.format(t) : F.h.format(t)}</text>);
        lastX = xx;
      }
    }
    let path = '';
    const dots = [];
    g.forEach((p, i) => {
      if (p.v === null) return;
      path += `${i === 0 || g[i - 1].v === null ? 'M' : 'L'}${xc(p.t).toFixed(1)},${y(plotV(p.v)).toFixed(1)}`;
      if ((i === 0 || g[i - 1].v === null) && (i === g.length - 1 || g[i + 1].v === null)) dots.push(<circle key={p.t} className="isolated-point" cx={xc(p.t)} cy={y(plotV(p.v))} r="2.5" fill="var(--deep)" />);
    });
    const pk = S ? g.find(p => p.v === S.max) : null;
    const right = pk && xc(pk.t) > m.l + iw * 0.6;
    const cp = cursor !== null ? g[cursor] : null;
    svg = (
      <svg viewBox={`0 0 ${W} ${Hc}`} aria-hidden="true">
        <defs>
          <pattern id="obs-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="6" stroke="var(--hatch)" strokeWidth="1.5" /></pattern>
          <clipPath id="obs-clip"><rect x={m.l} y={m.t - 4} width={iw} height={ih + 8} /></clipPath>
        </defs>
        {grids}
        {y0 !== 0 && <line x1={m.l} x2={W - m.r} y1={y(y0)} y2={y(y0)} stroke="var(--ink)" strokeWidth="1.5" />}
        <text className="axis-title" transform={`translate(14 ${m.t + ih / 2}) rotate(-90)`} textAnchor="middle">{unit || name}</text>
        {band && <rect x={m.l} width={iw} y={y(plotV(band.p75))} height={Math.max(1, y(plotV(band.p25)) - y(plotV(band.p75)))} fill="var(--band)" opacity=".9" />}
        {emptyRuns(g).map(([a, b]) => {
          const xa = x(g[a].t), xb = x(g[b].t + step);
          return <g key={a} className="empty-run"><rect x={xa} y={m.t} width={Math.max(1, xb - xa)} height={ih} fill="url(#obs-hatch)" opacity=".55" />
            {xb - xa > 80 && <text x={(xa + xb) / 2} y={m.t + 16} textAnchor="middle" className="lab">No data</text>}</g>;
        })}
        {ticks}
        <g clipPath="url(#obs-clip)"><path className="series-line" d={path} fill="none" stroke="var(--deep)" strokeWidth="2.25" strokeLinejoin="round" />{dots}</g>
        {pk && <><circle cx={xc(pk.t)} cy={y(plotV(pk.v))} r="4.5" fill="var(--deep)" stroke="#fff" strokeWidth="2" />
          <text className="lab" x={xc(pk.t) + (right ? -10 : 10)} y={y(plotV(pk.v)) + 5} textAnchor={right ? 'end' : 'start'}>Highest {fmtNum(pk.v, d)}{narrow ? '' : `, ${when(pk.t)}`}</text></>}
        {cp && <line x1={xc(cp.t)} x2={xc(cp.t)} y1={m.t} y2={m.t + ih} stroke="var(--ink)" opacity=".35" />}
        {cp && cp.v !== null && <circle cx={xc(cp.t)} cy={y(plotV(cp.v))} r="5" fill="var(--ink)" />}
      </svg>
    );
  }
  const cp = cursor !== null && geo ? g[cursor] : null;

  return (
    <>
      <div className="c-meta">
        <p>{name}, {res.toLowerCase()} averages <span className="small">({unit ? `${unit}, ` : ''}Pacific time)</span></p>
        <p className="legend" aria-hidden="true">
          <span><svg width="20" height="10"><line x1="0" x2="20" y1="5" y2="5" stroke="var(--deep)" strokeWidth="2.5" /></svg>{res} average</span>
          {band && <span><svg width="20" height="12"><rect width="20" height="12" fill="var(--band)" /></svg>Middle half of the values shown</span>}
          <span><svg width="20" height="12"><defs><pattern id="obs-lh" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="5" stroke="var(--hatch)" strokeWidth="1.5" /></pattern></defs><rect width="20" height="12" fill="url(#obs-lh)" /></svg>No data</span>
        </p>
      </div>
      <div className="chart" ref={box} tabIndex={0} role="group" aria-roledescription="chart" aria-label={`${name}, ${res.toLowerCase()} averages`} aria-describedby="obs-summary" aria-busy={pending}
        onMouseMove={onMove} onMouseLeave={() => { if (document.activeElement !== box.current) setCursor(null); }}
        onFocus={() => show(cursor ?? g.length - 1, true)} onBlur={() => setCursor(null)} onKeyDown={onKey}>
        {svg || <p className="chart-empty">{pending ? 'Loading averages' : 'No averages are available for this selection.'}</p>}
        {cp && (
          <div className="tip" style={{ left: `${Math.min(Math.max(90, geo.xc(cp.t)), W - 90)}px` }}>
            {F.wmd.format(cp.t)}, {F.hm.format(cp.t)} {tzAbbr(cp.t)}<br />
            <b>{cp.v === null ? 'No data' : `${formatReadingValue(String(cp.raw ?? cp.v))} ${unit}`}</b>
            {cp.v !== null && cp.n > 0 && <><br />{cp.n.toLocaleString('en-US')} readings</>}
          </div>
        )}
      </div>
      <p className="vh" aria-live="polite">{announce}</p>
      <p className="summary" id="obs-summary">{summary}</p>
      <details className="tbl" onToggle={e => setTableOpen(e.currentTarget.open)}>
        <summary>Show the numbers</summary>
        {tableOpen && <div className="tbl-scroll"><table>
          <caption className="vh">{name}, {unit}</caption>
          <thead><tr><th>Start ({g[0] ? tzAbbr(g[0].t) : ''})</th><th className="num">Average{unit ? ` (${unit})` : ''}</th><th className="num">Readings</th></tr></thead>
          <tbody>{g.map(p => <tr key={p.t}><td>{F.wmd.format(p.t)}, {F.hm.format(p.t)}</td><td className="num">{p.v === null ? 'No data' : formatReadingValue(String(p.raw ?? p.v))}</td><td className="num">{p.n > 0 ? p.n : ''}</td></tr>)}</tbody>
        </table></div>}
      </details>
    </>
  );
}

export default function ObservationsPage({ onNavigate }) {
  const initialId = INSTRUMENTS.some(c => c.id === new URLSearchParams(window.location.search).get('instrument'))
    ? new URLSearchParams(window.location.search).get('instrument') : 'SMPS';
  const [inst, setInst] = useState(initialId);
  const [meas, setMeas] = useState(cfgOf(initialId).column);
  const [measurements, setMeasurements] = useState([cfgOf(initialId).column]);
  const [base] = useState(() => defaultChartWindow());
  const [range, setRange] = useState(() => ({ ...base, custom: false }));
  const [fromText, setFromText] = useState(() => toLocalInput(base.start));
  const [toText, setToText] = useState(() => toLocalInput(base.end));
  const [formMsg, setFormMsg] = useState('');
  const [zoom, setZoom] = useState(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const [chart, setChart] = useState({ loading: true, series: [], bucket: 60, window: base, error: '', warning: '' });
  const [dl, setDl] = useState({ text: '', err: false, busy: false });
  const [order, setOrder] = useState('desc');

  const windowShown = zoom || range;

  useEffect(() => {
    const controller = new AbortController();
    const win = zoom || range;
    const b = chartBucketMinutes(zoom);
    const bounds = chartWindowParams(win, b);
    setChart(c => ({ ...c, loading: true, error: '' }));
    (async () => {
      try {
        const res = await api('/air-quality/v1/timeseries', { instrument: inst, measurement: meas, start: bounds.start, end: bounds.end, bucket_minutes: String(b) }, { signal: controller.signal });
        const payload = await res.json();
        if (controller.signal.aborted) return;
        if (!res.ok) throw new Error(payload.error || 'Averages could not be loaded.');
        const freshness = res.headers?.get('X-Data-Freshness');
        const publishedAt = res.headers?.get('X-Data-Generated-At');
        // A routine rebuild ("refreshing") still serves the latest published data; only a failed update is worth saying.
        const warning = freshness === 'failed'
          ? `The latest update failed, so this shows data published ${publishedAt && Number.isFinite(Date.parse(publishedAt)) ? `at ${when(Date.parse(publishedAt), Date.now())}` : 'earlier'}.` : '';
        if (payload.instrument_id !== inst || payload.measurement !== meas) throw new Error('The response does not match the selected instrument and measurement.');
        if ((payload.bucket_minutes ?? 60) !== b) throw new Error('The response has a different time interval.');
        if ((payload.series || []).some(p => !Number.isFinite(p.v) || !/(Z|[+-]\d{2}:?\d{2})$/i.test(p.t) || !Number.isFinite(Date.parse(p.t)))) throw new Error('Invalid chart values or timestamps were returned.');
        const list = (payload.measurements || []).filter(isChartMeasurement);
        if (list.length) setMeasurements(list.includes(meas) ? list : [meas, ...list]);
        setChart({ loading: false, series: payload.series || [], bucket: b, window: win, error: '', warning });
      } catch (error) {
        if (controller.signal.aborted) return;
        setChart(c => ({ ...c, loading: false, series: c.window === win ? c.series : [], error: error.message || 'Averages could not be loaded.' }));
      }
    })();
    return () => controller.abort();
  }, [inst, meas, range, zoom, refreshKey]);

  const grid = useMemo(() => toGrid(chart.series, chart.window.start, chart.window.end, chart.bucket), [chart.series, chart.window, chart.bucket]);
  const meta = measMeta(meas);
  const c = cfgOf(inst);
  const clamp = inst === 'BC-MA200' && meas === 'IR BCc';

  const apply = event => {
    event?.preventDefault();
    let a = fromLocalInput(fromText), b = fromLocalInput(toText);
    if (!Number.isFinite(a) || !Number.isFinite(b)) { setFormMsg('Enter both a start and an end time.'); return; }
    if (b <= a) { setFormMsg('The end time must be after the start time.'); return; }
    const now = defaultChartWindow();
    if (a < now.start && now.start - a <= HOUR) a = now.start;
    if (a < now.start) { setFormMsg(`Public data starts ${F.wmd.format(now.start)}, ${F.hm.format(now.start)}. Full history requires approved Team Console access.`); return; }
    if (b > now.end) b = now.end;
    setFormMsg('');
    setDl({ text: '', err: false, busy: false });
    setZoom(null);
    setRange({ start: a, end: b, custom: true });
  };
  const changeInstrument = id => {
    setInst(id);
    setMeas(cfgOf(id).column);
    setMeasurements([cfgOf(id).column]);
    setZoom(null);
    setDl({ text: '', err: false, busy: false });
  };
  const zoomBy = useCallback((dir, anchor = 0.5) => {
    setZoom(current => changeChartZoom(range, current, dir, anchor, current || range));
  }, [range]);

  const downloadChart = () => {
    const g = grid.filter(p => p.t >= windowShown.start && p.t < windowShown.end);
    const q = s => `"${String(s).replaceAll('"', '""')}"`;
    const res = chart.bucket === 15 ? '15min' : 'hourly';
    const lines = [['start_utc', 'start_pacific', q(meas), 'readings'].join(','),
      ...g.map(p => [new Date(p.t).toISOString(), q(`${toLocalInput(p.t).replace('T', ' ')} ${tzAbbr(p.t)}`), p.v === null ? '' : String(p.raw), p.n > 0 ? p.n : ''].join(','))];
    const url = URL.createObjectURL(new Blob([`${lines.join('\n')}\n`], { type: 'text/csv' }));
    const a = Object.assign(document.createElement('a'), { href: url, download: `${inst}_${meas.replace(/[^A-Za-z0-9]+/g, '_')}_${res}_${toLocalInput(windowShown.start).slice(0, 10)}_${toLocalInput(windowShown.end).slice(0, 10)}.csv` });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    setDl({ text: `Downloaded ${g.length.toLocaleString('en-US')} ${res === 'hourly' ? 'hourly' : '15-minute'} averages, including empty periods.`, err: false, busy: false });
  };
  const downloadAll = async () => {
    setDl({ text: 'Preparing the file', err: false, busy: true });
    try {
      const params = { instrument: inst };
      if (range.custom) { params.start = new Date(range.start).toISOString(); params.end = new Date(range.end).toISOString(); }
      const res = await api('/air-quality/v1/observations/export', params);
      const payload = await res.json().catch(() => ({}));
      if (res.status === 404) { setDl({ text: 'No readings are available for this instrument in the selected period.', err: true, busy: false }); return; }
      if (!res.ok || !payload.url) throw new Error(payload.error || 'The CSV could not be prepared. Please try again.');
      if (!Number.isInteger(payload.rows) || payload.rows < 0 || !Number.isFinite(payload.bytes) || payload.bytes < 0) throw new Error('Export size information is unavailable. Please try again.');
      const a = Object.assign(document.createElement('a'), { href: payload.url, download: payload.filename || `${inst}_observations.csv` });
      document.body.append(a); a.click(); a.remove();
      setDl({ text: `Prepared ${payload.rows.toLocaleString('en-US')} readings${Number.isInteger(payload.columns) ? ` with ${payload.columns} columns` : ''} (${bytesText(payload.bytes)}). Every instrument column and individual reading is included; the chart CSV has the averages shown.`
        + (Number.isInteger(payload.excluded_flagged) ? ` Readings flagged in quality review are left out (${payload.excluded_flagged.toLocaleString('en-US')} this time).` : '')
        + (payload.expires_in_seconds ? ` If the download did not start, try again; links expire after ${Math.round(payload.expires_in_seconds / 60)} minutes.` : ''), err: false, busy: false });
    } catch (error) {
      setDl({ text: error.message || 'The CSV could not be prepared. Please try again.', err: true, busy: false });
    }
  };

  return (
    <PageFrame active="review" onNavigate={onNavigate} title="Observations" intro="Public data covers the most recent 14 days. Times are Pacific." refreshKey={refreshKey}
      barAction={<button className="an-bar-action" type="button" onClick={() => setRefreshKey(k => k + 1)}>Refresh</button>}>
      <main id="main">
        <section className="sec pad" aria-labelledby="avg-h">
          <div className="sec-head"><h2 id="avg-h">Averages over time</h2></div>
          <form className="controls" onSubmit={apply} noValidate>
            <label className="fld">Instrument
              <select aria-label="Instrument" value={inst} onChange={e => changeInstrument(e.target.value)}>
                {INSTRUMENTS.map(i => <option key={i.id} value={i.id}>{i.name} ({i.device})</option>)}
              </select>
            </label>
            <label className="fld">Measurement
              <select aria-label="Measurement" value={meas} onChange={e => { setMeas(e.target.value); setZoom(null); }}>
                {measurements.map(col => { const mm = measMeta(col); return <option key={col} value={col}>{mm.label}{mm.unit ? ` (${mm.unit})` : ''}</option>; })}
              </select>
            </label>
            <label className="fld">From (Pacific)<input type="datetime-local" step="60" value={fromText} onChange={e => setFromText(e.target.value)} /></label>
            <label className="fld">To (Pacific)<input type="datetime-local" step="60" value={toText} onChange={e => setToText(e.target.value)} /></label>
            <div className="act"><button className="btn primary" type="submit">Show</button></div>
          </form>
          <p className={`msg ${formMsg || chart.error ? 'err' : ''}`} role="status">{formMsg || chart.error || chart.warning}</p>
          {meas === SMPS_BELOW_20_NM && <p className="small">Estimated over the measured size range. The channel crossing 20 nm contributes only its estimated share below 20 nm.</p>}
          <div className="toolbar">
            <div className="grp" role="group" aria-label="Chart zoom">
              <button className="btn" type="button" onClick={() => zoomBy('in')} disabled={windowShown.end - windowShown.start <= HOUR}>Zoom in</button>
              <button className="btn" type="button" onClick={() => zoomBy('out')} disabled={!zoom}>Zoom out</button>
              <button className="btn" type="button" onClick={() => setZoom(null)} disabled={!zoom}>Reset zoom</button>
              <span className="small" role="status">{chart.loading ? 'Loading' : `Showing ${chart.bucket === 15 ? '15-minute' : 'hourly'} averages`}</span>
            </div>
            <div className="grp">
              <button className="btn" type="button" onClick={downloadChart} disabled={chart.loading || !chart.series.length}>Download chart data (CSV)</button>
              <button className="btn" type="button" onClick={downloadAll} disabled={dl.busy}>{dl.busy ? 'Preparing' : 'Download all columns (CSV)'}</button>
            </div>
          </div>
          <p className={`msg ${dl.err ? 'err' : ''}`} role="status">{dl.text}</p>
          <p className="small">Ctrl or Command and scroll on the chart to zoom. With the chart focused, the arrow keys move between readings and + or − zooms.</p>
          {clamp && <p className="small">Negative black carbon averages are drawn at zero. The numbers, tooltip and CSV keep the signed values.</p>}
          <Chart grid={grid} step={chart.bucket * MINUTE} view={chart.window} name={`${c.name}: ${meta.label}`} unit={meta.unit} d={meta.d}
            clampAtZero={clamp} onZoom={zoomBy} pending={chart.loading} />
        </section>
        <Readings key={`${inst}|${range.start}|${range.end}|${range.custom}|${order}`} inst={inst} range={range} order={order} onOrder={setOrder} refreshKey={refreshKey} />
      </main>
    </PageFrame>
  );
}

function Readings({ inst, range, order, onOrder, refreshKey }) {
  const [cursors, setCursors] = useState(['0']);
  const [page, setPage] = useState(0);
  const [state, setState] = useState({ loading: true, rows: [], columns: [], next: null, error: '' });
  const c = cfgOf(inst);

  useEffect(() => {
    const controller = new AbortController();
    const params = { instrument: inst, limit: String(PAGE_SIZE), order, cursor: cursors[page] ?? '0' };
    if (range.custom) { params.start = new Date(range.start).toISOString(); params.end = new Date(range.end).toISOString(); }
    api('/air-quality/v1/observations', params, { signal: controller.signal })
      .then(async res => {
        const payload = await res.json().catch(() => ({}));
        if (controller.signal.aborted) return;
        if (res.status === 404) { setState({ loading: false, rows: [], columns: [], next: null, error: '' }); return; }
        if (!res.ok) throw new Error(payload.error || 'Readings could not be loaded.');
        if (payload.instrument_id !== inst || !Array.isArray(payload.rows)) throw new Error('The response does not match the selected instrument.');
        setState({ loading: false, rows: payload.rows, columns: payload.columns || [], next: payload.next_cursor ?? null, error: '' });
      })
      .catch(error => { if (!controller.signal.aborted) setState(s => ({ ...s, loading: false, error: error.message || 'Readings could not be loaded.' })); });
    return () => controller.abort();
  }, [inst, range, order, page, cursors, refreshKey]);

  const available = new Set(state.columns.length ? state.columns : Object.keys(state.rows[0]?.values || {}));
  const cols = (READING_COLUMNS[inst] || []).filter(col => available.has(col));
  const noteOf = r => (r.status && r.status !== 'normal'
    ? `${r.status.charAt(0).toUpperCase()}${r.status.slice(1)}${(r.flags || []).map(f => f.reason).filter(Boolean).length ? `: ${r.flags.map(f => f.reason).filter(Boolean).join('; ')}` : ''}` : '');
  const anyNote = state.rows.some(r => noteOf(r));
  const first = page * PAGE_SIZE + 1;
  const tz = state.rows[0] ? tzAbbr(Date.parse(observationTime(state.rows[0]))) : '';
  const newer = order === 'desc' ? 'Newer readings' : 'Earlier readings';
  const older = order === 'desc' ? 'Older readings' : 'Later readings';

  return (
    <section className="sec pad" aria-labelledby="read-h">
      <div className="sec-head"><h2 id="read-h">Individual readings</h2></div>
      <div className="readings-head">
        <p>{c.name} ({c.device}){range.custom ? `, ${F.wmd.format(range.start)}, ${F.hm.format(range.start)} to ${F.wmd.format(range.end)}, ${F.hm.format(range.end)}` : ''}. A review note appears only when a reading was flagged or corrected in quality review.</p>
        <label className="fld">Order
          <select aria-label="Order" value={order} onChange={e => onOrder(e.target.value)}>
            <option value="desc">Newest first</option>
            <option value="asc">Oldest first</option>
          </select>
        </label>
      </div>
      <div className="readings-wrap">
        <table className="readings">
          <caption className="vh">{c.name} readings</caption>
          <thead><tr><th scope="col">Time{tz ? ` (${tz})` : ''}</th>{cols.map(col => { const mm = measMeta(col); return <th key={col} scope="col" className="num">{mm.label}{mm.unit ? ` (${mm.unit})` : ''}</th>; })}{anyNote && <th scope="col">Review</th>}</tr></thead>
          <tbody>
            {state.loading && !state.rows.length && <tr><td colSpan={cols.length + 2}>Loading readings</td></tr>}
            {!state.loading && !state.rows.length && !state.error && <tr><td colSpan={cols.length + 2}>No readings in this period.</td></tr>}
            {state.rows.map((r, i) => {
              const t = Date.parse(observationTime(r));
              return (
                <tr key={r.row_key ?? i}>
                  <td>{Number.isFinite(t) ? `${F.md.format(t)}, ${F.hms.format(t)}` : r.timestamp}</td>
                  {cols.map(col => <td key={col} className="num">{formatReadingValue(expandExponent(r.values?.[col]), col)}</td>)}
                  {anyNote && <td className="note">{noteOf(r)}</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="pager">
        <button className="btn" type="button" disabled={page === 0 || state.loading} onClick={() => { setState(st => ({ ...st, loading: true })); setPage(p => p - 1); }}>{newer}</button>
        <button className="btn" type="button" disabled={!state.next || state.loading} onClick={() => { setState(st => ({ ...st, loading: true })); setCursors(cs => { const n = cs.slice(0, page + 1); n[page + 1] = String(state.next); return n; }); setPage(p => p + 1); }}>{older}</button>
        <span className="small" aria-live="polite">{state.rows.length ? `Readings ${first.toLocaleString('en-US')} to ${(first + state.rows.length - 1).toLocaleString('en-US')}` : ''}</span>
      </div>
      <p className={`msg ${state.error ? 'err' : ''}`} role="status">{state.error || (!anyNote && state.rows.length ? 'None of these readings were flagged or corrected.' : '')}</p>
    </section>
  );
}
