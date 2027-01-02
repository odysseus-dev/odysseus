// Server-side private browser: view and control a Chromium session that runs
// on the Odysseus host, so a user can log in once and keep cookies.

import * as Modals from './modalManager.js';
import { makeWindowDraggable } from './windowDrag.js';
import markdownModule from './markdown.js?v=20261231release104a';

const STYLE_ID = 'live-browser-styles';
const MODAL_ID = 'live-browser-modal';
const BOOKMARK_KEY = 'odysseus-live-browser-bookmarks';

let overlay = null;
let shell = null;
let canvas = null;
let ctx = null;
let stage = null;
let urlInput = null;
let statusEl = null;
let stopBtn = null;
let backBtn = null;
let forwardBtn = null;
let reloadBtn = null;
let bookmarkBtn = null;
let bookmarksBtn = null;
let bookmarksPanel = null;
let bookmarksList = null;
let loadingEl = null;
let blockedEl = null;
let installing = false;
let lbSpinner = null;
let soundBtn = null;
let audioStarted = false;
let audioMuted = false;
let audioLastAt = 0;
let audioWatch = 0;
let activeAudioTab = '';
const audioMutedByTab = new Map();
let audioCtx = null;
let audioGain = null;
let audioProc = null;
let audioAbort = null;
let audioQueue = new Float32Array(0);
let audioRead = 0;
let dragWired = false;
let bookmarks = [];
let running = false;
let statusTimer = 0;
let stream = null;
let pendingFrame = null;
let remoteW = 0;
let remoteH = 0;
let drawing = false;
let everLive = false;
let busy = false;
let siteLoading = false;
let newTabHandler = null;
let lastMove = 0;
let lastClick = 0;
let mouseDown = false;
let mouseDownButton = 'left';
let wheelTimer = 0;
let wheelAcc = null;
let tabs = [];
let tabsTimer = 0;
let agentTab = '';
let tabsEl = null;
let mobileViewportKey = '';
let viewportTimer = 0;
let inputChain = Promise.resolve();
let softInput = null;
let keyboardBtn = null;
let softInputToken = 0;
let remoteEditable = false;

