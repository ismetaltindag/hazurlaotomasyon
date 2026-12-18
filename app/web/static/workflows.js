'use strict';
(() => {
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text) n.textContent = text; if (cls) n.className = cls; return n; };
  const button = (text, fn, cls = 'ghost-btn small') => { const b = el('button', text, cls); b.type = 'button'; b.addEventListener('click', fn); return b; };
  const field = (label, input, parent) => { const l = el('label', null, 'workflow-field'); l.append(el('span', label), input); parent.append(l); return input; };
  const input = (type, value = '') => { const i = el('input'); i.type = type; i.value = value; i.className = 'curation-input'; return i; };
  async function request(url, body) {
    const r = await fetch(url, body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    if (r.status === 401) { location.href = '/panel/giris'; throw new Error('Oturum süresi doldu.'); }
    const data = await r.json();
    if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : data.error || 'İşlem tamamlanamadı. Girdileri kontrol edin.');
    return data;
  }
  const money = n => new Intl.NumberFormat('tr-TR', {maximumFractionDigits:2}).format(Number(n));
  const downloadLink = id => {
    const link=el('a','Z raporu indir','ghost-btn small');
    link.href='/panel/api/gunsonu/'+id+'/indir';link.setAttribute('download','');return link;
  };
  const localMonth = () => new Intl.DateTimeFormat('sv-SE', {timeZone:'Europe/Istanbul',year:'numeric',month:'2-digit'}).format(new Date());
  let closingData, closingMonth = localMonth(), selectedDay, closingSeq = 0;
  const calendarRoot = document.getElementById('closing-workspace');
  const recipeRoot = document.getElementById('recipe-workspace');
  const closingStatus = el('p', '', 'card-note'); closingStatus.setAttribute('role','status');
  const toolbar = el('div', null, 'workflow-toolbar');
  const monthInput = field('Belge ayı', input('month', closingMonth), toolbar);
  monthInput.addEventListener('change', () => { if(monthInput.value) { closingMonth = monthInput.value; selectedDay = null; loadClosing(); } });
  const fileInput = input('file'); fileInput.accept = 'image/jpeg,image/png,image/webp'; fileInput.multiple = true;
  field('Z fotoğrafları (en fazla 15 MB / fotoğraf)', fileInput, toolbar);
  const upload = button('Fotoğrafları ekle', uploadPhotos, 'primary-btn small'); toolbar.append(upload);
  const summary = el('p', '', 'workflow-summary');
  const grid = el('div', null, 'closing-calendar'); grid.setAttribute('aria-label', 'Gün sonu belge takvimi');
  const detail = el('div', null, 'closing-detail');
  const packages = el('section', null, 'closing-package');
  const legend = el('p', '✓ Tamam · ! Kontrol · – Eksik · K Kapalı', 'calendar-legend');
  calendarRoot.append(toolbar, closingStatus, summary, legend, grid, detail, packages);
  async function loadClosing() {
    const seq = ++closingSeq;
    closingStatus.textContent = 'Belge durumu yükleniyor…';
    try {
      const [data, incomeData] = await Promise.all([
        request('/panel/api/gunsonu/ay?month=' + encodeURIComponent(closingMonth)),
        request('/panel/api/gelirler?month=' + encodeURIComponent(closingMonth))
      ]);
      if(seq !== closingSeq) return;
      closingData = data; closingStatus.textContent = ''; renderClosing();
      incomeData.missing_note = `Belge takviminde ${data.counts.missing || 0} eksik gün, ${data.counts.review || 0} kontrol bekleyen gün, ${data.counts.closed || 0} kapalı gün var. Ciro yalnızca onaylı raporlardan hesaplanır.`;
      renderIncomes(incomeData, true);
    } catch(e) { if(seq === closingSeq) closingStatus.textContent = e.message; }
  }
  function renderClosing() {
    const counts = closingData.counts;
    summary.textContent = `${counts.ready || 0} tamam · ${counts.review || 0} kontrol bekliyor · ${counts.missing || 0} eksik · ${counts.closed || 0} kapalı`;
    grid.replaceChildren();
    ['Pzt','Sal','Çar','Per','Cum','Cmt','Paz'].forEach(d=>grid.append(el('span',d,'calendar-weekday')));
    for(let n=0;n<(new Date(closingMonth+'-01T12:00:00').getDay()+6)%7;n++) grid.append(el('span'));
    closingData.days.forEach(day => {
      const b = button('', () => { selectedDay = day.day; renderClosing(); }, 'calendar-day is-' + day.status);
      b.append(el('strong', String(Number(day.day.slice(-2)))), el('span', day.label), el('small', day.documents.length + ' rapor'));
      b.setAttribute('aria-label', day.day + ': ' + day.label); b.setAttribute('aria-pressed', String(selectedDay === day.day)); grid.append(b);
    });
    detail.replaceChildren(); const day = closingData.days.find(d=>d.day===selectedDay);
    if(day) renderDay(day); else detail.append(el('p','Fotoğrafları ve yapılacak işlemleri görmek için bir gün seçin.'));
    if(closingData.undated.length) {
      const section = el('details'); section.append(el('summary', closingData.undated.length + ' belgenin tarihi belirsiz — ayı doğrulayın'));
      closingData.undated.forEach(d => {
        const row=el('div',null,'workflow-toolbar');row.append(button('Belge #'+d.id+' · Aç',()=>openDetail(d.id)));
        if(d.has_file) row.append(downloadLink(d.id));
        if(['processing_failed','quality_check_failed'].includes(d.status)) row.append(button('Yeniden oku',async event=>{
          const b=event.currentTarget;b.disabled=true;closingStatus.textContent='Fotoğraf yeniden okunuyor…';
          try {const result=await request('/panel/api/gunsonu/'+d.id+'/yeniden-oku',{});await loadClosing();closingStatus.textContent=result.message;}
          catch(e){closingStatus.textContent=e.message;}finally{b.disabled=false;}
        }));
        else row.append(el('span',d.status==='processing'?'Okuma sürüyor':'Belgeyi açıp tarihini tamamlayın.'));
        section.append(row);
      }); detail.append(section);
    }
    renderPackage();
  }
  function renderDay(day) {
    detail.append(el('h3', day.day + ' · ' + day.label));
    day.documents.forEach(doc => {
      const row = el('div',null,'closing-document');
      if(doc.has_file) { const image=el('img');image.src='/panel/fis/'+doc.id+'/gorsel';image.alt='Z raporu #'+doc.id;image.loading='lazy';row.append(image); }
      const text = el('div');
      text.append(el('strong',`Kasa ${doc.register || '?'} · Z ${doc.z_number || '?'}`), el('p',doc.gross===null?'Ciro okunamadı':money(doc.gross)+' TL'),
        el('p',(doc.status==='approved'?'Onaylı':'Kontrol / onay gerekiyor')+(!doc.has_file?' · Fotoğraf eksik':'')+(doc.duplicate?' · Aynı kasa / Z için başka belge var':'')));
      doc.warnings.forEach(w=>text.append(el('p',w,'card-note')));
      text.append(button('Fotoğrafı aç ve kontrol et',()=>openDetail(doc.id)));
      if(doc.has_file) text.append(downloadLink(doc.id));
      if(doc.duplicate) {
        const cancel=el('details');cancel.append(el('summary','Bu mükerrer kaydı iptal et'));
        const reason=field('İptal gerekçesi (fotoğraf ve geçmiş saklanır)',input('text'),cancel);reason.maxLength=500;
        const feedback=el('p');feedback.setAttribute('role','status');
        cancel.append(button('Bu kaydı iptal et',async event=>{
          const b=event.currentTarget;b.disabled=true;
          try{await request('/panel/api/gunsonu/'+doc.id+'/iptal',{reason:reason.value});await loadClosing();}
          catch(e){feedback.textContent=e.message;}finally{b.disabled=false;}
        }),feedback);text.append(cancel);
      }
      row.append(text); detail.append(row);
    });
    if(day.status==='future') return;
    const form=el('div',null,'workflow-toolbar'), feedback=el('p'); feedback.setAttribute('role','status');
    if(day.can_complete && day.status!=='ready') {
      const checked=input('checkbox');field('Bu güne ait tüm kasaların Z raporlarını kontrol ettim',checked,form);
      const done=button('Günü tamamla',()=>saveDay(day,'ready','',feedback),'primary-btn small');done.disabled=true;
      checked.addEventListener('change',()=>done.disabled=!checked.checked);form.append(done);
    }
    if(!day.documents.length && day.status!=='closed') {
      const reason=field('İşletme kapalıysa açıklama',input('text'),form);reason.maxLength=500;
      form.append(button('Kapalı olarak işaretle',()=>saveDay(day,'closed',reason.value,feedback)),el('p','Rapor eksikse üstteki fotoğraf yükleme alanını kullanın. Tarih fotoğraftan okunur.','card-note'));
    }
    if(day.status==='closed'||day.status==='ready') form.append(button('Kontrole geri al',()=>saveDay(day,'reopen','',feedback)));
    if(day.note) form.append(el('p',day.note));detail.append(form,feedback);
  }
  async function saveDay(day,status,reason,feedback) {
    try {await request('/panel/api/gunsonu/gun',{day:day.day,state:status,reason,fingerprint:day.fingerprint});await loadClosing();}
    catch(e){feedback.textContent=e.message;}
  }
  async function uploadPhotos() {
    if(!fileInput.files.length){closingStatus.textContent='Önce fotoğraf seçin.';return;}
    upload.disabled=true;const files=Array.from(fileInput.files),results=[];
    try {
      for(const file of files){
        closingStatus.textContent=file.name+' okunuyor; bu işlem biraz sürebilir…';
        if(file.size>15*1024*1024){results.push(file.name+': 15 MB sınırını aşıyor.');continue;}
        const form=new FormData();form.append('dosya',file);
        const r=await fetch('/panel/api/gunsonu/yukle',{method:'POST',body:form});const data=await r.json();
        if(!r.ok) results.push(file.name+': '+(data.detail||'Yüklenemedi.'));
        else {results.push(file.name+': '+(data.duplicate?'Mevcut belge':'Kaydedildi')+' #'+data.receipt_id+(r.status===202?' · Otomatik okuma başarısız; kontrol edin.':'')+(data.similar_receipt_id?' · Benzer belge #'+data.similar_receipt_id+' kontrol edilmeli.':''));if(files.length===1)openDetail(data.receipt_id);}
      }
      fileInput.value='';await loadClosing();closingStatus.textContent=results.join(' / ');
    }catch(e){closingStatus.textContent='Bağlantı kesildi. Yeniden yüklemeden önce kayıtları kontrol edin. '+results.join(' / ');}
    finally{upload.disabled=false;}
  }
  function renderPackage(){
    packages.replaceChildren(el('h3','Muhasebe paketi'));
    packages.append(el('p',closingData.ready?'Ay kontrolü tamamlandı. Paket hazırlanabilir.':'Ay tamamlanmadı. Aşağıdaki indirmeler “eksik paket” olarak hazırlanır.'),el('p','PDF tarih sıralı raporları, ZIP ayrıca orijinal fotoğrafları içerir. Bekleyen ve mükerrer belgeler pakete alınmaz.','card-note'));
    const acknowledged=input('checkbox');if(!closingData.ready)field('Eksik gün ve belgeleri gördüm; mevcut onaylı belgeleri indirmek istiyorum',acknowledged,packages);
    const feedback=el('p');feedback.setAttribute('role','status');const actions=el('div',null,'workflow-toolbar');
    ['pdf','zip'].forEach(fmt=>actions.append(button((closingData.ready?'':'Eksik paket · ')+fmt.toUpperCase()+' indir',async()=>{
      if(!closingData.ready&&!acknowledged.checked){feedback.textContent='Eksik paket açıklamasını onaylayın.';return;}
      actions.querySelectorAll('button').forEach(n=>n.disabled=true);feedback.textContent='Paket hazırlanıyor…';
      try{
        const r=await fetch('/panel/api/gunsonu/paket',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({month:closingMonth,snapshot:closingData.snapshot,incomplete:acknowledged.checked,format:fmt})});
        if(!r.ok){const d=await r.json();throw new Error(d.detail||'Paket hazırlanamadı.');}
        const url=URL.createObjectURL(await r.blob()),a=el('a');a.href=url;a.download=(r.headers.get('Content-Disposition')||'').match(/filename="([^"]+)"/)?.[1]||'Z-raporlari.'+fmt;
        document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);await loadClosing();
      }catch(e){feedback.textContent=e.message;}finally{actions.querySelectorAll('button').forEach(n=>n.disabled=false);}
    })));
    packages.append(actions,feedback);
    if(closingData.package){
      packages.append(el('p','Son hazırlanan: '+closingData.package.filename+(closingData.package_current?'':' · Belgeler değişti, yeniden hazırlayın.')));
      if(closingData.sent)packages.append(el('p','Gönderildi olarak işaretlendi: '+closingData.sent.recipient+' · '+closingData.sent.at));
      else if(closingData.package_current){
        const recipient=field('Paketi gönderdiğiniz kişi / ofis',input('text'),packages);recipient.maxLength=120;
        packages.append(button('Kendim gönderdim, kaydet',async()=>{try{await request('/panel/api/gunsonu/gonderildi',{month:closingMonth,package_id:closingData.package.id,recipient:recipient.value});await loadClosing();}catch(e){feedback.textContent=e.message;}}),el('p','Bu düğme mesaj göndermez; sizin gönderiminizi kaydeder.','card-note'));
      }
    }
  }
  window.ClosingFlow={load:loadClosing};
  window.RecipeFlow=data=>{
    recipeRoot.replaceChildren(el('h2','Maliyetleri tamamla'));
    recipeRoot.append(el('p',data.incomplete+' reçetede eksik bilgi var. En fazla reçeteyi etkileyen malzemeler önce gösterilir.'));
    if(!data.gaps?.length){recipeRoot.append(el('p',data.incomplete?'Reçete içeriğini aşağıdaki uyarılardan kontrol edin.':'Tüm reçetelerin maliyeti hesaplanabiliyor.'));return;}
    data.gaps.forEach(gap=>{const section=el('details',null,'recipe-gap');section.append(el('summary',gap.name+' · '+gap.recipes.length+' reçete · '+gap.problem),el('p',gap.recipes.join(', '),'card-note'));if(gap.can_price)priceForm(gap,section);else gap.lines.forEach(line=>ingredientForm(line,data.product_choices,section));recipeRoot.append(section);});
  };
  function priceForm(gap,root){
    const form=el('form',null,'workflow-form');
    const amount=field('Toplam alış / paket tutarı (TL)',input('number'),form);amount.step='0.0001';amount.min='0.0001';amount.required=true;
    const quantity=field('Bu tutardaki toplam miktar ('+(gap.unit||'birim')+')',input('number','1'),form);quantity.step='0.0001';quantity.min='0.0001';quantity.required=true;
    const basis=el('select',null,'curation-select');[['','KDV durumu seçin'],['false','KDV hariç'],['true','KDV dahil']].forEach(([v,t])=>{const o=el('option',t);o.value=v;basis.append(o);});basis.required=true;field('Tutarın KDV durumu',basis,form);
    const vat=field('KDV oranı (%)',input('number'),form);vat.min='0';vat.max='100';vat.step='0.01';vat.required=true;
    const note=field('Kaynak / fatura numarası',input('text'),form);note.required=true;note.maxLength=100;
    const preview=el('p'),feedback=el('p');feedback.setAttribute('role','status');
    const update=()=>preview.textContent=Number(amount.value)>0&&Number(quantity.value)>0?money(Number(amount.value)/Number(quantity.value))+' TL / '+(gap.unit||'birim'):'Örneğin 944 TL / 5 kg = 188,80 TL/kg';amount.addEventListener('input',update);quantity.addEventListener('input',update);update();form.append(preview,el('p','Referans fiyat kaydedilir. Onaylı alış fiyatı varsa öncelik alış fiyatındadır. Paket miktarını faturadan doğrulayın.','card-note'));
    const save=el('button','Fiyatı kaydet ve reçeteleri hesapla','primary-btn small');save.type='submit';form.append(save,feedback);
    form.addEventListener('submit',async e=>{e.preventDefault();save.disabled=true;try{await request('/panel/api/urun/'+gap.product_id+'/elle-fiyat',{price:String(Number(amount.value)/Number(quantity.value)),unit:gap.unit,vat_included:basis.value==='true',vat_percent:vat.value,note:note.value+'; '+amount.value+' TL / '+quantity.value+' '+gap.unit});await load(state.period,'recipes');}catch(error){feedback.textContent=error.message;}finally{save.disabled=false;}});root.append(form);
  }
  function ingredientForm(line,choices,root){
    if(line.is_prep){root.append(el('p',line.recipe+': Ara reçetenin eksik malzemelerini tamamlayın.'));return;}
    const form=el('form',null,'workflow-form');form.append(el('strong',line.recipe+' · '+line.name));
    const product=el('select',null,'curation-select'),empty=el('option','Ürün seçin');empty.value='';product.append(empty);
    choices.forEach(p=>{const o=el('option',p.name+' · '+(p.unit||'birim belirsiz'));o.value=p.id;o.selected=p.id===line.product_id;product.append(o);});product.required=true;field('Doğru malzeme',product,form);
    const qty=field('Reçetedeki miktar (seçilen ürünün biriminde)',input('number',line.raw_quantity),form);qty.step='0.0001';qty.min='0.0001';qty.required=true;
    const reason=field('Düzeltme açıklaması',input('text'),form);reason.minLength=3;reason.required=true;reason.maxLength=300;
    const unit=el('p');const update=()=>{const p=choices.find(p=>String(p.id)===product.value);unit.textContent='Yeni birim: '+(p?.unit||'belirsiz')+' · Önceki: '+line.raw_quantity+' '+line.raw_unit+'. Litre ve kilogram otomatik çevrilmez.';};product.addEventListener('change',update);update();
    const save=el('button','Bu reçete satırını düzelt','primary-btn small');save.type='submit';const feedback=el('p');feedback.setAttribute('role','status');form.append(unit,save,feedback);
    form.addEventListener('submit',async e=>{e.preventDefault();save.disabled=true;try{const p=choices.find(p=>String(p.id)===product.value);await request('/panel/api/receteler/malzeme/'+line.item_id,{product_id:p.id,quantity:qty.value,unit:p.unit,previous_product_id:line.product_id,previous_quantity:line.raw_quantity,previous_unit:line.raw_unit,reason:reason.value});await load(state.period,'recipes');}catch(error){feedback.textContent=error.message;}finally{save.disabled=false;}});root.append(form);
  }
})();
