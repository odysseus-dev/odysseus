import './tts-ai.js?v=20261105ttsscroll1';

const manager = window.aiTTSManager;
const toolbarButton = document.getElementById('btn-listen');
const storyButton = document.getElementById('story-listen');

let activeButton = null;
let activeReset = null;

function reportTarget() {
  return document.querySelector('.content.body') || document.querySelector('.content');
}

function storyTarget() {
  const slide = document.querySelector('#story-mode .story-slide.is-active');
  if (!slide) return null;
  const target = slide.querySelector('.story-slide-body') || slide.querySelector('.body');
  if (!target) return null;
  if (!target.classList.contains('body')) target.classList.add('body');
  return target;
}

function readableText(target) {
  if (!target || !manager) return '';
  const clone = target.cloneNode(true);
  clone.querySelectorAll('.sources-panel, .chat-cta, .report-footer, .research-trace').forEach(el => el.remove());
  return manager.extractPlainText(clone.innerHTML);
}

function setButtonIdle(button, markup, title) {
  if (!button) return;
  button.disabled = false;
  button.classList.remove('is-playing', 'loading', 'playing');
  button.innerHTML = markup;
  button.title = title;
}

function clearActive() {
  activeButton = null;
  activeReset = null;
}

function stopActive() {
  if (!activeButton) return;
  const reset = activeReset;
  try { manager?.stop?.(); } catch {}
  clearActive();
  if (reset) reset();
}

function listen(button, target, idleTitle) {
  if (!button || !manager || !target) return;
  if (activeButton === button) {
    if (button.classList.contains('is-playing')) {
      stopActive();
      return;
    }
    activeButton = null;
    activeReset = null;
  }

  stopActive();

  const text = readableText(target).trim();
  if (!text) return;

  const markup = button.innerHTML;
  const originalTitle = button.title;
  activeButton = button;
  button.classList.add('is-playing');
  button.title = 'Stop listening';

  activeReset = () => {
    setButtonIdle(button, markup, idleTitle || originalTitle);
    clearActive();
  };

  manager.enqueue(text, button, activeReset, target);
}

function updateAvailability() {
  if (!manager) return;
  const unavailable = manager.available === false;
  for (const button of [toolbarButton, storyButton]) {
    if (!button) continue;
    button.disabled = unavailable;
    button.title = unavailable ? 'Read-along is not available' : button === storyButton ? 'Listen to this slide' : 'Listen to this report';
  }
}

function init() {
  if (!manager) return;

  if (toolbarButton) {
    toolbarButton.addEventListener('click', () => listen(toolbarButton, reportTarget(), 'Listen to this report'));
  }
  if (storyButton) {
    storyButton.addEventListener('click', () => listen(storyButton, storyTarget(), 'Listen to this slide'));
  }

  document.addEventListener('odysseus-story-slide', stopActive);
  document.addEventListener('odysseus-story-close', stopActive);
  document.addEventListener('odysseus-story-open', updateAvailability);
  document.addEventListener('odysseus-tts-state-change', updateAvailability);

  manager.checkAvailability().then(updateAvailability).catch(() => {});
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init, { once: true });
} else {
  init();
}
