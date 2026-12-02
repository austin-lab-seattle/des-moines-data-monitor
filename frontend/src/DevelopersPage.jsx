import { useEffect, useState } from 'react';
import PageFrame from './PageFrame.jsx';
import { fetchApiRead } from './apiFetch.js';
import { INSTRUMENTS, measMeta } from './observationsMeta.js';

// Developer documentation, ported from the supplied developers-redesigned.html.
// Endpoint definitions and code snippets are the documented API contract.
const API_BASE_URL = window.location.origin;
const RESEARCH_API_PATHS = {
  summary: '/air-quality/v1/keyed/summary',
  timeseries: '/air-quality/v1/keyed/timeseries',
  observations: '/air-quality/v1/keyed/observations',
  observationsExport: '/air-quality/v1/keyed/observations/export',
};
const documentedApiUrl = path => `${API_BASE_URL}${path}`;

const SNIPPET_TASKS = [
  { value: 'raw', label: 'CSV export' },
  { value: 'series', label: 'Time series' },
  { value: 'records', label: 'Records (JSON)' },
];

const SNIPPET_LANGS = [
  { value: 'python', label: 'Python' },
  { value: 'r', label: 'R' },
  { value: 'curl', label: 'curl' },
];

const PUBLIC_ENDPOINTS = [
  {
    id: 'metrics',
    method: 'GET',
    path: RESEARCH_API_PATHS.summary,
    title: 'Dashboard summary',
    summary: 'Returns the dashboard summary: upload freshness, instrument inventory, raw upload counts, cleaned row counts and site status.',
    access: 'Read',
    apiCall: `curl --fail-with-body -sS -H "x-api-key: $AQ_API_KEY" "${documentedApiUrl(RESEARCH_API_PATHS.summary)}"`,
    params: [
      { name: 'None', required: '-', description: 'This endpoint does not require query parameters.' },
    ],
    responseFields: ['refreshTime', 'systemStatus', 'kpis', 'instruments'],
  },
  {
    id: 'series',
    method: 'GET',
    path: RESEARCH_API_PATHS.timeseries,
    title: 'Time series',
    summary: 'Returns the mean of one measurement over fixed periods, computed from the cleaned records.',
    access: 'Read',
    apiCall: `curl --fail-with-body -sS -H "x-api-key: $AQ_API_KEY" "${documentedApiUrl(RESEARCH_API_PATHS.timeseries)}?instrument=SMPS&measurement=Total%20Concentration%20(%23/cm%C2%B3)"`,
    params: [
      { name: 'instrument', required: 'Yes', description: 'Instrument ID such as SMPS, NO2-CAPS, CO2-LICOR, NEPH-PM25, or BC-MA200.' },
      { name: 'measurement', required: 'No', description: 'Measurement column name. If omitted, the API chooses a default for the instrument.' },
      { name: 'start', required: 'No', description: 'ISO timestamp. Records before this time are excluded.' },
      { name: 'end', required: 'No', description: 'ISO timestamp. Records after this time are excluded.' },
      { name: 'bucket_minutes', required: 'No', description: 'Aggregation resolution: 1, 5, 15, or 60 minutes. Defaults to 60.' },
    ],
    responseFields: ['instrument_id', 'measurement', 'measurements', 'bucket_minutes', 'series', 'plotted_rows'],
  },
  {
    id: 'observations',
    method: 'GET',
    path: RESEARCH_API_PATHS.observations,
    title: 'Observations',
    summary: 'Returns cleaned individual readings, one page at a time, with their timestamps and measurement values.',
    access: 'Read',
    apiCall: `curl --fail-with-body -sS -H "x-api-key: $AQ_API_KEY" "${documentedApiUrl(RESEARCH_API_PATHS.observations)}?instrument=SMPS&limit=100&order=desc"`,
    params: [
      { name: 'instrument', required: 'Yes', description: 'Instrument ID.' },
      { name: 'start', required: 'No', description: 'ISO timestamp filter.' },
      { name: 'end', required: 'No', description: 'ISO timestamp filter.' },
      { name: 'limit', required: 'No', description: 'Number of records per page. The API caps the value.' },
      { name: 'cursor', required: 'No', description: 'Pagination cursor returned by the previous response.' },
      { name: 'order', required: 'No', description: 'Use asc or desc.' },
    ],
    responseFields: ['columns', 'rows', 'next_cursor'],
  },
  {
    id: 'observations-export',
    method: 'GET',
    path: RESEARCH_API_PATHS.observationsExport,
    title: 'Observation export',
    summary: 'Returns a short-lived download link for a cleaned CSV covering a bounded date range.',
    access: 'Read',
    apiCall: `curl --fail-with-body -sS -H "x-api-key: $AQ_API_KEY" "${documentedApiUrl(RESEARCH_API_PATHS.observationsExport)}?instrument=SMPS"`,
    params: [
      { name: 'instrument', required: 'Yes', description: 'Instrument ID.' },
      { name: 'start', required: 'No', description: 'ISO timestamp within the latest 14 days. Defaults to the public window start.' },
      { name: 'end', required: 'No', description: 'ISO timestamp within the public window. Defaults to now.' },
    ],
    responseFields: ['instrument_id', 'filename', 'rows', 'start', 'end', 'bytes', 'url'],
  },
];


