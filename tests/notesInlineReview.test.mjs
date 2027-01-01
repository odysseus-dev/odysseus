import test from 'node:test';
import assert from 'node:assert/strict';
import { createNoteSession } from '../frontend/src/features/notes/application/noteSession.js';
import { createNotesPersistence } from '../frontend/src/features/notes/infrastructure/storage.js';
import { createQuickAdd } from '../frontend/src/features/notes/ui/quickAdd.js';

function makeDom() {
  const listeners = new Map();
  const makeEl = (tag = 'div') => {
    const el = {
      tagName: tag.toUpperCase(),
      className: '',
      dataset: {},
      style: { setProperty() {} },
      attributes: {},
      children: [],
      parentNode: null,
      hidden: false,
      disabled: false,
      readOnly: false,
      value: '',
      textContent: '',
      scrollHeight: 200,
      isConnected: true,
      _listeners: new Map(),
      classList: {
        _set: new Set(),
        add(...c) { c.forEach(x => this._set.add(x)); },
        remove(...c) { c.forEach(x => this._set.delete(x)); },
        toggle(c, force) {
          if (force === undefined) { if (this._set.has(c)) this._set.delete(c); else this._set.add(c); }
          else if (force) this._set.add(c); else this._set.delete(c);
        },
        contains(c) { return this._set.has(c); },
      },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return this.attributes[k] ?? null; },
      removeAttribute(k) { delete this.attributes[k]; },
      addEventListener(type, fn) {
        if (!this._listeners.has(type)) this._listeners.set(type, []);
        this._listeners.get(type).push(fn);
      },
      removeEventListener(type, fn) {
        const list = this._listeners.get(type) || [];
        const idx = list.indexOf(fn);
        if (idx >= 0) list.splice(idx, 1);
      },
      dispatch(type, event = {}) {
        const ev = { preventDefault() {}, stopPropagation() {}, target: this, ...event };
        for (const fn of (this._listeners.get(type) || [])) fn(ev);
      },
      appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
      prepend(child) { child.parentNode = this; this.children.unshift(child); return child; },
      insertBefore(child, ref) {
        child.parentNode = this;
        const idx = this.children.indexOf(ref);
        if (idx >= 0) this.children.splice(idx, 0, child);
        else this.children.push(child);
        return child;
      },
      replaceChildren(...nodes) { this.children = []; nodes.forEach(n => this.appendChild(n)); },
      replaceWith(other) {
        if (!this.parentNode) return;
        const idx = this.parentNode.children.indexOf(this);
        if (idx >= 0) this.parentNode.children.splice(idx, 1, other);
        other.parentNode = this.parentNode;
        this.parentNode = null;
        this.isConnected = false;
      },
      remove() {
        if (this.parentNode) {
          const idx = this.parentNode.children.indexOf(this);
          if (idx >= 0) this.parentNode.children.splice(idx, 1);
        }
        this.parentNode = null;
        this.isConnected = false;
      },
      closest() { return null; },
      focus() {},
      setSelectionRange() {},
      click() { this.dispatch('click'); },
    };
    return el;
  };

  const makeFormParts = (form) => {
    const map = new Map();
    const register = (sel, tag = 'div') => {
      const node = makeEl(tag);
      node.parentNode = form;
      map.set(sel, node);
      return node;
    };
    register('.note-form-title', 'input');
    const bodyEl = register('.note-form-body', 'div');
    register('.note-form-save', 'button');
    register('.note-form-cancel', 'button');
    register('.note-form-close-mobile', 'button');
    const attachRow = register('.note-form-attach-row', 'div');
    const imgAddBtn = makeEl('button');
    attachRow.querySelector = (s) => (s === '[data-add="image"]' ? imgAddBtn : null);
    register('.note-form-attachments', 'div');
    register('.note-attach-input[data-kind="image"]', 'input');
    const seg = register('.note-form-type-seg', 'div');
    const pills = ['note', 'todo', 'draw'].map(t => {
      const b = makeEl('button');
      b.dataset.type = t;
      return b;
    });
    seg.querySelectorAll = (s) => (s === '.note-form-type-pill' ? pills : []);
    seg.querySelector = (s) => pills.find(p => s.includes(`"${p.dataset.type}"`)) || null;
    register('.note-form-remind-btn', 'button');
    register('.note-form-due', 'input');
    register('.note-form-repeat', 'input');
    register('.note-form-pin-toggle', 'button');
    register('.note-form-archive-toggle', 'button');
    register('.note-form-more-btn', 'button');
    const moreMenu = register('.note-form-more-menu', 'div');
    moreMenu.hidden = true;
    moreMenu.contains = () => false;
    const moreItems = {
      '[data-act="attach-image"]': makeEl('button'),
      '[data-act="duplicate"]': makeEl('button'),
      '[data-act="delete"]': makeEl('button'),
    };
    moreMenu.querySelector = (s) => moreItems[s] || null;
    moreMenu.querySelectorAll = () => [];
    register('.note-form-image-wrap', 'div');
    register('.note-form-image', 'img');
    register('.note-form-image-rm', 'button');
    register('.note-form-color-row', 'div');
    register('.note-form-color-btn', 'button');

    form.querySelector = (sel) => {
      if (map.has(sel)) return map.get(sel);
      if (sel === '.note-form-content') return bodyEl.children.find(c => c.className === 'note-form-content') || null;
      if (sel === '.note-form-conflict') return form.children.find(c => c.className === 'note-form-conflict') || null;
      if (sel === '.note-form-draft-notice') return form.children.find(c => c.className === 'note-form-draft-notice') || null;
      if (sel.startsWith('.note-form-type-pill')) return seg.querySelector(sel);
      return null;
    };
    form.querySelectorAll = (sel) => {
      if (sel === '.note-todo-row') {
        const wrap = bodyEl.children.find(c => c.className === 'note-todo-rows');
        return wrap ? wrap.children.filter(c => c.className === 'note-todo-row') : [];
      }
      return [];
    };
    bodyEl.querySelector = (sel) => {
      if (sel === '.note-form-content') return bodyEl.children.find(c => c.className === 'note-form-content') || null;
      if (sel === '.note-todo-rows') return bodyEl.children.find(c => c.className === 'note-todo-rows') || null;
      return null;
    };
    bodyEl.querySelectorAll = (sel) => {
      if (sel === '.note-todo-row') {
        const wrap = bodyEl.children.find(c => c.className === 'note-todo-rows');
        return wrap ? wrap.children.filter(c => c.className === 'note-todo-row') : [];
      }
      return [];
    };
  };

  const paneBody = makeEl('div');
  paneBody.className = 'notes-pane-body';
  paneBody.querySelectorAll = (sel) => {
    if (sel === '.note-form.note-form-new') return paneBody.children.filter(c => c.className.includes('note-form-new'));
    if (sel === '.note-card') return paneBody.children.filter(c => c.className.includes('note-card'));
    return [];
  };

  const doc = {
    body: makeEl('body'),
    getElementById: () => null,
    querySelector: (sel) => (sel.includes('notes-pane-body') ? paneBody : null),
    createElement: (tag) => {
      const el = makeEl(tag);
      let _innerHTML = '';
      Object.defineProperty(el, 'innerHTML', {
        get: () => _innerHTML,
        set: (v) => {
          _innerHTML = v;
          if (el.className === 'note-form note-form-new') makeFormParts(el);
          if (el.className === 'note-todo-row') {
            const check = makeEl('button');
            const m = /aria-pressed="(true|false)"/.exec(v);
            if (m) check.setAttribute('aria-pressed', m[1]);
            const parts={'.note-todo-input':makeEl('input'),'.note-todo-check':check,'.note-todo-remove':makeEl('button')};
            el.querySelector=k=>parts[k]||null;
          }
          if (el.className === 'note-form-draft-notice') {
            const copyBtn = makeEl('button');
            const discardBtn = makeEl('button');
            el.querySelector = (s) => (s.includes('copy') ? copyBtn : s.includes('discard') ? discardBtn : null);
          }
          if (el.className === 'note-form-conflict') {
            const reloadBtn = makeEl('button');
            const keepBtn = makeEl('button');
            el.querySelector = (s) => (s.includes('reload') ? reloadBtn : s.includes('keep') ? keepBtn : null);
          }
        },
      });
      return el;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type) || [];
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
  };
  return { doc, paneBody };
}

