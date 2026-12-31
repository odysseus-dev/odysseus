/** Build an element. Text always goes in as text: messages come from other people. */
export function el(tag, { className = '', text, on = {}, ...attributes } = {}, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === true) node.setAttribute(name, '');
    else if (value !== false && value !== undefined && value !== null) node.setAttribute(name, String(value));
  }
  for (const [event, listener] of Object.entries(on)) node.addEventListener(event, listener);
  node.append(...children.filter(Boolean));
  return node;
}

export const button = (text, onClick, options = {}) => el('button', {
  type: 'button', className: 'confirm-btn confirm-btn-secondary', text, on: { click: onClick }, ...options,
});