function buildSnippet({ task, lang, instrument, measurement }) {
  const base = API_BASE_URL;
  const encodedMeasurement = encodeURIComponent(measurement || '');

  if (task === 'raw') {
    if (lang === 'r') {
      return `library(jsonlite)
library(httr)

api_key <- Sys.getenv("AQ_API_KEY")
headers <- c("x-api-key" = api_key)

# 1. Ask the API for a short-lived export link (valid ~5 min)
response <- GET("${base}${RESEARCH_API_PATHS.observationsExport}?instrument=${instrument}",
                add_headers(.headers = headers))
stop_for_status(response)
meta <- fromJSON(content(response, "text", encoding = "UTF-8"))

# 2. Download the cleaned CSV (public access covers the latest 14 days)
download.file(meta$url, "${instrument}_observations.csv", mode = "wb")
df <- read.csv("${instrument}_observations.csv", check.names = FALSE)

nrow(df)`;
    }
    if (lang === 'python') {
      return `import os
import requests
import pandas as pd

# The API returns a short-lived download link; pandas reads it directly
headers = {"x-api-key": os.environ["AQ_API_KEY"]}
response = requests.get(
    "${base}${RESEARCH_API_PATHS.observationsExport}",
    params={"instrument": "${instrument}"},
    headers=headers,
)
response.raise_for_status()
url = response.json()["url"]

df = pd.read_csv(url)
print(df.shape)`;
    }
    return `# 1. Get a short-lived export link
curl --fail-with-body -sS -H "x-api-key: $AQ_API_KEY" "${base}${RESEARCH_API_PATHS.observationsExport}?instrument=${instrument}"

# 2. Download using the "url" field from the JSON response
curl -o ${instrument}_observations.csv "PASTE_URL_HERE"`;
  }

  if (task === 'series') {
    if (lang === 'r') {
      return `library(jsonlite)
library(httr)

api_key <- Sys.getenv("AQ_API_KEY")
headers <- c("x-api-key" = api_key)

# Hourly mean of one measurement. res$measurements lists the choices.
response <- GET("${base}${RESEARCH_API_PATHS.timeseries}?instrument=${instrument}&measurement=${encodedMeasurement}",
                add_headers(.headers = headers))
stop_for_status(response)
res <- fromJSON(content(response, "text", encoding = "UTF-8"))

ts <- res$series          # data.frame: t (hour, UTC), v (hourly mean)
head(ts)`;
    }
    if (lang === 'python') {
      return `import os
import requests
import pandas as pd

headers = {"x-api-key": os.environ["AQ_API_KEY"]}
response = requests.get("${base}${RESEARCH_API_PATHS.timeseries}", params={
    "instrument": "${instrument}",
    "measurement": "${measurement}",
}, headers=headers)
response.raise_for_status()
res = response.json()

ts = pd.DataFrame(res["series"])   # columns: t (hour, UTC), v (hourly mean)
print(res["measurements"])          # available measurements
ts.head()`;
    }
    return `curl --fail-with-body -sS -H "x-api-key: $AQ_API_KEY" "${base}${RESEARCH_API_PATHS.timeseries}?instrument=${instrument}&measurement=${encodedMeasurement}"`;
  }

  if (lang === 'r') {
    return `library(jsonlite)
library(httr)

api_key <- Sys.getenv("AQ_API_KEY")
headers <- c("x-api-key" = api_key)

# Paginated cleaned observations (100 per page)
response <- GET("${base}${RESEARCH_API_PATHS.observations}?instrument=${instrument}&limit=100",
                add_headers(.headers = headers))
stop_for_status(response)
res <- fromJSON(content(response, "text", encoding = "UTF-8"))

records <- res$rows        # each row: timestamp and measurement values
res$next_cursor            # pass as &cursor= to fetch the next page`;
  }
  if (lang === 'python') {
    return `import os
import requests

headers = {"x-api-key": os.environ["AQ_API_KEY"]}
response = requests.get("${base}${RESEARCH_API_PATHS.observations}", params={
    "instrument": "${instrument}",
    "limit": 100,
}, headers=headers)
response.raise_for_status()
res = response.json()

rows = res["rows"]                 # timestamp and measurement values
next_cursor = res["next_cursor"]   # pass as cursor= for the next page`;
  }
  return `curl --fail-with-body -sS -H "x-api-key: $AQ_API_KEY" "${base}${RESEARCH_API_PATHS.observations}?instrument=${instrument}&limit=100"`;
}


