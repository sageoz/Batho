// Batho suite report — client behaviour. All data is embedded; no network.

function navTo(id) {
  document.querySelectorAll('main section').forEach(s => s.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(b => b.classList.remove('active'));
  const sec = document.getElementById(id);
  if (sec) sec.classList.add('active');
  const btn = document.querySelector('.nav-item[data-target="' + id + '"]');
  if (btn) btn.classList.add('active');
  if (location.hash !== '#' + id) history.replaceState(null, '', '#' + id);
}

function applyTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  try { localStorage.setItem('batho-report-theme', theme); } catch (e) { /* private mode */ }
}

function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem('batho-report-theme'); } catch (e) { /* ignore */ }
  applyTheme(saved === 'light' ? 'light' : 'dark');
  document.querySelectorAll('.theme-toggle').forEach(btn => {
    btn.addEventListener('click', () => {
      const cur = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
      applyTheme(cur);
    });
  });
}

function cellValue(row, idx) {
  const cell = row.children[idx];
  if (!cell) return '';
  const v = cell.getAttribute('data-v');
  if (v !== null) return v;
  return cell.textContent.trim();
}

function sortTable(th) {
  const table = th.closest('table');
  const tbody = table.querySelector('tbody');
  const idx = Array.prototype.indexOf.call(th.parentNode.children, th);
  const numeric = th.getAttribute('data-sort') === 'num';
  const rows = Array.prototype.slice.call(tbody.querySelectorAll('tr'));
  const asc = th.getAttribute('data-asc') !== 'true';
  rows.sort((a, b) => {
    const av = cellValue(a, idx), bv = cellValue(b, idx);
    if (numeric) {
      const an = parseFloat(av) || 0, bn = parseFloat(bv) || 0;
      return asc ? an - bn : bn - an;
    }
    return asc ? String(av).localeCompare(String(bv)) : String(bv).localeCompare(String(av));
  });
  rows.forEach(r => tbody.appendChild(r));
  table.querySelectorAll('th').forEach(h => {
    h.removeAttribute('data-asc');
    const ind = h.querySelector('.sort-ind');
    if (ind) ind.remove();
  });
  th.setAttribute('data-asc', asc ? 'true' : 'false');
  const ind = document.createElement('span');
  ind.className = 'sort-ind';
  ind.textContent = asc ? '\u25B2' : '\u25BC';
  th.appendChild(ind);
}

function filterTable(input) {
  const targetId = input.getAttribute('data-filter');
  const table = document.getElementById(targetId);
  if (!table) return;
  const query = (input.value || '').toLowerCase();
  const colAttr = input.getAttribute('data-col');
  const colIdx = colAttr !== null ? parseInt(colAttr, 10) : -1;
  const rows = table.querySelectorAll('tbody tr');
  let visible = 0;
  rows.forEach(row => {
    let text;
    if (colIdx >= 0) {
      const cell = row.children[colIdx];
      text = cell ? (cell.getAttribute('data-v') || cell.textContent).toLowerCase() : '';
      const show = query === '' || text === query;
      row.style.display = show ? '' : 'none';
      if (show) visible++;
    } else {
      text = row.textContent.toLowerCase();
      const show = text.indexOf(query) !== -1;
      row.style.display = show ? '' : 'none';
      if (show) visible++;
    }
  });
  const note = document.querySelector('.count-note[data-for="' + targetId + '"]');
  if (note) note.textContent = visible + ' rows';
}

function initTableControls() {
  document.querySelectorAll('th[data-sort]').forEach(th => {
    th.addEventListener('click', () => sortTable(th));
  });
  document.querySelectorAll('input[data-filter], select[data-filter]').forEach(inp => {
    const evt = inp.tagName === 'SELECT' ? 'change' : 'input';
    inp.addEventListener(evt, () => {
      // apply every control bound to the same table so filters compose
      const target = inp.getAttribute('data-filter');
      document.querySelectorAll('[data-filter="' + target + '"]').forEach(other => {
        if (other !== inp) filterTable(other);
      });
      filterTable(inp);
    });
  });
}

document.addEventListener('DOMContentLoaded', () => {
  initTheme();
  const hash = (location.hash || '#executive').slice(1);
  navTo(document.getElementById(hash) ? hash : 'executive');
  initTableControls();
});
