// Static guided-tour step definitions and copy for single-phase modal tours.
// Pure domain module: no DOM access, browser globals, timers, or side effects.
// Each getter returns fresh arrays and plain step objects per invocation.

function cloneSteps(steps) {
  return steps.map(step => ({ ...step }));
}

const COOKBOOK_BASE_STEPS = [
  {
    sel: '#cookbook-modal .modal-content',
    text: '<b>Welcome to Cookbook!</b> Download / Cook / Serve models here!',
    placement: 'center-above',
  },
  {
    sel: '#cookbook-modal .cookbook-tab[data-backend="Settings"]',
    text: 'Hosting on another machine? Configure it under <b>Settings</b>.',
  },
  {
    sel: '#cookbook-dl-repo',
    text: 'Paste a HuggingFace URL or <code>org/model-name</code> to download. Quantizations like <code>org/model:Q4_K_M</code> work too.',
    tab: 'Search',
  },
  {
    sel: '#cookbook-modal .admin-card:has(> #hwfit-list)',
    text: '<b>Scan / Download</b> — reads your hardware and lists every model that\'ll run on it.',
    tab: 'Search',
  },
  {
    sel: '#hwfit-hw-manual-btn',
    text: 'Your detected hardware appears here. You can also manually edit it to see what would fit on other setups.',
    tab: 'Search',
  },
  {
    sel: '#cookbook-hf-latest-toggle',
    text: 'Check <b>latest trending models</b> here.',
    tab: 'Search',
  },
  {
    sel: '#cookbook-modal .cookbook-tab[data-backend="Serve"]',
    text: '<b>Serve</b> — fire up downloaded models with vLLM, Ollama, llama.cpp, and diffusion models too.',
    tab: 'Serve',
  },
  {
    sel: '#cookbook-modal .cookbook-tab[data-backend="Dependencies"]',
    text: '<b>Dependencies</b> — install missing Python packages or check GPU drivers.',
    tab: 'Dependencies',
  },
];

const COOKBOOK_RUNNING_STEP = {
  sel: '#cookbook-modal .cookbook-tab[data-backend="Running"]',
  text: '<b>Running</b> — live status, tail logs, downloads, kill.',
  tab: 'Running',
};

export const COOKBOOK_TOUR = {
  openError: 'Could not open Cookbook. Try clicking the Cookbook tool first.',
  doneText: 'That’s Cookbook. Pick a model that catches your eye and let it cook.',
  finalTab: 'Search',
  getSteps() {
    return cloneSteps(COOKBOOK_BASE_STEPS);
  },
  getRunningStep() {
    return { ...COOKBOOK_RUNNING_STEP };
  },
};

const THEME_STEPS = [
  {
    sel: '#theme-popup',
    text: '<b>Welcome to Theme.</b> Odysseus is yours to customize!',
    placement: 'center-above',
    tab: 'theme-tab-browse',
  },
  {
    sel: '#themeGrid',
    text: 'Try a <b>default theme</b> — or build your own with <b>Customize</b>.',
    extraSel: '#theme-tabs .admin-tab[data-tab="theme-tab-customize"]',
    interactive: true,
  },
  {
    sel: '#theme-harmony-card',
    text: 'Build a quick theme with <b>color harmony</b> — pick one accent color, hit Generate, and a matching palette falls out.',
    tab: 'theme-tab-customize',
    interactive: true,
  },
  {
    sel: '#themeCustom',
    text: 'Want finer control? <b>Edit each color individually</b> here — the page updates live.',
    tab: 'theme-tab-customize',
    interactive: true,
  },
  {
    sel: '#theme-bg-pattern-select',
    text: 'Add a <b>background animation</b> — rain, petals, constellations, sparkles, embers…',
    tab: 'theme-tab-customize',
    interactive: true,
  },
  {
    sel: '#theme-opacity-wrap',
    text: '<b>Peek</b> fades this window so you can see the page behind it while you tweak.',
    tab: 'theme-tab-customize',
    interactive: true,
  },
];

export const THEME_TOUR = {
  openError: 'Could not open Theme. Try clicking the Theme tool first.',
  doneText: 'That’s Theme. Make it yours.',
  getSteps() {
    return cloneSteps(THEME_STEPS);
  },
};