function ensureStyles() {
  if (document.getElementById(STYLE_ID)) return;
  const style = document.createElement('style');
  style.id = STYLE_ID;
  style.textContent = `
  #live-browser-modal .modal-content.lb-shell{width:min(1180px,calc(100vw - 32px));max-width:calc(100vw - 32px);max-height:calc(100vh - 32px);display:flex;flex-direction:column;padding:0;overflow:hidden;position:relative;background:var(--bg);}
  .lb-head{display:flex;align-items:flex-end;background:var(--bg);padding:6px 8px 0;border-bottom:1px solid var(--border,#2a2a2c);}
  .lb-status{font-size:11px;color:var(--muted,#8a8a8f);}
  .lb-sr{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;border:0;}
  .lb-head-actions{display:flex;align-items:center;gap:2px;margin-left:auto;flex-shrink:0;align-self:center;}
  .lb-head-actions .minimize-btn,.lb-head-actions .close-btn{margin-left:0;margin-right:0;}
  .lb-icon{border:0;background:transparent;color:var(--muted,#8a8a8f);line-height:1;padding:4px 6px;border-radius:6px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;}
  .lb-icon:hover{background:rgba(255,255,255,.07);color:var(--text,#e6e6e6);}
  .lb-icon:disabled{opacity:.35;cursor:default;background:transparent;}
  .lb-icon.is-on{color:var(--green,#98c379);}
  .lb-bar{display:flex;align-items:center;gap:5px;padding:7px 10px;border-bottom:1px solid var(--border,#2a2a2c);}
  .lb-tabs{display:flex;align-items:flex-end;gap:2px;flex:0 1 auto;min-width:0;overflow-x:auto;scrollbar-width:none;}
  .lb-tabs::-webkit-scrollbar{display:none;}
  .lb-tab{display:flex;align-items:center;gap:5px;max-width:190px;min-width:72px;height:30px;padding:0 5px 0 10px;border:1px solid transparent;border-bottom:0;border-radius:8px 8px 0 0;background:transparent;color:var(--muted,#8a8a8f);font-size:11px;cursor:pointer;white-space:nowrap;margin-bottom:-1px;}
  .lb-tab:hover{background:rgba(255,255,255,.05);color:var(--text,#e6e6e6);}
  .lb-tab.active{background:var(--panel,#141415);border-color:var(--border,#2a2a2c);color:var(--text,#e6e6e6);}
  .lb-tab.lb-tab-agent{box-shadow:inset 0 2px 0 var(--red,#e06c5a);}
  .lb-tab-icon{position:relative;width:11px;height:11px;flex:none;display:inline-flex;align-items:center;justify-content:center;opacity:.65;}
  .lb-tab.active .lb-tab-icon{opacity:.9;}
  .lb-tab-favicon{position:absolute;inset:0;width:11px;height:11px;border-radius:2px;object-fit:contain;background:transparent;}
  .lb-tab-favicon[hidden]{display:none;}
  .lb-tab-title{overflow:hidden;text-overflow:ellipsis;max-width:140px;}
  .lb-tab-close{flex:none;width:18px;height:18px;min-width:18px;min-height:18px;max-height:18px;border:0;background:transparent;color:var(--muted,#8a8a8f);font-size:11px;line-height:1;padding:0;border-radius:4px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;}
  .lb-tab-close:hover{background:rgba(255,255,255,.1);color:var(--text,#e6e6e6);}
  .lb-tab-new{flex:none;width:26px;height:26px;padding:0;margin-left:4px;margin-bottom:2px;}
  .lb-tab-new svg{transition:transform .45s cubic-bezier(.34,1.56,.64,1);}
  .lb-tab-new:hover svg{transform:rotate(180deg) scale(1.15);}
  .lb-url-wrap{position:relative;flex:1;min-width:0;display:flex;align-items:center;}
  .lb-url{flex:1;min-width:0;width:100%;background:var(--bg,#0f0f10);border:1px solid var(--border,#2a2a2c);border-radius:7px;color:var(--text,#e6e6e6);font-size:12px;padding:7px 34px 7px 9px;outline:none;}
  .lb-bookmark-add{position:absolute;right:4px;top:50%;transform:translateY(-50%);z-index:1;}
  .lb-url:focus{border-color:color-mix(in srgb,var(--red,#e06c5a) 55%,var(--border,#2a2a2c));}
  .lb-btn{background:rgba(255,255,255,.05);border:1px solid var(--border,#2a2a2c);color:var(--text,#e6e6e6);font-size:11.5px;padding:6px 11px;border-radius:7px;cursor:pointer;white-space:nowrap;}
  .lb-btn:hover{background:rgba(255,255,255,.09);}
  .lb-btn.primary{background:color-mix(in srgb,var(--red,#e06c5a) 22%,transparent);border-color:color-mix(in srgb,var(--red,#e06c5a) 48%,transparent);}
  .lb-btn:disabled{opacity:.45;cursor:default;}
  .lb-audio{display:none;}
  .lb-sound.is-hidden{display:none;}
  .lb-sound .lb-sound-off{display:none;}
  .lb-sound.muted .lb-sound-on{display:none;}
  .lb-sound.muted .lb-sound-off{display:block;}
  .lb-stage{position:relative;flex:1;min-height:240px;background:#0b0b0c;display:flex;align-items:center;justify-content:center;overflow:hidden;outline:none;}
  .lb-canvas{max-width:100%;max-height:calc(100vh - 220px);width:auto;height:auto;outline:none;cursor:default;background:#0b0b0c;touch-action:none;}
  .lb-stage:focus .lb-canvas{box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--red,#e06c5a) 55%,transparent);}
  .lb-soft-input{position:fixed;left:0;bottom:0;width:1px;height:1px;padding:0;margin:0;border:0;opacity:.01;background:transparent;color:transparent;caret-color:transparent;font-size:16px;line-height:1;resize:none;overflow:hidden;pointer-events:none;z-index:-1;}
  .lb-keyboard{display:none;}
  .lb-agent{position:relative;display:flex;align-items:center;gap:7px;margin:8px 10px 10px;padding:6px 6px 6px 11px;border:1px solid color-mix(in srgb,var(--border,#2a2a2c) 74%,var(--red,#e06c5a) 26%);border-radius:14px;background:radial-gradient(150px 46px at 24px 50%,color-mix(in srgb,var(--red,#e06c5a) 9%,transparent),transparent 72%),color-mix(in srgb,var(--panel,#141415) 88%,var(--bg,#211f23));box-shadow:inset 0 1px 0 rgba(255,255,255,.035),0 6px 18px rgba(0,0,0,.16);transition:border-color .18s,box-shadow .18s,background .18s;}
  .lb-agent:focus-within{border-color:color-mix(in srgb,var(--red,#e06c5a) 60%,var(--border,#2a2a2c));background:radial-gradient(170px 50px at 24px 50%,color-mix(in srgb,var(--red,#e06c5a) 13%,transparent),transparent 74%),color-mix(in srgb,var(--panel,#141415) 95%,var(--bg,#211f23));box-shadow:0 0 0 3px color-mix(in srgb,var(--red,#e06c5a) 13%,transparent),0 8px 22px rgba(0,0,0,.2);}
  .lb-agent-spark{flex:none;display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;color:color-mix(in srgb,var(--red,#e06c5a) 78%,var(--muted,#8a8a8f));opacity:.85;animation:lb-spark-pulse 3.6s ease-in-out infinite;}
  .lb-agent-spark-wave{display:none;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;line-height:1;letter-spacing:-0.5px;white-space:nowrap;overflow:hidden;}
  .lb-agent-working .lb-agent-spark{width:24px;}
  .lb-agent-working .lb-agent-spark-icon{display:none;}
  .lb-agent-working .lb-agent-spark-wave{display:inline-block;}
  .lb-agent:focus-within .lb-agent-spark{animation-duration:1.8s;}
  @keyframes lb-spark-pulse{0%,100%{opacity:.55;transform:scale(.94)}50%{opacity:1;transform:scale(1.06)}}
  @media (prefers-reduced-motion:reduce){.lb-agent-spark{animation:none;}}
  .lb-agent-model{flex:none;max-width:168px;height:32px;display:inline-flex;align-items:center;gap:5px;background:color-mix(in srgb,var(--bg,#211f23) 72%,transparent);border:1px solid var(--border,#2a2a2c);border-radius:9px;color:var(--muted,#8a8a8f);padding:0 9px;font-size:11px;font-weight:500;cursor:pointer;overflow:hidden;transition:color .15s,border-color .15s,background .15s;}
  .lb-agent-model:hover{color:var(--text,#e6e6e6);border-color:color-mix(in srgb,var(--red,#e06c5a) 40%,var(--border,#2a2a2c));background:color-mix(in srgb,var(--bg,#211f23) 90%,transparent);}
  .lb-agent-model-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
  .lb-agent-model svg{flex:none;opacity:.65;}
  .lb-agent-input{flex:1;min-width:0;height:32px;background:transparent;border:0;border-radius:0;color:var(--text,#e6e6e6);padding:0 2px;font-size:13px;outline:none;}
  .lb-agent-input::placeholder{color:color-mix(in srgb,var(--muted,#8a8a8f) 88%,transparent);}
  .lb-agent-input:focus{outline:none;background:transparent!important;box-shadow:none!important;}
  .lb-agent-send{flex:none;width:32px;min-width:32px;height:32px;display:flex;align-items:center;justify-content:center;border:none;border-radius:8px;background:var(--send-btn-bg,var(--red,#e06c5a));color:#fff;cursor:pointer;padding:0;overflow:hidden;transition:background .25s,color .25s,opacity .1s;}
  .lb-agent-send:hover{background:var(--send-btn-hover,color-mix(in srgb,var(--red,#e06c5a) 80%,white));}
  .lb-agent-send.lb-send-empty{background:color-mix(in srgb,var(--send-btn-bg,var(--red,#e06c5a)) 30%,var(--panel,#2a2a2a));color:var(--fg,#e6e6e6);border:1px solid var(--border,#2a2a2c);}
  .lb-agent-send.anim-launch{overflow:visible;}
  .lb-agent-send.anim-launch svg{animation:btn-launch .3s cubic-bezier(.6,0,.4,1) forwards;}
  .lb-agent-send.anim-land svg{animation:btn-land .25s cubic-bezier(.34,1.56,.64,1);}
  .lb-agent-send[data-phase="processing"]:not(.anim-launch):not(.anim-land) svg{animation:siren-icon 1.5s ease-in-out infinite;}
  .lb-agent-send[data-phase="receiving"]:not(.anim-launch):not(.anim-land) svg{animation:quarter-turn 2s cubic-bezier(.4,0,.2,1) infinite;}
  @media (prefers-reduced-motion:reduce){.lb-agent-send svg{animation:none!important;}}
  .lb-agent-last-btn{position:relative;flex:none;width:32px;height:32px;display:inline-flex;align-items:center;justify-content:center;background:transparent;border:1px solid var(--border,#2a2a2c);border-radius:9px;color:var(--muted,#8a8a8f);padding:0;cursor:pointer;transition:color .15s,border-color .15s,background .15s;}
  .lb-agent-last-btn:hover{color:var(--text,#e6e6e6);border-color:color-mix(in srgb,var(--red,#e06c5a) 40%,var(--border,#2a2a2c));background:color-mix(in srgb,var(--bg,#211f23) 90%,transparent);}
  .lb-agent-last-btn.has-new::after{content:"";position:absolute;top:3px;right:3px;width:8px;height:8px;border-radius:50%;background:var(--red,#e06c5a);box-shadow:0 0 0 2px var(--panel,#141415);pointer-events:none;}
  .lb-agent-last-pop{position:absolute;left:0;right:0;bottom:calc(100% + 8px);z-index:8;max-height:min(300px,45vh);overflow:auto;padding:10px 14px;background:var(--panel,#141415);border:1px solid color-mix(in srgb,var(--border,#2a2a2c) 80%,var(--red,#e06c5a) 20%);border-radius:12px;color:var(--fg,#e6e6e6);font-size:13px;line-height:1.5;overflow-wrap:anywhere;box-shadow:0 10px 30px rgba(0,0,0,.4);}
  .lb-agent-last-pop[hidden]{display:none;}
  .lb-reply-step{color:var(--muted,#8a8a8f);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
  .lb-reply-step:empty,.lb-reply:empty{display:none;}
  .lb-reply-step:not(:empty) + .lb-reply:not(:empty){margin-top:6px;}
  .lb-reply > *,.lb-reply .stream-content > *{margin:8px 0;}
  .lb-reply > :first-child,.lb-reply .stream-content > :first-child{margin-top:0;}
  .lb-reply > :last-child,.lb-reply .stream-content > :last-child{margin-bottom:0;}
  .lb-reply p:empty{display:none;}
  .lb-reply ul,.lb-reply ol{padding-left:20px;}
  .lb-reply li{margin:3px 0;}
  .lb-reply li > p{margin:0;}
  .lb-reply table{border-collapse:collapse;max-width:100%;}
  .lb-reply th,.lb-reply td{border:1px solid var(--border,#2a2a2c);padding:4px 8px;text-align:left;vertical-align:top;}
  .lb-reply blockquote{padding-left:10px;border-left:2px solid var(--border,#2a2a2c);}
  .lb-reply img{max-width:100%;height:auto;}
  .lb-agent-last-pop a{color:var(--red,#e06c5a);text-decoration:underline;word-break:break-word;}
  .lb-agent-last-pop strong{font-weight:700;color:var(--text,#e6e6e6);}
  .lb-agent-last-pop code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;background:color-mix(in srgb,var(--fg,#e6e6e6) 10%,transparent);padding:1px 4px;border-radius:4px;}
  .lb-agent-last-pop pre{white-space:pre-wrap;margin:6px 0;padding:8px;border-radius:6px;background:color-mix(in srgb,var(--fg,#e6e6e6) 8%,transparent);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;}
  .lb-agent-last-pop h1,.lb-agent-last-pop h2,.lb-agent-last-pop h3{font-size:13px;margin:8px 0 4px;}
  .lb-agent-working{border-color:color-mix(in srgb,var(--red,#e06c5a) 60%,var(--border,#2a2a2c));}
  .lb-agent-working .lb-agent-spark{animation:lb-spark-pulse .7s ease-in-out infinite;opacity:1;}
  .lb-agent-working .lb-agent-input{opacity:.65;}
  .lb-blocked{position:absolute;left:50%;top:14px;transform:translateX(-50%);z-index:10001;max-width:calc(100% - 24px);background:color-mix(in srgb,var(--panel,#141415) 92%,var(--red,#e06c5a));border:1px solid color-mix(in srgb,var(--red,#e06c5a) 45%,var(--border,#2a2a2c));border-radius:8px;padding:9px 12px;font-size:12px;line-height:1.45;color:var(--text,#e6e6e6);box-shadow:0 8px 24px rgba(0,0,0,.35);text-align:center;pointer-events:none;}
  .lb-blocked[hidden]{display:none;}
  .lb-loading{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:#0b0b0c;z-index:1;}
.lb-loading .ai-spinner{position:relative;z-index:5;color:var(--muted,#8a8a8f);background:rgba(11,11,12,.72);padding:5px 9px;border-radius:6px;}
    .lb-loading.hidden{display:none;}
  .lb-loading-skeleton{position:absolute;inset:0;overflow:hidden;display:flex;align-items:center;justify-content:center;background:#080a08;}
  .lb-loading-field{position:absolute;inset:0;margin:0;padding:0;overflow:hidden;white-space:pre;pointer-events:none;border-radius:3px;font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:11px;line-height:1;letter-spacing:0;color:var(--red,#e06c5a);opacity:0;transition:opacity .25s ease;text-shadow:0 0 6px color-mix(in srgb,var(--red,#e06c5a) 55%,transparent);}
  .lb-loading-field.ready{opacity:1;}
  .lb-loading-field::after{content:"";position:absolute;inset:0;pointer-events:none;background:linear-gradient(100deg,transparent 35%,color-mix(in srgb,var(--red,#e06c5a) 20%,transparent) 50%,transparent 65%);background-size:220% 100%;background-repeat:no-repeat;animation:lb-ascii-sheen 2.2s linear infinite;mix-blend-mode:screen;}
  .lb-loading-status{position:absolute;left:50%;bottom:14px;transform:translateX(-50%);z-index:2;display:inline-flex;align-items:baseline;gap:6px;font-family:ui-monospace,monospace;font-size:12px;color:var(--text,#ddd);background:rgba(11,11,12,.78);border:1px solid color-mix(in srgb,var(--red,#e06c5a) 28%,transparent);padding:5px 10px;border-radius:6px;box-shadow:0 4px 18px rgba(0,0,0,.35);}
  .lb-loading-status-bars{display:inline-block;min-width:3ch;color:color-mix(in srgb,var(--red,#e06c5a) 82%,#fff);letter-spacing:0;text-align:left;}
  @keyframes lb-ascii-sheen{0%{background-position:130% 0;}100%{background-position:-30% 0;}}
  @media (prefers-reduced-motion: reduce){.lb-loading-field{display:none;}}
  .lb-bookmarks{position:absolute;top:82px;right:10px;width:min(320px,calc(100% - 20px));max-height:320px;display:flex;flex-direction:column;background:var(--panel,#141415);border:1px solid var(--border,#2a2a2c);border-radius:10px;box-shadow:0 16px 40px rgba(0,0,0,.5);z-index:5;overflow:hidden;}
  .lb-bookmarks.hidden{display:none;}
  .lb-bm-head{display:flex;align-items:center;justify-content:space-between;padding:9px 11px;border-bottom:1px solid var(--border,#2a2a2c);font-size:11px;font-weight:600;color:var(--text,#e6e6e6);}
  .lb-bm-list{overflow-y:auto;padding:4px;}
  .lb-bm-item{display:flex;align-items:center;gap:6px;border-radius:6px;}
  .lb-bm-item:hover{background:rgba(255,255,255,.06);}
  .lb-bm-open{flex:1;min-width:0;border:0;background:transparent;color:var(--text,#e6e6e6);text-align:left;font-size:11.5px;padding:7px 8px;cursor:pointer;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
  .lb-bm-del{border:0;background:transparent;color:var(--muted,#8a8a8f);cursor:pointer;font-size:14px;line-height:1;padding:4px 7px;border-radius:5px;}
  .lb-bm-del:hover{color:var(--text,#e6e6e6);background:rgba(255,255,255,.08);}
  .lb-bm-empty{padding:14px 10px;color:var(--muted,#8a8a8f);font-size:11.5px;text-align:center;}
  @media (max-width:720px),(pointer:coarse){
    #live-browser-modal#live-browser-modal > .modal-content.lb-shell{width:100vw!important;max-width:100vw!important;height:var(--sheet-height)!important;max-height:var(--sheet-height)!important;border-radius:14px 14px 0 0!important;border:0!important;margin-bottom:0!important;align-self:flex-end!important;}
    .lb-head{padding:5px 8px 0 10px;}
    .lb-bar{padding:6px;gap:4px;}
    .lb-tab{min-width:0;max-width:118px;height:28px;padding-left:6px;}
    .lb-tab-new{width:24px;height:24px;margin-bottom:2px;}
    .lb-tab-title{max-width:104px;}
    .lb-stage{min-height:0;}
    .lb-canvas{width:100%;height:auto;max-height:100%;}
    .lb-keyboard{display:inline-flex;}
    .lb-keyboard.is-on{color:var(--green,#98c379);}
    .lb-agent{margin:6px 7px 7px;padding-left:9px;gap:5px;}
    .lb-agent-model{max-width:128px;padding:0 7px;}
    .lb-agent-spark{display:none;}
  }
  `;
  document.head.appendChild(style);
}

function setStatus(text, on) {
  if (statusEl) statusEl.textContent = text;
}

function setNavEnabled(on) {
  for (const b of [backBtn, forwardBtn, reloadBtn]) if (b) b.disabled = !on;
}

function setBlockedNotice(message) {
  if (!blockedEl) return;
  blockedEl.hidden = !message;
  blockedEl.textContent = message || '';
}

const LB_ASCII_RAMP = ' .,:;irsXA253hMHGS#9B&@';
let lbAsciiRaf = 0;
let lbAsciiPre = null;
let lbAsciiCanvas = null;
let lbAsciiCtx = null;
let lbAsciiLum = null;
let lbAsciiDims = null;
let lbAsciiLastDims = 0;
let lbAsciiLastFrame = 0;
let lbStatusTimer = 0;
const LB_STATUS_WAVE = ['▁▂▃','▂▃▄','▃▄▅','▄▅▆','▅▆▇','▆▇█','▇█▇','█▇▆','▇▆▅','▆▅▄','▅▄▃','▄▃▂','▃▂▁','▂▁▂'];

function _lbStatusStop() {
  if (lbStatusTimer) clearInterval(lbStatusTimer);
  lbStatusTimer = 0;
}

