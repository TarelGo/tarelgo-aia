"""nest/ui.py — the dashboard (spec 3.8): dark theme, RU/EN, vanilla JS,
no frameworks, no build step. One fetch layer over the Nest API, CSRF
header on every mutation, polling every 10 s for statuses.
"""
import html
import json

_CSS = """
:root{--bg:#0b0f14;--card:#111823;--line:#1d2635;--tx:#dbe4f0;--dim:#8194ab;
--acc:#4da3ff;--ok:#3ecf8e;--warn:#f5b950;--bad:#f0605d;--font:system-ui,
'Segoe UI',Roboto,sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);
font:14px/1.5 var(--font)}a{color:var(--acc);text-decoration:none}
.wrap{max-width:1060px;margin:0 auto;padding:20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:16px;margin-bottom:16px}
h1{font-size:19px;margin:0 0 4px}h2{font-size:15px;margin:0 0 12px;
color:var(--dim);text-transform:uppercase;letter-spacing:.06em}
input,select{background:#0d1420;border:1px solid var(--line);color:var(--tx);
border-radius:7px;padding:8px 10px;font:inherit}
input:focus{outline:1px solid var(--acc)}
button{background:var(--acc);border:0;color:#04121f;font:inherit;font-weight:600;
border-radius:7px;padding:8px 13px;cursor:pointer}
button.ghost{background:transparent;color:var(--tx);border:1px solid var(--line)}
button.red{background:var(--bad);color:#1b0505}
button:disabled{opacity:.45;cursor:default}
table{width:100%;border-collapse:collapse}th{color:var(--dim);text-align:left;
font-weight:500;font-size:12px;padding:6px 8px;border-bottom:1px solid var(--line)}
td{padding:7px 8px;border-bottom:1px solid var(--line)}
.badge{display:inline-block;padding:2px 9px;border-radius:20px;font-size:12px}
.b-run{background:#12351f;color:var(--ok)}.b-stop{background:#2a2416;
color:var(--warn)}.b-unknown{background:#1c2431;color:var(--dim)}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
.dim{color:var(--dim)}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.limit{font-size:13px;color:var(--dim)}.limit b{color:var(--tx);font-size:16px}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px}
.lang{cursor:pointer;color:var(--dim);user-select:none}
.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}
.err{color:var(--bad);font-size:13px;min-height:18px;margin:6px 0}
.center{max-width:430px;margin:9vh auto}
.big{font-size:26px;margin:6px 0}.qr{background:#fff;padding:10px;border-radius:8px}
.audit td{font-size:12px;color:var(--dim)}.audit td b{color:var(--tx)}
@media(max-width:760px){td,th{padding:5px 4px}.hide-sm{display:none}}
"""

