/* Monthly statement analytics; never calls receipt matching or ledger APIs. */
(() => {
  const $ = id => document.getElementById(id);
  const node = (tag, cls='', text='') => { const n=document.createElement(tag);n.className=cls;n.textContent=text;return n; };
  const button = (text, action, cls='ghost-btn') => { const n=node('button',cls,text);n.type='button';n.addEventListener('click',action);return n; };
  const empty = target => target.replaceChildren();
  const outOnly = new Set(['supplier','rent','staff','utilities','fees','tax','purchase']);
  let catalog={accounts:[],categories:{}}, report=null, sequence=0, initialized=false, page=0, rowFilter='all';
  const amount = value => new Intl.NumberFormat('tr-TR',{minimumFractionDigits:2,maximumFractionDigits:2}).format(Number(value));
  const money = value => amount(value)+' '+(report?.currency || $('finance-currency').value);
  function status(text,error=false) { $('finance-status').textContent=text;$('finance-status').className=error?'statement-error':'card-note'; }
  async function request(path,options={}) {
    const response=await fetch('/panel/api/finans'+path,options);
    if(response.status===401) { location.href='/panel/giris';throw new Error('Oturumunu yenile.'); }
    const data=await response.json();
    if(!response.ok)throw new Error(response.status===422 && typeof data.detail==='string'?data.detail:response.status===403?'Finans raporu yalnızca yöneticilere açıktır.':'İşlem tamamlanamadı. Tekrar dene.');
    return data;
  }
  function params() {return new URLSearchParams({month:$('finance-month').value,statement_id:$('finance-account').value,currency:$('finance-currency').value});}
  function accountChanged(resetMonth=true) {
    const item=catalog.accounts.find(a=>String(a.id)===$('finance-account').value);
    const previous=$('finance-currency').value;empty($('finance-currency'));
    (item?.currencies||['TRY']).forEach(c=>{const option=node('option','',c);option.value=c;$('finance-currency').append(option);});
    if(item?.currencies.includes(previous))$('finance-currency').value=previous;
    if(resetMonth && item?.months.length)$('finance-month').value=item.months[0];
  }
  async function loadCatalog(preferred=null) {
    catalog=await request('/secenekler');
    const current=$('finance-account').value;empty($('finance-account'));empty($('finance-account-names'));
    catalog.accounts.forEach(a=>{
      const option=node('option','',a.label+' · '+(a.kind==='bank'?'Banka':'Kart'));option.value=a.id;$('finance-account').append(option);
      const suggestion=node('option');suggestion.value=a.label;$('finance-account-names').append(suggestion);
    });
    const chosen=preferred?catalog.accounts.find(a=>a.kind===preferred.kind && a.label.trim().toLocaleLowerCase('tr-TR')===preferred.label.trim().toLocaleLowerCase('tr-TR')):catalog.accounts.find(a=>String(a.id)===current);
    if(chosen)$('finance-account').value=chosen.id;
    accountChanged(!initialized || !!preferred);initialized=true;
  }
  async function load() {
    const run=++sequence;report=null;page=0;empty($('finance-results'));
    if(!$('finance-account').value){
      const box=node('section','card empty-state');box.append(node('h2','','Henüz ekstre yok.'),node('p','','İlk ekstreyi yüklediğinde aylık para hareketlerini burada görebilirsin.'),button('+ Ekstre Yükle',openUpload,'primary-btn'));$('finance-results').append(box);status('');return;
    }
    status('Finans raporu hazırlanıyor…');$('finance-results').setAttribute('aria-busy','true');
    try { const data=await request('/rapor?'+params());if(run!==sequence)return;report=data;status('');render(); }
    catch(error){if(run!==sequence)return;status(error.message,true);$('finance-results').append(button('Tekrar dene',load));}
    finally{if(run===sequence)$('finance-results').setAttribute('aria-busy','false');}
  }
  function section(title) {const box=node('section','card finance-section');box.append(node('h2','card-title',title));return box;}
  function metric(title,value,note,attention=false) {const box=node('article','metric'+(attention?' attention':''));box.append(node('p','',title),node('strong','',value),node('span','',note));return box;}
  function render() {
    const root=$('finance-results');empty(root);
    const heading=node('div','section-heading finance-report-heading');heading.append(node('h2','',report.month+' · '+report.account));
    const actions=node('div','finance-actions finance-no-print');const csv=node('a','ghost-btn','Excel uyumlu CSV');csv.href='/panel/api/finans/export.csv?'+params();actions.append(csv,button('PDF / Yazdır',()=>window.print()));heading.append(actions);root.append(heading);
    root.append(node('p','finance-scope',report.rows.length+' hareket · '+report.currency+' · '+(report.date_from?report.date_from+' — '+report.date_to:'Bu ay kayıt yok')+'. Yalnızca yüklenen ekstreleri kapsar; tam ayın yüklendiğini göstermez.'));
    if(!report.rows.length){const blank=section('Bu seçimde hareket yok.');blank.append(node('p','card-note','Ayı, hesabı veya para birimini değiştir; ilgili ekstreyi henüz yüklememiş olabilirsin.'));root.append(blank);renderRules(root);return;}
    const kpis=node('div','supplier-kpis finance-kpis');
    kpis.append(metric(report.kind==='card'?'Kart girişleri':'Toplam giriş',money(report.totals.incoming),report.kind==='card'?'Kart ödemeleri ve iadeler dahil':'Her giriş satış geliri değildir'),
      metric(report.kind==='card'?'Kart çıkışları':'Toplam çıkış',money(report.totals.outgoing),report.kind==='card'?'Alışlar ve masraflar dahil':'Her çıkış gider değildir'),
      metric('Net hareket',money(report.totals.net),'Giriş − çıkış; hesap bakiyesi veya kâr değildir'));
    root.append(kpis);
    const overview=section('Bu ayın özeti');const ul=node('ul','finance-overview');report.overview.forEach(text=>ul.append(node('li','',text)));overview.append(ul);
    if(report.unknown_count){const warning=node('div','finance-notice');warning.append(node('strong','',report.unknown_count+' hareketin kategorisi henüz belli değil.'),node('p','','Sınıflandırılmamış çıkış: '+money(report.unknown_outgoing)+'. Karşı tarafı bir kez tanıt; sonraki ekstrelerde otomatik tanınsın.'),button('Sınıflandırılmamışları göster',()=>{rowFilter='unknown';page=0;renderRows();$('finance-movements').scrollIntoView({behavior:'smooth',block:'start'});}));overview.append(warning);}
    if(report.duplicates_excluded){const details=node('details','finance-duplicates');details.append(node('summary','',report.duplicates_excluded+' aynı bilgili hareket örtüşen dosyalardan çıkarıldı'));
      details.append(node('p','card-note','Tarih, açıklama, tutar, yön ve varsa referansı aynı olan hareketler dosyalar arasında tekilleştirilir. Aynı dosyanın içindeki tekrarlar korunur. Kaynakları kontrol et.'));
      report.excluded.forEach(r=>{const p=node('p','card-note',r.date+' · '+r.description+' · '+money(r.amount)+' ');const a=node('a','','Kaynak ekstre');a.href='/panel/api/ekstreler/'+r.statement_id+'/dosya';p.append(a);details.append(p);});overview.append(details);}
    root.append(overview);
    const grid=node('div','finance-grid');const categories=section('Para hareketlerinin dağılımı');
    categories.append(node('p','card-note','Kullanıcı kurallarına göre; transfer ve kart borcu ödemeleri ayrı satırlardadır.'));
    const table=node('table','finance-table');const head=node('thead');const hr=node('tr');['Kategori','Çıkış','Giriş'].forEach(t=>hr.append(node('th','',t)));head.append(hr);table.append(head);const body=node('tbody');
    report.categories.forEach(c=>{const tr=node('tr');[c.label,money(c.outgoing),money(c.incoming)].forEach((v,i)=>{const td=node('td',i?'finance-number':'',v);td.dataset.label=['Kategori','Çıkış','Giriş'][i];tr.append(td);});body.append(tr);});table.append(body);categories.append(table);grid.append(categories);
    const payees=section('En çok ödeme yapılanlar');payees.append(node('p','card-note','Tanıtılmamış karşı taraflarda ekstre açıklaması gösterilir.'));
    report.payees.forEach(p=>{const line=node('div','finance-payee');line.append(node('span','',p.label),node('strong','finance-number',money(p.amount)),node('small','',p.count+' hareket'));payees.append(line);});if(!report.payees.length)payees.append(node('p','card-note','Bu ay çıkış hareketi yok.'));grid.append(payees);root.append(grid);
    const highlights=section('Dikkat çeken ödemeler');report.largest.forEach(r=>highlights.append(node('p','finance-highlight',r.date+' · '+(r.counterparty||r.description)+' · '+money(r.amount))));
    const fees=report.categories.find(c=>c.code==='fees');if(fees)highlights.append(node('p','finance-highlight','Banka masrafı / faiz olarak sınıflandırılan çıkış: '+money(fees.outgoing)));
    if(report.repeated.length){highlights.append(node('h3','','Bu ay birden çok ödeme yapılanlar'));report.repeated.forEach(p=>highlights.append(node('p','card-note',p.label+' · '+p.count+' ödeme · '+money(p.amount))));highlights.append(node('p','card-note','Bu bilgi abonelik veya düzenli ödeme talimatı bulunduğu anlamına gelmez.'));}
    root.append(highlights);
    const movements=section('Tüm hareketler');movements.id='finance-movements';root.append(movements);renderRows();renderRules(root);
    const sources=node('details','finance-sources finance-no-print');sources.append(node('summary','','Raporun kaynak ekstreleri ('+report.sources.length+')'));
    report.sources.forEach(s=>{const a=node('a','ghost-btn','Ekstre #'+s.id+' · '+s.date);a.href='/panel/api/ekstreler/'+s.id+'/dosya';sources.append(a);});root.append(sources);
    root.append(node('p','card-note','Bu rapor fiş/fatura eşleştirmesi yapmaz ve gider/cari kayıtlarını değiştirmez. Kayıtlı kurallar değiştirildiğinde geçmiş raporların sınıflandırması da güncellenir.'));
  }
  function renderRows() {
    const box=$('finance-movements');if(!box)return;empty(box);box.append(node('h2','card-title','Tüm hareketler'));
    const filters=node('div','finance-actions finance-no-print');[['all','Tümü'],['unknown','Sınıflandırılmamış']].forEach(([key,label])=>{const b=button(label,()=>{rowFilter=key;page=0;renderRows();});b.setAttribute('aria-pressed',String(rowFilter===key));filters.append(b);});box.append(filters);
    const filtered=report.rows.filter(r=>rowFilter==='all'||r.category==='unclassified');
    const list=node('div','finance-movement-list');
    filtered.slice(page*25,(page+1)*25).forEach(row=>{
      const card=node('article','finance-movement');const main=node('div','finance-movement-main');main.append(node('strong','',row.counterparty||row.description),node('p','card-note',row.date+' · '+(row.direction==='outgoing'?'Çıkış':'Giriş')));
      if(row.counterparty)main.append(node('p','finance-description',row.description));
      main.append(node('span','status-pill '+(row.category==='unclassified'?'attention':'success'),catalog.categories[row.category]));
      if(row.classification==='ambiguous')main.append(node('p','statement-warning','Birden fazla tanıma kuralı uyuyor. Kayıtlı kuralları düzelt.'));
      const value=node('strong','finance-number',money(row.amount));card.append(main,value);
      const edit=node('details','finance-classify finance-no-print');edit.append(node('summary','ghost-btn',row.rule_id?'Atamayı düzenle':'Karşı tarafı tanıt'));
      edit.addEventListener('toggle',()=>{if(edit.open && !edit.querySelector('form'))edit.append(ruleForm(row));});card.append(edit);list.append(card);
    });box.append(list);
    if(!filtered.length)box.append(node('p','card-note','Bu filtrede hareket yok.'));
    const pager=node('div','finance-actions finance-no-print');pager.append(node('span','card-note',filtered.length+' hareket · Sayfa '+(page+1)+' / '+Math.max(1,Math.ceil(filtered.length/25))));
    if(page>0)pager.append(button('Önceki',()=>{page--;renderRows();}));if((page+1)*25<filtered.length)pager.append(button('Sonraki',()=>{page++;renderRows();}));box.append(pager);
  }
  function ruleForm(row) {
    const rule=report.rules.find(r=>r.id===row.rule_id);const form=node('form','finance-rule-form');
    function input(label,value,placeholder,max) {const wrap=node('label','',label);const field=node('input');field.value=value||'';field.placeholder=placeholder;field.required=true;field.maxLength=max;wrap.append(field);form.append(wrap);return field;}
    const pattern=input('Açıklamada tanınacak ad',rule?.pattern,'Örn. Yeni Erdem',120);pattern.minLength=3;if(rule)pattern.readOnly=true;
    const name=input('Raporda gösterilecek ad',row.counterparty,'Örn. Yeni Erdem',120);name.minLength=2;
    const label=node('label','','Kategori');const select=node('select');select.required=true;select.setAttribute('aria-label','Kategori');
    select.append(node('option','','Kategori seçin'));select.firstChild.value='';Object.entries(catalog.categories).filter(([code])=>code!=='unclassified' && !(row.direction==='incoming'&&outOnly.has(code))).forEach(([code,text])=>{const option=node('option','',text);option.value=code;select.append(option);});select.value=rule?.category||'';label.append(select);form.append(label);
    form.append(node('p','card-note','Bu adı içeren aynı türdeki '+(row.direction==='outgoing'?'çıkış':'giriş')+' hareketleri, sonraki yüklemeler dahil otomatik sınıflandırılır. Tarih ve işlem numarası yazma.'));
    const submit=node('button','primary-btn','Kaydet ve sonraki hareketlerde hatırla');submit.type='submit';const feedback=node('p','card-note');feedback.setAttribute('role','status');form.append(submit,feedback);
    form.addEventListener('submit',async event=>{event.preventDefault();submit.disabled=true;feedback.textContent='Kaydediliyor…';try{await request('/kurallar',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({movement_id:row.id,pattern:pattern.value,counterparty:name.value,category:select.value})});await load();status('Atama kaydedildi. Aynı karşı tarafın hareketleri artık otomatik sınıflandırılıyor.');}catch(error){feedback.textContent=error.message;submit.disabled=false;}});return form;
  }
  function renderRules(root) {
    const box=node('details','card finance-rules finance-no-print');box.append(node('summary','','Öğrenilen karşı taraflar ('+report.rules.length+')'));
    box.append(node('p','card-note','Bir atamayı değiştirmek için ilgili hareketin “Atamayı düzenle” alanını kullan. Yanlış tanıma metnini unutturup yeniden tanıtabilirsin.'));
    report.rules.forEach(rule=>{const row=node('div','finance-rule-row');row.append(node('span','',rule.counterparty+' · '+catalog.categories[rule.category]+' · '+(rule.direction==='outgoing'?'Çıkış':'Giriş')),node('small','','Tanınan ad: '+rule.pattern));const remove=button('Bu atamayı unut',async()=>{if(!confirm('Bu karşı tarafın otomatik ataması kaldırılsın mı? Geçmiş raporların sınıflandırması da değişir.'))return;remove.disabled=true;try{await request('/kurallar/'+rule.id,{method:'DELETE'});await load();}catch(error){status(error.message,true);remove.disabled=false;}});row.append(remove);box.append(row);});
    if(!report.rules.length)box.append(node('p','card-note','Henüz öğrenilmiş karşı taraf yok. Bir hareketi sınıflandırarak başlayabilirsin.'));root.append(box);
  }
  function openUpload() {$('finance-upload').open=true;$('finance-upload').scrollIntoView({behavior:'smooth',block:'start'});$('finance-account-name').focus();}
  window.addEventListener('beforeprint',()=>{
    if(!report || document.querySelector('[data-tab-panel=finance]').hidden)return;
    $('finance-print-movements')?.remove();
    const box=section('Tüm hareketler ('+report.rows.length+')');box.id='finance-print-movements';
    const table=node('table','finance-table');const head=node('thead');const heading=node('tr');
    ['Tarih','Açıklama / karşı taraf','Kategori','Yön','Tutar'].forEach(t=>heading.append(node('th','',t)));head.append(heading);table.append(head);
    const body=node('tbody');report.rows.forEach(r=>{const line=node('tr');[r.date,r.counterparty||r.description,catalog.categories[r.category],r.direction==='outgoing'?'Çıkış':'Giriş',money(r.amount)].forEach((v,i)=>line.append(node('td',i===4?'finance-number':'',v)));body.append(line);});table.append(body);box.append(table);$('finance-results').append(box);
  });
  window.addEventListener('afterprint',()=>$('finance-print-movements')?.remove());
  $('finance-upload-open').addEventListener('click',openUpload);
  $('finance-filters').addEventListener('submit',event=>{event.preventDefault();load();});
  $('finance-account').addEventListener('change',()=>{accountChanged();load();});
  $('finance-currency').addEventListener('change',load);
  $('finance-month').addEventListener('change',load);
  $('finance-upload-form').addEventListener('submit',async event=>{
    event.preventDefault();const file=$('finance-file').files[0];if(!file)return;
    const feedback=$('finance-upload-message');if(file.size>8*1024*1024){feedback.textContent='Dosya en fazla 8 MB olabilir.';return;}
    const submit=$('finance-upload-submit');submit.disabled=true;feedback.textContent='Ekstre okunuyor… PDF işlemi birkaç dakika sürebilir.';
    const preferred={kind:$('finance-kind').value,label:$('finance-account-name').value.trim()};const data=new FormData();data.append('dosya',file);data.append('tur',preferred.kind);data.append('hesap',preferred.label);
    try {const response=await fetch('/panel/api/ekstreler',{method:'POST',body:data});if(response.status===401){location.href='/panel/giris';return;}const result=await response.json();if(!response.ok)throw new Error(response.status===422 && typeof result.detail==='string'?result.detail:'Ekstre yüklenemedi. Tekrar dene.');await loadCatalog(preferred);await load();feedback.textContent='Ekstre alındı. Hesabın en güncel ayı gösteriliyor; ay seçimini değiştirebilirsin.';}
    catch(error){feedback.textContent=error.message;}finally{submit.disabled=false;}
  });
  document.addEventListener('finance:open',async()=>{status('Hesaplar yükleniyor…');try{await loadCatalog();await load();}catch(error){status(error.message,true);empty($('finance-results'));$('finance-results').append(button('Tekrar dene',()=>document.dispatchEvent(new CustomEvent('finance:open'))));}});
})();
