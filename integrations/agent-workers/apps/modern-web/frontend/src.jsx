import React, { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

async function request(path = '', method = 'GET', task) {
  const response = await fetch('./api/tasks' + path, {
    method,
    headers: task ? { 'Content-Type': 'application/json' } : {},
    body: task ? JSON.stringify(task) : undefined,
  });
  if (!response.ok) throw new Error('Task request failed');
  return response.status === 204 ? null : response.json();
}

const paths = {
  plus: 'M12 5v14M5 12h14',
  check: 'm5 12 4.5 4.5L19 7',
  cancel: 'm6 6 12 12M6 18 18 6',
  edit: 'm14 6 4 4M4 16 16.5 3.5a2 2 0 0 1 3 0l1 1a2 2 0 0 1 0 3L8 20l-5 1z',
  delete: 'M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7',
  calendar: 'M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2ZM3 10h18M8 3v4m8-4v4',
};

function Icon({ name }) {
  return <svg className="icon" viewBox="0 0 24 24" aria-hidden="true"><path d={paths[name]} /></svg>;
}

function Header() {
  const today = new Date();
  return (
    <header>
      <div className="brand">
        <svg width="36" height="36" viewBox="0 0 36 36" aria-hidden="true">
          <rect width="36" height="36" rx="11" fill="currentColor" />
          <path d="M5 16 30 7 21 29l-5-9z" fill="#e0f6ce" />
          <path d="M16 20 30 7 13 18l2 9z" fill="#f6ae72" />
        </svg>
        Glide
      </div>
      <time dateTime={today.toLocaleDateString('sv-SE')}>
        <Icon name="calendar" />
        {today.toLocaleDateString('en-US', { weekday: 'long', month: 'short', day: 'numeric' })}
      </time>
    </header>
  );
}

function Empty({ filter, total }) {
  const title = !total ? 'A fresh start' : filter === 'Active' ? 'All caught up' : 'Nothing completed yet';
  const hint = !total ? 'Add your first task above.' : filter === 'Active'
    ? 'Every task on your list is done.' : 'Check off a task to see it here.';
  return (
    <div className="empty">
      <svg viewBox="0 0 230 106" width="200" aria-hidden="true">
        <circle cx="153" cy="48" r="36" fill="#e0ecdf" />
        <circle cx="85" cy="23" r="11" fill="#ffc898" />
        <g stroke="#39705e" strokeWidth="1.6" fill="none" strokeLinecap="round" strokeLinejoin="round">
          <path d="M18 81c31-2 58-29 42-34-22-8-19 38 22 36 15-1 30-7 44-18" strokeDasharray="3 5" />
          <path d="m99 48 90-33-31 72-17-29z" fill="#fffef9" />
          <path d="m99 48 90-33-59 40z" fill="#c6e2cd" />
          <path d="m130 55 59-40-48 43-8 17z" fill="#79ad94" />
          <path d="m133 75 8-17 7 12z" fill="#39705e" />
          <path d="M193 68h12m-6-6v12M108 17h6m-3-3v6" />
        </g>
      </svg>
      <h2>{title}</h2>
      <p>{hint}</p>
    </div>
  );
}

function TaskRow({ task, busy, editing, onEdit, update, remove }) {
  const [draft, setDraft] = useState(task.title);
  if (editing) {
    return (
      <li>
        <form className="edit" onSubmit={event => {
          event.preventDefault();
          if (draft.trim()) update({ title: draft.trim() });
        }}>
          <input autoFocus aria-label="Edit task title" value={draft} readOnly={busy} maxLength={180}
            onChange={event => setDraft(event.target.value)}
            onKeyDown={event => { if (event.key === 'Escape' && !busy) onEdit(null); }} />
          <button className="save" disabled={busy || !draft.trim()}>Save</button>
          <button type="button" aria-label="Cancel edit" disabled={busy} onClick={() => onEdit(null)}>
            <Icon name="cancel" />
          </button>
        </form>
      </li>
    );
  }
  return (
    <li>
      <label className="task">
        <input type="checkbox" checked={task.completed} disabled={busy}
          onChange={event => update({ completed: event.target.checked })} />
        <span className="tick"><Icon name="check" /></span>
        <span className="title">{task.title}</span>
      </label>
      <button title="Edit task" aria-label={'Edit ' + task.title} disabled={busy}
        onClick={() => { setDraft(task.title); onEdit(task.id); }}>
        <Icon name="edit" />
      </button>
      <button className="delete" title="Delete task" aria-label={'Delete ' + task.title}
        disabled={busy} onClick={remove}>
        <Icon name="delete" />
      </button>
    </li>
  );
}

function App() {
  const [tasks, setTasks] = useState(null);
  const [filter, setFilter] = useState('All');
  const [editing, setEditing] = useState(null);
  const [title, setTitle] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const input = useRef(null);

  async function load() {
    setError('');
    try {
      setTasks(await request());
    } catch {
      setError('Couldn’t load your tasks. Check the connection and try again.');
    }
  }
  useEffect(() => { load(); }, []);

  async function change(action) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await action();
    } catch {
      setError('Couldn’t save that change. Please try again.');
    } finally {
      setBusy(false);
    }
  }

  function add(event) {
    event.preventDefault();
    if (!title.trim() || !tasks) return;
    change(async () => {
      const created = await request('', 'POST', { title: title.trim() });
      setTasks([created, ...tasks]);
      setTitle('');
      if (filter === 'Completed') setFilter('All');
      input.current.focus();
    });
  }

  function update(id, patch) {
    change(async () => {
      const updated = await request('/' + id, 'PATCH', patch);
      setTasks(tasks.map(task => task.id === id ? updated : task));
      if (patch.title) setEditing(null);
    });
  }

  function remove(id) {
    change(async () => {
      await request('/' + id, 'DELETE');
      setTasks(tasks.filter(task => task.id !== id));
    });
  }

  const total = tasks?.length ?? 0;
  const remaining = tasks?.filter(task => !task.completed).length ?? 0;
  const visible = tasks?.filter(task => filter === 'All' || task.completed === (filter === 'Completed'));
  return (
    <>
      <Header />
      <main>
        <div className="heading">
          <h1>My tasks<span>.</span></h1>
          {tasks && <div className="count" role="status">
            <strong>{remaining}</strong> {remaining === 1 ? 'task' : 'tasks'} left
            <progress max={total || 1} value={total - remaining} aria-label="Tasks completed" />
          </div>}
        </div>
        <form className="add" onSubmit={add}>
          <input ref={input} aria-label="New task" placeholder="What needs doing?" maxLength={180}
            disabled={!tasks} readOnly={busy} value={title} onChange={event => setTitle(event.target.value)} />
          <button disabled={busy || !title.trim()}><Icon name="plus" />Add task</button>
        </form>
        <nav aria-label="Filter tasks">
          {['All', 'Active', 'Completed'].map(name => (
            <button key={name} aria-pressed={filter === name} disabled={busy}
              onClick={() => { setFilter(name); setEditing(null); }}>
              {name}
            </button>
          ))}
        </nav>
        {error && <div role="alert">{error}{!tasks && <button onClick={load}>Retry</button>}</div>}
        {!tasks && !error && <p className="loading" role="status">Loading tasks…</p>}
        {visible?.length === 0 && <Empty filter={filter} total={total} />}
        {visible?.length > 0 && <ul aria-label="Tasks">
          {visible.map(task => (
            <TaskRow key={task.id} task={task} busy={busy} editing={editing === task.id}
              onEdit={setEditing} update={patch => update(task.id, patch)} remove={() => remove(task.id)} />
          ))}
        </ul>}
      </main>
    </>
  );
}

createRoot(document.getElementById('root')).render(<App />);
