// frontend/src/features/documents/ui/library/sortPicker.js
/**
 * Custom iconified sort picker enhancing native <select> elements in the
 * Document Library modal tabs.
 */

export const LIBRARY_SORT_ICONS = Object.freeze({
  recent: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></svg>',
  oldest: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"/><path d="M3.5 15a9 9 0 1 0 .7-9.4L1 10"/><polyline points="12 7 12 12 15 14"/></svg>',
  'most-messages': '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><path d="M8 9h8M8 13h5"/></svg>',
  'most-sources': '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.1.1l2-2a5 5 0 0 0-7.1-7.1l-1.1 1.1"/><path d="M14 11a5 5 0 0 0-7.1-.1l-2 2A5 5 0 0 0 12 20l1.1-1.1"/></svg>',
  edits: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>',
  alpha: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m3 16 4 4 4-4"/><path d="M7 20V4"/><path d="m15 4 3 4 3-4"/><path d="M18 8v12"/></svg>',
});

export function librarySortIcon(value) {
  return LIBRARY_SORT_ICONS[value] || LIBRARY_SORT_ICONS.recent;
}

export function closeLibrarySortMenus(root) {
  if (!root) return;
  root.querySelectorAll('.library-sort-menu:not([hidden])').forEach(menu => {
    menu.hidden = true;
  });
  root.querySelectorAll('.library-sort-btn[aria-expanded="true"]').forEach(button => {
    button.setAttribute('aria-expanded', 'false');
  });
}

export function enhanceLibrarySortSelect(select) {
  if (!select || select.dataset.enhanced === 'true') return;
  select.dataset.enhanced = 'true';

  const picker = document.createElement('div');
  picker.className = 'email-filter-picker library-sort-picker';

  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'email-filter-btn library-sort-btn';
  button.setAttribute('aria-haspopup', 'listbox');
  button.setAttribute('aria-expanded', 'false');

  const menu = document.createElement('div');
  menu.className = 'email-filter-menu library-sort-menu';
  menu.setAttribute('role', 'listbox');
  menu.hidden = true;

  const render = () => {
    const selected = select.options[select.selectedIndex] || select.options[0];
    button.innerHTML = `<span class="email-filter-current"><span class="email-filter-icon">${librarySortIcon(selected?.value)}</span><span class="email-filter-label"></span></span><svg class="email-filter-caret" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`;
    button.querySelector('.email-filter-label').textContent = selected?.textContent || 'Recent';
    menu.replaceChildren(...Array.from(select.options, option => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'email-filter-item library-sort-item';
      item.dataset.value = option.value;
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', String(option.value === select.value));
      item.innerHTML = `<span class="email-filter-item-icon">${librarySortIcon(option.value)}</span><span class="email-filter-item-label"></span>`;
      item.querySelector('.email-filter-item-label').textContent = option.textContent;
      item.addEventListener('click', () => {
        select.value = option.value;
        select.dispatchEvent(new Event('change', { bubbles: true }));
        menu.hidden = true;
        button.setAttribute('aria-expanded', 'false');
        render();
      });
      return item;
    }));
  };

  button.addEventListener('click', () => {
    const willOpen = menu.hidden;
    closeLibrarySortMenus(picker.closest('#doclib-modal'));
    menu.hidden = !willOpen;
    button.setAttribute('aria-expanded', String(willOpen));
  });

  select.addEventListener('change', render);
  select.parentNode.insertBefore(picker, select);
  picker.append(select, button, menu);
  select.style.display = 'none';
  render();
}
