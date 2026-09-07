/* Statement evidence never calls expense creation or supplier payment endpoints. */
(() => {
  const el = id => document.getElementById(id);
  let active = null, generation = 0;
  const labels = {pending:'Kontrol gerekiyor',matched:'Giderle eşleştirildi',missing_document:'Belgesi eksik',transfer:'Hesaplar arası transfer',card_payment:'Kart borcu ödemesi',refund:'İade',duplicate:'Mükerrer hareket',other:'Diğer / kontrol edildi'};
  async function request(path, options = {}) {
    const response = await fetch('/panel/api/ekstreler' + path, options);
    if (response.status === 401) { location.href='/panel/giris'; throw new Error('Oturumunuzu yenileyin.'); }
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail==='string' ? data.detail : 'İşlem tamamlanamadı. Bilgileri kontrol edin.');
    return data;
  }
  function message(text, error=false) {
    const box=el('statement-message'); box.textContent=text; box.className=error?'statement-error':'card-note';
  }
  async function history() {
    try {
      const data=await request(''); const select=el('statement-history'); clear(select);
      const first=h('option','','Ekstre seçin'); first.value=''; select.appendChild(first);
      data.items.forEach(item=>{const option=h('option','',item.date+' · '+item.account+' · '+(item.kind==='card'?'Kart':'Banka'));option.value=item.id;select.appendChild(option);});
      if(active) select.value=active;
    } catch(error) { message(error.message,true); }
  }
  async function open(id) {
    active=id; const run=++generation; const box=el('statement-detail');clear(box);box.appendChild(h('p','empty-note','Ekstre yükleniyor…'));box.setAttribute('aria-busy','true');
    try {
      const data=await request('/'+id); if(run!==generation)return;clear(box);
      const heading=h('div','section-heading');heading.appendChild(h('h2','card-title',data.account));
      const source=h('a','ghost-btn','Orijinal ekstreyi indir');source.href='/panel/api/ekstreler/'+id+'/dosya';heading.appendChild(source);box.appendChild(heading);
      box.appendChild(h('p','card-note',data.rows.length+' hareket · '+data.rows.filter(r=>r.decision==='pending').length+' kontrol bekliyor. Eşleştirme yeni gider veya ödeme kaydı oluşturmaz.'));
      const list=h('div','statement-movements');
      data.rows.forEach(row=>{
        const card=h('article','statement-movement');
        const title=h('div','statement-movement-head');title.appendChild(h('strong','',row.description));title.appendChild(h('strong','statement-amount',new Intl.NumberFormat('tr-TR',{minimumFractionDigits:2,maximumFractionDigits:2}).format(Number(row.amount))+' '+row.currency));card.appendChild(title);
        card.appendChild(h('p','card-note',row.date+' · '+(row.direction==='outgoing'?'Çıkış':'Giriş')+(row.reference?' · Provizyon: '+row.reference:'')));
        card.appendChild(h('span','status-pill '+(row.decision==='pending'?'attention':'success'),labels[row.decision]||'Kontrol gerekiyor'));
        if(row.duplicate)card.appendChild(h('p','statement-warning','Başka bir yüklemede aynı bilgiler var. Mükerrer olasılığını kontrol edin.'));
        if(row.receipt_id) {const detail=h('button','ghost-btn','Eşleşen belge #'+row.receipt_id);detail.type='button';detail.addEventListener('click',()=>openDetail(row.receipt_id));card.appendChild(detail);}
        if(row.note)card.appendChild(h('p','card-note',row.note));
        if(row.decision!=='pending') {
          const undo=h('button','ghost-btn','Kararı geri al');undo.type='button';card.appendChild(undo);
          undo.addEventListener('click',async()=>{if(!confirm('Bu hareket yeniden kontrol bekleyenlere alınsın mı?'))return;undo.disabled=true;try{await request('/hareket/'+row.id+'/geri-al',{method:'POST'});await open(id);}catch(error){message(error.message,true);undo.disabled=false;}});
        }
        if(row.decision==='pending') {
          if(row.candidates.length) {
            const proposed=h('details','statement-candidates');proposed.appendChild(h('summary','',row.candidates.length+' olası gider eşleşmesi — incele'));
            row.candidates.forEach(candidate=>{const line=h('p','card-note',candidate.supplier+' · '+candidate.amount+' '+row.currency+' · '+candidate.category+' · '+candidate.reason+' ');const button=h('button','ghost-btn','Belge #'+candidate.receipt_id);button.type='button';button.addEventListener('click',()=>openDetail(candidate.receipt_id));line.appendChild(button);proposed.appendChild(line);});card.appendChild(proposed);
          } else card.appendChild(h('p','card-note',row.direction==='outgoing'?'Yakın tarihli onaylı gider önerisi bulunamadı. Belgenin henüz onaylanmamış olabileceğini de kontrol edin.':'Giriş hareketleri yeni gelir veya gider oluşturmaz.'));
          const form=h('form','statement-decision');const label=h('label','','İşlem');const select=h('select');select.required=true;
          const placeholder=h('option','','İşlem seçin');placeholder.value='';select.appendChild(placeholder);
          row.candidates.forEach(candidate=>{const option=h('option','','Belge #'+candidate.receipt_id+' ile eşleştir · '+candidate.supplier);option.value='match:'+candidate.receipt_id;select.appendChild(option);});
          Object.entries(labels).filter(([key])=>!['pending','matched'].includes(key)).forEach(([key,text])=>{const option=h('option','',text);option.value=key;select.appendChild(option);});label.appendChild(select);form.appendChild(label);
          const noteLabel=h('label','','Not (isteğe bağlı)');const note=h('input');note.maxLength=240;noteLabel.appendChild(note);form.appendChild(noteLabel);
          const submit=h('button','ghost-btn','Kararı kaydet');submit.type='submit';form.appendChild(submit);
          const feedback=h('p','statement-feedback');feedback.setAttribute('role','status');card.appendChild(form);card.appendChild(feedback);
          form.addEventListener('submit',async event=>{event.preventDefault();
            if(!confirm('Ekstre hareketini ve seçtiğiniz işlemi kontrol ettiniz mi? Bu karar gider veya cari bakiyeyi değiştirmez.'))return;
            const choice=select.value;const body={decision:choice.startsWith('match:')?'matched':choice,receipt_id:choice.startsWith('match:')?Number(choice.split(':')[1]):null,note:note.value};
            submit.disabled=true;feedback.textContent='Kaydediliyor…';
            try {await request('/hareket/'+row.id+'/karar',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});await open(id);}
            catch(error){feedback.textContent=error.message;submit.disabled=false;}
          });
        }
        list.appendChild(card);
      });box.appendChild(list);
    } catch(error){if(run===generation){clear(box);box.appendChild(h('p','statement-error',error.message));const retry=h('button','ghost-btn','Tekrar dene');retry.addEventListener('click',()=>open(id));box.appendChild(retry);}}
    finally{if(run===generation)box.setAttribute('aria-busy','false');}
  }
  el('statement-form').addEventListener('submit',async event=>{
    event.preventDefault();const file=el('statement-file').files[0];if(!file)return;
    if(file.size>8*1024*1024){message('Dosya en fazla 8 MB olabilir.',true);return;}
    const data=new FormData();data.append('dosya',file);data.append('tur',el('statement-kind').value);data.append('hesap',el('statement-account').value);
    const submit=el('statement-start');submit.disabled=true;message('Ekstre okunuyor… PDF işlemi birkaç dakika sürebilir.');
    try {const result=await request('',{method:'POST',body:data});active=result.id;message('Ekstre alındı. Hareketleri orijinal dosyayla karşılaştırın.');await history();await open(result.id);}
    catch(error){message(error.message,true);}finally{submit.disabled=false;}
  });
  el('statement-history').addEventListener('change',event=>{if(event.target.value)open(Number(event.target.value));});
  el('statement-refresh').addEventListener('click',()=>{history();if(active)open(active);});
  el('document-upload').addEventListener('toggle',()=>{if(el('document-upload').open)history();});
})();
