// static/js/calendar/reminders.js
//
// Browser-notification poller for calendar reminder notes. Self-contained:
// module-private `_notifFired` Set tracks which note IDs we've already
// notified, persisted to localStorage. Polls `/api/notes?label=calendar`
// every 60 seconds and fires a Notification + toast for any note whose
// `due_date` is in the past but within the staleness window.
//
// `start()` kicks off the poll loop + permission request. Call once from
// the calendar's entry module.

import uiModule from '../ui.js?v=20260916largetoolscroll1';

const API_BASE = window.location.origin;

let _notifFired = new Set(JSON.parse(localStorage.getItem('cal-notif-fired') || '[]'));


let _started = false;

