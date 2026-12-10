/* TarelGo AIA — minimal client helpers. HTMX does the heavy lifting. */

// v0.4.0: live server clock in the sidebar. The server renders its own UTC
// time (the very clock all logs/journals/runs are stamped with) and the page
// ticks it forward every second — no client timezone confusion.
(function () {
  var el = document.getElementById('srv-clock');
  if (!el) return;
  var t0 = parseInt(el.dataset.epoch, 10);
  if (!t0) return;
  function two(n) { return (n < 10 ? '0' : '') + n; }
  function render(sec) {
    var d = new Date(sec * 1000);
    el.textContent = d.getUTCFullYear() + '-' + two(d.getUTCMonth() + 1) + '-' +
      two(d.getUTCDate()) + ' ' + two(d.getUTCHours()) + ':' +
      two(d.getUTCMinutes()) + ':' + two(d.getUTCSeconds()) + ' UTC';
  }
  var base = Math.floor(Date.now() / 1000);
  render(t0);
  setInterval(function () { render(t0 + Math.floor(Date.now() / 1000) - base); }, 1000);
})();

// v0.4.0: bulk selection. The bulk form sits outside the table (HTML
// forbids nested forms); row checkboxes join it via the form="id" attribute.
// app.js drives the select-all + counter + confirm on form.bulk-form.
function bulkBoxes(form) {
  return Array.prototype.slice.call(
    document.querySelectorAll('input[type=checkbox][name=sel]'))
    .filter(function (b) { return b.form === form; });
}

document.addEventListener('change', function (ev) {
  var t = ev.target;
  if (!t.matches('input[type=checkbox]')) return;
  var form = (t.form && t.form.classList.contains('bulk-form')) ? t.form
    : (t.closest ? t.closest('form.bulk-form') : null);
  if (!form) return;
  var boxes = bulkBoxes(form);
  if (t.classList.contains('check-all')) {
    boxes.forEach(function (b) { b.checked = t.checked; });
  }
  var n = boxes.filter(function (b) { return b.checked; }).length;
  var all = form.querySelector('.check-all');
  if (all) all.checked = n > 0 && n === boxes.length;
  var count = form.querySelector('.bulk-count');
  if (count) count.textContent = n ? n + ' selected' : 'nothing selected';
  var btn = form.querySelector('.bulk-submit');
  if (btn) {
    btn.disabled = n === 0;
    var label = btn.dataset.label || btn.textContent;
    btn.dataset.label = label;
    btn.textContent = n ? label + ' (' + n + ')' : label;
  }
});

// Guard: the bulk form is only submitted with something selected.
document.addEventListener('submit', function (ev) {
  var form = ev.target;
  if (!form.matches || !form.matches('form.bulk-form')) return;
  var n = bulkBoxes(form).filter(function (b) { return b.checked; }).length;
  if (!n) { ev.preventDefault(); return; }
  if (form.dataset.confirm && !window.confirm(form.dataset.confirm.replace('{n}', n))) {
    ev.preventDefault();
  }
});

// v0.3.4: the admin can switch tooltips off in Settings (kv ui_tooltips).
// Native title attributes cannot be hidden via CSS, so we strip them early.
if (document.body && document.body.dataset.tips === 'off') {
  document.querySelectorAll('[title]').forEach(function (el) {
    el.removeAttribute('title');
  });
  document.querySelectorAll('details.help-card').forEach(function (el) {
    el.style.display = 'none';
  });
}

function toast(message, ok) {
  var el = document.createElement('div');
  el.className = 'flash ' + (ok === false ? 'err' : 'ok');
  el.textContent = message;
  el.style.position = 'fixed';
  el.style.right = '18px';
  el.style.top = '18px';
  el.style.zIndex = '999';
  el.style.maxWidth = '380px';
  document.body.appendChild(el);
  setTimeout(function () { el.remove(); }, 4000);
}

function copyText(text) {
  navigator.clipboard.writeText(text).then(function () {
    toast('Copied to clipboard');
  }).catch(function () {
    toast('Copy failed — select manually', false);
  });
}

function submitSetup(panel) {
  var p1 = document.getElementById('p1').value;
  var p2 = document.getElementById('p2').value;
  var code = document.getElementById('code').value;
  if (!p1 || p1.length < 16) { toast('Passphrase must be at least 16 characters', false); return; }
  if (p1 !== p2) { toast('Passphrases do not match', false); return; }
  if (!/^\d{6}$/.test(code)) { toast('Enter the 6-digit TOTP code', false); return; }
  var f = document.getElementById('setupForm');
  f.passphrase.value = p1;
  f.passphrase2.value = p2;
  f.code.value = code;
  f.submit();
}

document.addEventListener('click', function (ev) {
  var el = ev.target.closest('.copyable');
  if (el) copyText(el.getAttribute('data-copy') || el.textContent);
});