_JS = r"""
const RU = {instances:'Экземпляры', open:'Открыть', start:'Запустить',
stop:'Стоп', restart:'Перезапуск', del:'Удалить', slug:'Slug', status:'Статус',
null1:'NULL1', version:'Версия', tga:'TGA', ram:'RAM', cpu:'CPU',
actions:'Действия', limit:'Лимит', invites:'Инвайты', createInvite:
'Создать инвайт', class:'Класс', ttl:'TTL (часов)', link:'Ссылка', qr:'QR',
limits:'Лимиты (RAM/CPU)', memory:'Память, МБ', cpuq:'CPU, %', disk:'Диск, ГБ',
save:'Сохранить', reset:'Сброс пароля', login:'Логин', mode:'Способ',
temp:'Временный пароль', magic:'Magic-ссылка', audit:'Аудит', logout:'Выход',
refresh:'Обновить', backup:'Бэкап сейчас', ssoUrl:'SSO ingest URL (с ключом) — с
 страницы Плагины экземпляра', changePass:'Сменить пароль', oldPass:'Старый пароль',
newPass:'Новый пароль', panelHint:'Скрытая панель экземпляра: путь вы выбрали
при инвайте', running:'работает', stopped:'остановлен', none:'нет инвайтов',
pass:'Пароль (>= 10)', panelPath:'Путь скрытой панели экземпляра', accept:'Создать логин и экземпляр',
ready:'Экземпляр готов', savePath:'СОХРАЙТЕ путь панели — он больше нигде не показывается',
url:'Адрес', tunnelTitle:'Доступ без доменов (port-режим)',
tunnelHint:'Каждая админка — свой порт на том же IP. Проброс портов по SSH:
ssh -L <порт>:127.0.0.1:<порт> user@vps — затем открывайте http://127.0.0.1:<порт>/',
tunnelBoth:'Панели доступны и по поддоменам, и по портам одного IP.',
toPanel:'Перейти в панель экземпляра',
err:'Ошибка', copied:'Скопировано'};
const EN = {instances:'Instances', open:'Open', start:'Start', stop:'Stop',
restart:'Restart', del:'Delete', slug:'Slug', status:'Status', null1:'NULL1',
version:'Version', tga:'TGA', ram:'RAM', cpu:'CPU', actions:'Actions',
limit:'Limit', invites:'Invites', createInvite:'Create invite', class:'Class',
ttl:'TTL (hours)', link:'Link', qr:'QR', limits:'Limits (RAM/CPU)',
memory:'Memory, MB', cpuq:'CPU, %', disk:'Disk, GB', save:'Save',
reset:'Reset password', login:'Login', mode:'Method', temp:'Temp password',
magic:'Magic link', audit:'Audit', logout:'Logout', refresh:'Refresh',
backup:'Backup now', ssoUrl:'SSO ingest URL (with key) — from the instance
 Plugins page', changePass:'Change password', oldPass:'Old password',
newPass:'New password', panelHint:'Instance hidden panel: the path you chose
 on the invite', running:'running', stopped:'stopped', none:'no invites',
pass:'Password (>= 10)', panelPath:'Instance hidden panel path',
accept:'Create login and instance', ready:'Instance is ready',
savePath:'SAVE the panel path — it is never shown again',
url:'Address', tunnelTitle:'Domain-free access (port mode)',
tunnelHint:'Every admin panel is its own port on the same IP. Forward the
 ports over SSH: ssh -L <port>:127.0.0.1:<port> user@vps — then open
 http://127.0.0.1:<port>/',
tunnelBoth:'Panels are reachable both by subdomain and by ports on one IP.',
toPanel:'Continue to the instance panel',
err:'Error', copied:'Copied'};
let T = RU, csrf = '', isAdmin = false, accessMode = 'subdomain', lang =
 localStorage.getItem('nest_lang') || 'ru';
function t(k){return (T[k] !== undefined) ? T[k] : k}
async function api(path, opts){
  opts = opts || {};
  opts.headers = Object.assign({'Content-Type':'application/json',
    'X-Nest-CSRF': csrf}, opts.headers || {});
  const r = await fetch(path, opts);
  let j = {}; try{ j = await r.json() }catch(e){}
  if(!r.ok) throw new Error(j.error || ('HTTP '+r.status));
  return j;
}
function badge(s){const cls = s==='running'?'b-run':'b-stop';
 return '<span class="badge '+cls+'">'+(s==='running'?t('running'):t('stopped'))
  +'</span>'}
async function loadMe(){
  const me = await api('/me');
  isAdmin = me.is_admin; csrf = me.csrf;
  document.getElementById('who').textContent = me.login + ' · ' + me.null1;
  if(me.must_change){ showChange(true); }
}
async function loadInstances(){
  const d = await api('/instances');
  accessMode = d.access_mode || 'subdomain';
  document.getElementById('limit').innerHTML = '<b>'+d.limit.used+' / '
   +d.limit.max+'</b> '+t('instances');
  renderTunnel(d);
  const tb = document.getElementById('rows'); tb.innerHTML = '';
  for(const i of d.instances){
    const tr = document.createElement('tr');
    tr.innerHTML = '<td class="mono"><a href="#" onclick="return openInst(\''
     +i.slug+'\')">'+i.slug+'</a></td>'
     +'<td>'+badge(i.status)+'</td>'
     +'<td class="mono">'+urlCell(i)+'</td>'
     +'<td class="mono hide-sm">'+i.null1+'</td>'
     +'<td class="mono hide-sm">'+(i.tga||'—')+'</td>'
     +'<td class="hide-sm">'+(i.version||'—')+'</td><td>'+actions(i)+'</td>';
    tb.appendChild(tr);
  }
}
function urlCell(i){
  const a = (href,label)=>'<a href="'+href+'" target="_blank" rel="noopener"'
   +' class="mono" title="'+label+'">'+href+'</a>';
  if(accessMode==='port') return a(i.port_url, t('tunnelHint'));
  if(accessMode==='both') return a(i.subdomain_url,'')+'<br>'
    +'<span class="dim mono">'+i.port_url+'</span>';
  return a(i.subdomain_url,'');
}
function renderTunnel(d){
  const el = document.getElementById('tunnel');
  if(!el) return;
  if(accessMode==='subdomain'){ el.style.display='none'; return; }
  el.style.display='';
  const lines = d.instances.map(i=>
    '<span class="mono dim">ssh -L '+i.port+':127.0.0.1:'+i.port
    +' user@vps</span>');
  el.innerHTML = '<h2>'+t('tunnelTitle')+'</h2><p class="dim">'
   +(accessMode==='both'?t('tunnelBoth'):t('tunnelHint'))+'</p>'
   +'<div>'+lines.join('<br>')+'</div>';
}
function actions(i){
  let h = '<div class="row">';
  h += '<button onclick="openInst(\''+i.slug+'\')">'+t('open')+'</button>';
  h += '<button class="ghost" onclick="op(\''+i.slug+'\',\'start\')">'
   +t('start')+'</button>';
  h += '<button class="ghost" onclick="op(\''+i.slug+'\',\'stop\')">'
   +t('stop')+'</button>';
  h += '<button class="ghost" onclick="op(\''+i.slug+'\',\'restart\')">'
   +t('restart')+'</button>';
  if(isAdmin) h += '<button class="red" onclick="del(\''+i.slug+'\')">'
   +t('del')+'</button>';
  return h + '</div>';
}
async function op(slug, verb){
  await api('/instances/'+slug+'/'+verb, {method:'POST'});
  loadInstances();
}
async function del(slug){
  if(!confirm(slug+': delete? archive first — ok?')) return;
  await api('/instances/'+slug, {method:'DELETE'});
  loadInstances();
}
async function openInst(slug){
  const d = await api('/instances/'+slug+'/open', {method:'POST'});
  location.href = d.redirect; return false;
}
async function loadAdmin(){
  if(!isAdmin){ document.getElementById('admin').style.display='none';
    return; }
  document.getElementById('admin').style.display='';
}
async function createInvite(){
  const slug = document.getElementById('inv_slug').value.trim();
  const cls = document.getElementById('inv_class').value;
  const ttl = document.getElementById('inv_ttl').value || 24;
  const d = await api('/invites', {method:'POST', body:JSON.stringify(
    {slug, class:cls, ttl_hours:parseInt(ttl)})});
  const url = location.origin + d.url;
  document.getElementById('inv_out').innerHTML = '<div class="card">'
   +'<div>'+t('link')+': <a href="'+url+'" class="mono">'+url+'</a></div>'
   +'<div class="row" style="margin-top:10px"><img class="qr" alt="QR" src="'
   +d.url+'/qr.svg" width="140" height="140"></div></div>';
  loadAudit();
}
async function saveLimits(){
  const body = {memory_max_mb:parseInt(document.getElementById('lim_m').value),
    cpu_quota_percent:parseInt(document.getElementById('lim_c').value),
    disk_soft_gb:parseInt(document.getElementById('lim_d').value)};
  await api('/settings/limits', {method:'PUT', body:JSON.stringify(body)});
}
async function saveSso(){
  const slug = document.getElementById('sso_slug').value.trim();
  const url = document.getElementById('sso_url').value.trim();
  await api('/settings/instance', {method:'PUT',
    body:JSON.stringify({slug, sso_ingest_url:url})});
}
async function resetPass(){
  const login = document.getElementById('rp_login').value.trim();
  const mode = document.getElementById('rp_mode').value;
  const d = await api('/admin/reset-password', {method:'POST',
    body:JSON.stringify({login, mode})});
  document.getElementById('rp_out').textContent = d.mode==='temp'
   ? ('PASSWORD (once): '+d.password) : ('LINK: '+location.origin+d.link);
  loadAudit();
}
async function loadAudit(){
  const d = await api('/audit?limit=25');
  const tb = document.getElementById('audit_rows'); tb.innerHTML = '';
  for(const a of d.items){
    const tr = document.createElement('tr');
    tr.innerHTML = '<td class="mono">'+a.ts+'</td><td><b>'+a.action
     +'</b></td><td>'+a.actor+'</td><td class="mono">'+a.ip+'</td><td>'
     +(a.target||'')+'</td>';
    tb.appendChild(tr);
  }
}
async function loadLimits(){
  if(!isAdmin) return;
  const d = await api('/settings/limits');
  document.getElementById('lim_m').value = d.memory_max_mb;
  document.getElementById('lim_c').value = d.cpu_quota_percent;
  document.getElementById('lim_d').value = d.disk_soft_gb;
}
function showChange(force){
  document.getElementById('chpass').style.display = '';
}
async function changePass(){
  const old = document.getElementById('cp_old').value;
  const nw = document.getElementById('cp_new').value;
  await api('/auth/change-password', {method:'POST',
    body:JSON.stringify({old, new:nw})});
  document.getElementById('chpass').style.display='none';
}
async function backupNow(){
  await api('/admin/backup', {method:'POST'}); }
function setLang(l){ lang = l; localStorage.setItem('nest_lang', l); T =
 (l==='ru')?RU:EN; applyLang(); }
function applyLang(){
  document.querySelectorAll('[data-t]').forEach(el=>{
    el.textContent = t(el.getAttribute('data-t')); });
  document.getElementById('lang_sw').textContent =
   lang==='ru' ? 'RU · EN' : 'RU · EN';
  loadInstances(); loadAudit(); loadAdmin(); loadLimits();
}
function boot(){
  document.getElementById('lang_sw').onclick = ()=>
   setLang(lang==='ru'?'en':'ru');
  loadMe().then(()=>{ applyLang(); setInterval(loadInstances, 10000); })
   .catch(()=>{ location.href='/'; });
}
"""