function _lbStatusStart(status, message) {
  _lbStatusStop();
  if (!status) return;
  status.textContent = '';
  const label = document.createElement('span');
  label.className = 'lb-loading-status-label';
  label.textContent = message;
  const bars = document.createElement('span');
  bars.className = 'lb-loading-status-bars';
  bars.setAttribute('aria-hidden', 'true');
  bars.textContent = LB_STATUS_WAVE[0];
  status.append(label, bars);
  let i = 0;
  lbStatusTimer = setInterval(() => {
    i = (i + 1) % LB_STATUS_WAVE.length;
    bars.textContent = LB_STATUS_WAVE[i];
  }, 120);
}

function _lbAsciiStop() {
  if (lbAsciiRaf) cancelAnimationFrame(lbAsciiRaf);
  lbAsciiRaf = 0;
  lbAsciiPre = null;
  lbAsciiCanvas = null;
  lbAsciiCtx = null;
  lbAsciiLum = null;
  lbAsciiDims = null;
  lbAsciiLastDims = 0;
  lbAsciiLastFrame = 0;
}

function _lbAsciiInit(cols, rows) {
  const width = cols * 2;
  const height = rows * 2;
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  lbAsciiCanvas = canvas;
  lbAsciiCtx = ctx;
  const roundRect = (rx, ry, rw, rh, rr) => {
    const radius = Math.min(rr, rw / 2, rh / 2);
    ctx.beginPath();
    ctx.moveTo(rx + radius, ry);
    ctx.arcTo(rx + rw, ry, rx + rw, ry + rh, radius);
    ctx.arcTo(rx + rw, ry + rh, rx, ry + rh, radius);
    ctx.arcTo(rx, ry + rh, rx, ry, radius);
    ctx.arcTo(rx, ry, rx + rw, ry, radius);
    ctx.closePath();
  };
  ctx.fillStyle = 'rgb(14,17,15)';
  ctx.fillRect(0, 0, width, height);
  const glow = ctx.createLinearGradient(0, 0, 0, height);
  glow.addColorStop(0, 'rgba(120,130,122,0.30)');
  glow.addColorStop(0.45, 'rgba(44,54,48,0.12)');
  glow.addColorStop(1, 'rgba(0,0,0,0)');
  ctx.fillStyle = glow;
  ctx.fillRect(0, 0, width, height);
  ctx.fillStyle = 'rgb(54,60,56)';
  ctx.fillRect(0, 0, width, Math.max(2, height * 0.13));
  const dotRadius = Math.max(0.8, height * 0.018);
  for (let i = 0; i < 3; i += 1) {
    ctx.beginPath();
    ctx.fillStyle = `rgb(${150 + i * 18},${156 + i * 18},${151 + i * 18})`;
    ctx.arc(width * (0.07 + i * 0.035), height * 0.065, dotRadius, 0, Math.PI * 2);
    ctx.fill();
  }
  const searchW = width * 0.58;
  const searchH = Math.max(3, height * 0.17);
  const searchX = (width - searchW) / 2;
  const searchY = height * 0.27;
  ctx.fillStyle = 'rgb(206,212,206)';
  roundRect(searchX, searchY, searchW, searchH, searchH * 0.45);
  ctx.fill();
  ctx.fillStyle = 'rgb(92,100,94)';
  roundRect(searchX + searchW * 0.06, searchY + searchH * 0.33, searchW * 0.55, Math.max(1, searchH * 0.18), 1);
  ctx.fill();
  const cardTop = height * 0.58;
  const cardW = width * 0.25;
  const cardH = Math.max(4, height * 0.27);
  for (let i = 0; i < 3; i += 1) {
    const cardX = width * 0.07 + i * width * 0.295;
    ctx.fillStyle = `rgb(${92 + i * 16},${100 + i * 16},${94 + i * 16})`;
    roundRect(cardX, cardTop, cardW, cardH, 2);
    ctx.fill();
    ctx.fillStyle = 'rgba(215,220,214,0.72)';
    roundRect(cardX + cardW * 0.08, cardTop + cardH * 0.16, cardW * 0.62, Math.max(1, cardH * 0.10), 1);
    ctx.fill();
    ctx.fillStyle = 'rgba(160,168,160,0.55)';
    roundRect(cardX + cardW * 0.08, cardTop + cardH * 0.42, cardW * 0.78, Math.max(1, cardH * 0.07), 1);
    ctx.fill();
    roundRect(cardX + cardW * 0.08, cardTop + cardH * 0.60, cardW * 0.52, Math.max(1, cardH * 0.07), 1);
    ctx.fill();
  }
  const nw = Math.max(8, Math.floor(cols / 5));
  const nh = Math.max(5, Math.floor(rows / 3));
  const noise = document.createElement('canvas');
  noise.width = nw;
  noise.height = nh;
  const nctx = noise.getContext('2d');
  const img = nctx.createImageData(nw, nh);
  for (let i = 0; i < img.data.length; i += 4) {
    const g = 22 + Math.random() * 180;
    img.data[i] = g;
    img.data[i + 1] = g;
    img.data[i + 2] = g;
    img.data[i + 3] = 255;
  }
  nctx.putImageData(img, 0, 0);
  ctx.imageSmoothingEnabled = true;
  ctx.globalAlpha = 0.24;
  ctx.drawImage(noise, 0, 0, width, height);
  ctx.globalAlpha = 1;
  let data;
  try {
    data = ctx.getImageData(0, 0, width, height).data;
  } catch (_) {
    lbAsciiLum = null;
    return;
  }
  const lum = new Float32Array(cols * rows);
  for (let y = 0; y < rows; y += 1) {
    for (let x = 0; x < cols; x += 1) {
      let sum = 0;
      for (let sy = 0; sy < 2; sy += 1) {
        for (let sx = 0; sx < 2; sx += 1) {
          sum += data[((y * 2 + sy) * width + x * 2 + sx) * 4];
        }
      }
      lum[y * cols + x] = sum / 4;
    }
  }
  lbAsciiLum = lum;
}

function _lbAsciiFrame(now) {
  if (!lbAsciiPre) return;
  if (!loadingEl || loadingEl.classList.contains('hidden')) {
    _lbAsciiStop();
    return;
  }
  if (!lbAsciiDims || now - lbAsciiLastDims > 500) {
    const width = Math.max(240, lbAsciiPre.clientWidth || 800);
    const height = Math.max(120, lbAsciiPre.clientHeight || 320);
    const fontSize = parseFloat(getComputedStyle(lbAsciiPre).fontSize) || 11;
    const measurer = document.createElement('canvas').getContext('2d');
    measurer.font = `${fontSize}px ui-monospace, SFMono-Regular, Menlo, monospace`;
    const charWidth = Math.max(4, measurer.measureText('M').width || 7);
    const cols = Math.max(8, Math.ceil(width / charWidth) + 1);
    const rows = Math.max(4, Math.ceil(height / fontSize) + 1);
    if (!lbAsciiDims || lbAsciiDims.cols !== cols || lbAsciiDims.rows !== rows) {
      lbAsciiDims = { cols, rows };
      _lbAsciiInit(cols, rows);
    }
    lbAsciiLastDims = now;
  }
  if (!lbAsciiLum || !lbAsciiDims) return;
  if (lbAsciiLastFrame && now - lbAsciiLastFrame < 80) {
    lbAsciiRaf = requestAnimationFrame(_lbAsciiFrame);
    return;
  }
  lbAsciiLastFrame = now;
  const { cols, rows } = lbAsciiDims;
  const t = now * 0.001;
  const lines = [];
  for (let row = 0; row < rows; row += 1) {
    let line = '';
    for (let col = 0; col < cols; col += 1) {
      const base = lbAsciiLum[row * cols + col] / 255;
      const wave = 0.5 + 0.5 * Math.sin(col * 0.42 + row * 0.6 - t * 2.6);
      const v = (base * 0.5 + wave * 0.5) * 255;
      const idx = Math.max(0, Math.min(LB_ASCII_RAMP.length - 1, Math.floor(v / 256 * LB_ASCII_RAMP.length)));
      line += LB_ASCII_RAMP[idx];
    }
    lines.push(line);
  }
  lbAsciiPre.textContent = lines.join('\n');
  lbAsciiPre.classList.add('ready');
  lbAsciiRaf = requestAnimationFrame(_lbAsciiFrame);
}

function _lbAsciiStart() {
  if (!loadingEl) return;
  const skel = loadingEl.querySelector('.lb-loading-skeleton');
  const pre = skel && skel.querySelector('.lb-loading-field');
  if (!pre) return;
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  _lbAsciiStop();
  lbAsciiPre = pre;
  pre.classList.remove('ready');
  if (reduce) {
    _lbAsciiFrame(1000);
    if (lbAsciiRaf) { cancelAnimationFrame(lbAsciiRaf); lbAsciiRaf = 0; }
  } else {
    lbAsciiRaf = requestAnimationFrame(_lbAsciiFrame);
  }
}

function setLoading(message) {
  if (!loadingEl) return;
  if (!message) {
    _lbStatusStop();
    _lbAsciiStop();
    if (lbSpinner) { try { lbSpinner.destroy(); } catch (_) {} lbSpinner = null; }
    loadingEl.querySelector('.lb-loading-spinner')?.remove();
    loadingEl.classList.add('hidden');
    loadingEl.removeAttribute('aria-label');
    return;
  }
  loadingEl.classList.remove('hidden');
  loadingEl.setAttribute('aria-label', message);
  if (!loadingEl.querySelector('.lb-loading-skeleton')) {
    const skel = document.createElement('div');
    skel.className = 'lb-loading-skeleton';
    skel.innerHTML = '<pre class="lb-loading-field" aria-hidden="true"></pre><span class="lb-loading-status"></span>';
    loadingEl.appendChild(skel);
  }
  loadingEl.querySelector('.lb-loading-spinner')?.remove();
  if (lbSpinner) { try { lbSpinner.destroy(); } catch (_) {} lbSpinner = null; }
  const skel = loadingEl.querySelector('.lb-loading-skeleton');
  const status = skel && skel.querySelector('.lb-loading-status');
  _lbStatusStart(status, message);
  _lbAsciiStart();
}

function _pushAudio(samples) {
  if (audioRead > 0) {
    audioQueue = audioQueue.slice(audioRead);
    audioRead = 0;
  }
  const merged = new Float32Array(audioQueue.length + samples.length);
  merged.set(audioQueue, 0);
  merged.set(samples, audioQueue.length);
  audioQueue = merged;
  const max = 48000 * 2 * 0.18;
  if (audioQueue.length > max) audioRead = audioQueue.length - max;
}

async function _readAudio(signal) {
  const res = await fetch('/api/live-browser/audio?fmt=pcm&t=' + Date.now(), {
    signal, cache: 'no-store',
  });
  if (!res.ok || !res.body) throw new Error('audio ' + res.status);
  const reader = res.body.getReader();
  let carry = new Uint8Array(0);
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    if (!value) continue;
    let bytes;
    if (carry.length) {
      bytes = new Uint8Array(carry.length + value.length);
      bytes.set(carry, 0);
      bytes.set(value, carry.length);
    } else {
      bytes = value;
    }
    const usable = bytes.length - (bytes.length % 4);
    const samples = new Float32Array(usable / 2);
    const view = new DataView(bytes.buffer, bytes.byteOffset, usable);
    for (let i = 0; i < usable; i += 2) samples[i / 2] = view.getInt16(i, true) / 32768;
    _pushAudio(samples);
    carry = bytes.slice(usable);
  }
}

function _setMuted(muted) {
  audioMuted = !!muted;
  if (audioGain) audioGain.gain.value = audioMuted ? 0 : 1;
  soundBtn?.classList.toggle('muted', audioMuted);
  soundBtn?.setAttribute('aria-pressed', String(audioMuted));
  soundBtn?.setAttribute('title', audioMuted ? 'Unmute audio' : 'Mute audio');
  soundBtn?.setAttribute('aria-label', audioMuted ? 'Unmute audio' : 'Mute audio');
}

