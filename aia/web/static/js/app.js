/* TarelGo AIA — minimal client helpers. HTMX does the heavy lifting. */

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