_LOGIN_CSS_EXTRA = ""


def _shell(title, body, js=""):
    return """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s — TarelGo Nest</title><style>%s</style></head><body>%s
<script>%s</script></body></html>""" % (title, _CSS, body, js)


def setup_page():
    body = """<div class="wrap center"><div class="card">
<h1>TarelGo Nest — первый вход</h1>
<p class="dim">Логинов ещё нет. Создайте первого админа Nest.</p>
<p class="dim">No logins yet. Create the first Nest admin.</p>
<div class="err" id="err"></div>
<p><input id="login" placeholder="login (a-z0-9-)" style="width:100%"></p>
<p><input id="pass" type="password" placeholder="password >= 10"
 style="width:100%"></p>
<button onclick="doSetup()">Create admin</button></div></div>"""
    js = r"""
async function doSetup(){
  document.getElementById('err').textContent = '';
  try{
    const r = await fetch('/setup', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({login: document.getElementById('login').value.trim(),
        password: document.getElementById('pass').value})});
    const j = await r.json();
    if(!j.ok) throw new Error(j.error || 'error');
    location.href = '/';
  }catch(e){ document.getElementById('err').textContent = e.message; }
}"""
    return _shell("setup", body, js)


def login_page():
    body = """<div class="wrap center"><div class="card">
<div class="top"><h1>TarelGo Nest</h1></div>
<div class="err" id="err"></div>
<p><input id="login" placeholder="login" style="width:100%"></p>
<p><input id="pass" type="password" placeholder="password"
 style="width:100%"></p>
<button onclick="doLogin()" style="width:100%">Войти · Sign in</button>
<p class="dim">Сессия: opaque-токен · argon2id · rate-limit 5/мин</p>
</div></div>"""
    js = r"""
async function doLogin(){
  document.getElementById('err').textContent = '';
  try{
    const r = await fetch('/auth/login', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({login: document.getElementById('login').value.trim(),
        password: document.getElementById('pass').value})});
    const j = await r.json();
    if(!r.ok) throw new Error(j.error || 'error');
    location.href = '/panel';
  }catch(e){ document.getElementById('err').textContent = e.message; }
}
document.addEventListener('keydown', e=>{ if(e.key==='Enter') doLogin(); });"""
    return _shell("login", body, js)