function _updateAudioVisibility() {
  if (!soundBtn) return;
  const playing = audioStarted && performance.now() - audioLastAt < 900;
  soundBtn.classList.toggle('is-hidden', !playing);
}

function _startAudioWatch() {
  clearInterval(audioWatch);
  audioWatch = setInterval(_updateAudioVisibility, 200);
}

function _syncTabAudio(tabId) {
  if (!tabId || tabId === activeAudioTab) return;
  if (activeAudioTab) audioMutedByTab.set(activeAudioTab, audioMuted);
  activeAudioTab = tabId;
  _setMuted(audioMutedByTab.get(tabId) || false);
  audioLastAt = 0;
  _updateAudioVisibility();
}

async function _beginAudio() {
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    audioCtx = new Ctx({ latencyHint: 'interactive' });
    await audioCtx.resume();
    audioGain = audioCtx.createGain();
    audioGain.gain.value = audioMuted ? 0 : 1;
    audioProc = audioCtx.createScriptProcessor(2048, 2, 2);
    const analyser = audioCtx.createAnalyser();
    analyser.fftSize = 1024;
    audioProc.connect(analyser);
    analyser.connect(audioGain);
    audioGain.connect(audioCtx.destination);
    audioProc.onaudioprocess = (event) => {
      const left = event.outputBuffer.getChannelData(0);
      const right = event.outputBuffer.getChannelData(1);
      let peak = 0;
      for (let i = 0; i < left.length; i++) {
        if (audioRead + 1 < audioQueue.length) {
          left[i] = audioQueue[audioRead++];
          right[i] = audioQueue[audioRead++];
        } else {
          left[i] = 0;
          right[i] = 0;
        }
        const a = Math.abs(left[i]), b = Math.abs(right[i]);
        if (a > peak) peak = a;
        if (b > peak) peak = b;
      }
      if (peak > 0.004) audioLastAt = performance.now();
    };
    window.__lbAudio = { ctx: audioCtx, gain: audioGain, analyser };
    audioAbort = new AbortController();
    _startAudioWatch();
    _updateAudioVisibility();
    _readAudio(audioAbort.signal).catch((err) => {
      if (err?.name !== 'AbortError') console.warn('[live-browser] audio stopped:', err);
    });
  } catch (err) {
    console.warn('[live-browser] audio failed:', err);
    audioStarted = false;
    _setMuted(true);
    soundBtn?.classList.add('is-hidden');
  }
}

function startAudio() {
  if (!audioStarted) {
    audioStarted = true;
    _beginAudio();
  } else if (audioCtx?.state === 'suspended') {
    audioCtx.resume().catch(() => {});
  }
}

function stopAudio() {
  audioStarted = false;
  try { audioAbort?.abort(); } catch (_) {}
  audioAbort = null;
  clearInterval(audioWatch);
  audioWatch = 0;
  audioLastAt = 0;
  activeAudioTab = '';
  try { audioProc?.disconnect(); } catch (_) {}
  try { audioGain?.disconnect(); } catch (_) {}
  try { audioCtx?.close(); } catch (_) {}
  audioCtx = null;
  audioGain = null;
  audioProc = null;
  audioQueue = new Float32Array(0);
  audioRead = 0;
  window.__lbAudio = null;
  soundBtn?.classList.add('is-hidden');
}

function toggleAudio() {
  startAudio();
  const next = !audioMuted;
  if (activeAudioTab) audioMutedByTab.set(activeAudioTab, next);
  _setMuted(next);
  _updateAudioVisibility();
}

function loadBookmarks() {
  try {
    const raw = JSON.parse(localStorage.getItem(BOOKMARK_KEY) || '[]');
    return Array.isArray(raw) ? raw.filter(b => b && typeof b.url === 'string') : [];
  } catch (_) { return []; }
}

function saveBookmarks() {
  try { localStorage.setItem(BOOKMARK_KEY, JSON.stringify(bookmarks)); } catch (_) {}
}

function bookmarkLabel(url) {
  try {
    const u = new URL(url);
    const path = u.pathname === '/' ? '' : u.pathname;
    return u.hostname + path;
  } catch (_) { return url; }
}

function updateBookmarkStar() {
  if (!bookmarkBtn) return;
  const on = bookmarks.some((b) => b.url === String(urlInput?.value || '').trim());
  bookmarkBtn.classList.toggle('is-on', on);
  bookmarkBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  bookmarkBtn.title = on ? 'Remove from favorites' : 'Add to favorites';
  bookmarkBtn.setAttribute('aria-label', bookmarkBtn.title);
  bookmarkBtn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="${on ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>`;
}

function renderBookmarks() {
  if (!bookmarksList) return;
  bookmarksList.innerHTML = '';
  if (!bookmarks.length) {
    const empty = document.createElement('div');
    empty.className = 'lb-bm-empty';
    empty.textContent = 'No bookmarks yet.';
    bookmarksList.appendChild(empty);
    return;
  }
  for (const bm of bookmarks) {
    const row = document.createElement('div');
    row.className = 'lb-bm-item';
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'lb-bm-open';
    open.textContent = bookmarkLabel(bm.url);
    open.title = bm.url;
    open.addEventListener('click', () => openBookmark(bm.url));
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'lb-bm-del';
    del.textContent = '×';
    del.title = 'Remove bookmark';
    del.addEventListener('click', (e) => {
      e.stopPropagation();
      bookmarks = bookmarks.filter(x => x.url !== bm.url);
      saveBookmarks();
      renderBookmarks();
      updateBookmarkStar();
    });
    row.append(open, del);
    bookmarksList.appendChild(row);
  }
}

function closeBookmarks() {
  bookmarksPanel?.classList.add('hidden');
}

function openBookmarks() {
  renderBookmarks();
  bookmarksPanel?.classList.remove('hidden');
}

async function openBookmark(url) {
  closeBookmarks();
  if (running) await nav({ url });
  else { urlInput.value = url; await start(url); }
  stage?.focus();
}

function toggleBookmark() {
  const url = urlInput.value.trim();
  if (!url || url === 'about:blank') return;
  if (bookmarks.some(b => b.url === url)) bookmarks = bookmarks.filter(b => b.url !== url);
  else bookmarks.unshift({ url, added: Date.now() });
  saveBookmarks();
  renderBookmarks();
  updateBookmarkStar();
}

