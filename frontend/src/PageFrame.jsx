import { useEffect, useState } from 'react';
import { SiteBar } from './AirNow.jsx';
import { fetchApiRead } from './apiFetch.js';
import { observationTime } from './dataPresentation.js';
import { readingStamp } from './airNow.js';
import './Pages.css';

const IDS = ['SMPS', 'NEPH-PM25', 'NO2-CAPS', 'BC-MA200', 'CO2-LICOR'];

// Newest reading time across the instruments, for the masthead.
function useLatestStamp(refreshKey = 0) {
  const [stamp, setStamp] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    Promise.all(IDS.map(id => fetchApiRead(`/air-quality/v1/observations?${new URLSearchParams({ instrument: id, limit: '1', order: 'desc' })}`, { signal: controller.signal })
      .then(r => (r.ok ? r.json() : null))
      .then(j => (j?.instrument_id === id ? Date.parse(observationTime(j.rows?.[0])) : NaN))
      .catch(() => NaN)))
      .then(times => {
        const t = Math.max(...times.filter(Number.isFinite));
        if (!controller.signal.aborted && Number.isFinite(t)) setStamp(`Latest reading ${readingStamp(t, Date.now())}`);
      });
    return () => controller.abort();
  }, [refreshKey]);
  return stamp;
}

export default function PageFrame({ active, onNavigate, title, intro, headClass = '', headExtra, barAction, refreshKey, children }) {
  const stamp = useLatestStamp(refreshKey);
  const go = (event, view) => { event.preventDefault(); onNavigate(view); };
  return (
    <div className="dma">
      <a className="skip" href="#main">Skip to content</a>
      <header className="field an-masthead">
        <SiteBar active={active} onNavigate={onNavigate}>
          {barAction}
          <p className="an-stamp">{stamp}</p>
        </SiteBar>
        <div className={`pad pagehead ${headClass}`}>
          <div><h1>{title}</h1>{intro && <p>{intro}</p>}</div>
          {headExtra}
        </div>
      </header>
      {children}
      <footer className="foot pad">
        <a className="mark" href="/" onClick={e => go(e, 'overview')}>Des Moines Air</a>
        <p>Data from the Austin Lab, <a href="https://deohs.washington.edu/">Department of Environmental &amp; Occupational Health Sciences</a>, University of Washington. Readings may be revised after quality review. Times are Pacific.</p>
        <nav aria-label="Footer">
          <a href="/observations" onClick={e => go(e, 'review')}>Observations</a>
          <a href="/developers" onClick={e => go(e, 'api')}>Developers</a>
        </nav>
      </footer>
    </div>
  );
}