def panel_page():
    body = """<div class="wrap">
<div class="top"><h1>🪺 TarelGo Nest</h1><div class="row">
<span id="who" class="dim mono"></span>
<span class="lang" id="lang_sw">RU · EN</span>
<button class="ghost" onclick="backupNow()" data-t="backup">Бэкап сейчас</button>
<button class="ghost" onclick="doLogout()" data-t="logout">Выход</button>
</div></div>

<div class="card">
<div class="row" style="justify-content:space-between">
<h2 data-t="instances">Экземпляры</h2>
<div class="row"><span class="limit" id="limit"></span>
<button class="ghost" onclick="loadInstances()" data-t="refresh">
Обновить</button></div></div>
<table><thead><tr><th data-t="slug">Slug</th><th data-t="status">Статус</th>
<th data-t="url">Адрес</th>
<th class="hide-sm" data-t="null1">NULL1</th>
<th class="hide-sm" data-t="tga">TGA</th>
<th class="hide-sm" data-t="version">Версия</th>
<th data-t="actions">Действия</th></tr></thead>
<tbody id="rows"></tbody></table></div>

<div id="tunnel" class="card" style="display:none"></div>

<div id="chpass" class="card" style="display:none">
<h2 data-t="changePass">Сменить пароль</h2>
<div class="row"><input id="cp_old" type="password" data-ph="oldPass"
 placeholder="Старый пароль">
<input id="cp_new" type="password" placeholder="Новый пароль (>= 10)">
<button onclick="changePass()" data-t="save">Сохранить</button></div></div>

<div id="admin">
<div class="card"><h2 data-t="invites">Инвайты</h2>
<div class="row">
<input id="inv_slug" placeholder="slug (acme)">
<select id="inv_class"><option>PLUGIN</option><option>CORE</option>
<option>OTHER</option></select>
<input id="inv_ttl" type="number" value="24" style="width:90px">
<button onclick="createInvite()" data-t="createInvite">Создать инвайт</button>
</div><div id="inv_out" style="margin-top:12px"></div>
<p class="dim" data-t="none">нет инвайтов</p></div>

<div class="card"><h2 data-t="limits">Лимиты (RAM/CPU)</h2>
<div class="row">
<span data-t="memory">Память, МБ</span><input id="lim_m" type="number"
 value="250" style="width:90px">
<span data-t="cpuq">CPU, %</span><input id="lim_c" type="number" value="50"
 style="width:80px">
<span data-t="disk">Диск, ГБ</span><input id="lim_d" type="number" value="10"
 style="width:80px">
<button onclick="saveLimits()" data-t="save">Сохранить</button></div>
<p class="dim" data-t="ssoUrl">SSO ingest URL (с ключом) — со страницы
 Плагины экземпляра</p>
<div class="row"><input id="sso_slug" placeholder="slug" style="width:120px">
<input id="sso_url" placeholder="https://…/ingest/sso-gate?key=…" style="width:380px">
<button onclick="saveSso()" data-t="save">Сохранить</button></div></div>

<div class="card"><h2 data-t="reset">Сброс пароля</h2>
<div class="row">
<input id="rp_login" placeholder="login" style="width:160px">
<select id="rp_mode"><option value="temp" data-t="temp">Временный пароль
</option><option value="magic" data-t="magic">Magic-ссылка</option></select>
<button onclick="resetPass()" data-t="reset">Сброс пароля</button></div>
<p class="mono" id="rp_out"></p></div>

<div class="card"><h2 data-t="audit">Аудит</h2>
<table class="audit"><thead><tr><th>ts</th><th>action</th><th>actor</th>
<th>ip</th><th>target</th></tr></thead>
<tbody id="audit_rows"></tbody></table></div>
</div>
</div>"""
    js = _JS + r"""
async function doLogout(){
  await api('/auth/logout', {method:'POST'});
  location.href = '/';
}
document.addEventListener('DOMContentLoaded', boot);"""
    return _shell("panel", body, js)


