// Light, dark or the system setting; the choice stays in this browser only.
const KEY = 'pa-theme';
export const theme = $state({ value: 'system' });

function read() {
  try {
    const v = localStorage.getItem(KEY);
    return v === 'light' || v === 'dark' ? v : 'system';
  } catch {
    return 'system';
  }
}

export function setTheme(value) {
  const v = value === 'light' || value === 'dark' ? value : 'system';
  theme.value = v;
  if (v === 'system') delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = v;
  try {
    localStorage.setItem(KEY, v);
  } catch {
    // private window or blocked storage: the choice just does not persist
  }
}

export function initTheme() {
  setTheme(read());
}