function build() {
  if (overlay) return;
  ensureStyles();
  overlay = document.createElement('div');
  overlay.id = MODAL_ID;
  overlay.className = 'modal hidden';
  overlay.innerHTML = `
    <div class="modal-content lb-shell" role="dialog" aria-modal="true" aria-label="Browser">
      <div class="modal-header lb-head">
        <span class="lb-status lb-sr" role="status">Not running</span>
        <div class="lb-tabs" role="tablist"></div>
        <button type="button" class="lb-icon lb-tab-new" title="New tab" aria-label="New tab">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
        </button>
        <div class="lb-head-actions">
          <button type="button" class="minimize-btn" title="Minimize">_</button>
          <button type="button" class="close-btn lb-close" title="Close" aria-label="Close">✖</button>
        </div>
      </div>
      <div class="lb-bar">
        <button type="button" class="lb-icon lb-back" title="Back" aria-label="Back">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>
        </button>
        <button type="button" class="lb-icon lb-forward" title="Forward" aria-label="Forward">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>
        </button>
        <button type="button" class="lb-icon lb-reload" title="Reload" aria-label="Reload">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
        </button>
        <div class="lb-url-wrap">
          <input class="lb-url" type="text" placeholder="Search or enter address" spellcheck="false" autocomplete="off" aria-label="Address">
          <button type="button" class="lb-icon lb-bookmark-add" title="Add to favorites" aria-label="Add to favorites" aria-pressed="false"></button>
        </div>
        <button type="button" class="lb-icon lb-sound is-hidden" title="Mute audio" aria-label="Mute audio" aria-pressed="false">
          <svg class="lb-sound-on" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>
          <svg class="lb-sound-off" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>
        </button>
        <button type="button" class="lb-icon lb-keyboard" title="Show keyboard" aria-label="Show keyboard" aria-pressed="false">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 13h.01M10 13h.01M14 13h.01M18 13h.01M8 16h8"/></svg>
        </button>
        <button type="button" class="lb-icon lb-paste" title="Paste" aria-label="Paste">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/></svg>
        </button>
        <button type="button" class="lb-icon lb-settings" title="Browser settings" aria-label="Browser settings">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.01a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z"/></svg>
        </button>
        <button type="button" class="lb-icon lb-bookmarks-btn" title="Favorites" aria-label="Favorites">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="20" y2="18"/></svg>
        </button>
      </div>
      <div class="lb-stage" tabindex="0">
        <canvas class="lb-canvas" tabindex="0"></canvas>
        <div class="lb-blocked" hidden></div>
        <div class="lb-loading hidden"></div>
        <div class="lb-paste-panel" style="display:none;position:absolute;z-index:10002;left:50%;top:50%;transform:translate(-50%,-50%);background:#141415;border:1px solid #3a3a3d;border-radius:8px;padding:10px;width:min(420px,calc(100% - 24px));box-shadow:0 8px 30px rgba(0,0,0,.45);">
          <div style="font-size:12px;color:#ddd;margin-bottom:6px;">Paste into this box (Ctrl+V)</div>
          <textarea class="lb-paste-input" rows="3" style="width:100%;box-sizing:border-box;background:#0b0b0c;color:#ddd;border:1px solid #3a3a3d;border-radius:6px;padding:6px;font:12px ui-monospace,monospace;resize:vertical;"></textarea>
        </div>
        <textarea class="lb-soft-input" rows="1" tabindex="-1" aria-label="Browser keyboard" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"></textarea>
      </div>
      <form class="lb-agent">
        <span class="lb-agent-spark" aria-hidden="true"><svg class="lb-agent-spark-icon" width="16" height="16" viewBox="0 0 32 32" fill="none" aria-hidden="true"><path d="M16 4v18" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/><path d="M8 8C13.3 7.3 18.7 7.3 24 8c-2.5 3.3-4.4 7.7-3.2 12.2-5.2-.1-10.5-.1-15.6 0C4.5 15.7 5.9 11.2 8 8Z" fill="currentColor"/><path d="M16 7.5c2.7-.2 5.3 0 8 .5-2.5 3.3-4.4 7.7-3.2 12.2-2.6-.1-5.2.1-7.8.5-.8-4.7.8-9.2 3-13.2Z" fill="#fff" opacity=".18"/><path d="M4 24Q10 20 16 24" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"/><path d="M16 22.75Q22 27.2 28 23.6Q28.6 24 28 24.4Q22 28.8 16 25.25Z" fill="currentColor"/></svg><span class="lb-agent-spark-wave">▁▂▃</span></span>
        <input class="lb-agent-input" type="text" placeholder="Ask the agent to use this browser" aria-label="Ask the agent to use this browser" autocomplete="off" spellcheck="false">
        <button type="button" class="lb-agent-model" title="Choose model" aria-label="Choose model">
          <span class="lb-agent-model-label">Model</span>
          <svg width="9" height="9" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 15 12 9 18 15"/></svg>
        </button>
        <button class="lb-agent-send" type="submit" title="Send to agent" aria-label="Send to agent">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>
        </button>
        <button type="button" class="lb-agent-last-btn" title="Read last agent reply" aria-label="Read last agent reply" aria-expanded="false">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
        </button>
        <div class="lb-agent-last-pop" hidden><div class="lb-reply-step" role="status"></div><div class="lb-reply"></div></div>
      </form>
      <div class="lb-bookmarks hidden">
        <div class="lb-bm-head"><span>Favorites</span><button type="button" class="lb-icon lb-bm-close" title="Close" aria-label="Close favorites">✖</button></div>
        <div class="lb-bm-list"></div>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  shell = overlay.querySelector('.lb-shell');
  canvas = overlay.querySelector('.lb-canvas');
  ctx = canvas.getContext('2d', { alpha: false });
  if (ctx) ctx.imageSmoothingQuality = 'high';
  stage = overlay.querySelector('.lb-stage');
  urlInput = overlay.querySelector('.lb-url');
  statusEl = overlay.querySelector('.lb-status');
  tabsEl = overlay.querySelector('.lb-tabs');
  backBtn = overlay.querySelector('.lb-back');
  forwardBtn = overlay.querySelector('.lb-forward');
  reloadBtn = overlay.querySelector('.lb-reload');
  bookmarkBtn = overlay.querySelector('.lb-bookmark-add');
  bookmarksBtn = overlay.querySelector('.lb-bookmarks-btn');
  overlay.querySelector('.lb-settings')?.addEventListener('click', () => {
    import('./settings.js?v=20261231release104')
      .then((mod) => (mod.open || mod.default?.open)?.('browser'))
      .catch(() => {});
  });
  bookmarksPanel = overlay.querySelector('.lb-bookmarks');
  bookmarksList = overlay.querySelector('.lb-bm-list');
  loadingEl = overlay.querySelector('.lb-loading');
  blockedEl = overlay.querySelector('.lb-blocked');
  soundBtn = overlay.querySelector('.lb-sound');
  keyboardBtn = overlay.querySelector('.lb-keyboard');
  softInput = overlay.querySelector('.lb-soft-input');
  bookmarks = loadBookmarks();
  overlay.querySelector('.lb-close').addEventListener('click', () => Modals.close(MODAL_ID));
  overlay.querySelector('.lb-bm-close').addEventListener('click', closeBookmarks);
  overlay.querySelector('.lb-tab-new').addEventListener('click', () => tabAction('new'));
  const agentForm = overlay.querySelector('.lb-agent');
  const agentInput = overlay.querySelector('.lb-agent-input');
  const agentWaveEl = overlay.querySelector('.lb-agent-spark-wave');
  const AGENT_WAVE_FRAMES = ['▁▂▃', '▂▃▄', '▃▄▅', '▄▅▆', '▅▆▅', '▆▅▄', '▅▄▃', '▄▃▂', '▃▂▁'];
  let agentWaveIdx = 0;
  const agentWaveTimer = setInterval(() => {
    if (!overlay.isConnected) { clearInterval(agentWaveTimer); return; }
    agentWaveIdx = (agentWaveIdx + 1) % AGENT_WAVE_FRAMES.length;
    if (agentWaveEl) agentWaveEl.textContent = AGENT_WAVE_FRAMES[agentWaveIdx];
  }, 130);
  const agentSendBtn = overlay.querySelector('.lb-agent-send');
  const agentLastBtn = overlay.querySelector('.lb-agent-last-btn');
  const agentLastPop = overlay.querySelector('.lb-agent-last-pop');
  const agentStepEl = overlay.querySelector('.lb-reply-step');
  const agentReplyEl = overlay.querySelector('.lb-reply');
  let agentReplySeen = null;
  let agentWorking = false;
  let agentPreviousPrompt = null;
  let agentRefreshTimer = 0;
  const AGENT_STEPS = { open: 'Opening', goto: 'Opening', navigate: 'Opening', search: 'Searching', click: 'Clicking', fill: 'Typing', type: 'Typing', press: 'Pressing', scroll: 'Scrolling', read: 'Reading the page', snapshot: 'Reading the page', screenshot: 'Looking at the page' };
  const latestTurn = () => {
    const rows = [...(document.getElementById('chat-history')?.children || [])];
    const at = rows.findLastIndex(row => row.classList.contains('msg-user'));
    if (agentWorking && rows[at] === agentPreviousPrompt) return [];
    return rows.slice(at + 1);
  };
  // `nodes` are copies of what the chat already shows. Writing their HTML back
  // would parse the reply a second time.
  const replyOf = (row) => {
    if (!row?.classList.contains('msg-ai')) return null;
    const body = row.querySelector('.body') || row;
    const clone = body.cloneNode(true);
    clone.querySelectorAll('.thinking-section,.msg-footer,.msg-actions,.followup-suggestions,.msg-sources,.sources-section,.ai-spinner,button,script,style,.typing-indicator').forEach(n => n.remove());
    clone.querySelectorAll('[id]').forEach(n => n.removeAttribute('id'));
    const wrapped = clone.querySelectorAll('pre > code.language-markdown, pre > code.language-md');
    if (wrapped.length === 1 && wrapped[0].textContent.trim() === clone.textContent.trim()) {
      // Some models put the whole reply in one Markdown block.
      clone.innerHTML = markdownModule.mdToHtml(wrapped[0].textContent);
    }
    return clone.textContent.trim() || clone.querySelector('img') ? { key: clone.innerHTML, nodes: [...clone.childNodes] } : null;
  };
  const currentAgentStep = (rows) => {
    const last = rows.at(-1);
    if (replyOf(last)) return '';
    const node = last?.querySelector('.agent-thread-node.running');
    if (node) {
      const raw = (node.querySelector('.private-browser-preview-status')?.textContent || '').trim();
      const [, action, detail] = raw.match(/^(\w+)(?::\s*(.*))?$/s) || [];
      const verb = AGENT_STEPS[action?.toLowerCase()];
      if (!verb) return raw || 'Working…';
      return /page$/.test(verb) ? `${verb}…` : `${verb} ${detail || ''}`.trim() + '…';
    }
    return last?.querySelector('.live-think-toggle') ? 'Thinking…' : 'Working…';
  };
  const readLastAgentReply = () => {
    for (const row of latestTurn().reverse()) {
      const reply = replyOf(row);
      if (reply) return reply;
    }
    return { key: '', nodes: [] };
  };
  const showLastAgentReply = () => {
    const atEnd = agentLastPop.scrollHeight - agentLastPop.scrollTop - agentLastPop.clientHeight < 24;
    const { nodes } = readLastAgentReply();
    agentReplyEl.replaceChildren(...nodes);
    agentStepEl.textContent = agentWorking ? currentAgentStep(latestTurn()) : (nodes.length ? '' : 'No agent reply yet.');
    if (agentWorking && atEnd) agentLastPop.scrollTop = agentLastPop.scrollHeight;
  };
  const refreshAgentLastPop = () => {
    if (!agentLastPop || agentLastPop.hidden) return;
    showLastAgentReply();
  };
  const markAgentReplySeen = () => {
    agentReplySeen = readLastAgentReply().key;
    agentLastBtn?.classList.remove('has-new');
  };
  markAgentReplySeen();
  const setAgentPopOpen = (open) => {
    agentLastPop.hidden = !open;
    agentLastBtn?.setAttribute('aria-expanded', String(open));
    if (open) showLastAgentReply();
  };
  const chatHistory = document.getElementById('chat-history');
  const agentReplyWatch = new MutationObserver(() => {
    if (agentRefreshTimer) return;
    agentRefreshTimer = setTimeout(() => {
      agentRefreshTimer = 0;
      if (agentWorking) {
        const phase = document.querySelector('.send-btn')?.dataset.phase;
        if (phase === 'processing' || phase === 'receiving') agentSendBtn.dataset.phase = phase;
      }
      refreshAgentLastPop();
    }, 100);
  });
  const toggleAgentLastPop = (e) => {
    if (!agentLastPop) return;
    e?.preventDefault?.();
    e?.stopPropagation?.();
    const nextOpen = agentLastPop.hidden;
    setAgentPopOpen(nextOpen);
    if (nextOpen) markAgentReplySeen();
  };
  agentLastBtn?.addEventListener('click', toggleAgentLastPop);
  agentLastPop?.addEventListener('click', async (e) => {
    const link = e.target.closest?.('a[href]');
    if (!link) return;
    const href = link.href || link.getAttribute('href') || '';
    if (!/^https?:\/\//i.test(href)) return;
    e.preventDefault();
    e.stopPropagation();
    setAgentPopOpen(false);
    if (running) {
      await tabAction('new', null, href);
    } else if (urlInput) {
      urlInput.value = href;
      await start(href);
    }
    stage?.focus();
  });
  document.addEventListener('click', (e) => {
    if (!agentLastPop || agentLastPop.hidden) return;
    if (!stage?.contains(e.target)) return;
    setAgentPopOpen(false);
  });
  const AGENT_SEND_ICON = window._odysseusBtnIcons?.send
    || '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>';
  const AGENT_STOP_ICON = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>';
  const swapSendIcon = (icon, anim) => {
    agentSendBtn.classList.remove('anim-launch', 'anim-land');
    agentSendBtn.innerHTML = icon;
    if (!anim) return;
    void agentSendBtn.offsetWidth;
    agentSendBtn.classList.add(anim);
  };
  const syncSendEmpty = () => agentSendBtn?.classList.toggle('lb-send-empty', !agentWorking && !agentInput?.value.trim());
  agentInput?.addEventListener('input', syncSendEmpty);
  if (agentSendBtn) swapSendIcon(AGENT_SEND_ICON);
  syncSendEmpty();
  agentSendBtn?.addEventListener('animationend', () => agentSendBtn.classList.remove('anim-land'));
  const setAgentWorking = (on) => {
    agentWorking = !!on;
    agentForm?.classList.toggle('lb-agent-working', agentWorking);
    if (agentWorking) {
      agentReplyWatch.observe(chatHistory, { childList: true, subtree: true, characterData: true });
      setAgentPopOpen(true);
    } else {
      agentReplyWatch.disconnect();
    }
    if (agentSendBtn) {
      if (agentWorking) {
        agentSendBtn.dataset.phase = 'processing';
        swapSendIcon(AGENT_SEND_ICON, 'anim-launch');
        setTimeout(() => { if (agentWorking) swapSendIcon(AGENT_STOP_ICON, 'anim-land'); }, 300);
      } else {
        delete agentSendBtn.dataset.phase;
        swapSendIcon(AGENT_SEND_ICON, 'anim-land');
      }
      const label = agentWorking ? 'Stop agent' : 'Send to agent';
      agentSendBtn.title = label;
      agentSendBtn.setAttribute('aria-label', label);
    }
    syncSendEmpty();
    renderTabs();
    if (agentInput) {
      agentInput.disabled = agentWorking;
      agentInput.placeholder = agentWorking ? 'Agent is working…' : 'Ask the agent to use this browser';
    }
    setStatus(agentWorking ? 'Agent is working…' : 'Ready', true);
  };
  window.addEventListener('odysseus:chat-busy-change', (e) => {
    if (!agentWorking) return;
    if (!e.detail?.active) {
      setAgentWorking(false);
      const finish = () => {
        if (agentWorking) return;
        if (agentLastPop?.hidden) {
          const latest = readLastAgentReply().key;
          if (latest && latest !== agentReplySeen) agentLastBtn?.classList.add('has-new');
        } else {
          refreshAgentLastPop();
          markAgentReplySeen();
        }
      };
      finish();
      // The chat renders the finished message once more after the stream ends.
      setTimeout(finish, 600);
    }
  });
  const submitAgentForm = async () => {
    if (agentWorking) return;
    const text = String(agentInput?.value || '').trim();
    if (!text) return;
    const sendPrompt = window.chatModule?.sendAgentPrompt;
    if (!sendPrompt) { setStatus('Chat is not ready', false); return; }
    agentPreviousPrompt = [...document.querySelectorAll('#chat-history > .msg-user')].at(-1) || null;
    const result = await sendPrompt(`Use private_browser: ${text}`, { toolScope: 'browser' });
    if (result?.ok) {
      agentInput.value = '';
      setAgentWorking(true);
    } else {
      setStatus(String(result?.error || 'Could not send to agent'), false);
    }
  };
  agentForm?.addEventListener('submit', (e) => {
    e.preventDefault();
    submitAgentForm();
  });
  agentSendBtn?.addEventListener('click', (e) => {
    e.preventDefault();
    if (agentWorking) {
      try { window.chatModule?.abortCurrentRequest?.(true); } catch (_) {}
      setStatus('Stopping agent…', true);
      return;
    }
    submitAgentForm();
  });

  const agentModelBtn = overlay.querySelector('.lb-agent-model');
  const agentModelLabel = overlay.querySelector('.lb-agent-model-label');
  const agentPickerMenu = document.getElementById('model-picker-menu');
  const syncAgentModel = () => {
    const src = document.getElementById('model-picker-label');
    const text = (src?.textContent || '').trim();
    if (agentModelLabel && text) agentModelLabel.textContent = text;
  };
  syncAgentModel();
  const mainModelLabel = document.getElementById('model-picker-label');
  if (mainModelLabel) {
    new MutationObserver(syncAgentModel).observe(mainModelLabel, { childList: true, characterData: true, subtree: true });
  }
  let agentPickerHome = null;
  agentPickerMenu?.addEventListener('click', (e) => e.stopPropagation());
  if (agentPickerMenu) {
    new MutationObserver(() => {
      if (!agentPickerMenu.classList.contains('hidden') || !agentPickerHome) return;
      agentPickerMenu.removeAttribute('style');
      agentPickerHome.appendChild(agentPickerMenu);
      agentPickerHome = null;
    }).observe(agentPickerMenu, { attributes: true, attributeFilter: ['class'] });
  }
  agentModelBtn?.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const menu = agentPickerMenu;
    const mainBtn = document.getElementById('model-picker-btn');
    if (!menu || !mainBtn) return;
    if (!menu.classList.contains('hidden')) { mainBtn.click(); return; }
    if (!agentPickerHome) {
      agentPickerHome = menu.parentElement;
      document.body.appendChild(menu);
    }
    mainBtn.click();
    const place = () => {
      const r = agentModelBtn.getBoundingClientRect();
      const width = Math.min(320, Math.max(260, r.width + 120));
      const height = Math.min(360, Math.max(180, r.top - 14));
      menu.style.position = 'fixed';
      menu.style.zIndex = '10060';
      menu.style.width = width + 'px';
      menu.style.maxHeight = height + 'px';
      menu.style.right = 'auto';
      menu.style.left = Math.max(8, Math.min(innerWidth - width - 8, r.right - width)) + 'px';
      menu.style.top = 'auto';
      menu.style.bottom = (innerHeight - r.top + 6) + 'px';
    };
    place();
    requestAnimationFrame(place);
  });
  let selectUrlOnClick = false;
  urlInput.addEventListener('focus', () => {
    selectUrlOnClick = true;
    urlInput.select();
  });
  urlInput.addEventListener('click', () => {
    if (!selectUrlOnClick) return;
    selectUrlOnClick = false;
    urlInput.select();
  });
  urlInput.addEventListener('blur', () => { selectUrlOnClick = false; });
  soundBtn.addEventListener('click', toggleAudio);
  // A tap would take the focus first, which closes the keyboard before the click can see that it was open.
  keyboardBtn?.addEventListener('mousedown', (e) => e.preventDefault());
  keyboardBtn?.addEventListener('click', () => {
    if (!running) return;
    setSoftKeyboard(document.activeElement !== softInput);
  });
  backBtn.addEventListener('click', () => nav({ action: 'back' }));
  forwardBtn.addEventListener('click', () => nav({ action: 'forward' }));
  reloadBtn.addEventListener('click', () => nav({ action: 'reload' }));
  bookmarkBtn.addEventListener('click', toggleBookmark);
  bookmarksBtn.addEventListener('click', () => {
    if (bookmarksPanel.classList.contains('hidden')) openBookmarks();
    else closeBookmarks();
  });
  document.addEventListener('mousedown', (e) => {
    if (!bookmarksPanel || bookmarksPanel.classList.contains('hidden')) return;
    if (bookmarksPanel.contains(e.target) || bookmarksBtn?.contains(e.target)) return;
    closeBookmarks();
  });
  urlInput.addEventListener('input', updateBookmarkStar);
  urlInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); go(); }
    if (e.key === 'Escape') { e.preventDefault(); urlInput.blur(); stage.focus(); }
  });
  renderBookmarks();
  updateBookmarkStar();
  bindInput();
}

function show(autoStart = false) {
  build();
  if (Modals.isRegistered(MODAL_ID) && Modals.isMinimized(MODAL_ID)) {
    Modals.restore(MODAL_ID);
    return;
  }
  overlay.classList.remove('hidden');
  Modals.register(MODAL_ID, {
    sidebarBtnId: 'tool-live-browser-btn',
    label: 'Browser',
    icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3a15 15 0 0 1 0 18a15 15 0 0 1 0-18Z"/></svg>',
    closeFn: hide,
    restoreFn: () => {
      overlay.classList.remove('hidden');
      if (running) { loadTabs(); scheduleTabs(); }
      refresh();
    },
  });
  Modals.injectMinimizeButton(overlay, MODAL_ID);
  if (!dragWired) {
    makeWindowDraggable(overlay, {
      content: shell,
      header: overlay.querySelector('.lb-head'),
      skipSelector: 'button, input, .lb-icon, .lb-url, .lb-tab',
      enableDock: true,
    });
    dragWired = true;
  }
  const ready = refresh();
  if (autoStart) {
    ready.then(() => {
      if (running || busy || overlay.classList.contains('hidden')) return;
      const target = String(urlInput?.value || '').trim();
      if (target) start(target);
    });
  }
  setTimeout(() => stage?.focus(), 0);
}

function hide() {
  overlay?.classList.add('hidden');
  mobileViewportKey = '';
  clearTimeout(viewportTimer);
  softInputToken += 1;
  remoteEditable = false;
  softInput?.blur();
  stage?.blur();
  closeBookmarks();
  stopAudio();
  setLoading(null);
  stopPolling();
  stopTabsPolling();
  disconnectStream();
}

async function refresh() {
  try {
    const res = await fetch('/api/live-browser/status', { credentials: 'same-origin' });
    if (!res.ok) throw new Error('status');
    const data = await res.json();
    applyStatus(data);
  } catch (_) {
    setStatus('Server unavailable', false);
  }
  schedulePoll();
}

function applyStatus(data) {
  const wasRunning = running;
  running = !!data?.running;
  setBlockedNotice(data?.blocked ? String(data.blocked_message || 'Adult and gambling sites are blocked. You can turn this off in Settings → Browser.') : String(data?.error || ''));
  installing = !!data?.installing;
  if (running) {
    if (data.url && document.activeElement !== urlInput) {
      urlInput.value = data.url === 'about:blank' ? '' : data.url;
    }
    updateBookmarkStar();
      if (!wasRunning || !stream) {
      // Opening (or restoring) the panel after hide() disconnected the stream
      // must reconnect and reload tabs. Without this the address bar updates
      // from /status but the canvas stays frozen on the last tab visited.
      if (!wasRunning) {
        setStatus('Connecting…', true);
        setLoading('Connecting…');
      }
      connectStream();
      loadTabs();
      scheduleTabs();
    }
    setNavEnabled(true);
    _scheduleViewportSync();
  } else if (!busy) {
    busy = false;
    if (wasRunning) disconnectStream();
    tabs = [];
    renderTabs();
    stopTabsPolling();
    setNavEnabled(false);
    setStatus('Not running', false);
    setLoading(null);
    if (!String(urlInput?.value || '').trim() && data?.default_url) {
      urlInput.value = data.default_url;
        }
    updateBookmarkStar();
  }
}

function _mobileLayout() {
  return window.matchMedia('(max-width: 720px), (pointer: coarse)').matches;
}

async function _syncMobileViewport() {
  if (!running || !overlay || overlay.classList.contains('hidden') || !stage) return;
  const width = Math.max(320, Math.min(1600, Math.round(stage.clientWidth)));
  const height = Math.max(320, Math.min(1000, Math.round(stage.clientHeight)));
  if (!width || !height) return;
  const key = `${width}x${height}`;
  if (key === mobileViewportKey) return;
  mobileViewportKey = key;
  try {
    const res = await fetch('/api/live-browser/viewport', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ width, height }),
    });
    if (!res.ok) mobileViewportKey = '';
  } catch (_) { mobileViewportKey = ''; }
}

function _scheduleViewportSync() {
  clearTimeout(viewportTimer);
  viewportTimer = setTimeout(_syncMobileViewport, 250);
}

window.addEventListener('resize', _scheduleViewportSync);
window.addEventListener('orientationchange', _scheduleViewportSync);

function schedulePoll() {
  clearTimeout(statusTimer);
  if (!overlay || overlay.classList.contains('hidden')) return;
  statusTimer = setTimeout(refresh, 1000);
}

function _tabLabel(tab) {
  const title = String(tab?.title || '').trim();
  const tabUrl = String(tab?.url || '');
  if ((!title || /^localhost(?::\d+)?$/i.test(title)) && /^https?:\/\/(localhost|127\.0\.0\.1):8080\b/i.test(tabUrl)) return 'SearXNG';
  if (title) return title;
  const url = String(tab?.url || '').trim();
  if (url && url !== 'about:blank') {
    try { return new URL(url).hostname || url; } catch (_) { return url; }
  }
  return 'New tab';
}

function _faviconUrl(url) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    return '/api/live-browser/favicon?url=' + encodeURIComponent(parsed.origin);
  } catch (_) {
    return '';
  }
}

function _applyFavicon(img, fallback, url) {
  if (!img) return;
  const src = _faviconUrl(url);
  if (!src) {
    img.hidden = true;
    img.onload = img.onerror = null;
    img.removeAttribute('src');
    img.dataset.faviconSrc = '';
    if (fallback) fallback.hidden = false;
    return;
  }
  if (img.dataset.faviconSrc === src) return;
  img.dataset.faviconSrc = src;
  img.hidden = true;
  img.onload = () => {
    img.hidden = false;
    if (fallback) fallback.hidden = true;
  };
  img.onerror = () => {
    img.hidden = true;
    if (fallback) fallback.hidden = false;
  };
  img.src = src;
}

function renderTabs() {
  if (!tabsEl) return;
  tabsEl.innerHTML = '';
  for (const tab of tabs) {
    const el = document.createElement('div');
    const agentHere = tab.id === agentTab && !!overlay?.querySelector('.lb-agent-working');
    el.className = 'lb-tab' + (tab.active ? ' active' : '') + (agentHere ? ' lb-tab-agent' : '');
    el.setAttribute('role', 'tab');
    el.setAttribute('aria-selected', tab.active ? 'true' : 'false');
    el.title = (agentHere ? 'The agent is working in this tab\n' : '') + (tab.url || _tabLabel(tab));
    const icon = document.createElement('span');
    icon.className = 'lb-tab-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.innerHTML = '<svg class="lb-tab-fallback" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3a15 15 0 0 1 0 18a15 15 0 0 1 0-18Z"/></svg><img class="lb-tab-favicon" width="11" height="11" alt="" referrerpolicy="no-referrer" hidden>';
    _applyFavicon(icon.querySelector('.lb-tab-favicon'), icon.querySelector('.lb-tab-fallback'), tab.url);
    el.appendChild(icon);
    const label = document.createElement('span');
    label.className = 'lb-tab-title';
    label.textContent = _tabLabel(tab);
    el.appendChild(label);
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'lb-tab-close';
    close.title = 'Close tab';
    close.setAttribute('aria-label', 'Close tab');
    close.textContent = '×';
    close.addEventListener('click', (e) => { e.stopPropagation(); tabAction('close', tab.id); });
    el.appendChild(close);
    el.addEventListener('click', () => { if (!tab.active) tabAction('select', tab.id); });
    tabsEl.appendChild(el);
  }
  const activeTab = tabs.find((tab) => tab.active);
  if (activeTab) _syncTabAudio(activeTab.id);
}

async function loadTabs() {
  if (!running) { tabs = []; renderTabs(); return; }
  try {
    const res = await fetch('/api/live-browser/tabs', { credentials: 'same-origin' });
    if (!res.ok) throw new Error('tabs');
    const data = await res.json();
    tabs = Array.isArray(data?.tabs) ? data.tabs : [];
    agentTab = data?.agent_tab || '';
    renderTabs();
    const active = tabs.find((tab) => tab.active);
    if (active?.url && document.activeElement !== urlInput) {
      urlInput.value = active.url === 'about:blank' ? '' : active.url;
          updateBookmarkStar();
    }
  } catch (_) {}
}

async function tabAction(action, id, url = null) {
  if (!running) return;
  if (action === 'select') {
    // A step of the agent can hold the browser for a moment; show the choice right away.
    tabs = tabs.map((tab) => ({ ...tab, active: tab.id === id }));
    renderTabs();
  }
  try {
    const payload = { action, id };
    if (url) payload.url = url;
    const res = await fetch('/api/live-browser/tabs', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) { setStatus(String(data.detail || 'Tab action failed'), false); return; }
    if (Array.isArray(data?.tabs)) {
      tabs = data.tabs;
      agentTab = data.agent_tab || '';
      renderTabs();
      const active = tabs.find((tab) => tab.active);
      if (action === 'new') {
        urlInput.value = active?.url && active.url !== 'about:blank' ? active.url : '';
        updateBookmarkStar();
        if (!url) setTimeout(() => { urlInput.focus(); urlInput.select(); }, 0);
        setTimeout(loadTabs, 400);
        setTimeout(loadTabs, 1200);
      } else if (active?.url && document.activeElement !== urlInput) {
        urlInput.value = active.url === 'about:blank' ? '' : active.url;
              updateBookmarkStar();
      }
    }
  } catch (_) {}
}

function scheduleTabs() {
  clearTimeout(tabsTimer);
  if (!overlay || overlay.classList.contains('hidden') || !running) return;
  tabsTimer = setTimeout(async () => { await loadTabs(); scheduleTabs(); }, 3000);
}

function stopTabsPolling() {
  clearTimeout(tabsTimer);
  tabsTimer = 0;
}

function stopPolling() {
  clearTimeout(statusTimer);
  statusTimer = 0;
}

async function go() {
  if (busy || siteLoading) return;
  const text = urlInput.value.trim();
  if (!text) {
    if (running) { await tabAction('new'); }
    else urlInput.focus();
    return;
  }
  if (running) {
    urlInput.blur();
    await nav({ url: text });
    stage?.focus();
  } else {
    await start(text);
  }
}

async function start(url) {
  busy = true;
  setStatus('Starting…', false);
  setLoading('Starting private browser…');
  everLive = false;
  try {
    const res = await fetch('/api/live-browser/start', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || 'Could not start the browser');
    running = true;
    setNavEnabled(true);
    setStatus('Starting…', true);
    setLoading('Connecting…');
    connectStream();
    schedulePoll();
    _scheduleViewportSync();
  } catch (err) {
    const message = String(err.message || err);
    setStatus(message, false);
    setBlockedNotice(message.toLowerCase().includes('blocked') ? message : '');
    setLoading(null);
  } finally {
    if (!running) { busy = false; }
  }
}

async function nav(body) {
  if (!running) return;
  siteLoading = true;
  try { return await _nav(body); }
  finally { siteLoading = false; }
}

async function _nav(body) {
  if (!running) return;
  try {
    const res = await fetch('/api/live-browser/navigate', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const message = String(data.detail || 'Navigation failed');
      setStatus(message, false);
      setBlockedNotice(res.status === 403 ? message : '');
    } else {
      setBlockedNotice('');
    }
  } catch (_) {}
}

async function stop() {
  siteLoading = false;
  mobileViewportKey = '';
  clearTimeout(viewportTimer);
  busy = false;
  stopAudio();
  disconnectStream();
  setLoading(null);
  running = false;
  tabs = [];
  renderTabs();
  stopTabsPolling();
  setNavEnabled(false);
  try {
    await fetch('/api/live-browser/stop', { method: 'POST', credentials: 'same-origin' });
  } catch (_) {}
  everLive = false;
  setStatus('Stopped', false);
  updateBookmarkStar();
  schedulePoll();
}

function connectStream() {
  if (!running || stream) return;
  setStatus('Connecting…', true);
  const es = new EventSource('/api/live-browser/stream');
  stream = es;
  es.addEventListener('frame', (event) => {
    try {
      const data = JSON.parse(event.data);
      if (data?.w > 0 && data?.h > 0) { remoteW = data.w; remoteH = data.h; }
      if (data?.data) queueFrame(data.data);
    } catch (_) {}
  });
  es.onerror = () => {
    if (stream !== es) return;
    es.close();
    stream = null;
    if (!running) return;
    setStatus(everLive ? 'Reconnecting…' : 'Starting…', false);
    setLoading(everLive ? 'Reconnecting…' : installing ? 'Downloading the browser, first time only…' : 'Starting private browser…');
    setTimeout(() => {
      // A hidden panel does not poll the status, so it would retry a closed browser forever.
      if (running && !stream && !overlay?.classList.contains('hidden')) connectStream();
    }, 900);
  };
}

function disconnectStream() {
  if (stream) { stream.close(); stream = null; }
  pendingFrame = null;
}

function queueFrame(b64) {
  pendingFrame = b64;
  if (!drawing) drawNext();
}

async function drawNext() {
  drawing = true;
  while (pendingFrame) {
    const b64 = pendingFrame;
    pendingFrame = null;
    try {
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      const bitmap = await createImageBitmap(new Blob([bytes], { type: 'image/jpeg' }));
      if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
      if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
      ctx.drawImage(bitmap, 0, 0);
      bitmap.close?.();
      const firstLive = !everLive;
      everLive = true;
      busy = false;
          if (!audioStarted) startAudio();
      setLoading(null);
      if (statusEl && statusEl.textContent !== 'Live') setStatus('Live', true);
      if (firstLive) {
      stage?.focus({ preventScroll: true });
        loadTabs();
        scheduleTabs();
        _scheduleViewportSync();
        setTimeout(_syncMobileViewport, 700);
      }
    } catch (_) {}
  }
  drawing = false;
}

function pointFor(event) {
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return { x: 0, y: 0 };
  const w = remoteW || canvas.width || 1280;
  const h = remoteH || canvas.height || 720;
  return {
    x: Math.max(0, Math.min(w, ((event.clientX - rect.left) * w) / rect.width)),
    y: Math.max(0, Math.min(h, ((event.clientY - rect.top) * h) / rect.height)),
  };
}

function send(payload) {
  // Preserve pointer/key order: separate fetches can arrive out of order, which
  // makes a click look like a release before a press to CAPTCHAs and menus.
  // A stuck request must not stall every later click/keypress forever.
  const run = async () => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      await fetch('/api/live-browser/input', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
    } catch (_) {
      // Timeout/abort: drop this event and let the queue continue.
    } finally {
      clearTimeout(timer);
    }
  };
  inputChain = inputChain.then(run, run);
  return inputChain;
}

function syncKeyboardButton() {
  const on = !!softInput && document.activeElement === softInput;
  keyboardBtn?.classList.toggle('is-on', on);
  keyboardBtn?.setAttribute('aria-pressed', String(on));
  const label = on ? 'Hide keyboard' : 'Show keyboard';
  if (keyboardBtn) {
    keyboardBtn.title = label;
    keyboardBtn.setAttribute('aria-label', label);
  }
}

function setSoftKeyboard(on) {
  if (!softInput) return;
  if (on) {
    softInput.value = '';
    try { softInput.focus({ preventScroll: true }); } catch (_) { softInput.focus(); }
  } else {
    softInput.blur();
  }
  syncKeyboardButton();
}

async function syncSoftKeyboardToRemote() {
  if (!_mobileLayout() || !running || !softInput) return;
  const token = ++softInputToken;
  await inputChain;
  await new Promise((resolve) => setTimeout(resolve, 180));
  if (token !== softInputToken || !running) return;
  let editable = false;
  try {
    const res = await fetch('/api/live-browser/focus', {
      credentials: 'same-origin', cache: 'no-store',
    });
    if (res.ok) editable = !!(await res.json()).editable;
  } catch (_) {}
  if (token !== softInputToken || !running) return;
  remoteEditable = editable;
  if (editable) {
    if (document.activeElement !== softInput) {
      softInput.value = '';
      try { softInput.focus({ preventScroll: true }); } catch (_) { softInput.focus(); }
    }
  } else if (document.activeElement === softInput) {
    softInput.blur();
  }
  syncKeyboardButton();
}

const VIRTUAL_KEY_CODES = {
  Backspace: 8, Tab: 9, Enter: 13, Escape: 27, ' ': 32,
  PageUp: 33, PageDown: 34, End: 35, Home: 36,
  ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40,
  Insert: 45, Delete: 46,
};

function virtualKeyFields(key) {
  let vk = VIRTUAL_KEY_CODES[key];
  if (!vk && /^[a-zA-Z0-9]$/.test(key)) vk = key.toUpperCase().charCodeAt(0);
  return vk ? { windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk } : {};
}

function mouseModifiers(event) {
  let mask = 0;
  if (event.altKey) mask |= 1;
  if (event.ctrlKey) mask |= 2;
  if (event.metaKey) mask |= 4;
  if (event.shiftKey) mask |= 8;
  return mask;
}

function sendMouse(eventType, event, extra = {}) {
  const { x, y } = pointFor(event);
  const pressed = eventType === 'mousePressed' || (eventType === 'mouseMoved' && mouseDown);
  send({
    type: 'input_mouse', eventType, x, y,
    button: extra.button || 'left',
    buttons: eventType === 'mouseReleased' ? 0 : (pressed ? 1 : 0),
    clickCount: 1,
    modifiers: mouseModifiers(event),
    ...extra,
  });
}

function flushWheel() {
  const acc = wheelAcc;
  wheelAcc = null;
  wheelTimer = 0;
  if (acc) send({ type: 'input_mouse', eventType: 'mouseWheel', x: acc.x, y: acc.y, buttons: 0, deltaX: acc.dx, deltaY: acc.dy });
}

function bindInput() {
  canvas.addEventListener('mousemove', (e) => {
    const now = performance.now();
    if (now - lastMove < 40) return;
    lastMove = now;
    sendMouse('mouseMoved', e);
  });
  canvas.addEventListener('wheel', (e) => {
    e.preventDefault();
    const { x, y } = pointFor(e);
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? (canvas.clientHeight || 720) : 1;
    if (!wheelAcc) wheelAcc = { x, y, dx: 0, dy: 0 };
    wheelAcc.x = x; wheelAcc.y = y;
    wheelAcc.dx += e.deltaX * unit;
    wheelAcc.dy += e.deltaY * unit;
    if (!wheelTimer) wheelTimer = setTimeout(flushWheel, 40);
  }, { passive: false });
  let touch = null;
  canvas.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1) return;
    e.preventDefault();
    if (document.activeElement !== softInput) {
      if (remoteEditable && _mobileLayout()) {
        softInput.value = '';
        softInput.focus({ preventScroll: true });
      } else {
        stage.focus();
      }
    }
    const t = e.touches[0];
    touch = { id: t.identifier, startX: t.clientX, startY: t.clientY, lastX: t.clientX, lastY: t.clientY, moved: false };
  }, { passive: false });
  canvas.addEventListener('touchmove', (e) => {
    if (!touch) return;
    const t = Array.from(e.touches).find((item) => item.identifier === touch.id);
    if (!t) return;
    e.preventDefault();
    const dx = t.clientX - touch.lastX;
    const dy = t.clientY - touch.lastY;
    touch.lastX = t.clientX; touch.lastY = t.clientY;
    if (!touch.moved && Math.abs(t.clientX - touch.startX) + Math.abs(t.clientY - touch.startY) > 8) touch.moved = true;
    if (!touch.moved) return;
    const { x, y } = pointFor(t);
    if (!wheelAcc) wheelAcc = { x, y, dx: 0, dy: 0 };
    wheelAcc.x = x; wheelAcc.y = y;
    wheelAcc.dx += -dx * 1.6;
    wheelAcc.dy += -dy * 1.6;
    if (!wheelTimer) wheelTimer = setTimeout(flushWheel, 45);
  }, { passive: false });
  const endTouch = (e) => {
    if (!touch) return;
    e.preventDefault();
    if (!touch.moved) {
      const at = { clientX: touch.lastX, clientY: touch.lastY };
      const now = performance.now();
      const clickCount = now - lastClick < 420 ? 2 : 1;
      lastClick = now;
      sendMouse('mousePressed', at, { clickCount });
      sendMouse('mouseReleased', at, { clickCount });
      void syncSoftKeyboardToRemote();
    }
    touch = null;
  };
  canvas.addEventListener('touchend', endTouch, { passive: false });
  canvas.addEventListener('touchcancel', () => { touch = null; }, { passive: true });
  canvas.addEventListener('mousedown', (e) => {
    if (e.button !== 0 && e.button !== 2) return;
    e.preventDefault();
    stage.focus();
    const now = performance.now();
    const clickCount = now - lastClick < 420 ? 2 : 1;
    lastClick = now;
    // CAPTCHAs and hover-dependent controls expect the pointer to arrive
    // before the button goes down; send the hover event in the same queue.
    lastMove = now;
    sendMouse('mouseMoved', e, { clickCount: 0 });
    mouseDown = true;
    mouseDownButton = e.button === 2 ? 'right' : 'left';
    sendMouse('mousePressed', e, { button: mouseDownButton, clickCount });
  });
  window.addEventListener('mouseup', (e) => {
    if (!mouseDown || !overlay || overlay.classList.contains('hidden')) return;
    if (e.button !== 0 && e.button !== 2) return;
    mouseDown = false;
    sendMouse('mouseReleased', e, { button: mouseDownButton });
  });
  canvas.addEventListener('contextmenu', (e) => {
    e.preventDefault();
    stage.focus();
  });
  function newTab() {
    if (running) tabAction('new'); else start('');
  }
  newTabHandler = newTab;

  tabsEl?.addEventListener('dblclick', (e) => {
    if (e.target.closest('.lb-tab')) return;
    e.preventDefault();
    newTab();
  });

  function pressRemote(keys) {
    if (!running) return;
    fetch('/api/live-browser/press', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ keys })
    }).catch(() => {});
  }

  stage.addEventListener('keydown', (e) => {
    const target = e.target;
    if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable)) return;
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'a' || e.key === 'A')) {
      e.preventDefault();
      pressRemote('Control+a');
      return;
    }
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'v' || e.key === 'V')) {
      e.preventDefault();
      void requestPaste();
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === 'Backspace') {
      e.preventDefault();
      pressRemote('Backspace');
      return;
    }
    const printable = e.key.length === 1;
    e.preventDefault();
    const vk = virtualKeyFields(e.key);
    send({ type: 'input_keyboard', eventType: 'keyDown', key: e.key, code: e.code, ...vk, ...(printable ? { text: e.key } : {}) });
    if (e.key === 'Enter') {
      send({ type: 'input_keyboard', eventType: 'char', key: 'Enter', code: 'Enter', ...vk, text: '\r' });
    }
    send({ type: 'input_keyboard', eventType: 'keyUp', key: e.key, code: e.code, ...vk });
  });
  document.addEventListener('keydown', (e) => {
    if (!overlay || overlay.classList.contains('hidden')) return;
    const target = e.target;
    if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable)) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === ' ' || e.key === 'Backspace' || e.key === 'Tab' || e.key.startsWith('Arrow') || e.key === 'PageDown' || e.key === 'PageUp' || e.key === 'Home' || e.key === 'End') {
      e.preventDefault();
      if (stage && (e.target === stage || stage.contains(e.target))) return;
      stage?.focus({ preventScroll: true });
      if (e.key === 'Backspace') { pressRemote('Backspace'); return; }
      const vk = virtualKeyFields(e.key);
      const printable = e.key.length === 1;
      send({ type: 'input_keyboard', eventType: 'keyDown', key: e.key, code: e.code, ...vk, ...(printable ? { text: e.key } : {}) });
      send({ type: 'input_keyboard', eventType: 'keyUp', key: e.key, code: e.code, ...vk });
    }
  }, true);
  const sendText = (text) => {
    if (!text) return;
    const items = [];
    for (const ch of text) {
      const key = ch === '\n' ? 'Enter' : ch === '\t' ? 'Tab' : ch;
      const code = ch === '\n' ? 'Enter' : ch === '\t' ? 'Tab' : ch === ' ' ? 'Space'
        : /^[a-zA-Z]$/.test(ch) ? `Key${ch.toUpperCase()}`
        : /^[0-9]$/.test(ch) ? `Digit${ch}` : undefined;
      const vk = virtualKeyFields(key);
      items.push({ type: 'input_keyboard', eventType: 'keyDown', key, ...(code ? { code } : {}), ...vk, text: ch });
      items.push({ type: 'input_keyboard', eventType: 'keyUp', key, ...(code ? { code } : {}), ...vk });
    }
    send({ type: 'batch', items });
  };

  let composing = false;
  const flushSoftInput = () => {
    const text = softInput ? String(softInput.value || '') : '';
    if (!text) return;
    softInput.value = '';
    sendText(text);
  };
  softInput?.addEventListener('focus', syncKeyboardButton);
  softInput?.addEventListener('blur', syncKeyboardButton);
  softInput?.addEventListener('compositionstart', () => { composing = true; });
  softInput?.addEventListener('compositionend', () => { composing = false; flushSoftInput(); });
  softInput?.addEventListener('input', (e) => {
    if (composing || e.isComposing) return;
    flushSoftInput();
  });
  softInput?.addEventListener('paste', (e) => {
    const text = e.clipboardData?.getData('text/plain');
    if (!text) return;
    e.preventDefault();
    softInput.value = '';
    sendText(text);
  });
  softInput?.addEventListener('keydown', (e) => {
    if (e.isComposing) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const special = e.key === 'Backspace' || e.key === 'Enter' || e.key === 'Tab'
      || e.key.startsWith('Arrow') || e.key === 'Delete' || e.key === 'Home'
      || e.key === 'End' || e.key === 'PageUp' || e.key === 'PageDown' || e.key === 'Escape';
    if (!special) return;
    e.preventDefault();
    if (e.key === 'Escape') {
      e.stopPropagation();
      softInput.blur();
      stage?.focus({ preventScroll: true });
      return;
    }
    if (e.key === 'Backspace') {
      pressRemote('Backspace');
      return;
    }
    const vk = virtualKeyFields(e.key);
    send({ type: 'input_keyboard', eventType: 'keyDown', key: e.key, code: e.code, ...vk });
    if (e.key === 'Enter') {
      send({ type: 'input_keyboard', eventType: 'char', key: 'Enter', code: 'Enter', ...vk, text: '\r' });
    }
    send({ type: 'input_keyboard', eventType: 'keyUp', key: e.key, code: e.code, ...vk });
  });

  const requestPaste = async () => {
    try {
      if (navigator.clipboard?.readText) {
        const text = await navigator.clipboard.readText();
        if (text) { sendText(text); stage?.focus({ preventScroll: true }); return; }
      }
    } catch (_) {}
    const input = overlay.querySelector('.lb-paste-input');
    if (input) {
      input.value = '';
      const panel = overlay.querySelector('.lb-paste-panel');
      if (panel) panel.style.display = 'block';
      input.focus({ preventScroll: true });
      setStatus('Paste into the box', false);
    }
  };

  overlay.querySelector('.lb-paste')?.addEventListener('click', () => { void requestPaste(); });
  overlay.querySelector('.lb-paste-input')?.addEventListener('blur', () => {
    const panel = overlay.querySelector('.lb-paste-panel');
    if (panel) panel.style.display = 'none';
  });
  overlay.querySelector('.lb-paste-input')?.addEventListener('paste', (e) => {
    const text = e.clipboardData?.getData('text/plain');
    if (!text) return;
    e.preventDefault();
    sendText(text);
    const panel = overlay.querySelector('.lb-paste-panel');
    if (panel) panel.style.display = 'none';
    e.target.blur();
    stage?.focus({ preventScroll: true });
  });
}

export async function openPrivateBrowser(url) {
  if (window._canManageSettings === false) {
    if (/^https?:\/\//i.test(url || '')) window.open(url, '_blank', 'noopener');
    return;
  }
  show();
  const target = String(url || '').trim();
  if (!target) { setTimeout(() => urlInput?.focus(), 0); return; }
  let isRunning = running;
  try {
    const res = await fetch('/api/live-browser/status');
    if (res.ok) isRunning = !!(await res.json()).running;
  } catch (_) {}
  if (isRunning) {
    let picked = false;
    try {
      const res = await fetch('/api/live-browser/tabs');
      if (res.ok) {
        const data = await res.json();
        const norm = (u) => String(u || '').replace(/\/+$/, '');
        const match = (data.tabs || []).find((t) => norm(t.url) === norm(target));
        if (match) { await tabAction('select', match.id); picked = true; }
      }
    } catch (_) {}
    if (!picked) await nav({ url: target });
  } else {
    await start(target);
  }
  setTimeout(() => stage?.focus(), 0);
}

export function initLiveBrowser() {
  const btn = document.getElementById('tool-live-browser-btn');
  btn?.addEventListener('click', () => show(true));
  document.addEventListener('keydown', (e) => {
    if (!overlay || overlay.classList.contains('hidden')) return;
    const mod = e.ctrlKey || e.metaKey;
    if (mod && e.key.toLowerCase() === 't') {
      e.preventDefault();
      newTabHandler?.();
      return;
    }
    if (e.altKey && !e.ctrlKey && !e.metaKey && e.key.toLowerCase() === 't') {
      e.preventDefault();
      newTabHandler?.();
      return;
    }
    if (mod && e.key.toLowerCase() === 'l') { e.preventDefault(); urlInput.focus(); urlInput.select(); return; }
    if ((mod && e.key.toLowerCase() === 'r') || e.key === 'F5') {
      e.preventDefault();
      if (running) nav({ action: 'reload' });
      return;
    }
    if (e.altKey && e.key === 'ArrowLeft') { e.preventDefault(); nav({ action: 'back' }); return; }
    if (e.altKey && e.key === 'ArrowRight') { e.preventDefault(); nav({ action: 'forward' }); return; }
    if (e.key === 'Escape' && document.activeElement !== stage && document.activeElement !== urlInput) {
      e.preventDefault();
      Modals.close(MODAL_ID);
    }
  });
}

initLiveBrowser();
