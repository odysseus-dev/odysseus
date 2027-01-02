import React, { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

async function api(path, method = 'GET', payload) {
  const response = await fetch('./api/' + path, {
    method, cache: 'no-store',
    headers: payload ? { 'Content-Type': 'application/json' } : {},
    body: payload ? JSON.stringify(payload) : undefined,
  });
  if (!response.ok) throw new Error('Request failed');
  if (response.status !== 202 && response.status !== 204) return response.json();
}

const icons = {
  board: 'M3 4h18v16H3zM12 4v16M6 8h3m-3 4h3m6-4h3',
  report: 'M4 3h12l4 4v14H4zM15 3v5h5M8 17v-3m4 3v-7m4 7v-5',
  plus: 'M5 12h14m-7-7v14',
  check: 'm5 12 4.5 4.5L19 7',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0zm-2 5 6 6',
  refresh: 'M20 10a8 8 0 1 0-1 6m1-12v6h-6',
  edit: 'm14 6 4 4M4 16 16.5 3.5a2 2 0 0 1 3 0l1 1a2 2 0 0 1 0 3L8 20l-5 1z',
  trash: 'M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7',
  empty: 'M3 12 7 5h10l4 7v7H3zM3 12h5l2 3h4l2-3h5',
  download: 'M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4',
};

function Icon({ name }) {
  return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d={icons[name]} /></svg>;
}

function timestamp(value) {
  return new Date(value).toLocaleString('en-US', {
    month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit',
  });
}

function Completion({ completed, total }) {
  const percent = total ? Math.round(completed / total * 100) : 0;
  return (
    <div className="completion">
      <progress aria-label="Tasks completed" value={completed} max={total || 1} />
      <span>{percent}%</span>
    </div>
  );
}

function Sidebar({ page, navigate, reports, running }) {
  const latest = reports?.find(item => item.status === 'ready');
  return (
    <aside>
      <div className="brand">
        <svg viewBox="0 0 36 36" width="34" height="34" aria-hidden="true">
          <path fill="#9fbfff" d="M2 5h20l7 7H9zM2 16h9l9 9h-9z" />
          <path fill="#5ae2c6" d="M34 12 15 31H5l19-19z" />
        </svg>
        Relay
      </div>
      <nav aria-label="Workspace">
        <div className="kicker">Workspace</div>
        {['Task board', 'Reports'].map((name, index) => (
          <button key={name} aria-current={page === name ? 'page' : undefined} onClick={() => navigate(name)}>
            <Icon name={index ? 'report' : 'board'} />{name}
            {index === 1 && running && <span className="spinner" aria-label="Report in progress" />}
          </button>
        ))}
      </nav>
      {latest && <div className="summary">
        <div className="kicker">Latest report</div>
        <strong>{latest.completed} of {latest.total} completed</strong>
        <Completion {...latest} />
        <time dateTime={latest.created_at}>{timestamp(latest.created_at)}</time>
      </div>}
    </aside>
  );
}

function TaskDialog({ selected, onClose, onSave }) {
  const dialog = useRef(null);
  const [title, setTitle] = useState(selected.task?.title || '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(false);
  const removing = selected.type === 'Delete';
  useEffect(() => { dialog.current.showModal(); }, []);
  async function submit(event) {
    event.preventDefault();
    if (saving || (!removing && !title.trim())) return;
    setSaving(true);
    try {
      await onSave(title.trim());
      onClose();
    } catch {
      setError(true);
      setSaving(false);
    }
  }
  return (
    <dialog ref={dialog} aria-labelledby="dialog-title" onCancel={event => {
      event.preventDefault();
      if (!saving) onClose();
    }}>
      <form onSubmit={submit}>
        <h2 id="dialog-title">{selected.type} task{removing ? '?' : ''}</h2>
        {removing ? <p>“{title}” will be removed from the board. You can’t undo this.</p> :
          <label>Task title
            <input autoFocus required maxLength={180} value={title} placeholder="What needs to be done?"
              readOnly={saving} onChange={event => setTitle(event.target.value)} />
          </label>}
        {error && <p role="alert">Couldn’t save this change. Please try again.</p>}
        <footer>
          <button type="button" disabled={saving} onClick={onClose}>Cancel</button>
          <button className={removing ? 'danger' : 'primary'} disabled={saving || (!removing && !title.trim())}>
            {selected.type === 'Edit' ? 'Save changes' : selected.type + ' task'}
          </button>
        </footer>
      </form>
    </dialog>
  );
}

function Board() {
  const [tasks, setTasks] = useState(null);
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState(null);
  const [pending, setPending] = useState(null);
  const [error, setError] = useState('');
  const [drag, setDrag] = useState(null);
  async function load() {
    setError('');
    try { setTasks(await api('tasks')); }
    catch { setError('Couldn’t load tasks.'); }
  }
  useEffect(() => { load(); }, []);

  async function update(id, patch) {
    const updated = await api('tasks/' + id, 'PATCH', patch);
    setTasks(items => items.map(task => task.id === id ? updated : task));
  }
  async function save(title) {
    const { type, task } = selected;
    if (type === 'New') {
      const created = await api('tasks', 'POST', { title });
      setTasks(items => [created, ...items]);
      setQuery('');
    } else if (type === 'Edit') {
      await update(task.id, { title });
    } else {
      await api('tasks/' + task.id, 'DELETE');
      setTasks(items => items.filter(item => item.id !== task.id));
    }
    setError('');
  }
  async function toggle(task) {
    if (pending !== null) return;
    setPending(task.id);
    setError('');
    try { await update(task.id, { completed: !task.completed }); }
    catch { setError('Couldn’t move the task. Please try again.'); }
    finally { setPending(null); }
  }
  const completed = tasks?.filter(task => task.completed).length || 0;
  const matches = tasks?.filter(task => task.title.toLowerCase().includes(query.trim().toLowerCase()));
  return (
    <>
      <div className="heading">
        <h1>Task board</h1>
        <button className="primary" disabled={!tasks} onClick={() => setSelected({ type: 'New' })}>
          <Icon name="plus" />New task
        </button>
      </div>
      {error && <p role="alert">{error} {!tasks && <button onClick={load}>Retry</button>}</p>}
      {!tasks && !error && <p role="status">Loading tasks…</p>}
      {tasks && <>
        <div className="toolbar">
          <label className="search">
            <Icon name="search" />
            <input type="search" placeholder="Search tasks" aria-label="Search tasks"
              value={query} onChange={event => setQuery(event.target.value)} />
          </label>
          <div className="progress">
            <span>{completed} of {tasks.length} completed</span>
            <Completion completed={completed} total={tasks.length} />
          </div>
        </div>
        <div className="board">
          {[false, true].map(done => {
            const group = matches.filter(task => task.completed === done);
            return (
              <section key={String(done)} className={done ? 'done' : 'open'}
                onDragOver={event => { if (drag && drag.completed !== done) event.preventDefault(); }}
                onDrop={event => {
                  event.preventDefault();
                  if (drag && drag.completed !== done) toggle(drag);
                  setDrag(null);
                }} data-drop={drag && drag.completed !== done ? 'true' : undefined}>
                <h2>{done ? 'Completed' : 'Open'} <span>{group.length}</span></h2>
                {group.length === 0 && <div className="empty">
                  <Icon name={done ? 'check' : 'empty'} />
                  <strong>{query.trim() ? 'No matching tasks' : done ? 'No completed tasks' : tasks.length ? 'All caught up' : 'No open tasks'}</strong>
                  <p>{query.trim() ? 'Try another search.' : done ? 'Check off a task to move it here.' : 'Select New task to add one.'}</p>
                </div>}
                <ul>
                  {group.map(task => (
                    <li key={task.id} draggable={pending === null}
                      onDragStart={event => {
                        event.dataTransfer.setData('text/plain', String(task.id));
                        setDrag(task);
                      }} onDragEnd={() => setDrag(null)}>
                      <label className="task">
                        <input type="checkbox" checked={done} disabled={pending !== null} onChange={() => toggle(task)} />
                        <span className="tick"><Icon name="check" /></span>
                        <span>{task.title}</span>
                      </label>
                      <div className="actions">
                        <span>#{task.id}</span>
                        <button title="Edit task" aria-label={'Edit ' + task.title} disabled={pending !== null}
                          onClick={() => setSelected({ type: 'Edit', task })}><Icon name="edit" /></button>
                        <button title="Delete task" aria-label={'Delete ' + task.title} disabled={pending !== null}
                          onClick={() => setSelected({ type: 'Delete', task })}><Icon name="trash" /></button>
                      </div>
                    </li>
                  ))}
                </ul>
              </section>
            );
          })}
        </div>
      </>}
      {selected && <TaskDialog selected={selected} onClose={() => setSelected(null)} onSave={save} />}
    </>
  );
}

function reportCsv(report) {
  const { id, created_at, total, completed } = report;
  const row = [id, new Date(created_at).toISOString(), total, total - completed, completed].join(',');
  return 'data:text/csv;charset=utf-8,' + encodeURIComponent('Report,Created UTC,Total,Open,Completed\r\n' + row + '\r\n');
}

function History({ reports }) {
  if (!reports.length) return <div className="empty">
    <Icon name="report" />
    <strong>No reports yet</strong>
    <p>Create a report to save the current task totals.</p>
  </div>;
  return <ul className="reports">
    {reports.map(report => (
      <li key={report.id}>
        <div className="report-name">
          <strong>Report #{report.id}</strong>
          <time dateTime={report.created_at}>{timestamp(report.created_at)}</time>
        </div>
        <span className={'status ' + report.status}>{report.status}</span>
        {report.status === 'ready' ? <>
          <div className="results">
            <span>{report.total - report.completed} open · {report.completed} completed</span>
            <Completion {...report} />
          </div>
          <a href={reportCsv(report)} download={'task-report-' + report.id + '.csv'}
            aria-label={'Download report ' + report.id + ' as CSV'}><Icon name="download" />CSV</a>
        </> : <p>{report.status === 'failed' ? 'Generation failed. Create a new report to retry.' : 'Waiting for the background job…'}</p>}
      </li>
    ))}
  </ul>;
}

function App() {
  const [page, navigate] = useState('Task board');
  const [reports, setReports] = useState(null);
  const [error, setError] = useState('');
  const [creating, setCreating] = useState(false);
  const [reload, setReload] = useState(0);
  const [previous, setPrevious] = useState(null);
  const running = creating || previous !== null || reports?.some(row => ['queued', 'processing'].includes(row.status));

  useEffect(() => {
    let closed = false, timer, attempts = 0;
    async function poll() {
      try {
        const rows = await api('reports');
        if (closed) return;
        setReports(rows);
        setError('');
        // A newly accepted job may not yet appear in the first response.
        if (previous !== null && rows.length && rows[0].id !== previous) {
          setPrevious(null);
          return;
        }
        if (previous !== null && ++attempts >= 12) {
          setError('The new report hasn’t appeared yet. Refresh to check its status.');
          return;
        }
        if (previous !== null || rows.some(row => ['queued', 'processing'].includes(row.status))) {
          timer = setTimeout(poll, 1500);
        }
      } catch {
        if (!closed) setError('Couldn’t load reports.');
      }
    }
    poll();
    return () => { closed = true; clearTimeout(timer); };
  }, [previous, reload]);

  async function createReport() {
    if (!reports || running) return;
    setCreating(true);
    try {
      await api('reports', 'POST', {});
      setPrevious(reports[0]?.id ?? -1);
    } catch {
      setError('Couldn’t start the report. Please try again.');
    } finally {
      setCreating(false);
    }
  }
  return (
    <>
      <Sidebar page={page} navigate={navigate} reports={reports} running={running} />
      <main>
        <div className="breadcrumb">Workspace <span>/</span> <strong>{page}</strong></div>
        {page === 'Task board' ? <Board /> : <>
          <div className="heading">
            <h1>Reports</h1>
            <button className="primary" disabled={running || !reports} onClick={createReport}>
              {running ? <span className="spinner" /> : <Icon name="plus" />}
              {running ? 'Generating…' : 'Create report'}
            </button>
          </div>
          <p>Each report captures the team’s task counts when the background job runs.</p>
          <div className="history-head">
            <h2>Report history</h2>
            <button onClick={() => setReload(n => n + 1)}><Icon name="refresh" />Refresh</button>
          </div>
          {error && <p role="alert">{error}</p>}
          <div aria-live="polite">
            {reports ? <History reports={reports} /> : !error && <p>Loading reports…</p>}
          </div>
        </>}
      </main>
    </>
  );
}

createRoot(document.getElementById('root')).render(<App />);
