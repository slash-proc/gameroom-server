(() => {
  const root = document.documentElement;
  const themes = new Set(['theater', 'classic', 'dark', 'light']);
  const layouts = new Set(['standard', 'wide']);
  const themeKey = 'gameroom.theme';
  const layoutKey = 'gameroom.layout';

  function readPreference(key, allowed, fallback) {
    try {
      const value = localStorage.getItem(key);
      return allowed.has(value) ? value : fallback;
    } catch {
      return fallback;
    }
  }

  function savePreference(key, value) {
    try { localStorage.setItem(key, value); } catch { /* Preferences still work for this visit. */ }
  }

  let theme = readPreference(themeKey, themes, 'theater');
  let layout = readPreference(layoutKey, layouts, 'standard');

  function applyAppearance() {
    root.dataset.theme = theme;
    root.dataset.layout = layout;
    const colorScheme = theme === 'light' ? 'light' : 'dark';
    root.style.colorScheme = colorScheme;
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = colorScheme;

    const selector = document.getElementById('theme-select');
    if (selector) selector.value = theme;
    const button = document.getElementById('theater-mode');
    if (button) {
      const wide = layout === 'wide';
      button.setAttribute('aria-pressed', String(wide));
      button.setAttribute('aria-label', wide ? 'Standard view' : 'Theater view');
      button.title = wide ? 'Standard view' : 'Theater view';
    }
    const label = document.getElementById('layout-label');
    if (label) label.textContent = layout === 'wide' ? 'Standard view' : 'Theater view';
  }

  // This script runs in the head so a saved palette is applied before paint.
  applyAppearance();

  function bindControls() {
    const selector = document.getElementById('theme-select');
    if (selector) selector.addEventListener('change', () => {
      if (themes.has(selector.value)) {
        theme = selector.value;
        savePreference(themeKey, theme);
      }
      applyAppearance();
    });
    const button = document.getElementById('theater-mode');
    if (button) button.addEventListener('click', () => {
      layout = layout === 'wide' ? 'standard' : 'wide';
      savePreference(layoutKey, layout);
      applyAppearance();
    });
    applyAppearance();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindControls, { once: true });
  } else {
    bindControls();
  }

  window.addEventListener('storage', event => {
    if (event.key === themeKey || event.key === null) {
      theme = themes.has(event.newValue) ? event.newValue : 'theater';
    }
    if (event.key === layoutKey || event.key === null) {
      layout = layouts.has(event.newValue) ? event.newValue : 'standard';
    }
    applyAppearance();
  });
})();
