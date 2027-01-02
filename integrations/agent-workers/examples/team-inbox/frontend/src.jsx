import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

// Reuse the Modern Web tasks API. A completed task is a resolved request.
async function api(path = '', method = 'GET', body) {
  const response = await fetch('./api/tasks' + path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error('Request failed');
  return response.json();
}

const icons = {
  refresh: 'M20 10a8 8 0 1 0-1 6M20 4v6h-6',
  add: 'M12 5v14M5 12h14',
  resolve: 'm5 12 5 5 9-10',
  reopen: 'M4 10h10a6 6 0 0 1 0 12M10 4l-6 6 6 6',
};

function Icon({ name }) {
  return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d={icons[name]} /></svg>;
}

function Empty({ resolved }) {
  return (
    <div className="empty">
      <svg viewBox="0 0 184 112" width="166" aria-hidden="true">
        <ellipse cx="92" cy="99" rx="70" ry="6" fill="#7792d2" opacity=".18" />
        <g stroke="#263f74" strokeWidth="2.3" strokeLinejoin="round" strokeLinecap="round">
          <path d="M35 78 49 42h86l14 36Z" fill="#87a4ed" />
          <g transform="rotate(-10 92 55)">
            <rect x="57" y="20" width="70" height="58" rx="6" fill="#fffef8" />
            <path d="M69 35h40M69 45h24" stroke="#91a9df" />
          </g>
          <path d="M35 70h39l6 10h24l6-10h39v20a7 7 0 0 1-7 7H42a7 7 0 0 1-7-7Z" fill="#baceff" />
          <circle cx="125" cy="28" r="17" fill={resolved ? '#9be3c9' : '#ffcc73'} />
          <path d={resolved ? 'm118 28 5 5 9-11' : 'M125 21v14m-7-7h14'} />
          <path d="m34 27 5 5M28 42h7m10-25 2 7m105 29 7-4" stroke="#849cdc" />
        </g>
      </svg>
      <h2>{resolved ? 'No resolved requests yet' : 'Your inbox is clear'}</h2>
      <p>{resolved ? 'Resolve an incoming request to move it here.' : 'New requests will appear here, newest first.'}</p>
    </div>
  );
}

function Inbox() {
  const [items, setItems] = useState(null);
  const [title, setTitle] = useState('');
  const [resolved, setResolved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function run(action) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await action();
    } catch {
      setError('Couldn’t update the inbox. Refresh to check the latest requests.');
    } finally {
      setBusy(false);
    }
  }

  const refresh = () => run(async () => setItems(await api()));
  useEffect(() => { refresh(); }, []);

  function add(event) {
    event.preventDefault();
    if (!title.trim() || !items) return;
    run(async () => {
      const created = await api('', 'POST', { title: title.trim() });
      setItems([created, ...items]);
      setTitle('');
      setResolved(false);
    });
  }

  function move(item) {
    run(async () => {
      const updated = await api('/' + item.id, 'PATCH', { completed: !item.completed });
      setItems(items.map(row => row.id === item.id ? updated : row));
    });
  }

  const incoming = items?.filter(item => !item.completed);
  const done = items?.filter(item => item.completed);
  const visible = resolved ? done : incoming;
  return (
    <main>
      <header>
        <h1>
          <svg viewBox="0 0 40 40" width="40" aria-hidden="true">
            <rect width="40" height="40" rx="12" fill="#345bc3" />
            <path d="M8 22 12 11h16l4 11v7H8Z M8 22h7l2 3h6l2-3h7" className="icon" stroke="white" />
            <circle cx="29" cy="11" r="5" fill="#ffcc73" stroke="#345bc3" strokeWidth="2" />
          </svg>
          Team Inbox
        </h1>
        <button onClick={refresh} disabled={busy}><Icon name="refresh" />Refresh</button>
      </header>
      <form onSubmit={add}>
        <label htmlFor="title">New request</label>
        <div className="compose">
          <input id="title" placeholder="What needs attention?" value={title} required readOnly={busy}
            onChange={event => setTitle(Array.from(event.target.value).slice(0, 180).join(''))} />
          <button className="primary" disabled={busy || !items || !title.trim()}>
            <Icon name="add" />Add request
          </button>
        </div>
      </form>
      {error && <p role="alert">{error}</p>}
      <section aria-label="Requests" aria-busy={busy}>
        <nav aria-label="Request status">
          <button aria-pressed={!resolved} onClick={() => setResolved(false)}>
            Incoming <span>{incoming?.length ?? '–'}</span>
          </button>
          <button aria-pressed={resolved} onClick={() => setResolved(true)}>
            Resolved <span>{done?.length ?? '–'}</span>
          </button>
        </nav>
        {!items && !error && <p className="loading" role="status">Loading requests…</p>}
        {visible?.length === 0 && <Empty resolved={resolved} />}
        {visible?.length > 0 && <ul>
          {visible.map(item => (
            <li key={item.id}>
              <span className="number">#{item.id}</span>
              <bdi>{item.title}</bdi>
              <button disabled={busy} onClick={() => move(item)}>
                <Icon name={resolved ? 'reopen' : 'resolve'} />{resolved ? 'Reopen' : 'Resolve'}
              </button>
            </li>
          ))}
        </ul>}
      </section>
    </main>
  );
}

createRoot(document.getElementById('root')).render(<Inbox />);
