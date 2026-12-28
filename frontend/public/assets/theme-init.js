// New cabinet: apply the theme before first paint (contracts/ui-tokens.md); keep in sync with app/src/theme.ts.
(function () {
  var pref = 'system';
  try { pref = localStorage.getItem('cabinet.theme') || 'system'; } catch (e) {}
  var dark = pref === 'dark' || (pref !== 'light' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
})();