const LIMITS = [['Requests / minute', '30'], ['Requests / day', '5,000'], ['CSV exports / day', '20']];
const NOTES = { raw: 'Every column for one instrument, as a CSV file.', records: 'Individual cleaned readings, one page at a time.' };

function CopyButton({ text, label = 'Copy' }) {
  const [state, setState] = useState(label);
  const copy = async () => {
    try { await navigator.clipboard.writeText(text); setState('Copied'); }
    catch { setState('Select the text and copy it'); }
    setTimeout(() => setState(label), 2500);
  };
  return <button className="quiet" type="button" onClick={copy} aria-live="polite">{state}</button>;
}

function Tabs({ label, items, value, onChange }) {
  const onKey = e => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    const i = items.findIndex(t => t.value === value);
    const next = items[(i + (e.key === 'ArrowRight' ? 1 : items.length - 1)) % items.length];
    onChange(next.value);
    e.currentTarget.querySelector(`[data-k="${next.value}"]`)?.focus();
  };
  return (
    <div className="tabs" role="tablist" aria-label={label} onKeyDown={onKey}>
      {items.map(t => <button key={t.value} data-k={t.value} type="button" role="tab" aria-selected={t.value === value} tabIndex={t.value === value ? 0 : -1} onClick={() => onChange(t.value)}>{t.label}</button>)}
    </div>
  );
}

function KeyRequest() {
  const [form, setForm] = useState({ name: '', email: '', organization: '', useCase: '' });
  const [state, setState] = useState({ busy: false, text: '', err: false });
  const set = field => e => setForm(f => ({ ...f, [field]: e.target.value }));
  const submit = async e => {
    e.preventDefault();
    if (!e.currentTarget.checkValidity()) { e.currentTarget.reportValidity(); setState({ busy: false, text: 'Fill in your name, a valid work email and how you will use the data.', err: true }); return; }
    setState({ busy: true, text: 'Sending', err: false });
    try {
      const res = await fetchApiRead('/air-quality/v1/access-requests', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: form.name, email: form.email, organization: form.organization, use_case: form.useCase }),
      });
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(payload.error || 'The access request service is not available at the moment.');
      setState({ busy: false, text: payload.message || 'Check your email for the verification link.', err: false });
      setForm({ name: '', email: '', organization: '', useCase: '' });
    } catch (error) {
      setState({ busy: false, text: error.message || 'The access request service is not available at the moment.', err: true });
    }
  };
  return (
    <>
      <form className="key-form" onSubmit={submit} noValidate>
        <label className="fld">Name<input value={form.name} onChange={set('name')} autoComplete="name" required /></label>
        <label className="fld">Work email<input value={form.email} onChange={set('email')} type="email" autoComplete="email" required /></label>
        <label className="fld wide">Organization<input value={form.organization} onChange={set('organization')} autoComplete="organization" /></label>
        <label className="fld wide">How you will use the data<textarea value={form.useCase} onChange={set('useCase')} required rows="4" /></label>
        <div className="wide actions"><button className="btn primary" type="submit" disabled={state.busy}>{state.busy ? 'Sending request' : 'Send request'}</button><span className="small">Email verification and team approval required.</span></div>
      </form>
      <p className={`msg ${state.err ? 'err' : ''}`} role="status">{state.text}</p>
    </>
  );
}

