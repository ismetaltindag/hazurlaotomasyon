/* Separate expense and day-end review; server revalidates the exact preview. */
(() => {
  'use strict';
  let preview = null, error = '', busy = false, message = '', flight = null;
  let actionData = null, inboxData = null, controlData = null;
  const modes = new Map();
  const money = value => Number(value || 0).toLocaleString('tr-TR', {style:'currency', currency:'TRY'});
  const element = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls || '';
    if (text !== undefined) el.textContent = text;
    return el;
  };
  function button(text, run, cls = 'ghost-btn') {
    const el = element('button', cls, text); el.type = 'button'; el.addEventListener('click', run); return el;
  }
  async function request(url, options = {}) {
    const response = await fetch(url, {headers:{Accept:'application/json', 'Content-Type':'application/json'}, ...options});
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'İşlem tamamlanamadı. Listeyi yenileyin.');
    return data;
  }
  function zPane(scope) {
    const pane = element('div', 'z-review-pane');
    pane.appendChild(element('p', 'card-note', scope ? 'Seçili kontrol filtresindeki Z raporları' : 'Tüm dönemlerde kontrol bekleyen Z raporları'));
    if (message) { const note = element('p', 'z-review-message', message); note.setAttribute('role','status'); pane.appendChild(note); }
    if (error || !preview) {
      const note = element('p','empty-note',error || 'Z raporları yükleniyor…'); note.setAttribute('role','status'); pane.appendChild(note);
      if (error) pane.appendChild(button('Yeniden dene', refresh));
      return pane;
    }
    const items = preview.items.filter(row => !scope || scope.includes(row.id));
    const eligible = items.filter(row => row.eligible);
    const total = eligible.reduce((sum,row) => sum + Number(row.gross), 0);
    const summary = element('div','z-review-summary');
    const copy = element('div');
    copy.appendChild(element('strong','',eligible.length + ' rapor onaya uygun · ' + money(total)));
    copy.appendChild(element('p','card-note',(items.length-eligible.length) + ' rapor ayrıca kontrol gerektiriyor. Toplu onaya yalnızca uygun raporlar alınır.'));
    copy.appendChild(element('p','card-note','Rapor onayı, günün eksiksiz kapatıldığı veya muhasebeye gönderildiği anlamına gelmez.'));
    summary.appendChild(copy);
    const approve = button(busy ? 'Onaylanıyor…' : 'Hepsini onayla (' + eligible.length + ')', () => approveAll(eligible), 'primary-btn');
    approve.dataset.zApprove = 'true'; approve.disabled = busy || !eligible.length || eligible.length > 500;
    summary.appendChild(approve); pane.appendChild(summary);
    if (eligible.length > 500) pane.appendChild(element('p','card-note','Bir işlemde en fazla 500 rapor onaylanabilir. Listeyi kontrol filtresiyle daraltın.'));
    if (!items.length) pane.appendChild(element('p','empty-note','Kontrol bekleyen Z raporu yok.'));
    for (const row of items) {
      const article = element('article','z-review-row'); article.dataset.receiptId = String(row.id);
      const details = element('div','z-review-copy');
      details.appendChild(element('strong','',(row.date ? row.date.split('-').reverse().join('.') : 'Tarih eksik') + ' · Kasa ' + (row.register || '—') + ' · Z ' + (row.z_number || '—')));
      details.appendChild(element('p','card-note','#' + row.id + ' · ' + (row.gross === null ? 'Ciro eksik' : money(row.gross))));
      details.appendChild(element('p', row.eligible ? 'z-review-ready' : 'z-review-warning', row.eligible ? 'Onaya uygun' : row.reasons.join(' ')));
      article.appendChild(details);
      const actions = element('div','z-review-actions');
      actions.appendChild(button('İncele', () => openDetail(row.id)));
      const download = element('a','ghost-btn','Z raporu indir'); download.href = '/panel/api/gunsonu/' + row.id + '/indir'; actions.appendChild(download);
      article.appendChild(actions); pane.appendChild(article);
    }
    return pane;
  }
  async function approveAll(rows) {
    if (busy || !rows.length) return;
    busy = true; message = ''; render();
    try {
      const result = await request('/panel/api/gunsonu/toplu-onay', {method:'POST', body:JSON.stringify({items:rows.map(({id,fingerprint}) => ({id,fingerprint}))})});
      message = result.count + ' Z raporu onaylandı. ' + (result.notes || []).join(' ');
    } catch (err) { message = err.message; }
    finally { busy = false; await refresh(); await refreshBase(); render(); }
  }
  function tabs(host, list, expenseCount, scope, note) {
    if (!host || !list) return;
    host.querySelectorAll(':scope > .z-review-tabs, :scope > .z-review-pane').forEach(el => el.remove());
    const key = host.id || host.dataset.card;
    const mode = modes.get(key) || 'expense';
    const nav = element('div','z-review-tabs'); nav.setAttribute('role','group'); nav.setAttribute('aria-label','Kontrol edilecek belge türü');
    const zCount = preview ? preview.items.filter(row => !scope || scope.includes(row.id)).length : '…';
    for (const [value,label] of [['expense','Fiş / fatura (' + expenseCount + ')'], ['income','Gün sonu (' + zCount + ')']]) {
      const tab = button(label, () => { modes.set(key,value); render(); host.querySelector('[data-z-tab="'+value+'"]').focus(); });
      tab.dataset.zTab = value; tab.setAttribute('aria-pressed',String(mode === value)); nav.appendChild(tab);
    }
    const pane = zPane(scope); pane.hidden = mode !== 'income'; list.hidden = mode === 'income';
    if (note) note.hidden = mode === 'income';
    list.before(nav,pane);
  }
  const actionBase = typeof renderActionCenter === 'function' ? renderActionCenter : null;
  if (actionBase) renderActionCenter = action => {
    actionData = action;
    const host = document.querySelector('[data-card="action-center"]'); if (!host) return;
    const ids = new Set(preview ? preview.items.map(row => row.id) : []);
    const items = preview ? action.items.map(item => {
      if (!item.receipt_ids?.length) return item;
      const receipt_ids = item.receipt_ids.filter(id => !ids.has(id)); return {...item,receipt_ids,count:receipt_ids.length};
    }).filter(item => item.count) : [];
    actionBase({...action,items});
    const list = host.querySelector('[data-slot="list"]');
    if (!preview) list.replaceChildren(element('p','empty-note',error || 'Kontrol listesi yükleniyor…'));
    const expenseIds = new Set(items.flatMap(item => item.receipt_ids || []));
    tabs(host,list,expenseIds.size,null,host.querySelector('[data-slot="note"]'));
  };
  const inboxBase = renderInbox;
  renderInbox = data => {
    data = data._zOriginal || data; inboxData = data;
    const expenses = data.items.filter(row => row.kind !== 'income');
    const filtered = {...data,items:expenses,count:expenses.length,_zOriginal:data};
    inboxBase(filtered);
    const host = document.querySelector('[data-card="inbox"]'); if (!host) return;
    host.classList.add('z-review-enabled');
    const foldedReports = host.closest('details.document-tools');
    if (foldedReports) foldedReports.before(host);
    host.hidden = !data.count && !preview?.count;
    const list = host.querySelector('[data-slot="list"]');
    if (!expenses.length) list.replaceChildren(element('p','empty-note','Kontrol bekleyen fiş / fatura yok.'));
    document.getElementById('inbox-count').textContent = 'Belge kontrolleri';
    const scope = state.inboxFilter?.ids || null;
    tabs(host,list,expenses.filter(row => !scope || scope.includes(row.receipt_id)).length,scope,null);
    if (!expenses.length) {
      const filter = document.getElementById('inbox-filter'); filter.replaceChildren(); filter.hidden = !scope;
      if (scope) { filter.appendChild(document.createTextNode('Filtre: ' + state.inboxFilter.label + ' ')); filter.appendChild(button('Filtreyi kaldır',()=>{state.inboxFilter=null;renderInbox(data);},'link-btn')); }
    }
  };
  // The newer local dashboard already has an income filter.
  const controlBase = typeof renderControlQueue === 'function' ? renderControlQueue : null;
  if (controlBase) renderControlQueue = data => {
    controlData = data; controlBase(data);
    if (controlQueueFilter === 'income') document.getElementById('control-today').replaceChildren(zPane(null));
  };
  function render() {
    if (actionData) renderActionCenter(actionData);
    if (inboxData) renderInbox(inboxData);
    if (controlData) renderControlQueue(controlData);
  }
  async function refresh() {
    if (flight) return flight;
    flight = (async () => {
      try { preview = await request('/panel/api/gunsonu/kontrol'); error = ''; }
      catch (err) { preview = null; error = 'Kontrol listesi alınamadı: ' + err.message; }
      finally { flight = null; render(); }
    })();
    return flight;
  }
  const refreshBase = refreshAll;
  refreshAll = async () => { await refresh(); return refreshBase(); };
  refresh();
})();