function makeStorage() {
  const map = new Map();
  return {
    get length() { return map.size; },
    key: (i) => [...map.keys()][i] ?? null,
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: (k) => { map.delete(k); },
  };
}


function setup(serverNote, extra = {}){
  const { doc } = makeDom(); const storage = makeStorage();
  globalThis.document=doc; globalThis.window={innerWidth:1280,addEventListener(){},removeEventListener(){}};
  globalThis.requestAnimationFrame=fn=>{fn();return 1;}; globalThis.localStorage=storage;
  const S={note:serverNote,patches:[],created:[],n:1};
  const persistence=createNotesPersistence({storage}); let t=1000;
  const api={ getNote:async()=>({...S.note}), saveNote:async b=>{S.created.push(b);return {id:'new1',updated_at:'x',body_revision:'c1',...b};},
    patchNote:async(id,b)=>{ S.patches.push(b);
      if(b.body_revision && b.body_revision!==S.note.body_revision){const e=new Error('Conflict');e.status=409;e.body={detail:{note:{...S.note}}};throw e;}
      S.note={...S.note,...b,updated_at:'u'+(++S.n),body_revision:'rev-'+(S.n+10)}; return {...S.note}; } };
  const colors={COLORS:[{value:'red',name:'red'}],COLOR_HEX:{red:'#f00'},_dotBg:()=>'' ,_bgImageUrl:()=>''};
  const qa=createQuickAdd({openPanel(){},state:{open:true,notes:[serverNote]},canEditNote:()=>true,
    createSession:o=>createNoteSession({api,persistence,scheduler:{setTimeout:()=>null,clearTimeout(){}},clock:{now:()=>++t},delay:86400000,firstWrite:()=>({}),...o}),
    onNoteSaved:()=>{},...extra});
  return {S,qa,storage};
}
const wait=()=>new Promise(r=>setTimeout(r,20));
const base={id:'n1',title:'T',content:'V1',note_type:'note',updated_at:'u1',body_revision:'rev-1',pinned:false,color:null};
test('A keep mine after a conflict still saves the pin the user set', async()=>{
  const {S,qa}=setup({...base}); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelector('.note-form-content').value='mine'; f.dispatch('input');
  f.querySelector('.note-form-pin-toggle').click();
  S.note={...S.note,content:'theirs',body_revision:'rev-2',updated_at:'u2'};
  f.querySelector('.note-form-save').click(); await wait();
  f.querySelector('.note-form-conflict').querySelector('.note-form-conflict-keep').click(); await wait();
  console.log('A connected',f.isConnected,'server',S.note.content,'pinned',S.note.pinned);
  assert.equal(S.note.content,'mine'); assert.equal(S.note.pinned,true);
});
test('B unsaved edit comes back after Escape when nothing changed elsewhere', async()=>{
  const {S,qa}=setup({...base}); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelector('.note-form-content').value='unsaved'; f.dispatch('input'); f.dispatch('keydown',{key:'Escape'});
  const g=qa._openInlineForm('note','',{...S.note}); assert.equal(g.querySelector('.note-form-content').value,'unsaved');
});
test('C stale unsaved edit is kept somewhere the user can reach', async()=>{
  const {S,qa,storage}=setup({...base}); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelector('.note-form-content').value='an hour of typing'; f.dispatch('input'); f.dispatch('keydown',{key:'Escape'});
  const dump=()=>{const o=[];const o2=storage; for(const k of ['odysseus-note-draft-n1','odysseus-note-recovery-n1']) o.push([k,o2.getItem(k)]);return o;};
  console.log('C before reopen',JSON.stringify(dump()));
  S.note={...S.note,content:'theirs',body_revision:'rev-2',updated_at:'u2'};
  qa._openInlineForm('note','',{...S.note});
  console.log('C after reopen',JSON.stringify(dump()));
  assert.ok(dump().some(([,v])=>v&&v.includes('an hour of typing')),'the typed text is gone from this device');
});
test('D a new note left with Escape is offered again', async()=>{
  const {qa,storage}=setup({...base}); const f=qa._openInlineForm('note');
  f.querySelector('.note-form-content').value='new idea'; f.dispatch('input'); f.dispatch('keydown',{key:'Escape'});
  const g=qa._openInlineForm('note'); assert.equal(g.querySelector('.note-form-content').value,'new idea');
});
test('E renaming a nested checklist keeps its levels', async()=>{
  const n={...base,note_type:'checklist',content:'- [ ] Pack\n  - [x] Charger\n- [ ] Passport',items:[{index:0,text:'Pack',done:false,indent:0},{index:1,text:'Charger',done:true,indent:1},{index:2,text:'Passport',done:false,indent:0}]};
  const {S,qa}=setup(n); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelector('.note-form-title').value='Trip'; f.dispatch('input'); f.querySelector('.note-form-save').click(); await wait();
  console.log('E PUT',JSON.stringify(S.patches[0])); assert.equal(S.note.content,n.content);
});
test('F renaming a checklist note preserves surrounding headings and prose', async()=>{
  const md='## Trip\n\n- [ ] Pack\n  - [ ] Charger\n\nCall the hotel first';
  const n={...base,note_type:'checklist',content:md,items:[{index:0,text:'Pack',done:false,indent:0},{index:1,text:'Charger',done:false,indent:1}]};
  const {S,qa}=setup(n); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelector('.note-form-title').value='T2'; f.dispatch('input'); f.querySelector('.note-form-save').click(); await wait();
  assert.equal(S.note.title,'T2');
  assert.equal(S.note.content,md);
});
test('G ticking or removing a todo item is backed up across Escape', async()=>{
  const n={...base,note_type:'checklist',content:'- [ ] Pack\n- [ ] Passport',items:[{index:0,text:'Pack',done:false,indent:0},{index:1,text:'Passport',done:false,indent:0}]};
  const {S,qa}=setup(n); const f=qa._openInlineForm('note','',{...S.note});
  const rows1=f.querySelectorAll('.note-todo-row');
  assert.equal(rows1.length,2);
  rows1[0].querySelector('.note-todo-check').click();
  f.querySelectorAll('.note-todo-row')[1].querySelector('.note-todo-remove').click();
  f.dispatch('keydown',{key:'Escape'});
  const g=qa._openInlineForm('note','',{...S.note});
  const rows2=g.querySelectorAll('.note-todo-row');
  assert.equal(rows2.length,1);
  assert.equal(rows2[0].querySelector('.note-todo-input').value,'Pack');
  assert.equal(rows2[0].querySelector('.note-todo-check').getAttribute('aria-pressed'),'true');
});
test('H clicking Note then Todo preserves headings and edits made in Note mode', async()=>{
  const md='## Monday\n- [ ] a1\n- [ ] a2\n## Tuesday\n- [ ] b1';
  const n={...base,note_type:'checklist',content:md};
  const {S,qa}=setup(n); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelector('.note-form-type-pill[data-type="note"]').click();
  assert.equal(f.querySelector('.note-form-content').value,md);
  f.querySelector('.note-form-content').value='## Monday\n- [ ] a1 edited\n- [ ] a2\n## Tuesday\n- [ ] b1';
  f.querySelector('.note-form-content').dispatch('input');
  f.querySelector('.note-form-type-pill[data-type="todo"]').click();
  f.querySelector('.note-form-save').click(); await wait();
  assert.equal(S.note.content,'## Monday\n- [ ] a1 edited\n- [ ] a2\n## Tuesday\n- [ ] b1');
});
test('I removing a task keeps remaining tasks under their original headings', async()=>{
  const md='## Monday\n- [ ] a1\n- [ ] a2\n## Tuesday\n- [ ] b1';
  const n={...base,note_type:'checklist',content:md};
  const {S,qa}=setup(n); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelectorAll('.note-todo-row')[1].querySelector('.note-todo-remove').click();
  f.querySelector('.note-form-save').click(); await wait();
  assert.equal(S.note.content,'## Monday\n- [ ] a1\n## Tuesday\n- [ ] b1');
});
test('J checklist with plain text and no task lines does not duplicate text on title edit', async()=>{
  const n={...base,note_type:'checklist',content:'milk\neggs'};
  const {S,qa}=setup(n); const f=qa._openInlineForm('note','',{...S.note});
  f.querySelector('.note-form-title').value='Groceries'; f.dispatch('input');
  f.querySelector('.note-form-save').click(); await wait();
  assert.equal(S.note.content,'- [ ] milk\n- [ ] eggs');
});
test('K stale draft remains recoverable across typing and saving until explicitly discarded', async()=>{
  const {S,qa,storage}=setup({...base});
  const f1=qa._openInlineForm('note','',{...S.note});
  f1.querySelector('.note-form-content').value='stale draft text'; f1.dispatch('input');
  f1.dispatch('keydown',{key:'Escape'});
  S.note={...S.note,content:'theirs',body_revision:'rev-2',updated_at:'u2'};
  const f2=qa._openInlineForm('note','',{...S.note});
  assert.ok(f2.querySelector('.note-form-draft-notice'),'stale draft notice should show');
  f2.querySelector('.note-form-content').value='fresh save text'; f2.dispatch('input');
  f2.querySelector('.note-form-save').click(); await wait();
  assert.equal(S.note.content,'fresh save text');
  const f3=qa._openInlineForm('note','',{...S.note});
  const notice3=f3.querySelector('.note-form-draft-notice');
  assert.ok(notice3,'stale draft notice must still appear after saving new edit');
  assert.ok(String(storage.getItem('odysseus-note-recovery-n1')||'').includes('stale draft text'));
  notice3.querySelector('.note-form-draft-discard').click();
  assert.equal(storage.getItem('odysseus-note-recovery-n1'),null);
});
test('L saved new note does not reappear in the next new note', async()=>{
  const {qa,storage}=setup({...base});
  const f1=qa._openInlineForm('note');
  f1.querySelector('.note-form-content').value='Buy bread'; f1.dispatch('input');
  f1.dispatch('keydown',{key:'Escape'});
  const f2=qa._openInlineForm('note');
  assert.equal(f2.querySelector('.note-form-content').value,'Buy bread');
  f2.querySelector('.note-form-save').click(); await wait();
  const f3=qa._openInlineForm('note');
  assert.equal(f3.querySelector('.note-form-content').value,'');
  for (let i=0; i<storage.length; i++) {
    assert.ok(!storage.key(i).includes('__new__'), `leftover key: ${storage.key(i)}`);
  }
});
test('M typing text in a new note, switching to Draw, and saving preserves the typed text', async()=>{
  const savedDrawings=[];
  const {qa}=setup({...base},{
    createNote:async p=>{savedDrawings.push(p);return {id:'draw-1',...p};},
    getDrawing:()=>({_buildDrawHtml:()=>'<div class="note-form-draw-wrap"><canvas class="note-form-canvas"></canvas></div>',_wireCanvas(){},_uploadCanvasAsPng:async()=>({url:'/uploads/draw.png',galleryId:'g1'})}),
  });
  const f=qa._openInlineForm('note');
  const ta=f.querySelector('.note-form-content');
  ta.value='Typed before switching to draw';
  ta.dispatch('input');
  f.querySelector('.note-form-type-pill[data-type="draw"]').click();
  f.querySelector('.note-form-save').click(); await wait();
  assert.equal(savedDrawings.length,1);
  assert.equal(savedDrawings[0].note_type,'draw');
  assert.equal(savedDrawings[0].content,'Typed before switching to draw');
  assert.equal(savedDrawings[0].image_url,'/uploads/draw.png');
});