const SETTINGS_STEPS = [
  {
    sel: '#settings-modal .modal-content',
    text: '<b>Welcome to Settings.</b> HOW EXCITING.',
    placement: 'center-above',
  },
  {
    sel: '#settings-modal .settings-nav-item[data-settings-tab="services"]',
    text: '<b>Add Models</b> — add a local endpoint first, like Ollama, vLLM, or llama.cpp. Cloud providers are optional.',
    tab: 'services',
  },
  {
    sel: '#settings-modal .settings-nav-item[data-settings-tab="ai"]',
    text: '<b>AI Defaults</b> — three roles share the work. Let\'s walk through them.',
    tab: 'ai',
  },
  {
    sel: '#settings-modal .admin-card:has(#set-defaultModelSelect)',
    text: '<b>Default Chat Model</b> — your main model. The one Odysseus reaches for whenever you start a new chat.',
    tab: 'ai',
  },
  {
    sel: '#settings-modal .admin-card:has(#set-utilityModelSelect)',
    text: '<b>Utility Model</b> — your hard-working sidekick. Runs background tasks (compaction, cleanup, auto-naming, summarization) so your chat model doesn\'t burn cycles on chores. <b>Recommend a small local model</b> here — it\'s free and always on.',
    tab: 'ai',
  },
  {
    sel: '#settings-modal .admin-card:has(#set-vlModelSelect)',
    text: '<b>Vision</b> — powers any image-recognition feature: drop a photo in chat, ask what\'s in it, OCR, etc.',
    tab: 'ai',
  },
  {
    sel: '#settings-modal .settings-nav-item[data-settings-tab="integrations"]',
    text: '<b>Integrations</b> — wire up email, calendar, contacts here (per-account).',
    tab: 'integrations',
  },
  {
    sel: '#settings-modal .settings-nav-item[data-settings-tab="search"]',
    text: '<b>Search</b> — plug in your own search provider, or use the bundled <b>SearXNG</b> out of the box.',
    tab: 'search',
  },
  {
    sel: '#settings-modal .settings-nav-item[data-settings-tab="appearance"]',
    text: '<b>Appearance</b> — too many tools you don\'t need? Adjust them here! Toggle sidebar buttons, tool icons, and section visibility.',
    tab: 'appearance',
  },
  {
    sel: '#settings-modal .settings-nav-item[data-settings-tab="email"]',
    text: '<b>Email</b> — sync schedule, drafts, snooze defaults — everything email-flow related.',
    tab: 'email',
  },
  {
    sel: '#settings-modal .settings-nav-item[data-settings-tab="reminders"]',
    text: '<b>Reminders</b> — quiet hours and how Odysseus nudges you about calendar + urgent email.',
    tab: 'reminders',
  },
];

export const SETTINGS_TOUR = {
  openError: 'Could not open Settings. Try clicking the gear icon first.',
  doneText: 'See? Not so bad. Tweak away.',
  finalTab: 'services',
  getSteps() {
    return cloneSteps(SETTINGS_STEPS);
  },
};

const GALLERY_STEPS = [
  {
    sel: '#gallery-modal .modal-content',
    text: '<b>Welcome to Gallery.</b> Photos and albums live here.',
    placement: 'center-above',
    tab: 'images',
  },
  {
    sel: '#gallery-modal .gallery-tab[data-tab="images"]',
    text: '<b>Photos</b> — every image you\'ve uploaded, in one grid.',
    tab: 'images',
  },
  {
    sel: '#gallery-upload-tile',
    text: 'Drop or click this tile to <b>upload</b> photos and videos.',
    tab: 'images',
  },
  {
    sel: '#gallery-modal .gallery-tab[data-tab="albums"]',
    text: '<b>Albums</b> — group images into collections.',
    tab: 'albums',
  },
  {
    sel: '#gallery-modal .gallery-tab[data-tab="editor"]',
    text: '<b>Editor</b> — honestly still WIP, so explore as you want.',
    tab: 'editor',
  },
];

export const GALLERY_TOUR = {
  openError: 'Could not open Gallery. Try clicking the Gallery tool first.',
  doneText: 'That\'s Gallery. Editor is rough — feedback welcome.',
  finalTab: 'images',
  getSteps() {
    return cloneSteps(GALLERY_STEPS);
  },
};

const BRAIN_STEPS = [
  {
    sel: '#memory-modal .memory-modal-content',
    text: '<b>Memory</b> is where your memories are. You can edit them, or add new ones under <b>Add</b>. Wow.',
    tab: 'browse',
    placement: 'center-above',
  },
  {
    sel: '#memory-tidy-btn',
    text: '<b>Tidy</b> runs your model to clear out irrelevant memories and duplicates. It also triggers automatically from Tasks.',
    tab: 'browse',
  },
  {
    sel: '.memory-tab-panel[data-memory-panel="skills"]',
    text: '<b>Skills</b> are basically your AI’s memory for improving its abilities.',
    tab: 'skills',
  },
  {
    sel: '.memory-tab-panel[data-memory-panel="settings"]',
    text: '<b>Settings</b> lets you turn off auto extraction and set how strong skills need to be before they are tagged.',
    tab: 'settings',
  },
];

export const BRAIN_TOUR = {
  openError: 'Could not open Memory. Try clicking the Memory tool first.',
  doneText: 'That’s Memory — memories, skills, tidy, and settings in one place.',
  getSteps() {
    return cloneSteps(BRAIN_STEPS);
  },
};

const TASK1_STEPS = [
  {
    sel: '#tasks-modal .modal-content',
    text: '<b>Welcome to Tasks.</b> Manage all your AI background work here.',
  },
  {
    sel: '#tasks-pause-all-btn',
    text: 'Tasks are <b>paused by default</b> — resume whichever ones make sense for you. (Or pause anything that\'s running.)',
  },
  {
    sel: '#tasks-modal .modal-body',
    text: 'When enabled, Tasks use the <b>utility model configured in Settings</b> for cleanup and organization jobs.',
  },
];

export const TASK1_TOUR = {
  doneText: 'Use Tasks when you want Odysseus to handle background housekeeping.',
  continueLabel: 'continue →',
  continueText: '<b>Part 1 done.</b> Want to keep going into <b>adding & managing tasks</b>?',
  getSteps() {
    return cloneSteps(TASK1_STEPS);
  },
};