const TOC = [
  { id: 'overview', label: 'Get started' },
  { id: 'auth', label: 'Authentication' },
  { id: 'endpoints', label: 'API reference', children: PUBLIC_ENDPOINTS.map(e => ({ id: `ep-${e.id}`, label: e.title })) },
  { id: 'examples', label: 'Code examples' },
  { id: 'limits', label: 'Usage limits' },
  { id: 'key', label: 'Request an API key' },
];

export default function DevelopersPage({ onNavigate }) {
  const [task, setTask] = useState('raw');
  const [lang, setLang] = useState('python');
  const [instrument, setInstrument] = useState('SMPS');
  const [measurement, setMeasurement] = useState(INSTRUMENTS[0].column);
  const [measurements, setMeasurements] = useState([INSTRUMENTS[0].column]);
  const [current, setCurrent] = useState('overview');

  useEffect(() => {
    let cancelled = false;
    const fallback = INSTRUMENTS.find(i => i.id === instrument).column;
    fetchApiRead(`/air-quality/v1/timeseries?${new URLSearchParams({ instrument })}`)
      .then(res => res.json())
      .then(data => {
        if (cancelled) return;
        const list = (data.measurements || []).filter(name => String(name).toUpperCase() !== 'HHMMSS');
        setMeasurements(list.length ? list : [fallback]);
        setMeasurement(data.measurement || fallback);
      })
      .catch(() => { if (!cancelled) { setMeasurements([fallback]); setMeasurement(fallback); } });
    return () => { cancelled = true; };
  }, [instrument]);

  useEffect(() => {
    const ids = TOC.map(t => t.id);
    const update = () => {
      let active = ids[0];
      for (const id of ids) { const el = document.getElementById(id); if (el && el.getBoundingClientRect().top <= 100) active = id; }
      setCurrent(active);
    };
    window.addEventListener('scroll', update, { passive: true });
    window.addEventListener('resize', update);
    update();
    return () => { window.removeEventListener('scroll', update); window.removeEventListener('resize', update); };
  }, []);

  const code = buildSnippet({ task, lang, instrument, measurement });
  const note = task === 'series' ? `Hourly means of ${measMeta(measurement).label}.` : NOTES[task];

  return (
    <PageFrame active="api" onNavigate={onNavigate} title="Developers" headClass="dev"
      intro="A read-only API for Des Moines air monitoring data. Access cleaned observations, time-series averages and CSV exports for your research."
      headExtra={<div className="hero-actions"><a className="btn primary" href="#key">Request an API key</a><a className="btn secondary" href="#examples">Code examples</a></div>}>
      <div className="docs pad">
        <nav className="toc" aria-label="On this page">
          <p>On this page</p>
          <ul>
            {TOC.map(item => (
              <li key={item.id}>
                <a href={`#${item.id}`} aria-current={current === item.id ? 'location' : undefined}>{item.label}</a>
                {item.children && <ul>{item.children.map(ch => <li key={ch.id}><a href={`#${ch.id}`}>{ch.label}</a></li>)}</ul>}
              </li>
            ))}
          </ul>
        </nav>
        <main className="article" id="main">
          <section className="sec" id="overview" aria-labelledby="overview-h">
            <h2 id="overview-h">Get started</h2>
            <p>Use the API to bring air monitoring data into your own analysis in Python, R or any HTTP client.</p>
            <div className="baseurl"><span className="lbl">Base URL</span><code>{API_BASE_URL}</code><CopyButton text={API_BASE_URL} /></div>
            <ol className="quicksteps">
              <li><strong>Request access</strong><span>Apply for a personal read-only key using a work email.</span></li>
              <li><strong>Authenticate</strong><span>Send the key in the <code>x-api-key</code> request header.</span></li>
              <li><strong>Query the data</strong><span>Choose an endpoint and use its query parameters.</span></li>
            </ol>
            <p className="public-note">The pages of this site read the same data without a key through <code>/air-quality/v1/</code>, limited to the most recent 14 days.</p>
          </section>

          <section className="sec" id="auth" aria-labelledby="auth-h">
            <h2 id="auth-h">Authentication</h2>
            <p>Every endpoint below requires a valid key in a request header. Invalid keys are rejected. Keys are read-only, so they cannot change monitoring records.</p>
            <pre><code>x-api-key: YOUR_API_KEY</code></pre>
          </section>

          <section className="sec" id="endpoints" aria-labelledby="ep-h">
            <h2 id="ep-h">API reference</h2>
            <p className="small">Four read-only endpoints. All requests use the GET method and require an API key.</p>
            {PUBLIC_ENDPOINTS.map(e => {
              const params = e.params.filter(p => p.name !== 'None');
              return (
                <article className="endpoint" id={`ep-${e.id}`} key={e.id} aria-labelledby={`ep-${e.id}-h`}>
                  <h3 id={`ep-${e.id}-h`}>{e.title}</h3>
                  <p className="path"><b>{e.method}</b>{e.path}</p>
                  <p style={{ marginTop: 8 }}>{e.summary}</p>
                  {params.length ? (
                    <table className="params">
                      <caption className="vh">{e.title} parameters</caption>
                      <thead><tr><th scope="col">Parameter</th><th scope="col">Required</th><th scope="col">Description</th></tr></thead>
                      <tbody>{params.map(p => <tr key={p.name}><td><code>{p.name}</code></td><td>{p.required}</td><td>{p.description}</td></tr>)}</tbody>
                    </table>
                  ) : <p className="small" style={{ marginTop: 8 }}>No query parameters.</p>}
                  <p className="fields">Response fields: {e.responseFields.map((f, i) => <span key={f}>{i ? ', ' : ''}<code>{f}</code></span>)}</p>
                  <div className="code-head"><p className="small">Example request</p><CopyButton text={e.apiCall} /></div>
                  <pre><code>{e.apiCall}</code></pre>
                </article>
              );
            })}
          </section>

          <section className="sec" id="examples" aria-labelledby="ex-h">
            <h2 id="ex-h">Code examples</h2>
            <p>Choose a task, instrument and language to generate a ready-to-copy example.</p>
            <div className="example-shell">
              <div className="example-controls">
                <Tabs label="Task" items={SNIPPET_TASKS} value={task} onChange={setTask} />
                <div className="row">
                  <Tabs label="Language" items={SNIPPET_LANGS} value={lang} onChange={setLang} />
                  <div className="selects">
                    <label className="fld">Instrument
                      <select aria-label="Instrument" value={instrument} onChange={e => setInstrument(e.target.value)}>
                        {INSTRUMENTS.map(i => <option key={i.id} value={i.id}>{i.name} ({i.id})</option>)}
                      </select>
                    </label>
                    {task === 'series' && <label className="fld">Measurement
                      <select aria-label="Measurement" value={measurement} onChange={e => setMeasurement(e.target.value)}>
                        {measurements.map(name => <option key={name} value={name}>{measMeta(name).label}{measMeta(name).unit ? ` (${measMeta(name).unit})` : ''}</option>)}
                      </select>
                    </label>}
                  </div>
                </div>
              </div>
              <div className="example-toolbar"><p className="small">{note}</p><CopyButton text={code} /></div>
              <pre><code>{code}</code></pre>
            </div>
          </section>

          <section className="sec" id="limits" aria-labelledby="lim-h">
            <h2 id="lim-h">Usage limits</h2>
            <p>Limits apply to each personal API key.</p>
            <dl className="limit-grid">{LIMITS.map(([t, v]) => <div key={t}><dt>{t}</dt><dd>{v}</dd></div>)}</dl>
            <p>Use pagination, cache your analysis results, and request a fresh export link for each download.</p>
          </section>

          <section className="sec" id="key" aria-labelledby="key-h">
            <h2 id="key-h">Request an API key</h2>
            <p>Submit your details and verify your email. The research team reviews each request and emails a personal read-only key after approval.</p>
            <KeyRequest />
          </section>
        </main>
      </div>
    </PageFrame>
  );
}