def invite_page(token, slug, cls):
    # every value interpolated into HTML/JS is escaped — the invite URL is
    # attacker-craftable up to the token check, nothing raw ever lands in
    # the page (CodeQL py/reflective-xss barrier)
    body = """<div class="wrap center"><div class="card">
<h1>🪺 Инвайт в TarelGo Nest</h1>
<p class="dim">Экземпляр: <b>%s</b> · класс NULL1: <b>%s</b></p>
<p class="dim">Invite for instance <b>%s</b>, NULL1 class <b>%s</b></p>
<div class="err" id="err"></div>
<p><input id="pass" type="password" placeholder="Пароль / password (>= 10)"
 style="width:100%%"></p>
<p><input id="panel" placeholder="Путь скрытой панели (напр. my-secret-room)"
 style="width:100%%"></p>
<button onclick="doAccept()" style="width:100%%">Создать логин и экземпляр</button>
</div><div class="card" id="done" style="display:none"></div></div>""" % (
        html.escape(str(slug)), html.escape(str(cls)),
        html.escape(str(slug)), html.escape(str(cls)))
    js = (r"""
const TOKEN = %s;
async function doAccept(){
  document.getElementById('err').textContent = '';
  try{
    const r = await fetch('/invites/' + TOKEN + '/accept', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({password: document.getElementById('pass').value,
        panel_path: document.getElementById('panel').value.trim()})});
    const j = await r.json();
    if(!j.ok) throw new Error(j.error || 'error');
    document.getElementById('done').style.display = '';
    document.getElementById('done').innerHTML =
      '<h2>Готово · Ready</h2><div class="big mono">' + j.slug + '</div>'
      + '<p>NULL1: <span class="mono">' + j.null1 + '</span></p>'
      + '<p>URL: <a class="mono" href="' + j.url + '">' + j.url + '</a></p>'
      + (j.port_url && j.port_url !== j.url
        ? '<p>Port: <a class="mono" href="' + j.port_url + '">'+ j.port_url + '</a></p>' : '')
      + '<p>Панель: <span class="mono">' + j.panel_path + '</span></p>'
      + '<p class="warn">СОХРАЙТЕ путь панели — он больше нигде не показывается.'
      + '<br>SAVE the panel path — it is never shown again.</p>';
    window.scrollTo(0, document.body.scrollHeight);
  }catch(e){ document.getElementById('err').textContent = e.message; }
}""" % (json.dumps(html.escape(str(token))),))
    return _shell("invite", body, js)


