/* Management Summary: presentation only. Money and changes come from one API. */
(() => {
  'use strict';
  const root = document.querySelector('.management-summary');
  if (!root) return;
  const $ = id => document.getElementById('ms-' + id);
  const ns = 'http://www.w3.org/2000/svg';
  const colors = ['#33658a', '#779da3', '#b78d54', '#799470', '#928ca9', '#a4acb8'];
  let payload = null, loadedMonth = null, pendingMonth = null, controller = null, requestId = 0;
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function svg(tag, attrs = {}) {
    const node = document.createElementNS(ns, tag);
    Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
  }
  const number = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));
  function money(value, currency = 'TRY', digits = 2) {
    if (!number(value)) return '—';
    try { return new Intl.NumberFormat('tr-TR', { style: 'currency', currency, maximumFractionDigits: digits }).format(value); }
    catch (_) { return '—'; }
  }
  const percent = value => number(value) ? (Number(value) > 0 ? '+' : '') + new Intl.NumberFormat('tr-TR', {maximumFractionDigits: 2}).format(value) + '%' : '—';
  const count = value => Number.isInteger(value) && value >= 0 ? value.toLocaleString('tr-TR') : '—';
  function currentMonth() {
    const parts = new Intl.DateTimeFormat('en', {timeZone: 'Europe/Istanbul', year:'numeric', month:'2-digit'}).formatToParts(new Date());
    return parts.find(p => p.type === 'year').value + '-' + parts.find(p => p.type === 'month').value;
  }
  function navigate(detail) { document.dispatchEvent(new CustomEvent('management:navigate', {detail})); }
  function button(label, detail) {
    const node = el('button', 'ms-text-button', label);
    node.type = 'button'; node.addEventListener('click', () => navigate(detail));
    return node;
  }
  function empty(target, title, description) {
    const box = el('div', 'ms-empty');
    const symbol = el('span', 'ms-empty-symbol', '—'); symbol.setAttribute('aria-hidden', 'true');
    box.append(symbol, el('strong', '', title), el('p', '', description));
    target.replaceChildren(box);
  }
  const notes = {
    missing_z_days: 'Kapanmış günlerde eksik Z raporu var; ciro kısmi.',
    missing_z_identity: 'Bazı Z raporlarının kasa kimliği veya Z numarası eksik.',
    duplicate_z_reports: 'Mükerrer onaylı Z raporları nedeniyle ciro gösterilemiyor.',
    income_history_incomplete: 'Dönemin başında gelir takibi henüz başlamamış.',
    current_day_open: 'Bugün henüz kapanmadı; güncel dönem tutarı kısmi.',
    unsupported_currency: 'Para birimi uyumsuzluğu nedeniyle tutar gösterilemiyor.',
    missing_total: 'Eksik tutarlı kayıtlar var.',
    missing_opening_balance: 'Bazı açılış bakiyeleri eksik.',
    source_changed_during_read: 'Kayıtlar güncellendi. Raporu yeniden yükleyin.'
  };
  function reason(status) {
    return (status?.reason_codes || []).map(code => notes[code]).filter(Boolean).join(' ');
  }
  function table(headers, rows, label) {
    const node = el('table', 'ms-table'); node.setAttribute('aria-label', label);
    const head = el('thead'), tr = el('tr');
    headers.forEach((h, i) => { const th = el('th', i ? 'ms-numeric' : '', h); th.scope='col'; tr.append(th); });
    head.append(tr); const body = el('tbody');
    rows.forEach(values => { const row = el('tr'); values.forEach((value, i) => {
      const cell = el('td', i ? 'ms-numeric' : '');
      cell.append(value instanceof Node ? value : document.createTextNode(value));
      row.append(cell);
    }); body.append(row); });
    node.append(head, body); return node;
  }
  function renderKpis(data) {
    const target = $('kpis'); target.replaceChildren();
    const definitions = [
      ['revenue', 'CİRO', '↗', 'ms-blue', 'Onaylı Z raporları · KDV dahil'],
      ['expenses', 'ALIŞ / GİDER', '▤', 'ms-rose', 'Onaylı belgeler · Seçili dönem'],
      ['supplier_debt', 'TEDARİKÇİ BORCU', '⇄', 'ms-blue', 'Güncel kayıtlı bakiye · Ay sonu bakiyesi değil'],
      ['open_issues', 'AÇIK KONU', '!', 'ms-amber', 'Güncel kontrol konuları · Tüm dönemler']
    ];
    definitions.forEach(([key, title, icon, tone, help]) => {
      const kpi = data.kpis[key] || {}, card = el('section', 'ms-kpi');
      const symbol = el('span', 'ms-symbol ' + tone, icon); symbol.setAttribute('aria-hidden','true');
      const inner = el('div', 'ms-kpi-content'); inner.append(el('h2','',title));
      inner.append(el('div','ms-value', key === 'open_issues' ? count(kpi.count) : money(kpi.amount,kpi.currency)));
      if (key === 'open_issues') {
        inner.append(el('p',kpi.critical_count ? 'ms-negative' : 'ms-muted',count(kpi.critical_count) + ' kritik · ' + count(kpi.warning_count) + ' dikkat'));
      } else if (number(kpi.percentage_change)) {
        const up = Number(kpi.percentage_change) > 0;
        inner.append(el('p', (key === 'revenue' ? up : !up) ? 'ms-positive' : 'ms-negative', percent(kpi.percentage_change) + ' · ' + data.period.comparison_label + ' ile'));
        if (data.period.comparison_truncated) inner.append(el('small','ms-muted','Değişim eşit gün sayısıyla karşılaştırıldı.'));
      } else if (key !== 'supplier_debt') inner.append(el('p','ms-muted',number(kpi.previous_amount) && Number(kpi.previous_amount) === 0 ? 'Önceki dönem sıfır; yüzde hesaplanmıyor.' : 'Karşılaştırılabilir önceki dönem verisi yok.'));
      inner.append(el('small','ms-muted',help));
      if (kpi.quality_status) inner.append(el('p', kpi.quality_status === 'complete' ? 'ms-muted' : 'ms-inline-warning',
        {complete: 'Veri tam', partial: 'Veri kısmi', unavailable: 'Veri kullanılamıyor'}[kpi.quality_status]));
      if (key === 'revenue' && kpi.previous_status?.quality_status !== 'complete')
        inner.append(el('small','ms-muted','Önceki dönemin veri kapsamı tamamlanmadığı için değişim hesaplanmıyor.'));
      if (reason(kpi)) inner.append(el('p','ms-inline-warning',reason(kpi)));
      card.append(symbol, inner); target.append(card);
    });
  }
  function renderCategories(data) {
    const target = $('categories'), rows = data.expense_categories || [];
    if (!rows.length) return empty(target,'Gider dağılımı henüz yok',reason(data.section_status?.expense_categories) || 'Onaylı giderler bu alanda kategorileriyle görünür.');
    const layout = el('div','ms-donut-layout'), figure = el('div','ms-donut');
    const chart = svg('svg',{viewBox:'0 0 220 220',role:'img','aria-label':'Giderlerin kategori dağılımı. Tutarlar yandaki listede.'});
    chart.append(svg('circle',{cx:110,cy:110,r:85,fill:'none',stroke:'#edf0f4','stroke-width':28}));
    let offset = 0;
    rows.forEach((row,i) => {
      // Geometry only: use the backend share, never recompute a financial share.
      if (!number(row.share) || Number(row.share) <= 0) return;
      const share = Math.min(100,Number(row.share));
      chart.append(svg('circle',{cx:110,cy:110,r:85,fill:'none',stroke:colors[i%colors.length],'stroke-width':28,pathLength:100,
        'stroke-dasharray':share+' '+(100-share),'stroke-dashoffset':-offset,transform:'rotate(-90 110 110)'}));
      offset += share;
    });
    const center = el('div','ms-donut-center'); center.append(el('strong','',money(data.kpis.expenses.amount,data.kpis.expenses.currency)),el('small','ms-muted','Toplam gider'));
    figure.append(chart,center);
    const legend = el('ul','ms-legend');
    rows.forEach((row,i) => {
      const item = el('li'), dot = el('span','ms-dot'); dot.style.background=colors[i%colors.length]; dot.setAttribute('aria-hidden','true');
      item.append(dot,el('span','ms-category-name',row.category),el('strong','',money(row.amount,row.currency)),
        el('span','ms-muted',number(row.share) ? percent(row.share).replace('+','') : '—'));
      legend.append(item);
    });
    layout.append(figure,legend); target.replaceChildren(layout);
  }
  function renderAlerts(data) {
    const target=$('alerts'), rows=[...(data.alerts || [])].sort((a,b)=>({critical:0,warning:1,info:2}[a.severity]??2)-({critical:0,warning:1,info:2}[b.severity]??2));
    if (!rows.length) return empty(target,'Şu an listelenen bir kontrol konusu yok','Bu görünüm yalnızca sistemdeki mevcut kontrolleri kapsar.');
    target.replaceChildren();
    rows.forEach(row=>{
      const item=el('div','ms-alert'), symbol=el('span','ms-symbol '+(row.severity==='critical'?'ms-rose':row.severity==='warning'?'ms-amber':'ms-blue'), row.severity==='info'?'i':'!');
      symbol.setAttribute('aria-hidden','true');
      item.classList.add(row.severity==='critical'?'ms-alert-critical':row.severity==='info'?'ms-alert-info':'ms-alert-warning');
      const info=el('div','ms-alert-text'); info.append(
        el('span','ms-severity',row.severity==='critical'?'KRİTİK':row.severity==='info'?'BİLGİ':'KONTROL GEREKİYOR'),
        el('strong','',row.title),el('p','',row.description));
      if (row.monetary_impact && number(row.monetary_impact.amount)) info.append(el('strong','ms-impact',money(row.monetary_impact.amount,row.monetary_impact.currency)));
      item.append(symbol,info);
      const id=Number(row.entity_id);
      let detail=null;
      if (row.entity_type==='supplier' && Number.isInteger(id) && id>0) detail={tab:'ledger',supplierId:id};
      if (row.entity_type==='receipt' && Number.isInteger(id) && id>0) detail={receiptId:id};
      if (row.entity_type==='bank_report') detail={tab:'finance'};
      if (row.entity_type==='income_report') detail={tab:'income'};
      if (detail && row.action_hint) item.append(button(row.action_hint,detail));
      target.append(item);
    });
    target.append(el('p','ms-note','Banka eşleştirme bekleyenleri, belgesiz gider anlamına gelmez.'));
  }
  function renderVariance(data) {
    const target=$('variance'), rows=data.variance || [];
    $('comparison').textContent = data.period.start_date + ' – ' + data.period.current_comparison_end_date + ' / ' + data.period.comparison_label;
    if (!rows.length) return empty(target,'Dönem değişimi henüz yok',reason(data.section_status?.variance) || 'Karşılaştırılabilir kategori kayıtları burada gösterilir.');
    const maximum=Math.max(...rows.map(r=>Math.abs(Number(r.absolute_change)||0)),1);
    target.replaceChildren();
    rows.forEach(row=>{
      const item=el('div','ms-variance-row'), value=Number(row.absolute_change);
      const head=el('div','ms-variance-label'); head.append(el('span','',row.category),el('strong',value>0?'ms-negative':'ms-positive',(value>0?'+':'')+money(row.absolute_change,row.currency)));
      const track=el('div','ms-variance-track'), bar=el('span',value>=0?'ms-bar-up':'ms-bar-down');
      bar.style.width=(Math.abs(value)/maximum*50)+'%'; track.append(bar); track.setAttribute('aria-hidden','true');
      item.append(head,track,el('small','ms-muted',money(row.previous_amount,row.currency)+' → '+money(row.current_amount,row.currency)+' · '+percent(row.percentage_change)));
      target.append(item);
    });
    target.append(el('p','ms-note','Kategori tutar değişimi; tek başına fiyat artışının nedeni değildir.'));
  }
  function renderSuppliers(data) {
    const target=$('suppliers'), rows=data.supplier_summary || [];
    if (!rows.length) return empty(target,'Henüz tedarikçi hesabı yok','Kayıtlı hesaplar burada görünür.');
    const records=rows.map(row=>{
      const name=button(row.supplier_name,{tab:'ledger',supplierId:row.supplier_id});
      const badge=el('span','ms-badge '+(row.status==='ready'?'ms-good':'ms-caution'),row.status==='ready'?'Kayıtlı':row.status==='unavailable'?'Belirsiz':'Kontrol');
      badge.title=(row.warnings || []).map(w=>({missing_opening_balance:'Açılış bakiyesi eksik',stale_payment_information:'Ödeme bilgisi güncel olmayabilir',duplicate_suspects:'Mükerrer şüphesi',unsupported_currency:'Para birimi uyumsuz',missing_total:'Tutar eksik'}[w] || 'Hesabı kontrol edin')).join(' · ');
      // A visible status remains available without hover.
      return [name,money(row.purchases,row.currency),money(row.payments,row.currency),money(row.balance,row.currency),badge];
    });
    target.replaceChildren(table(['Tedarikçi','Dönem alış','Ödenen','Bakiye','Durum'],records,'Tedarikçi alış, ödeme ve güncel bakiyeleri'));
  }
  function renderPrices(data) {
    const target=$('prices'), rows=data.price_changes || [];
    if (!rows.length) return empty(target,'Karşılaştırılabilir fiyat değişimi yok','Aynı birim ve para biriminde iki uygun onaylı alış bulunduğunda karşılaştırma burada görünür.');
    target.replaceChildren();
    rows.forEach(row=>{
      const item=el('div','ms-price'), symbol=el('span','ms-product-mark',(row.product_name || 'Ü').slice(0,2).toLocaleUpperCase('tr'));
      symbol.setAttribute('aria-hidden','true');
      const info=el('div'); info.append(el('strong','',row.product_name),el('p','',money(row.previous_price,row.currency)+' → '+money(row.current_price,row.currency)+' / '+row.unit),
        el('small','ms-muted',row.supplier_name),el('small','ms-muted',row.previous_date+' → '+row.current_date));
      const change=el('strong',Number(row.percentage_change)>0?'ms-negative':'ms-positive',percent(row.percentage_change));
      item.append(symbol,info,change); target.append(item);
    });
  }
  function renderTrend(data) {
    const target=$('trend'), rows=data.trend || [];
    if (!rows.length) return empty(target,'Trend için henüz veri yok','Onaylı aylık kayıtlar burada görünür.');
    target.replaceChildren();
    const values=rows.flatMap(row=>[row.revenue,row.expenses]).filter(number).map(Number);
    const legend=el('div','ms-trend-legend');
    [['Ciro','#397bb5'],['Gider','#ce7377']].forEach(([label,color])=>{
      const item=el('span'),dot=el('span','ms-dot');dot.style.background=color;
      item.append(dot,document.createTextNode(label));legend.append(item);
    });
    target.append(legend);
    if (values.length) {
      const max=Math.max(...values,1), min=Math.min(...values,0), span=max-min;
      const chart=svg('svg',{viewBox:'0 0 660 230',role:'img','aria-label':'Aylık ciro ve gider trendi. Kesin değerler aşağıdaki tabloda.'});
      const x=i=>60+i*(570/Math.max(rows.length-1,1)), y=v=>180-(Number(v)-min)/span*150;
      for(let i=0;i<4;i++) {
        const py=30+i*50;
        chart.append(svg('line',{x1:60,x2:630,y1:py,y2:py,stroke:'#e7ebf0','stroke-dasharray':'3 4'}));
      }
      [['revenue','#397bb5'],['expenses','#ce7377']].forEach(([field,color])=>{
        let path='',connected=false;
        rows.forEach((row,i)=>{
          if (!number(row[field])) { connected=false; return; }
          path+=(connected?'L':'M')+x(i)+' '+y(row[field])+' '; connected=true;
          chart.append(svg('circle',{cx:x(i),cy:y(row[field]),r:3.5,fill:color}));
        });
        chart.prepend(svg('path',{d:path,fill:'none',stroke:color,'stroke-width':2.5}));
      });
      rows.forEach((row,i)=>{const text=svg('text',{x:x(i),y:211,'text-anchor':'middle',fill:'#64748b','font-size':12});text.textContent=row.period;chart.append(text);});
      target.append(chart);
    } else target.append(el('p','ms-empty','Bu altı aylık dönemde henüz onaylı gelir veya gider kaydı yok.'));
    const wrap=el('div','ms-table-scroll'); wrap.tabIndex=0;wrap.setAttribute('role','region');wrap.setAttribute('aria-label','Aylık trend değerleri');
    wrap.append(table(['Ay','Ciro','Gider','Ciro verisi'],rows.map(row=>[
      row.period+(row.is_partial?' (devam ediyor)':''),money(row.revenue,row.currency),money(row.expenses,row.currency),
      {complete:'Tam',partial:'Kısmi',unavailable:'Kullanılamıyor'}[row.revenue_status?.quality_status] || '—'
    ]),'Aylık ciro ve gider değerleri'));
    if (rows.some(row => row.revenue_status?.quality_status === 'partial'))
      target.append(el('p','ms-inline-warning','Bazı ayların ciro verisi kısmi. Eksik günler veya rapor kimlikleri nedeniyle aylar doğrudan karşılaştırılamayabilir.'));
    const details=el('details','ms-values'), summary=el('summary','','Aylık değerleri göster');
    details.append(summary,wrap);
    details.addEventListener('toggle',()=>{summary.textContent=details.open?'Aylık değerleri gizle':'Aylık değerleri göster';});
    target.append(details,el('p','ms-note','—: Kayıt yok veya tutar hesaplanamıyor. Eksik dönemler sıfır olarak çizilmez.'));
  }
  function renderQuality(data) {
    const target=$('quality'), q=data.data_quality || {};
    const definitions=[['approved_documents','Onaylı belge','Seçili dönem'],['pending_documents','Bekleyen belge','Tüm dönemler'],
      ['duplicate_suspects','Mükerrer şüphesi','Kontrol gerektiren kayıt'],
      ['unmatched_bank_movements','Ekstre kararı bekleyen','Ham hareket sayısı · Tüm dönemler'],
      ['supplier_opening_balance_warnings','Açılış bakiyesi eksik','Mevcut tedarikçi hesapları']];
    target.replaceChildren();
    definitions.forEach(([key,label,hint],i)=>{
      const row=el('div','ms-quality-row'), dot=el('span','ms-quality-mark '+(i===0?'ms-good':q[key]>0?'ms-caution':''),i===0?'✓':'·');
      dot.setAttribute('aria-hidden','true'); const text=el('div');text.append(el('span','',label),el('small','ms-muted',hint));
      row.append(dot,text,el('strong','',count(q[key])));target.append(row);
    });
    target.append(el('p','ms-note','Bu göstergeler bir güven puanı değildir. Banka sınıflandırması hesap seçimi gerektirir; kapsam tüm kontrolleri içermez.'));
  }
  function render(data) {
    if (!data || data.schema_version!==1 || !data.period || !data.kpis || !data.data_quality) throw new Error('contract');
    renderKpis(data); renderCategories(data); renderAlerts(data); renderVariance(data);
    renderSuppliers(data); renderPrices(data); renderTrend(data); renderQuality(data);
    root.querySelectorAll('.ms-period-label').forEach(node=>node.textContent=data.period.label);
    $('empty').hidden=!(data.kpis.expenses.availability==='empty' && data.kpis.revenue.availability==='empty');
    const date=new Date(data.generated_at);
    $('updated').textContent=Number.isNaN(date.getTime())?'Son güncelleme bilgisi yok.':'Son güncelleme: '+new Intl.DateTimeFormat('tr-TR',{dateStyle:'medium',timeStyle:'short',timeZone:data.period.timezone || 'Europe/Istanbul'}).format(date);
  }
  function skeleton() {
    $('kpis').replaceChildren();
    for(let i=0;i<4;i++) $('kpis').append(el('div','ms-kpi ms-skeleton'));
    ['categories','alerts','variance','suppliers','prices','trend','quality'].forEach(id=>{
      const node=el('div','ms-skeleton ms-placeholder');node.setAttribute('aria-hidden','true');$(id).replaceChildren(node);
    });
  }
  async function load(force=false) {
    const month=$('month').value;
    if (!/^\d{4}-\d{2}$/.test(month)) { $('month').setCustomValidity('Bir ay seçin.');$('month').reportValidity();return; }
    $('month').setCustomValidity('');
    if (!force && payload && loadedMonth===month) return;
    if (!force && pendingMonth===month) return;
    if (controller) controller.abort();
    controller=new AbortController();pendingMonth=month;const id=++requestId;
    $('error').hidden=true;$('empty').hidden=true;$('loading').hidden=false;
    $('body').hidden=false;$('body').setAttribute('aria-busy','true');$('print').disabled=true;
    skeleton();
    try {
      const response=await fetch('/panel/api/management-summary?month='+encodeURIComponent(month),{headers:{Accept:'application/json'},signal:controller.signal,cache:'no-store'});
      if (!response.ok) { const error=new Error('request');error.status=response.status;throw error; }
      const data=await response.json();
      if (id!==requestId) return;
      render(data);payload=data;loadedMonth=month;$('print').disabled=false;
    } catch(error) {
      if(error.name==='AbortError' || id!==requestId) return;
      payload=null;loadedMonth=null;$('body').hidden=true;$('error').hidden=false;
      $('updated').textContent='Güncel veriler alınamadı.';
      $('error-note').textContent=error.status===403?'Bu raporu yalnızca işletme sahibi görüntüleyebilir.':error.status===401?'Oturumunuz sona ermiş olabilir. Yeniden giriş yapın.':'Lütfen bağlantınızı kontrol edip tekrar deneyin.';
    } finally {if(id===requestId){pendingMonth=null;$('loading').hidden=true;$('body').setAttribute('aria-busy','false');}}
  }
  $('month').value=currentMonth();$('month').max=currentMonth();
  $('month').addEventListener('change',()=>load());
  $('current').addEventListener('click',()=>{$('month').value=currentMonth();load(true);});
  $('retry').addEventListener('click',()=>load(true));
  $('print').addEventListener('click',()=>{if(payload)window.print();});
  let valuesWereOpen=false;
  window.addEventListener('beforeprint',()=>{
    const details=root.querySelector('.ms-values');
    if(!root.hidden && details){valuesWereOpen=details.open;details.open=true;}
  });
  window.addEventListener('afterprint',()=>{
    const details=root.querySelector('.ms-values');
    if(details)details.open=valuesWereOpen;
  });
  root.querySelectorAll('[data-ms-go]').forEach(node=>node.addEventListener('click',()=>navigate({tab:node.dataset.msGo})));
  document.addEventListener('management:open',()=>load());
})();
