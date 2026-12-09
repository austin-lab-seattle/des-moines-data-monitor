import { lazy, Suspense, useEffect, useState } from 'react';
import AirNow from './AirNow.jsx';
import ObservationsPage from './ObservationsPage.jsx';
import DevelopersPage from './DevelopersPage.jsx';

// Aircraft work has a separate local workspace and is not part of public navigation.
const FlightsLive = import.meta.env.DEV ? lazy(() => import('./FlightsLive.jsx')) : null;
const isAircraftWorkspace = import.meta.env.DEV && window.location.pathname === '/lab/aircraft';

const PATHS = { overview: '/', review: '/observations', api: '/developers', aircraft: '/lab/aircraft' };
const viewFor = path => (isAircraftWorkspace ? 'aircraft' : path === '/developers' ? 'api' : path === '/observations' ? 'review' : 'overview');
const TITLES = {
  overview: 'Des Moines Air: air quality in Des Moines, Washington',
  review: 'Observations | Des Moines Air',
  api: 'Developers | Des Moines Air',
  aircraft: 'Aircraft | Des Moines Air',
};

export default function Dashboard() {
  const [view, setView] = useState(() => viewFor(window.location.pathname));

  useEffect(() => { document.title = TITLES[view]; }, [view]);
  useEffect(() => {
    const back = () => setView(viewFor(window.location.pathname));
    window.addEventListener('popstate', back);
    return () => window.removeEventListener('popstate', back);
  }, []);

  const navigate = next => {
    setView(next);
    if (window.location.pathname !== PATHS[next] || window.location.hash) window.history.pushState({}, '', PATHS[next]);
    window.scrollTo(0, 0);
  };

  if (view === 'review') return <ObservationsPage onNavigate={navigate} />;
  if (view === 'api') return <DevelopersPage onNavigate={navigate} />;
  if (view === 'aircraft' && FlightsLive) {
    return <Suspense fallback={<div className="loading-screen">Loading aircraft workspace…</div>}><FlightsLive /></Suspense>;
  }
  return <AirNow onNavigate={navigate} />;
}