def sso_landing_page(login, slug, ingest_url, token, panel_url=""):
    auto_post = ""
    if ingest_url:
        auto_post = ("""<form id="f" method="POST" action="%s">
<input type="hidden" name="token" value="%s"></form>
<script>document.getElementById('f').submit();</script>"""
                     % (ingest_url, token))
    panel_link = ""
    if panel_url:
        panel_link = ('<p>' + RU_PANEL_LABEL
                      + ': <a class="mono" href="%s">%s</a></p>'
                      % (panel_url, panel_url))
    body = """<div class="wrap center"><div class="card">
<h1 class="ok">SSO OK</h1>
<p>Логин <b>%s</b> → экземпляр <b>%s</b>. JWT подтверждён, jti использован
один раз.</p>
<p>Login <b>%s</b> → instance <b>%s</b>. JWT verified, jti consumed once.</p>
%s
<p class="dim" data-hint>Скрытая панель экземпляра: путь вы выбрали при
инвайте (закладка в браузере). The hidden panel path is the one you chose
on the invite.</p>
%s</div></div>""" % (login, slug, login, slug, panel_link, auto_post)
    return _shell("sso", body)


RU_PANEL_LABEL = "Перейти в панель экземпляра · Continue to the instance panel"


def message_page(title, text):
    body = """<div class="wrap center"><div class="card">
<h1>%s</h1><p class="dim">%s</p>
<p><a href="/">← Nest</a></p></div></div>""" % (title, text)
    return _shell(title, body)
