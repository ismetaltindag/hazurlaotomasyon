/* HAZ Gider Paneli — grafikler elle çizilir, dış kütüphane yok.
 *
 * İki kural her yerde geçerli:
 *   1. Etiketler veriden gelir ve DOM'a **textContent** ile girer; innerHTML
 *      ile string birleştirme yok (tedarikçi adı fişten okunmuş, güvenilmez).
 *   2. Tooltip hiçbir değeri tek başına taşımaz — her kartın tablo ikizi var,
 *      yani fareyle gezmeden de her sayıya ulaşılır.
 */
'use strict';

const SVG_NS = 'http://www.w3.org/2000/svg';
const THEME_KEY = 'haz-panel-theme-v2';

/* Silme onay metni. Sunucudaki `routes.CLEANUP_CONFIRM` ile birebir aynı
   olmalı; buradaki kontrol yalnızca kullanıcıya anında geri bildirim için,
   asıl doğrulama sunucuda. */
const CLEANUP_CONFIRM = 'SILMEYI ONAYLIYORUM';

const state = {
  period: 'this_month',
  tab: 'dashboard',
  dashboard: null,      // Özet sekmesi (dönemden bağımsız)
  data: null,           // Giderler sekmesi
  inbox: null,          // Karar bekleyen fişler (dönemden bağımsız)
  suppliers: null,      // Tedarikçiler sekmesi
  products: null,       // Ürünler sekmesi
  recipes: null,        // Reçeteler sekmesi
  incomes: null,        // Gelirler sekmesi
  cleanup: null,        // Arşivle ve temizle (admin)
  curation: null,       // Düzeltme kuyruğu (kategori + malzeme)
  recipeImport: null,   // Excel içe aktarma durumu
  staff: null,          // Personel listesi (yalnızca admin)
  ledger: null,         // Cari: tedarikçi bakiyeleri
  ledgerDetail: null,   // Açık ekstre (tek tedarikçi)
  // Özet'ten inilen kova: {key, label, ids}. Boşsa kuyruk tam görünür.
  inboxFilter: null,
  // Dönem düğmeleri sunucunun listesiyle bir kez hizalanır.
  periodOptionsSynced: false,
  views: {
    months: 'chart',
    suppliers: 'chart',
    payments: 'chart',
    'product-spend': 'chart',
    trend: 'chart',
    'income-days': 'chart',
  },
};

// Dönem seçicisi bu sekmelerde anlamsız: sayıları mutlak ya da dönemden
// bağımsız. Filtre çubuğunu göstermek "bu sayı seçili döneme ait" yanılgısı
// üretirdi.
const PERIODLESS_TABS = ['dashboard', 'staff', 'ledger', 'expenses', 'incomes'];

// Sekme -> (endpoint, state alanı). Yeni modül eklemek buraya bir satır.
const TABS = {
  dashboard: { url: '/panel/api/management/today', key: 'dashboard', periodless: true },
  expenses: { url: '/panel/api/ozet', key: 'data' },
  suppliers: { url: '/panel/api/tedarikciler', key: 'suppliers' },
  products: { url: '/panel/api/urunler', key: 'products' },
  recipes: { url: '/panel/api/receteler/calisma', key: 'recipes' },
  incomes: { url: '/panel/api/gelirler', key: 'incomes' },
  staff: { url: '/panel/api/personel', key: 'staff', periodless: true },
  ledger: { url: '/panel/api/cari', key: 'ledger', periodless: true },
};

/* --------------------------------------------------------------------- */
/* Küçük yardımcılar                                                      */
/* --------------------------------------------------------------------- */
function h(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function svg(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const key in attrs) node.setAttribute(key, String(attrs[key]));
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function trimNum(value) {
  const rounded = Math.round(value * 10) / 10;
  const text = Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
  return text.replace('.', ',');
}

/** Eksen etiketi: 12500 -> "12,5B", 3400000 -> "3,4M" */
function compact(value) {
  const abs = Math.abs(value);
  if (abs >= 1e6) return trimNum(value / 1e6) + 'M';
  if (abs >= 1e3) return trimNum(value / 1e3) + 'B';
  return trimNum(value);
}

/* Yüzde TR biçiminde: işaret ÖNDE ("%30", "30%" değil).
   Sunucu tarafındaki metinler ("harcamanın %35'i") baştan böyleydi; JS'te
   sonda olması aynı ekranda iki farklı biçim gösteriyordu. */
function pct(value) {
  return '%' + trimNum(value);
}

/** Eksen üst sınırını okunur bir yuvarlak sayıya çeker. */
function niceMax(value) {
  if (!(value > 0)) return 1;
  const magnitude = Math.pow(10, Math.floor(Math.log10(value)));
  const n = value / magnitude;
  const step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10;
  return step * magnitude;
}

/** "Ağustos 2026" -> "Ağu 26"; eksende yer açar, tooltip tam adı gösterir. */
function shortMonth(label) {
  const match = /^(\S+)\s+(\d{4})$/.exec(label);
  if (!match) return label.length > 10 ? label.slice(0, 9) + '…' : label;
  return match[1].slice(0, 3) + ' ' + match[2].slice(2);
}

function seriesVar(slot) {
  return 'var(--series-' + slot + ')';
}

/* --------------------------------------------------------------------- */
/* Tooltip                                                                */
/* --------------------------------------------------------------------- */
const tooltip = {
  node: null,

  init() {
    this.node = document.getElementById('tooltip');
  },

  /** rows: [{name, value, meta, color}] — değer güçlü, ad ikincil. */
  show(event, rows) {
    clear(this.node);
    rows.forEach((row) => {
      const nameLine = h('div', 'tt-name');
      if (row.color) {
        const key = h('span', 'tt-key');
        key.style.background = row.color;
        nameLine.appendChild(key);
      }
      nameLine.appendChild(document.createTextNode(row.name));
      this.node.appendChild(nameLine);
      this.node.appendChild(h('div', 'tt-value', row.value));
      if (row.meta) this.node.appendChild(h('div', 'tt-meta', row.meta));
    });
    this.node.hidden = false;
    this.move(event);
  },

  move(event) {
    if (this.node.hidden) return;
    const box = this.node.getBoundingClientRect();
    const point = event.touches ? event.touches[0] : event;
    let x = (point.clientX || 0) + 14;
    let y = (point.clientY || 0) + 14;
    if (x + box.width > window.innerWidth - 8) x = (point.clientX || 0) - box.width - 14;
    if (y + box.height > window.innerHeight - 8) y = (point.clientY || 0) - box.height - 14;
    this.node.style.left = Math.max(8, x) + 'px';
    this.node.style.top = Math.max(8, y) + 'px';
  },

  /** Klavye odağında fare koordinatı yok — hedefin kendi konumunu kullanırız. */
  showAt(element, rows) {
    const box = element.getBoundingClientRect();
    this.show({ clientX: box.left + box.width / 2, clientY: box.top }, rows);
  },

  hide() {
    this.node.hidden = true;
  },
};

/** Bir işaretin tooltip'ini fare + klavye için birlikte bağlar. */
function bindTooltip(element, rowsFn) {
  element.addEventListener('pointerenter', (e) => tooltip.show(e, rowsFn()));
  element.addEventListener('pointermove', (e) => tooltip.move(e));
  element.addEventListener('pointerleave', () => tooltip.hide());
  element.addEventListener('focus', () => tooltip.showAt(element, rowsFn()));
  element.addEventListener('blur', () => tooltip.hide());
}

/* --------------------------------------------------------------------- */
/* Tablo kurucu (her grafiğin ikizi)                                      */
/* --------------------------------------------------------------------- */
/**
 * @param columns [{title, num?, render(row) -> string, key?(row) -> renk}]
 * @param footer  [{text, num?}] veya null
 */
/** `onRowClick` verilirse satırlar tıklanabilir olur (klavyeyle de: satır
 *  odaklanabilir ve Enter/Space aynı işi yapar — fare zorunluluğu olmaz). */
function buildTable(columns, rows, footer, onRowClick) {
  const table = h('table', 'viz-table');

  const thead = h('thead');
  const headRow = h('tr');
  columns.forEach((col) => {
    const th = h('th', col.num ? 'num' : null, col.title);
    th.scope = 'col';
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = h('tbody');
  rows.forEach((row) => {
    const tr = h('tr');
    columns.forEach((col) => {
      const td = h('td', col.num ? 'num' : null);
      if (col.key) {
        const key = h('span', 'key');
        key.style.background = col.key(row);
        td.appendChild(key);
      }
      const rendered = col.render(row);
      td.appendChild(rendered instanceof Node ? rendered : document.createTextNode(rendered));
      tr.appendChild(td);
    });
    if (onRowClick) {
      tr.classList.add('is-clickable');
      tr.tabIndex = 0;
      tr.addEventListener('click', () => onRowClick(row));
      tr.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onRowClick(row);
        }
      });
    }
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);

  if (footer) {
    const tfoot = h('tfoot');
    const tr = h('tr');
    footer.forEach((cell) => tr.appendChild(h('td', cell.num ? 'num' : null, cell.text)));
    tfoot.appendChild(tr);
    table.appendChild(tfoot);
  }
  return table;
}

/* --------------------------------------------------------------------- */
/* Kolon grafiği — aya göre gider (tek seri, legend gerekmez)              */
/* --------------------------------------------------------------------- */
function renderMonthChart(container, items) {
  clear(container);

  if (items.length < 2) {
    container.appendChild(
      h(
        'p',
        'empty-note',
        items.length === 0
          ? 'Bu dönemde onaylanmış kayıt yok.'
          : 'Tek bir aya ait veri var — eğilim grafiği için en az iki ay gerekiyor. Tutar yukarıdaki toplamda ve Tablo görünümünde.'
      )
    );
    return;
  }

  const width = Math.max(280, container.clientWidth || 640);
  const margin = { top: 30, right: 12, bottom: 34, left: 60 };
  const plotH = 200;
  const height = plotH + margin.top + margin.bottom;
  const plotW = width - margin.left - margin.right;

  const values = items.map((item) => item.amount.value);
  const max = niceMax(Math.max.apply(null, values));
  const maxIndex = values.indexOf(Math.max.apply(null, values));

  const y = (value) => margin.top + plotH - (value / max) * plotH;
  const band = plotW / items.length;
  const barW = Math.max(4, Math.min(24, band - 10));

  const root = svg('svg', {
    class: 'chart-svg',
    viewBox: '0 0 ' + width + ' ' + height,
    height: height,
    role: 'img',
    'aria-label': 'Aya göre onaylanmış gider tutarları',
  });

  // Izgara + y ekseni: düz saç teli çizgiler, kesikli değil.
  const TICKS = 4;
  for (let i = 0; i <= TICKS; i++) {
    const value = (max / TICKS) * i;
    const yy = y(value);
    root.appendChild(
      svg('line', { class: 'chart-grid', x1: margin.left, x2: margin.left + plotW, y1: yy, y2: yy })
    );
    const label = svg('text', {
      class: 'chart-tick',
      x: margin.left - 8,
      y: yy + 4,
      'text-anchor': 'end',
    });
    label.textContent = compact(value);
    root.appendChild(label);
  }

  // Taban çizgisi
  root.appendChild(
    svg('line', {
      class: 'chart-axis',
      x1: margin.left,
      x2: margin.left + plotW,
      y1: margin.top + plotH,
      y2: margin.top + plotH,
    })
  );

  // X etiketleri sığmıyorsa atlanarak yazılır — üst üste binmesine izin yok.
  const everyNth = Math.max(1, Math.ceil(42 / band));

  items.forEach((item, index) => {
    const cx = margin.left + band * index + band / 2;
    const top = y(item.amount.value);
    const barH = margin.top + plotH - top;

    // Hit alanı bandın tamamı: 8px'lik bir çubuğa nişan almak gerekmiyor.
    const hit = svg('rect', {
      class: 'chart-hit',
      x: margin.left + band * index,
      y: margin.top,
      width: band,
      height: plotH,
      tabindex: '0',
      'aria-label': item.label + ': ' + item.amount.text + ', ' + item.count + ' kayıt',
    });
    root.appendChild(hit);

    // Veri ucu 4px yuvarlak, tabanda köşeli.
    const r = Math.min(4, barW / 2, Math.max(0, barH));
    const x0 = cx - barW / 2;
    const bottom = margin.top + plotH;
    const bar = svg('path', {
      class: 'chart-bar',
      d:
        'M' + x0 + ',' + bottom +
        ' L' + x0 + ',' + (top + r) +
        ' Q' + x0 + ',' + top + ' ' + (x0 + r) + ',' + top +
        ' L' + (x0 + barW - r) + ',' + top +
        ' Q' + (x0 + barW) + ',' + top + ' ' + (x0 + barW) + ',' + (top + r) +
        ' L' + (x0 + barW) + ',' + bottom + ' Z',
    });
    root.appendChild(bar);

    bindTooltip(hit, () => [
      { name: item.label, value: item.amount.text, meta: item.count + ' kayıt' },
    ]);

    if (index % everyNth === 0) {
      const xLabel = svg('text', {
        class: 'chart-xlabel',
        x: cx,
        y: bottom + 18,
        'text-anchor': 'middle',
      });
      xLabel.textContent = shortMonth(item.label);
      root.appendChild(xLabel);
    }

    // Seçici doğrudan etiket: yalnızca en yüksek ay. Her çubuğa sayı yazmak
    // okunmayan bir gürültü olurdu; kalanı eksen ve tooltip taşıyor.
    if (index === maxIndex) {
      const value = svg('text', {
        class: 'chart-datalabel',
        x: cx,
        y: Math.max(14, top - 8),
        'text-anchor': 'middle',
      });
      value.textContent = compact(item.amount.value);
      root.appendChild(value);
    }
  });

  container.appendChild(root);
}

/* --------------------------------------------------------------------- */
/* Yatay çubuklar — tedarikçi                                             */
/* --------------------------------------------------------------------- */
function renderSupplierBars(container, items, options) {
  const opts = options || {};
  const countLabel = opts.countLabel || 'kayıt';
  const showShare = opts.showShare !== false;

  clear(container);
  if (!items.length) {
    container.appendChild(h('p', 'empty-note', 'Bu dönemde onaylanmış kayıt yok.'));
    return;
  }

  const max = Math.max.apply(null, items.map((item) => item.amount.value)) || 1;
  const wrap = h('div', 'bars');

  items.forEach((item) => {
    const row = h('div', 'bar-row');

    const label = h('span', 'bar-label', item.label);
    label.title = item.label;
    row.appendChild(label);

    const track = h('div', 'bar-track');
    const fill = h('div', 'bar-fill');
    fill.style.width = Math.max(2, (item.amount.value / max) * 100) + '%';
    track.appendChild(fill);
    row.appendChild(track);

    // Değer çubuğun *içinde* değil, kendi sütununda. Çubuğun peşine takılırsa
    // en uzun çubukta (genişlik %100) karttan taşıp kırpılıyor; ayrı sütunda
    // hem kırpılmıyor hem de rakamlar alt alta hizalanıp karşılaştırılabiliyor.
    row.appendChild(h('span', 'bar-value', item.amount.text));

    const meta =
      item.count + ' ' + countLabel +
      (showShare ? ' · dönemin ' + pct(item.share) + "'i" : '');
    row.tabIndex = 0;
    row.setAttribute('aria-label', item.label + ': ' + item.amount.text + ', ' + meta);
    bindTooltip(row, () => [
      {
        name: item.label,
        value: item.amount.text,
        meta: meta,
        color: 'var(--series-1)',
      },
    ]);

    wrap.appendChild(row);
  });

  container.appendChild(wrap);
}

/* --------------------------------------------------------------------- */
/* Yığın çubuk + legend — ödeme şekli                                     */
/* --------------------------------------------------------------------- */
function renderPaymentStack(container, items) {
  clear(container);
  if (!items.length) {
    container.appendChild(h('p', 'empty-note', 'Bu dönemde onaylanmış kayıt yok.'));
    return;
  }

  const stack = h('div', 'stack');
  stack.setAttribute('role', 'img');
  stack.setAttribute('aria-label', 'Ödeme şekline göre dağılım');

  items.forEach((item) => {
    const seg = h('div', 'stack-seg');
    seg.style.background = seriesVar(item.slot);
    seg.style.flex = item.amount.value + ' 0 0px';
    bindTooltip(seg, () => [
      {
        name: item.label,
        value: item.amount.text,
        meta: item.count + ' kayıt · ' + pct(item.share),
        color: seriesVar(item.slot),
      },
    ]);
    stack.appendChild(seg);
  });
  container.appendChild(stack);

  // Legend her zaman var: kimlik hiçbir zaman yalnızca renkte durmaz.
  const legend = h('ul', 'legend');
  items.forEach((item) => {
    const li = h('li', 'legend-item');
    const swatch = h('span', 'legend-swatch');
    swatch.style.background = seriesVar(item.slot);
    li.appendChild(swatch);
    li.appendChild(h('span', 'legend-name', item.label));

    const value = h('span', 'legend-value', item.amount.text);
    value.appendChild(h('span', 'legend-share', pct(item.share)));
    li.appendChild(value);
    legend.appendChild(li);
  });
  container.appendChild(legend);
}

/* --------------------------------------------------------------------- */
/* Render                                                                 */
/* --------------------------------------------------------------------- */
const groupColumns = (firstTitle, colorFn) => [
  {
    title: firstTitle,
    render: (row) => row.label,
    key: colorFn,
  },
  { title: 'Kayıt', num: true, render: (row) => String(row.count) },
  { title: 'Tutar', num: true, render: (row) => row.amount.text },
  { title: 'Pay', num: true, render: (row) => pct(row.share) },
];

function cardSlot(card, slot) {
  return document.querySelector('[data-card="' + card + '"] [data-slot="' + slot + '"]');
}

function renderGroupTable(card, firstTitle, items, colorFn) {
  const total = items.reduce((sum, item) => sum + item.amount.value, 0);
  const footer = [
    { text: 'Toplam' },
    { text: String(items.reduce((sum, item) => sum + item.count, 0)), num: true },
    { text: state.data ? state.data.totals.total.text : '', num: true },
    { text: total ? '100,0%' : '—', num: true },
  ];
  const slot = cardSlot(card, 'table');
  clear(slot);
  slot.appendChild(buildTable(groupColumns(firstTitle, colorFn), items, items.length ? footer : null));
}

function renderRecordsTable(data) {
  const columns = [
    { title: 'Fiş', num: true, render: (r) => String(r.receipt_id) },
    { title: 'Tarih', render: (r) => r.date_text },
    { title: 'Tedarikçi', render: (r) => r.supplier },
    { title: 'Belge No', render: (r) => r.document_number },
    { title: 'Tip', render: (r) => r.document_type },
    { title: 'Kategori', render: (r) => r.category },
    { title: 'Ara toplam', num: true, render: (r) => r.subtotal.text },
    { title: 'KDV', num: true, render: (r) => r.vat.text },
    { title: 'Toplam', num: true, render: (r) => r.total.text },
    { title: 'Ödeme', render: (r) => r.payment },
    { title: 'Personel', render: (r) => r.uploader },
  ];
  const slot = cardSlot('records', 'table');
  clear(slot);
  slot.appendChild(
    buildTable(columns, data.rows, null, (row) => openDetail(row.receipt_id))
  );

  const note = document.querySelector('[data-card="records"] [data-slot="note"]');
  note.textContent = data.rows_truncated
    ? data.rows.length +
      ' satır gösteriliyor; ' +
      data.rows_truncated +
      ' satır tabloya sığmadı. Tamamı için Telegram\'dan /rapor ile Excel alın.'
    : data.rows.length + ' satır · satıra tıklayınca fiş açılır';
}

function render(data) {
  state.data = data;

  // Dönem listesinin kaynağı sunucu (report.PERIOD_LABELS) — açılışta
  // yazılan liste yalnızca ilk boyama için.
  if (!state.periodOptionsSynced) {
    buildPeriodButtons(data.period.options);
    state.periodOptionsSynced = true;
  }

  document.getElementById('period-label').textContent = data.period.label;
  document.getElementById('hero-value').textContent = data.totals.total.text;
  document.getElementById('hero-meta').textContent =
    data.period.label +
    ' · ' +
    data.totals.count +
    ' onaylanmış kayıt · ' +
    data.totals.supplier_count +
    ' tedarikçi';

  document.getElementById('tile-count').textContent = String(data.totals.count);
  document.getElementById('tile-subtotal').textContent = data.totals.subtotal.text;
  document.getElementById('tile-vat').textContent = data.totals.vat.text;
  document.getElementById('tile-average').textContent = data.totals.average.text;

  renderMonthChart(cardSlot('months', 'chart'), data.by_month);
  renderGroupTable('months', 'Ay', data.by_month, null);

  renderSupplierBars(cardSlot('suppliers', 'chart'), data.by_supplier.items);
  renderGroupTable('suppliers', 'Tedarikçi', data.by_supplier.items, () => 'var(--series-1)');
  document.querySelector('[data-card="suppliers"] [data-slot="note"]').textContent =
    data.by_supplier.folded
      ? 'İlk 8 tedarikçi ayrı, kalan ' + data.by_supplier.folded + ' tedarikçi "Diğer"de toplandı.'
      : '';

  renderPaymentStack(cardSlot('payments', 'chart'), data.by_payment);
  renderGroupTable('payments', 'Ödeme şekli', data.by_payment, (row) => seriesVar(row.slot));

  renderGroupTable('categories', 'Kategori', data.by_category, null);

  renderRecordsTable(data);
}

/* --------------------------------------------------------------------- */
/* Tedarikçiler sekmesi                                                   */
/* --------------------------------------------------------------------- */
function renderSuppliers(data) {
  state.suppliers = data;

  const queue = document.querySelector('[data-card="merge-queue"]');
  const list = cardSlot('merge-queue', 'list');
  clear(list);
  queue.hidden = data.pending_merges.length === 0;
  data.pending_merges.forEach((item) => {
    const row = h('div', 'merge-row');
    row.appendChild(h('span', 'merge-score', '%' + item.score));
    const names = h('div', 'merge-names');
    names.appendChild(h('div', 'merge-name', item.source));
    names.appendChild(h('div', 'merge-vs', 'ile'));
    names.appendChild(h('div', 'merge-name', item.candidate));
    row.appendChild(names);

    /* Karar burada verilebiliyor. Telegram'daki fiş mesajı aylar önce
       kaybolmuş olabilir; kararın oraya bağlı kalması soruların süresiz
       beklemesi demekti (bu iki soru 6 Ağustos'tan beri bekliyordu). */
    const actions = h('div', 'merge-actions');
    const same = h('button', 'primary-btn small', 'Aynı firma');
    same.type = 'button';
    same.addEventListener('click', () => {
      same.disabled = true;
      decideMerge(item.id, true);
    });
    const apart = h('button', 'ghost-btn small', 'Ayrı firma');
    apart.type = 'button';
    apart.addEventListener('click', () => {
      apart.disabled = true;
      decideMerge(item.id, false);
    });
    actions.appendChild(same);
    actions.appendChild(apart);
    row.appendChild(actions);

    list.appendChild(row);
  });

  const columns = [
    { title: 'Tedarikçi', render: (r) => r.name },
    { title: 'Vergi no', render: (r) => r.tax_number || '—' },
    { title: 'Yazım', num: true, render: (r) => String(r.aliases + 1) },
    { title: 'Kayıt', num: true, render: (r) => String(r.count) },
    { title: 'Tutar', num: true, render: (r) => r.amount.text },
    { title: 'Pay', num: true, render: (r) => pct(r.share) },
  ];
  const slot = cardSlot('supplier-list', 'table');
  clear(slot);
  slot.appendChild(buildTable(columns, data.items, null));

  const note = document.querySelector('[data-card="supplier-list"] [data-slot="note"]');
  note.textContent = data.unlinked
    ? data.items.length +
      ' tedarikçi · ' +
      data.unlinked +
      ' kayıt henüz kimliğe bağlanmadı (scripts/backfill_suppliers.py)'
    : data.items.length + ' tedarikçi · hepsi kimliğe bağlı';
}

/* --------------------------------------------------------------------- */
/* Ürünler sekmesi                                                        */
/* --------------------------------------------------------------------- */
const SOURCE_NOTE = {
  donem: '',
  donem_disi: 'dönem dışı fiyat',
  /* Elle girilen fiyat her yerde etiketli: belgeye dayanmıyor. */
  elle: 'elle girildi',
  yok: 'fiyat yok',
};

function renderProducts(data) {
  state.products = data;

  const spend = data.items
    .filter((item) => item.amount.value > 0)
    .slice(0, 10)
    .map((item) => ({
      label: item.name,
      count: item.purchases,
      amount: item.amount,
      share: 0,
    }));
  renderSupplierBars(cardSlot('product-spend', 'chart'), spend, {
    countLabel: 'alış',
    showShare: false,
  });

  const spendColumns = [
    { title: 'Ürün', render: (r) => r.label, key: () => 'var(--series-1)' },
    { title: 'Alış', num: true, render: (r) => String(r.count) },
    { title: 'Tutar', num: true, render: (r) => r.amount.text },
  ];
  const spendSlot = cardSlot('product-spend', 'table');
  clear(spendSlot);
  spendSlot.appendChild(buildTable(spendColumns, spend, null));

  const priceColumns = [
    { title: 'Ürün', render: (r) => r.name },
    { title: 'Birim', render: (r) => r.unit || '—' },
    { title: 'Birim fiyat', num: true, render: (r) => r.price.text },
    { title: 'Not', render: (r) => SOURCE_NOTE[r.source] || '' },
    { title: 'Alış', num: true, render: (r) => String(r.purchases) },
    { title: 'Toplam', num: true, render: (r) => r.amount.text },
    { title: 'Miktar', num: true, render: (r) => r.quantity },
    { title: 'Son alış', render: (r) => r.last_date || '—' },
  ];
  const slot = cardSlot('product-prices', 'table');
  clear(slot);
  slot.appendChild(buildTable(priceColumns, data.items, null));

  renderPricingGaps(data);

  const parts = [data.items.length + ' ürün kartı'];
  if (data.out_of_period) {
    parts.push(
      data.out_of_period + " üründe bu dönemde alış yok; fiyat en son alıştan alındı"
    );
  }
  if (data.unpriced) parts.push(data.unpriced + ' üründe hiç birim fiyat yok');
  document.querySelector('[data-card="product-prices"] [data-slot="note"]').textContent =
    parts.join(' · ');
}

/* --------------------------------------------------------------------- */
/* Reçeteler sekmesi                                                      */
/* --------------------------------------------------------------------- */
function renderRecipes(data) {
  if (window.RecipeFlow) window.RecipeFlow(data);
  state.recipes = data;

  const list = cardSlot('recipe-list', 'list');
  clear(list);

  if (!data.items.length) {
    list.appendChild(
      h('p', 'empty-note', 'Henüz reçete yok. Telegram’dan /receteekle ile ekleyin.')
    );
  }

  data.items.forEach((item) => {
    const card = h('article', 'recipe');

    const head = h('div', 'recipe-head');
    const title = h('div', 'recipe-title');
    title.appendChild(h('span', 'recipe-name', item.name));
    title.appendChild(h('span', 'recipe-type', item.type));
    head.appendChild(title);

    const figures = h('div', 'recipe-figures');
    if (item.complete) {
      const main = h('div', 'recipe-cost');
      main.appendChild(h('span', 'recipe-cost-value', item.per_portion_excl.text));
      main.appendChild(h('span', 'recipe-cost-label', 'porsiyon · KDV hariç'));
      figures.appendChild(main);

      const alt = h('div', 'recipe-cost secondary');
      alt.appendChild(h('span', 'recipe-cost-value', item.per_portion_incl.text));
      alt.appendChild(h('span', 'recipe-cost-label', 'KDV dahil'));
      figures.appendChild(alt);

      /* Menü fiyatı KDV DAHİL saklanıyor (müşterinin gördüğü fiyat); food cost
         ise aynı tabanda karşılaştırılıyor. Hangi taban olduğu etikette
         yazmak zorunda — yalnızca "%25,8" yazmak iki farklı doğru yüzdeden
         hangisi olduğunu belirsiz bırakır. */
      if (item.menu_price.value) {
        const menu = h('div', 'recipe-cost secondary');
        menu.appendChild(h('span', 'recipe-cost-value', item.menu_price.text));
        menu.appendChild(
          h('span', 'recipe-cost-label',
            'menü · KDV dahil (%' + trimNum(item.menu_vat_percent) + ')')
        );
        figures.appendChild(menu);

        const menuExcl = h('div', 'recipe-cost secondary');
        menuExcl.appendChild(h('span', 'recipe-cost-value', item.menu_price_excl.text));
        menuExcl.appendChild(h('span', 'recipe-cost-label', 'menü · KDV hariç'));
        figures.appendChild(menuExcl);
      }

      if (item.food_cost !== null) {
        const fc = h('div', 'recipe-cost secondary');
        fc.appendChild(h('span', 'recipe-cost-value', '%' + trimNum(item.food_cost)));
        fc.appendChild(h('span', 'recipe-cost-label', 'food cost · hariç / hariç'));
        figures.appendChild(fc);
      }
      if (item.food_cost_incl !== null) {
        const fcIncl = h('div', 'recipe-cost secondary');
        fcIncl.appendChild(h('span', 'recipe-cost-value', '%' + trimNum(item.food_cost_incl)));
        fcIncl.appendChild(h('span', 'recipe-cost-label', 'food cost · dahil / dahil'));
        figures.appendChild(fcIncl);
      }
    } else {
      figures.appendChild(h('span', 'recipe-warning', '⚠ maliyet eksik'));
    }
    head.appendChild(figures);
    card.appendChild(head);

    if (item.problems.length) {
      const problems = h('ul', 'recipe-problems');
      item.problems.forEach((problem) => problems.appendChild(h('li', null, problem)));
      card.appendChild(problems);
    }

    const columns = [
      { title: 'Malzeme', render: (r) => r.name },
      { title: 'Miktar', num: true, render: (r) => r.quantity },
      { title: 'Fire', num: true, render: (r) => (r.waste ? '%' + trimNum(r.waste) : '—') },
      { title: 'Birim fiyat', num: true, render: (r) => r.unit_price },
      { title: 'Maliyet', num: true, render: (r) => r.cost },
      { title: 'Not', render: (r) => r.problem || [r.source_label || SOURCE_NOTE[r.source], r.source_note, r.price_date].filter(Boolean).join(' · ') },
    ];
    card.appendChild(buildTable(columns, item.lines, null));
    list.appendChild(card);
  });

  const note = document.querySelector('[data-card="recipe-list"] [data-slot="note"]');
  note.textContent = data.incomplete
    ? data.items.length + ' reçete · ' + data.incomplete + ' tanesinin maliyeti eksik'
    : data.items.length + ' reçete';
}

/* --------------------------------------------------------------------- */
/* Özet — KPI şeridi + aksiyon merkezi                                    */
/* --------------------------------------------------------------------- */
/* Yön hem renkle hem sözcükle veriliyor. Renk tek kanal olamaz: kırmızı
   göremeyen biri için "+%12,4 artış" metni tek bilgi kaynağı. */
const CHANGE_CLASS = {
  up: 'is-up',
  down: 'is-down',
  flat: 'is-flat',
  unknown: 'is-unknown',
};

function renderLegacyDashboard(data) {
  state.dashboard = data;

  // "0,00 TL" gerçek bir sıfır gibi okunuyor; "bugün hiç fiş gelmedi" başka
  // şey. İkisini ayırmak tek satır ve günde bir kez yanlış okumayı önlüyor.
  document.getElementById('kpi-today').textContent = data.today.empty
    ? '—'
    : data.today.total.text;
  document.getElementById('kpi-today-note').textContent = data.today.empty
    ? 'bugün henüz fiş yok'
    : data.today.count + ' onaylanmış kayıt';

  document.getElementById('kpi-month').textContent = data.month.total.text;
  document.getElementById('kpi-month-note').textContent =
    data.month.label + ' · ' + data.month.count + ' kayıt';

  const change = document.getElementById('kpi-change');
  clear(change);
  change.appendChild(document.createTextNode(data.change.text));
  change.appendChild(h('span', 'kpi-word', data.change.word));
  const card = document.getElementById('kpi-change-card');
  card.className = 'kpi ' + (CHANGE_CLASS[data.change.direction] || '');
  document.getElementById('kpi-change-note').textContent =
    data.change.note + ' (' + data.change.previous.text + ')';

  document.getElementById('kpi-pending').textContent = String(data.counts.pending);
  document.getElementById('kpi-duplicates').textContent = String(data.counts.duplicates);
  document.getElementById('kpi-problems').textContent = String(data.counts.problems);

  renderActionCenter(data.action_center);
  renderBreakdown(data.breakdown);
  renderIncomeCard(data.income);
  renderCredit(data.credit);
  renderTrend(data.trend);
  renderHealth(data.health);
}

/* Değişim kırılımı: kategori ve tedarikçi ayrı bloklar. Kategori atanmamışsa
   blok kendi gerekçesini yazıyor — boş kutu bırakmıyoruz. */
function renderBreakdown(breakdown) {
  const list = cardSlot('breakdown', 'list');
  clear(list);
  document.querySelector('[data-card="breakdown"] [data-slot="note"]').textContent =
    breakdown.current_label + ' ile ' + breakdown.previous_label;

  [
    { title: 'Kategoriye göre', block: breakdown.categories },
    { title: 'Tedarikçiye göre', block: breakdown.suppliers },
  ].forEach((section) => {
    list.appendChild(h('h3', 'sub-title', section.title));
    const block = section.block;

    if (!block.items.length) {
      list.appendChild(h('p', 'empty-note', block.note || 'Fark yok.'));
      return;
    }
    block.items.forEach((item) => {
      const row = h('div', 'diff-row');
      const delta = h('span', 'diff-delta ' + (item.direction === 'up' ? 'is-up' : 'is-down'),
        item.delta.text);
      row.appendChild(delta);
      row.appendChild(h('span', 'diff-label', item.label));
      // "yeni" / "kayboldu": sıfırdan yüzde üretmek yerine sözcük.
      row.appendChild(h('span', 'diff-state', item.state || ''));
      row.appendChild(
        h('span', 'diff-from', item.previous.text + ' → ' + item.current.text)
      );
      list.appendChild(row);
    });
    if (block.folded) {
      list.appendChild(
        h('p', 'card-note',
          'Kalan ' + block.folded.count + ' kalem toplamı: ' + block.folded.delta.text)
      );
    }
    if (block.note) list.appendChild(h('p', 'card-note', block.note));
  });
}

/* Veresiye: bakiye DEĞİL. Not sunucudan geliyor ki ekranda "borç" yazma
   riski kaynağında kesilsin. */
function renderCredit(credit) {
  const list = cardSlot('credit', 'list');
  clear(list);
  document.querySelector('[data-card="credit"] [data-slot="note"]').textContent =
    credit.label + ' · ' + credit.note;

  if (!credit.count) {
    list.appendChild(h('p', 'empty-note', 'Bu dönemde veresiye alım yok.'));
    return;
  }

  const head = h('div', 'credit-head');
  head.appendChild(h('span', 'credit-total', credit.total.text));
  head.appendChild(
    h('span', 'credit-meta',
      credit.count + ' kayıt · dönemin ' + pct(credit.share) + "'i")
  );
  list.appendChild(head);

  list.appendChild(
    buildTable(
      [
        { title: 'Tedarikçi', render: (r) => r.label },
        { title: 'Kayıt', num: true, render: (r) => String(r.count) },
        { title: 'Veresiye alım', num: true, render: (r) => r.amount.text },
      ],
      credit.items,
      null
    )
  );
}

/* Ciro ve brüt kâr — Özet ve Gelirler sekmelerinde aynı blok.
 *
 * Gelir kaydı yoksa hiçbir sayı çizilmiyor. "0 TL ciro, -57.207 TL brüt zarar"
 * teknik olarak doğru ama işletmeyi tam gider kadar zararda gösterir; ciro
 * bilinmiyor olmakla sıfır olmak aynı şey değil. */
function renderIncomeBlock(cardName, income) {
  const list = cardSlot(cardName, 'list');
  clear(list);
  document.querySelector('[data-card="' + cardName + '"] [data-slot="note"]')
    .textContent = income.label;

  if (!income.has_income) {
    list.appendChild(h('p', 'empty-note', income.empty_note));
    return;
  }

  const head = h('div', 'credit-head');
  head.appendChild(h('span', 'credit-total', income.total.text));
  head.appendChild(
    h('span', 'credit-meta',
      income.days + ' gün · ciro KDV dahil · hariç ' + income.net.text)
  );
  list.appendChild(head);

  const rows = [{ label: 'Gider', value: income.expense_total.text }];
  if (income.expense_ratio !== null) {
    rows.push({ label: 'Gider / ciro', value: pct(income.expense_ratio) });
  }
  /* Yön hem renkle hem SÖZCÜKLE ("brüt zarar"): renk tek kanal olamaz. */
  rows.push({
    label: 'Brüt ' + income.profit_word,
    value: income.gross_profit.text,
    strong: true,
    good: income.profit_positive,
  });
  if (income.average_ticket) {
    rows.push({
      label: 'Ortalama fiş',
      value: income.average_ticket.text + ' · ' + income.tickets + ' fiş',
    });
  }

  const kv = h('div', 'kv-list');
  rows.forEach((row) => {
    const line = h('div', 'kv-row' + (row.strong ? ' is-strong' : ''));
    line.appendChild(h('span', 'kv-label', row.label));
    const value = h('span', 'kv-value', row.value);
    if (row.strong) value.classList.add(row.good ? 'is-up-good' : 'is-down-bad');
    line.appendChild(value);
    kv.appendChild(line);
  });
  list.appendChild(kv);

  if (income.payments.length) {
    list.appendChild(
      buildTable(
        [
          { title: 'Ödeme türü', render: (r) => r.label },
          { title: 'Tutar', num: true, render: (r) => r.amount.text },
        ],
        income.payments,
        null
      )
    );
  }
}

function renderIncomeCard(income) {
  renderIncomeBlock('income', income);
}

function renderIncomes(data, fromClosing = false) {
  if (!fromClosing && window.ClosingFlow) { window.ClosingFlow.load(); return; }
  state.incomes = data;
  renderIncomeBlock('income-summary', data.summary);

  /* Gün gün ciro. Eksik günler grafikte SIFIR olarak çizilmiyor — veri
     yokluğu ile sıfır satış farklı şey; eksik gün sayısı grafiğin altına
     yazılıyor. */
  const items = data.days.map((day) => ({
    label: day.date.slice(8, 10) + '.' + day.date.slice(5, 7),
    count: 1,
    amount: day.amount,
  }));
  renderMonthChart(cardSlot('income-days', 'chart'), items);

  const table = cardSlot('income-days', 'table');
  clear(table);
  table.appendChild(
    buildTable(
      [
        { title: 'Gün', render: (r) => r.label },
        { title: 'Ciro', num: true, render: (r) => r.amount.text },
      ],
      items,
      null
    )
  );
  document.querySelector('[data-card="income-days"] [data-slot="note"]').textContent =
    data.missing_note;

  const slot = cardSlot('income-list', 'table');
  clear(slot);
  slot.appendChild(
    buildTable(
      [
        { title: 'Fiş', num: true, render: (r) => String(r.receipt_id) },
        { title: 'Tarih', render: (r) => r.date },
        { title: 'Kasa', render: (r) => r.register_id },
        { title: 'Z No', render: (r) => r.z_number },
        { title: 'Ciro', num: true, render: (r) => r.gross.text },
        { title: 'KDV', num: true, render: (r) => r.vat.text },
        { title: 'Nakit', num: true, render: (r) => r.cash.text },
        { title: 'Kart', num: true, render: (r) => r.card.text },
        { title: 'Yemek kartı', num: true, render: (r) => r.meal_card.text },
        {
          title: 'Fiş sayısı',
          num: true,
          render: (r) => (r.tickets === null ? '—' : String(r.tickets)),
        },
        { title: 'Onaylayan', render: (r) => r.approver },
      ],
      data.rows,
      null
    )
  );
  document.querySelector('[data-card="income-list"] [data-slot="note"]').textContent =
    data.rows.length
      ? data.rows.length + ' onaylanmış gün sonu raporu'
      : 'Bu dönemde onaylanmış gün sonu raporu yok.';
}

function renderTrend(trend) {
  renderMonthChart(cardSlot('trend', 'chart'), trend.items);

  const table = cardSlot('trend', 'table');
  clear(table);
  table.appendChild(
    buildTable(
      [
        { title: 'Ay', render: (r) => r.label },
        { title: 'Kayıt', num: true, render: (r) => String(r.count) },
        { title: 'Tutar', num: true, render: (r) => r.amount.text },
      ],
      trend.items,
      null
    )
  );
  document.querySelector('[data-card="trend"] [data-slot="note"]').textContent =
    trend.note;
}

function renderHealth(health) {
  const card = document.querySelector('[data-card="health"]');
  card.hidden = health.count === 0;
  if (!health.count) return;

  const list = cardSlot('health', 'list');
  clear(list);
  health.items.forEach((item) => {
    const row = h('button', 'action-row is-quiet');
    row.type = 'button';
    row.appendChild(h('span', 'action-count', String(item.count)));
    row.appendChild(h('span', 'action-label', item.label));
    row.appendChild(h('span', 'action-go', 'Git →'));
    row.addEventListener('click', () => selectTab(item.tab));
    list.appendChild(row);
  });
}

function renderActionCenter(action) {
  const list = cardSlot('action-center', 'list');
  clear(list);

  const note = document.querySelector('[data-card="action-center"] [data-slot="note"]');
  if (!action.items.some(item => item.tab !== 'recipes')) {
    // Boş durum bir başarı bildirimi: "veri yok" değil, "yapacak iş yok".
    list.appendChild(h('p', 'empty-note', 'Bekleyen iş yok. Onay kuyruğu boş, karar bekleyen soru yok.'));
    note.textContent = '';
    return;
  }
  note.textContent = 'Dönem filtresinden bağımsız · satıra tıklayın';

  action.items.filter(item => item.tab !== 'recipes').forEach((item) => {
    const row = h('button', 'action-row');
    row.type = 'button';
    row.appendChild(h('span', 'action-count', String(item.count)));
    const labels = {pending_approval: 'Onayını bekliyor', payment_missing: 'Ödeme bilgisi eksik', duplicate_suspected: 'Mükerrer olabilir', unreadable: 'Belge işlenemedi', amount_or_date_missing: 'Tutar veya tarih eksik', low_confidence: 'Okunan bilgileri kontrol et', supplier_merges: 'Tedarikçi eşleşmesini kontrol et'};
    row.appendChild(h('span', 'action-label', labels[item.key] || item.label));
    row.appendChild(h('span', 'action-reason', actionReason(item.key)));
    row.appendChild(h('span', 'action-go', item.key === 'duplicate_suspected' ? 'İncele →' : 'Kaydı aç →'));
    row.addEventListener('click', () => openBucket(item));
    list.appendChild(row);
  });
}

/** Aksiyon satırından ilgili kayda iniş. */
function openBucket(item) {
  if (item.receipt_ids && item.receipt_ids.length) {
    // Tek fiş varsa doğrudan belgeyi aç: bir adım eksilir.
    if (item.receipt_ids.length === 1) {
      selectTab('expenses');
      openDetail(item.receipt_ids[0]);
      return;
    }
    state.inboxFilter = {
      key: item.key,
      label: item.label,
      ids: item.receipt_ids.slice(),
    };
    selectTab('expenses');
    if (state.inbox) renderInbox(state.inbox);
    document.querySelector('[data-card="inbox"]').scrollIntoView({ block: 'nearest' });
    return;
  }
  selectTab(item.tab);
}

/* --------------------------------------------------------------------- */
/* Onay kuyruğu                                                           */
/* --------------------------------------------------------------------- */
/* Kuyruk dönem filtresine bağlı değil: "bu ay" seçiliyken geçen ayın bekleyen
   fişi gizlenirse kimse ona bir daha bakmaz. */
async function loadInbox() {
  const card = document.querySelector('[data-card="inbox"]');
  try {
    const response = await fetch('/panel/api/kuyruk', { headers: { Accept: 'application/json' } });
    if (!response.ok) return;
    const data = await response.json();
    state.inbox = data;
    renderInbox(data);
  } catch (error) {
    card.hidden = true;
  }
}

function renderInbox(data) {
  const card = document.querySelector('[data-card="inbox"]');
  card.hidden = data.count === 0;
  if (!data.count) return;

  document.getElementById('inbox-count').textContent = data.count + ' fiş karar bekliyor';

  /* Özet'ten bir kovaya inildiyse kuyruk daralır. Daraltma görünür ve geri
     alınabilir: gizli filtre "başka iş yok" yanılgısı üretir. */
  const filter = state.inboxFilter;
  const shown = filter
    ? data.items.filter((item) => filter.ids.indexOf(item.receipt_id) !== -1)
    : data.items;

  const filterNote = document.getElementById('inbox-filter');
  clear(filterNote);
  filterNote.hidden = !filter;
  if (filter) {
    filterNote.appendChild(
      document.createTextNode(
        'Filtre: ' + filter.label + ' · ' + shown.length + '/' + data.items.length + ' fiş'
      )
    );
    const reset = h('button', 'link-btn', 'filtreyi kaldır');
    reset.type = 'button';
    reset.addEventListener('click', () => {
      state.inboxFilter = null;
      renderInbox(data);
    });
    filterNote.appendChild(reset);
  }

  const list = cardSlot('inbox', 'list');
  clear(list);
  shown.forEach((item) => {
    const row = h('button', 'inbox-row');
    row.type = 'button';
    row.appendChild(h('span', 'inbox-id', '#' + item.receipt_id));
    row.appendChild(h('span', 'inbox-date', item.date_text));
    row.appendChild(h('span', 'inbox-supplier', item.supplier));
    row.appendChild(h('span', 'inbox-total', item.total.text));
    row.appendChild(h('span', 'inbox-who', item.uploader));

    const flags = h('span', 'inbox-flags');
    if (item.status !== 'pending_approval') {
      flags.appendChild(h('span', 'chip chip-warn', item.status_text));
    } else if (!item.ready) {
      flags.appendChild(h('span', 'chip chip-warn', 'Ödeme şekli eksik'));
    }
    if (item.low_confidence) {
      flags.appendChild(h('span', 'chip', item.low_confidence + ' alan şüpheli'));
    }
    row.appendChild(flags);
    row.appendChild(h('span', 'inbox-open', 'İncele →'));

    row.addEventListener('click', () => openDetail(item.receipt_id));
    list.appendChild(row);
  });
}

/* --------------------------------------------------------------------- */
/* Fiş detayı — yan panel                                                 */
/* --------------------------------------------------------------------- */
/* Onay/ret düğmeleri **yalnızca** bu panelde, fişin görüntüsünün yanında.
   Listeden tek tıkla onaylamak, belgeye bakmadan onaylamayı kolaylaştırırdı;
   bu sistemin tek amacı ise belgeye bakılması. */
const INCOME_FIELDS = [
  { key: 'report_date', label: 'Rapor tarihi', type: 'date' },
  { key: 'register_id', label: 'Kasa kimliği', type: 'text' },
  { key: 'z_number', label: 'Z numarası', type: 'text' },
  { key: 'gross_total', label: 'Günlük ciro (KDV dahil)', type: 'money' },
  { key: 'vat_total', label: 'KDV toplamı', type: 'money' },
  { key: 'subtotal', label: 'KDV hariç toplam', type: 'money' },
  { key: 'cash_total', label: 'Nakit', type: 'money' },
  { key: 'card_total', label: 'Kredi/banka kartı', type: 'money' },
  { key: 'meal_card_total', label: 'Yemek kartı', type: 'money' },
  { key: 'other_total', label: 'Diğer ödeme', type: 'money' },
  { key: 'ticket_count', label: 'Fiş sayısı', type: 'text' },
];
const DETAIL_FIELDS = [
  { key: 'supplier_id', label: 'Kayıtlı tedarikçi', type: 'select', from: 'suppliers', empty: '(eşleşmemiş)' },
  { key: 'supplier_name', label: 'Belgedeki tedarikçi adı', type: 'text' },
  { key: 'document_number', label: 'Belge no', type: 'text' },
  { key: 'document_date', label: 'Belge tarihi', type: 'date' },
  { key: 'document_type', label: 'Belge tipi', type: 'select', from: 'document_types' },
  { key: 'category_id', label: 'Kategori', type: 'select', from: 'categories', empty: '(atanmadı)' },
  { key: 'payment_method', label: 'Ödeme şekli', type: 'select', from: 'payments', empty: 'Seçilmedi' },
  { key: 'subtotal', label: 'Ara toplam', type: 'money' },
  { key: 'vat_total', label: 'KDV', type: 'money' },
  { key: 'grand_total', label: 'Genel toplam', type: 'money' },
];

function optionList(detail, name) {
  const raw = detail.options[name] || [];
  return name === 'categories'
    ? raw.map((o) => ({ value: String(o.id), label: o.name }))
    : raw.map((o) => ({ value: o.value, label: o.label }));
}

function fieldValue(detail, field) {
  const value = detail.fields[field.key];
  if (field.type === 'money') return value.input;
  if (field.key === 'category_id') return value === null ? '' : String(value);
  return value === null || value === undefined ? '' : String(value);
}

function buildField(detail, field) {
  const wrap = h('label', 'field');
  const suspect = detail.low_confidence.indexOf(field.key) !== -1;

  const head = h('span', 'field-label');
  head.appendChild(document.createTextNode(field.label));
  if (suspect) {
    // Modelin kendi düşük güven beyanı — "kontrol et" demek, "yanlış" demek değil.
    head.appendChild(h('span', 'field-flag', 'şüpheli'));
  }
  wrap.appendChild(head);

  let input;
  if (field.type === 'select') {
    input = h('select', 'field-input');
    const empty = h('option', null, field.empty || '—');
    empty.value = '';
    input.appendChild(empty);
    optionList(detail, field.from).forEach((option) => {
      const node = h('option', null, option.label);
      node.value = option.value;
      input.appendChild(node);
    });
  } else {
    input = h('input', 'field-input');
    input.type = field.type === 'date' ? 'date' : 'text';
    if (field.type === 'money') {
      input.inputMode = 'decimal';
      input.classList.add('field-money');
    }
  }
  input.name = field.key;
  input.value = fieldValue(detail, field);
  if (!detail.editable) input.disabled = true;
  if (suspect) input.classList.add('is-suspect');
  wrap.appendChild(input);
  return wrap;
}

const drawer = {
  node: null,
  detail: null,
  lastFocus: null,

  init() {
    this.node = document.getElementById('drawer');
    document.getElementById('drawer-close').addEventListener('click', () => this.close());
    document.getElementById('drawer-backdrop').addEventListener('click', () => this.close());
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !this.node.hidden && !document.querySelector('dialog[open]')) this.close();
    });
  },

  open() {
    this.lastFocus = document.activeElement;
    this.node.hidden = false;
    document.getElementById('drawer-backdrop').hidden = false;
    document.body.classList.add('drawer-open');
    document.getElementById('drawer-close').focus();
  },

  close() {
    this.node.hidden = true;
    document.getElementById('drawer-backdrop').hidden = true;
    document.body.classList.remove('drawer-open');
    this.detail = null;
    if (this.lastFocus && this.lastFocus.focus) this.lastFocus.focus();
  },
};

function drawerMessage(text, kind) {
  const box = document.getElementById('drawer-message');
  clear(box);
  box.className = 'drawer-message' + (kind ? ' is-' + kind : '');
  if (!text) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  (Array.isArray(text) ? text : [text]).forEach((line) => box.appendChild(h('p', null, line)));
}

async function openDetail(receiptId) {
  drawer.open();
  document.getElementById('drawer-title').textContent = 'Fiş #' + receiptId;
  drawerMessage('');
  const body = document.getElementById('drawer-body');
  clear(body);
  body.appendChild(h('p', 'empty-note', 'Yükleniyor…'));

  try {
    const response = await fetch('/panel/api/fis/' + receiptId, {
      headers: { Accept: 'application/json' },
    });
    if (response.status === 401) {
      window.location.href = '/panel/giris';
      return;
    }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    renderDetail(await response.json());
  } catch (error) {
    clear(body);
    body.appendChild(h('p', 'empty-note', 'Fiş açılamadı: ' + error.message));
  }
}

function renderDetail(detail) {
  drawer.detail = detail;
  const body = document.getElementById('drawer-body');
  clear(body);

  document.getElementById('drawer-title').textContent = (detail.kind === 'income' ? 'Gün sonu #' : 'Fiş #') + detail.receipt_id;
  const badge = document.getElementById('drawer-status');
  badge.textContent = detail.status_text;
  badge.className = 'chip chip-' + (detail.decidable ? 'warn' : 'quiet');

  const split = h('div', 'drawer-split');

  /* Sol: belgenin kendisi. Panelin bütün varlık sebebi bu görüntü. */
  const left = h('div', 'drawer-image');
  if (detail.has_image && !detail.is_pdf) {
    const link = h('a', 'image-link');
    link.href = detail.image_url;
    link.target = '_blank';
    link.rel = 'noopener';
    link.title = 'Tam boyut aç';
    const img = h('img', 'receipt-image');
    img.src = detail.image_url;
    img.alt = 'Fiş #' + detail.receipt_id + ' görüntüsü';
    link.appendChild(img);
    left.appendChild(link);
  } else if (detail.has_image) {
    const link = h('a', 'primary-btn', 'PDF belgeyi aç');
    link.href = detail.image_url;
    link.target = '_blank';
    link.rel = 'noopener';
    left.appendChild(link);
  } else {
    left.appendChild(h('p', 'empty-note', 'Bu kayıtta belge görüntüsü yok.'));
  }

  /* Sağ: okunan alanlar — hepsi düzeltilebilir. */
  const right = h('div', 'drawer-form');
  const form = h('form', 'field-grid');
  form.id = 'detail-form';
  if (detail.kind === 'income') {
    const report = detail.income || {};
    const fields = [
      ['Belge başlığı', report.document_label || 'Gün sonu raporu'],

    ];
    fields.forEach(([label, value]) => {
      const field = h('div', 'field');
      field.appendChild(h('span', 'field-label', label));
      field.appendChild(h('strong', 'income-field-value', value));
      form.appendChild(field);
    });
    INCOME_FIELDS.forEach(field => form.appendChild(buildField(detail, field)));
    if (detail.editable) form.appendChild(h('p', 'card-note',
      'Tutar veya fiş sayısı değişirse rapor yeniden onaya alınır. Boş alan bilinmiyor demektir; sıfır yerine boş bırakın.'));
    (report.warnings || []).forEach(w => form.appendChild(h('p', 'card-note', String(w))));
  } else {
    DETAIL_FIELDS.forEach((field) => form.appendChild(buildField(detail, field)));
    if (detail.date_fallback) form.appendChild(h('p', 'card-note',
      'Belge tarihi eksik; gider ve ürün döneminde kayıt tarihi kullanılıyor: ' + detail.effective_date));
  }
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    saveDetail();
  });
  right.appendChild(form);

  const meta = h('p', 'drawer-meta');
  meta.appendChild(
    document.createTextNode(
      detail.uploader + ' yükledi · ' + detail.uploaded_text
    )
  );
  if (detail.supplier_linked) {
    meta.appendChild(h('span', 'drawer-meta-line', 'Tedarikçi kimliği: ' + detail.supplier_linked));
  }
  if (detail.note) {
    meta.appendChild(h('span', 'drawer-meta-line', 'Personel notu: ' + detail.note));
  }
  right.appendChild(meta);

  if (detail.editable || detail.decidable || detail.cancellable) {
    const actions = h('div', 'drawer-actions');
    const save = h('button', 'primary-btn', 'Değişiklikleri kaydet');
    save.type = 'submit';
    save.setAttribute('form', 'detail-form');
    if (detail.editable) actions.appendChild(save);
    if (detail.cancellable) {
      const cancel = h('button', 'danger-btn', 'Belgeyi iptal et');
      cancel.type = 'button';
      cancel.addEventListener('click', cancelReceipt);
      actions.appendChild(cancel);
    }

    if (detail.decidable) {
      const approve = h('button', 'ok-btn', '✓ Onayla');
      approve.type = 'button';
      approve.addEventListener('click', () => decide('approve'));
      const reject = h('button', 'danger-btn', '✕ Reddet');
      reject.type = 'button';
      reject.addEventListener('click', () => decide('reject'));
      actions.appendChild(approve);
      actions.appendChild(reject);
    }
    /* Tip düzeltmesi: aynı fotoğrafı /gunsonu ile tekrar göndermek işe
     * yaramıyor (SHA-256 mükerrer kontrolüne takılıyor), o yüzden yanlış
     * tipte okunmuş belgeyi kurtarmanın tek yolu bu düğme. */
    if (detail.kind === 'expense' && !['cancelled', 'rejected'].includes(detail.status)) {
      const toIncome = h('button', 'ghost-btn', '📊 Gün sonu (Z) raporu olarak oku');
      toIncome.type = 'button';
      toIncome.addEventListener('click', () => reclassifyAsIncome());
      actions.appendChild(toIncome);
    }
    right.appendChild(actions);
  }

  split.appendChild(left);
  split.appendChild(right);
  body.appendChild(split);

  if (detail.lines.length) {
    const lines = h('section', 'drawer-section');
    lines.appendChild(h('h3', 'drawer-section-title', 'Belgedeki satırlar (' + detail.lines.length + ')'));
    lines.appendChild(
      buildTable(
        [
          { title: 'Ürün', render: r => {
            if (!r.line_item_id || ['cancelled','rejected','processing'].includes(detail.status)) return r.name;
            const button=receiptActionButton(r.name,()=>openProductMapping({...r,receipt_id:detail.receipt_id,supplier:detail.supplier_linked}));
            button.className='receipt-product-link';button.title='Ürün kartına bağla veya düzelt';return button;
          } },
          { title: 'Ürün kartı', render: r => productLineActions(r, detail.receipt_id, !['rejected','cancelled','processing'].includes(detail.status)) },
          { title: 'Miktar', render: (r) => r.quantity },
          { title: 'Tutar', num: true, render: (r) => r.amount },
        ],
        detail.lines,
        null
      )
    );
    body.appendChild(lines);
  }

  const history = h('section', 'drawer-section');
  history.appendChild(h('h3', 'drawer-section-title', 'İşlem geçmişi'));
  const log = h('ul', 'history');
  detail.history.forEach((entry) => {
    const item = h('li', 'history-row');
    item.appendChild(h('span', 'history-when', entry.when));
    const what = h('span', 'history-what');
    what.appendChild(document.createTextNode(entry.action + ' · ' + entry.actor));
    if (entry.source === 'panel') what.appendChild(h('span', 'chip chip-quiet', 'panel'));
    if (entry.detail) what.appendChild(h('span', 'history-detail', entry.detail));
    item.appendChild(what);
    log.appendChild(item);
  });
  history.appendChild(log);
  body.appendChild(history);
}

function collectChanges() {
  const detail = drawer.detail;
  const form = document.getElementById('detail-form');
  const changes = {};
  (detail.kind === 'income' ? INCOME_FIELDS : DETAIL_FIELDS).forEach((field) => {
    const input = form.elements[field.key];
    if (!input) return;
    if (input.value !== fieldValue(detail, field)) changes[field.key] = input.value;
  });
  return changes;
}

async function saveDetail() {
  const changes = collectChanges();
  if (!Object.keys(changes).length) {
    drawerMessage('Değişen bir alan yok.', 'quiet');
    return;
  }
  drawerMessage('Kaydediliyor…', 'quiet');
  try {
    const response = await fetch('/panel/api/fis/' + drawer.detail.receipt_id, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(changes),
    });
    const payload = await response.json();
    if (!response.ok) {
      drawerMessage(payload.error || payload.detail || 'Kaydedilemedi.', 'error');
      return;
    }
    renderDetail(payload.detail);
    const lines = [payload.changed.length + ' alan güncellendi.'];
    if (payload.note) lines.push(payload.note);
    drawerMessage(lines.concat(payload.warnings), payload.warnings.length ? 'warn' : 'ok');
    await refreshAll();
  } catch (error) {
    drawerMessage('Kaydedilemedi: ' + error.message, 'error');
  }
}

/* Fiş → gün sonu raporu dönüştürmesi.
 *
 * İkinci bir onay soruluyor çünkü işlem gider kaydını ve belgeden okunan
 * ürün satırlarını SİLİYOR; belge dosyası ise duruyor. Sonuç yan panelde
 * gösterilip kuyruk yenileniyor. */
let incomeConversionBusy = false;
async function reclassifyAsIncome() {
  if (incomeConversionBusy || !drawer.detail) return;
  const id = drawer.detail.receipt_id;
  if (
    !window.confirm(
      'Fiş #' + id + ' gün sonu (Z) raporu olarak yeniden okunacak.\n\n' +
        'Gider kaydı ve okunan ürün satırları silinir, belge dosyası kalır. ' +
        'Rapor yeniden onayınıza düşer. Emin misiniz?'
    )
  )
    return;

  incomeConversionBusy = true;
  drawerMessage('Gün sonu raporu olarak okunuyor…', 'quiet');
  try {
    const response = await fetch('/panel/api/fis/' + id + '/gun-sonu', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    });
    const payload = await response.json();
    if (!drawer.detail || drawer.detail.receipt_id !== id) return;
    if (!response.ok) {
      drawerMessage(payload.error || payload.detail || 'Dönüştürülemedi.', 'error');
      return;
    }
    if (payload.detail) renderDetail(payload.detail);
    const lines = ['Belge gün sonu raporuna çevrildi, gider kaydı silindi.'];
    if (payload.document_label) lines.push('Belge başlığı: ' + payload.document_label);
    if (payload.note) lines.push(payload.note);
    drawerMessage(
      lines.concat(payload.warnings || []),
      (payload.warnings || []).length ? 'warn' : 'ok'
    );
    await refreshAll();
  } catch (error) {
    if (drawer.detail && drawer.detail.receipt_id === id) drawerMessage('Dönüştürülemedi. Yeniden deneyin.', 'error');
  } finally {
    incomeConversionBusy = false;
  }
}

function receiptActionDialog(titleText) {
  const previous = document.activeElement;
  const dialog = h('dialog', 'receipt-action-dialog');
  const form = h('form');
  const title = h('h2', '', titleText);
  title.id = 'receipt-action-title';
  dialog.setAttribute('aria-labelledby', title.id);
  const close = h('button', 'ghost-btn', 'Vazgeç'); close.type = 'button';
  close.addEventListener('click', () => dialog.close());
  const head = h('div', 'receipt-action-head'); head.append(title, close); form.appendChild(head);
  dialog.appendChild(form);
  dialog.addEventListener('close', () => { dialog.remove(); if (previous.isConnected) previous.focus(); });
  dialog.addEventListener('keydown', event => {
    if (event.key !== 'Tab') return;
    const items = Array.from(dialog.querySelectorAll('button, input, select')).filter(node => !node.disabled);
    const first = items[0], last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });
  document.body.appendChild(dialog); dialog.showModal();
  return {dialog, form};
}

function receiptActionField(form, labelText, type='text') {
  const label = h('label', '', labelText);
  const input = h(type === 'select' ? 'select' : 'input', 'field-input');
  if (type !== 'select') input.type = type;
  input.setAttribute('aria-label', labelText);
  label.appendChild(input); form.appendChild(label); return input;
}

function receiptActionButton(label, action) {
  const button = h('button', 'ghost-btn', label); button.type = 'button';
  button.addEventListener('click', action); return button;
}

async function receiptActionJSON(url) {
  const response = await fetch(url, {headers:{Accept:'application/json'}});
  if (!response.ok) throw new Error('HTTP ' + response.status);
  return response.json();
}

function cancelReceipt() {
  if (!drawer.detail?.cancellable) return;
  const id = drawer.detail.receipt_id;
  const {dialog,form} = receiptActionDialog('Belge #' + id + ' iptal edilsin mi?');
  form.appendChild(h('p', 'card-note',
    'Belge gider/ciro, cari alış ve fiyat hesaplarından çıkarılır. Dosya ve işlem geçmişi korunur. Bağımsız ödeme kayıtları silinmez.'));
  const label = h('label', '', 'İptal gerekçesi');
  const reason = h('input', 'field-input'); reason.type = 'text';
  label.appendChild(reason); form.appendChild(label);
  reason.required = true; reason.minLength = 3; reason.maxLength = 500;
  const feedback = h('p', 'card-note'); feedback.setAttribute('role', 'status');
  const submit = h('button', 'danger-btn', 'İptali onayla'); submit.type = 'submit';
  form.append(feedback, submit);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled) return;
    if (reason.value.trim().length < 3) { feedback.textContent = 'En az 3 karakterlik gerekçe yazın.'; reason.focus(); return; }
    submit.disabled = true;
    try {
      const response = await fetch('/panel/api/fis/' + id + '/iptal', {
        method: 'POST', headers: {'Content-Type': 'application/json', Accept: 'application/json'},
        body: JSON.stringify({reason: reason.value.trim()}),
      });
      const payload = await response.json();
      if (!response.ok) { feedback.textContent = payload.error || payload.detail || 'İptal edilemedi.'; return; }
      dialog.close();
      if (drawer.detail?.receipt_id === id) {
        renderDetail(payload.detail);
        drawerMessage(['Belge iptal edildi. Dosya ve işlem geçmişi korundu.', payload.note].filter(Boolean), 'ok');
      }
      await refreshAll();
    } catch (error) { feedback.textContent = 'İşlem tamamlanamadı. Belgenin durumunu kontrol edip yeniden deneyin.'; }
    finally { submit.disabled = false; }
  });
  reason.focus();
}

async function decide(action) {
  if (!drawer.detail) return;
  const receiptId = drawer.detail.receipt_id;
  const verb = action === 'approve' ? 'onaylanacak' : 'reddedilecek';
  if (!window.confirm('Fiş #' + drawer.detail.receipt_id + ' ' + verb + '. Emin misiniz?')) return;

  drawerMessage(action === 'approve' ? 'Onaylanıyor…' : 'Reddediliyor…', 'quiet');
  try {
    const response = await fetch('/panel/api/fis/' + drawer.detail.receipt_id + '/karar', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ action: action }),
    });
    const payload = await response.json();
    if (!response.ok) {
      drawerMessage(payload.error || payload.detail || 'İşlem tamamlanamadı.', 'error');
      return;
    }
    await refreshAll();
    if (!drawer.detail || drawer.detail.receipt_id !== receiptId) return;
    if (payload.detail && payload.detail.kind === 'income') {
      renderDetail(payload.detail);
      drawerMessage(action === 'approve' ? 'Gün sonu raporu onaylandı.' : 'Gün sonu raporu reddedildi.', 'ok');
    } else {
      drawer.close();
    }
  } catch (error) {
    drawerMessage('İşlem tamamlanamadı: ' + error.message, 'error');
  }
}

/* Fiyatı olmayan ürünler: ürün kartına elle referans fiyat girme.
 *
 * Sıralama reçete kullanımına göre — bir ürünün fiyatı kaç reçetenin
 * maliyetini açıyorsa o kadar yukarıda. Gerçek veride "TUZ" 18 reçetenin
 * maliyetini bloke ediyordu; 135 fiyatsız kartı eşit göstermek o bilgiyi
 * gizlemek olurdu.
 *
 * Yalnızca belge fiyatı OLMAYAN kartlar listeleniyor: elle girilen fiyat
 * belgeden gelenin yerine geçmiyor, o yüzden fiyatı olan kartta girişe gerek
 * yok. */
function renderPricingGaps(data) {
  const card = document.querySelector('[data-card="pricing-gaps"]');
  const gaps = data.items
    .filter((item) => item.source === 'yok' || item.source === 'elle')
    .sort(
      (a, b) =>
        b.recipe_uses - a.recipe_uses || a.name.localeCompare(b.name, 'tr')
    );

  card.hidden = gaps.length === 0;
  if (card.hidden) return;

  const inRecipes = gaps.filter((g) => g.recipe_uses > 0).length;
  document.querySelector('[data-card="pricing-gaps"] [data-slot="note"]').textContent =
    gaps.length + ' kartta belge fiyatı yok · ' + inRecipes +
    ' tanesi reçetede kullanılıyor — fiyatı girilince o reçetelerin maliyeti açılır';

  const list = cardSlot('pricing-gaps', 'list');
  clear(list);

  /* Uzun kuyruk katlanıyor: fiyatsız kartların çoğu hiçbir reçetede geçmiyor
     ve onlara fiyat girmek hiçbir sayıyı değiştirmiyor. Reçetede kullanılanlar
     her zaman görünür, gerisi istenirse açılır — gizlemiyoruz, katlıyoruz. */
  const primary = gaps.filter((g) => g.recipe_uses > 0);
  const rest = gaps.filter((g) => g.recipe_uses === 0);

  primary.forEach((item) => list.appendChild(pricingGapRow(item, data.vat_options)));

  if (rest.length) {
    const more = h(
      'button', 'ghost-btn small',
      'Reçetede kullanılmayan ' + rest.length + ' kartı da göster'
    );
    more.type = 'button';
    more.addEventListener('click', () => {
      more.remove();
      rest.forEach((item) => list.appendChild(pricingGapRow(item, data.vat_options)));
    });
    list.appendChild(more);
  }
}

function pricingGapRow(item, vatOptions) {
  const row = h('div', 'curation-row');

  const info = h('div', 'curation-info');
  info.appendChild(h('span', 'curation-name', item.name));
  let meta = item.recipe_uses
    ? item.recipe_uses + ' reçetede kullanılıyor'
    : 'reçetede kullanılmıyor';
  if (item.unit) meta += ' · birim ' + item.unit;
  /* Elle girilen fiyatın kim ve ne zaman girdiği YAZILIYOR: elle girilen bir
     sayı, kaynağı sorulabilir olmadıkça güvenilmez. */
  if (item.manual) {
    meta += ' · elle: ' + item.manual.price_text +
      (item.manual.vat_included ? ' KDV dahil' : ' KDV hariç') +
      ' · ' + item.manual.at + (item.manual.by ? ' · ' + item.manual.by : '');
  }
  info.appendChild(h('span', 'curation-meta', meta));
  row.appendChild(info);

  const price = document.createElement('input');
  price.type = 'text';
  price.className = 'curation-input';
  price.placeholder = item.unit ? 'TL / ' + item.unit : 'birim fiyat';
  price.inputMode = 'decimal';
  if (item.manual) price.value = item.manual.price_raw;
  row.appendChild(price);

  /* KDV tabanı ve oranı SORULUYOR, tahmin edilmiyor: reçete motoru tabanı
     satır kalemlerinden okuyor ve elle fiyat girilen üründe satır kalemi yok.
     Tahmin %20'ye varan sessiz hata olurdu. */
  const basis = h('select', 'curation-select narrow');
  [['1', 'KDV dahil'], ['0', 'KDV hariç']].forEach((pair) => {
    const option = h('option', null, pair[1]);
    option.value = pair[0];
    if (item.manual && item.manual.vat_included === (pair[0] === '1')) {
      option.selected = true;
    }
    basis.appendChild(option);
  });
  row.appendChild(basis);

  const vat = h('select', 'curation-select narrow');
  (vatOptions || [1, 10, 20]).forEach((percent) => {
    const option = h('option', null, '%' + percent);
    option.value = String(percent);
    if (item.manual && item.manual.vat_percent === percent) option.selected = true;
    else if (!item.manual && percent === 10) option.selected = true;
    vat.appendChild(option);
  });
  row.appendChild(vat);

  const save = h('button', 'primary-btn small', item.manual ? 'Güncelle' : 'Kaydet');
  save.type = 'button';
  save.addEventListener('click', async () => {
    save.disabled = true;
    await saveManualPrice(item.id, price.value, basis.value === '1', vat.value);
    save.disabled = false;
  });
  row.appendChild(save);

  if (item.manual) {
    const remove = h('button', 'ghost-btn small', 'Kaldır');
    remove.type = 'button';
    remove.addEventListener('click', async () => {
      remove.disabled = true;
      await saveManualPrice(item.id, '', true, vat.value);
      remove.disabled = false;
    });
    row.appendChild(remove);
  }

  return row;
}

async function saveManualPrice(productId, price, vatIncluded, vatPercent) {
  try {
    const response = await fetch('/panel/api/urun/' + productId + '/elle-fiyat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({
        price: price,
        vat_included: vatIncluded,
        vat_percent: vatPercent,
      }),
    });
    const payload = await response.json();
    if (!response.ok) {
      curationStatus(
        'pricing-gaps', payload.error || payload.detail || 'Kaydedilemedi.', 'error'
      );
      return;
    }
    curationStatus('pricing-gaps', payload.message, 'done');
    await load(state.period, 'products');
  } catch (error) {
    curationStatus('pricing-gaps', 'Kaydedilemedi: ' + error.message, 'error');
  }
}

/* --------------------------------------------------------------------- */
/* Personel yönetimi (yalnızca işletme sahibi)                            */
/* --------------------------------------------------------------------- */

/* Sekmenin görünürlüğünü SUNUCU belirliyor: yetkisiz kullanıcıda endpoint
   403 döner ve sekme hidden kalır. Rolü tarayıcıya sormak, yetkiyi
   tarayıcıya emanet etmek olurdu. */
async function loadStaff() {
  const tab = document.querySelector('.tab[data-tab="staff"]');
  try {
    const response = await fetch('/panel/api/personel', {
      headers: { Accept: 'application/json' },
    });
    if (response.status === 403) {
      if (tab) tab.hidden = true;
      return;
    }
    if (response.status === 401) {
      window.location.href = '/panel/giris';
      return;
    }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    state.staff = await response.json();
    if (tab) tab.hidden = false;
    renderStaff(state.staff);
  } catch (error) {
    if (tab) tab.hidden = true;
  }
}

function staffSlot(card, slot) {
  return document.querySelector('[data-card="' + card + '"] [data-slot="' + slot + '"]');
}

function renderStaff(data) {
  /* Rol seçici sunucudan gelen listeden kuruluyor; arayüz kendi rol listesini
     uydurmuyor. Rol eklenirse tek yerden gelir. */
  const select = document.getElementById('staff-role');
  if (select && !select.options.length) {
    data.roles.forEach((role) => {
      const option = h('option', null, role.label);
      option.value = role.value;
      if (role.value === 'staff') option.selected = true;
      select.appendChild(option);
    });
  }

  /* Hangi rolün ne yapabildiği ekranda yazıyor: "yönetici" ile "personel"
     arasındaki farkı tahmin ettirmek, yanlış yetki vermenin en kolay yolu. */
  const roles = staffSlot('staff-add', 'roles');
  clear(roles);
  const kv = h('div', 'kv-list');
  data.roles.forEach((role) => {
    const line = h('div', 'kv-row');
    line.appendChild(h('span', 'kv-label', role.label));
    line.appendChild(
      h('span', 'kv-value staff-help',
        role.help + (role.can_login ? '' : ' · panele giremez'))
    );
    kv.appendChild(line);
  });
  roles.appendChild(kv);

  const active = data.people.filter((p) => p.is_active);
  staffSlot('staff-list', 'note').textContent =
    active.length + ' etkin kişi · ' +
    active.filter((p) => p.can_login).length + ' panele girebiliyor';

  const list = cardSlot('staff-list', 'list');
  clear(list);

  data.people.forEach((person) => {
    const row = h('div', 'curation-row' + (person.is_active ? '' : ' is-muted'));

    const info = h('div', 'curation-info');
    const title = person.name + (person.is_self ? ' (siz)' : '');
    info.appendChild(h('span', 'curation-name', title));
    let meta = 'no ' + person.telegram_user_id + ' · ' + person.role_label;
    if (!person.is_active) meta += ' · PASİF';
    else if (!person.can_login) meta += ' · yalnızca Telegram';
    if (person.receipts) meta += ' · ' + person.receipts + ' fiş yükledi';
    info.appendChild(h('span', 'curation-meta', meta));
    row.appendChild(info);

    const roleSelect = h('select', 'curation-select narrow');
    data.roles.forEach((role) => {
      const option = h('option', null, role.label);
      option.value = role.value;
      if (role.value === person.role) option.selected = true;
      roleSelect.appendChild(option);
    });
    roleSelect.addEventListener('change', () =>
      updateStaff(person.id, { role: roleSelect.value })
    );
    row.appendChild(roleSelect);

    const toggle = h(
      'button',
      person.is_active ? 'ghost-btn small' : 'primary-btn small',
      person.is_active ? 'Pasifleştir' : 'Etkinleştir'
    );
    toggle.type = 'button';
    toggle.addEventListener('click', () =>
      updateStaff(person.id, { is_active: !person.is_active })
    );
    row.appendChild(toggle);

    list.appendChild(row);
  });
}

async function addStaff() {
  const id = document.getElementById('staff-id');
  const name = document.getElementById('staff-name');
  const role = document.getElementById('staff-role');
  const button = document.getElementById('staff-save');
  const summary = staffSlot('staff-add', 'summary');

  button.disabled = true;
  summary.className = 'cleanup-summary';
  summary.textContent = 'Ekleniyor…';
  try {
    const response = await fetch('/panel/api/personel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({
        telegram_user_id: id.value,
        name: name.value,
        role: role.value,
      }),
    });
    const payload = await response.json();
    if (!response.ok) {
      summary.className = 'cleanup-summary is-error';
      summary.textContent = payload.error || payload.detail || 'Eklenemedi.';
      return;
    }
    summary.className = 'cleanup-summary is-done';
    summary.textContent = payload.message;
    id.value = '';
    name.value = '';
    await loadStaff();
  } catch (error) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'Eklenemedi: ' + error.message;
  } finally {
    button.disabled = false;
  }
}

async function updateStaff(personnelId, changes) {
  const status = staffSlot('staff-list', 'status');
  try {
    const response = await fetch('/panel/api/personel/' + personnelId, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(changes),
    });
    const payload = await response.json();
    if (!response.ok) {
      /* Son admin koruması buraya düşüyor: sunucu sebebi yazıyor ve liste
         eski hâline dönüyor, böylece ekranda olmayan bir değişiklik
         görünmüyor. */
      status.className = 'card-note is-error';
      status.textContent = payload.error || payload.detail || 'Güncellenemedi.';
      await loadStaff();
      return;
    }
    status.className = 'card-note is-done';
    status.textContent = payload.message;
    await loadStaff();
  } catch (error) {
    status.className = 'card-note is-error';
    status.textContent = 'Güncellenemedi: ' + error.message;
    await loadStaff();
  }
}

function initStaff() {
  const button = document.getElementById('staff-save');
  if (button) button.addEventListener('click', addStaff);
  /* Açılışta bir kez: sekmenin görünüp görünmeyeceğini belirliyor. */
  loadStaff();
}

/* --------------------------------------------------------------------- */
/* e-Fatura ZIP ile toplu ekleme                                          */
/* --------------------------------------------------------------------- */

/* İş sunucuda arka planda sürüyor; burada yalnızca durumu soruyoruz.
   Sayfa kapanıp açılsa bile süren iş bulunur ve izlemeye devam edilir —
   10 dakikalık bir işi tarayıcı sekmesine bağlamak, sekmeyi kapatanın
   "ne oldu" diye soracağı bir boşluk bırakırdı. */
let invoicePollTimer = null;

function invoiceSlot(name) {
  return document.querySelector('[data-card="invoice-import"] [data-slot="' + name + '"]');
}

async function startInvoiceImport() {
  const input = document.getElementById('invoice-file');
  const payment = document.getElementById('invoice-payment');
  const button = document.getElementById('invoice-start');
  const summary = invoiceSlot('summary');

  if (!input.files || !input.files.length) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'Önce bir .zip dosyası seçin.';
    return;
  }

  button.disabled = true;
  summary.className = 'cleanup-summary';
  summary.textContent = 'ZIP açılıyor…';

  const body = new FormData();
  body.append('dosya', input.files[0]);
  body.append('odeme', payment.value);

  try {
    const response = await fetch('/panel/api/fatura-ice-aktar', {
      method: 'POST',
      headers: { Accept: 'application/json' },
      body: body,
    });
    const payload = await response.json();
    if (!response.ok) {
      summary.className = 'cleanup-summary is-error';
      summary.textContent = payload.error || payload.detail || 'Başlatılamadı.';
      button.disabled = false;
      return;
    }
    renderInvoiceJob(payload.job);
    pollInvoiceJob(payload.job.id);
  } catch (error) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'Başlatılamadı: ' + error.message;
    button.disabled = false;
  }
}

function pollInvoiceJob(jobId) {
  if (invoicePollTimer) clearTimeout(invoicePollTimer);
  const tick = async () => {
    try {
      const url = '/panel/api/fatura-ice-aktar' + (jobId ? '?is_id=' + encodeURIComponent(jobId) : '');
      const response = await fetch(url, { headers: { Accept: 'application/json' } });
      if (!response.ok) return;
      const payload = await response.json();
      if (!payload.job) return;
      renderInvoiceJob(payload.job);
      if (!payload.job.finished) {
        /* 3 saniye: her fatura ~5-10 saniye sürüyor, daha sık sormak
           sunucuyu boşuna meşgul eder. */
        invoicePollTimer = setTimeout(tick, 3000);
      } else {
        document.getElementById('invoice-start').disabled = false;
        /* Bitince kuyruk ve toplamlar tazelenir: eklenen faturalar onay
           bekliyor ve Özet'teki sayaçlara girmesi gerekiyor. */
        await refreshAll();
      }
    } catch (error) {
      /* Ağ hatası izlemeyi bitirmez; iş sunucuda sürüyor. */
      invoicePollTimer = setTimeout(tick, 5000);
    }
  };
  tick();
}

function renderInvoiceJob(job) {
  const summary = invoiceSlot('summary');
  const bar = invoiceSlot('bar');
  const table = invoiceSlot('table');

  bar.hidden = false;
  bar.firstElementChild.style.width = job.percent + '%';

  const parts = [job.done + '/' + job.total + ' belge (%' + job.percent + ')'];
  if (job.added) parts.push(job.added + ' eklendi');
  if (job.duplicates) parts.push(job.duplicates + ' mükerrer');
  if (job.skipped) parts.push(job.skipped + ' atlandı');
  if (job.failed) parts.push(job.failed + ' hata');
  if (!job.finished && job.current) parts.push('okunuyor: ' + job.current);

  summary.className = 'cleanup-summary' + (job.finished ? ' is-done' : '');
  summary.textContent =
    (job.finished ? 'Bitti · ' : 'Sürüyor · ') + parts.join(' · ');
  if (job.error) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'Durdu: ' + job.error;
  }

  clear(table);
  if (job.results.length) {
    /* Sonuçlar ters sırada: en son işlenen üstte, ilerlemeyi izlerken
       kaymayan bir liste okumak zor. */
    const rows = job.results.slice().reverse();
    table.appendChild(
      buildTable(
        [
          { title: 'Dosya', render: (r) => r.name },
          { title: 'Sonuç', render: (r) => INVOICE_STATUS[r.status] || r.status },
          { title: 'Ayrıntı', render: (r) => r.detail || '—' },
          { title: 'Fiş', num: true, render: (r) => (r.receipt_id ? '#' + r.receipt_id : '—') },
        ],
        rows,
        null,
        (row) => (row.receipt_id ? openDetail(row.receipt_id) : null)
      )
    );

    /* Mükerrer diye atlananlar için "yine de ekle": karar sistemin değil
       kullanıcının. Aynı tedarikçiden aynı gün aynı tutarda iki gerçek fatura
       olabilir; gerçek veride öyle örnekler vardı. */
    const forceable = job.results.filter((r) => r.status === 'mukerrer');
    if (forceable.length) {
      const box = h('div', 'force-list');
      box.appendChild(h('p', 'card-note',
        forceable.length + ' dosya mükerrer diye atlandı. Gerçekten ayrı bir ' +
        'fatura ise "yine de ekle" ile kaydedebilirsiniz.'));
      forceable.forEach((r) => {
        const row = h('div', 'curation-row');
        const info = h('div', 'curation-info');
        info.appendChild(h('span', 'curation-name', r.name));
        info.appendChild(h('span', 'curation-meta', r.detail));
        row.appendChild(info);
        const btn = h('button', 'ghost-btn small', 'Yine de ekle');
        btn.type = 'button';
        btn.disabled = (job.can_force || []).indexOf(r.name) === -1;
        if (btn.disabled) btn.title = "Dosya bellekte yok; ZIP'i tekrar yükleyin.";
        btn.addEventListener('click', async () => {
          btn.disabled = true;
          await forceAddInvoice(job.id, r.name);
        });
        row.appendChild(btn);
        box.appendChild(row);
      });
      table.appendChild(box);
    }
  }
}

const INVOICE_STATUS = {
  eklendi: 'eklendi',
  mukerrer: 'mükerrer — atlandı',
  atlandi: 'atlandı',
  hata: 'hata',
};

async function forceAddInvoice(jobId, name) {
  const summary = invoiceSlot('summary');
  try {
    const response = await fetch('/panel/api/fatura-ice-aktar/yine-ekle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({
        is_id: jobId,
        dosya: name,
        odeme: document.getElementById('invoice-payment').value,
      }),
    });
    const payload = await response.json();
    if (!response.ok) {
      summary.className = 'cleanup-summary is-error';
      summary.textContent = payload.error || payload.detail || 'Eklenemedi.';
      return;
    }
    if (payload.job) renderInvoiceJob(payload.job);
    await refreshAll();
  } catch (error) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'Eklenemedi: ' + error.message;
  }
}

function initInvoiceImport() {
  const button = document.getElementById('invoice-start');
  if (!button) return;
  button.addEventListener('click', startInvoiceImport);
  /* Sayfa açılışında süren bir iş varsa izlemeye devam et. */
  pollInvoiceJob('');
}

/* --------------------------------------------------------------------- */
/* Menü Excel'inden reçete içe aktarma                                    */
/* --------------------------------------------------------------------- */

/* İki adım: ÖNİZLE hiçbir şey yazmaz ama raporu aynen üretir, sonra UYGULA
   yazar. Aynı dosya iki kez yükleniyor — sunucuda geçici durum tutmamak için
   bilinçli: yarım kalmış bir yükleme oturumu, "uyguladım sandım" hatasının
   kaynağı olurdu. Dosya ~26 KB, ikinci yükleme bedava sayılır. */
function importState() {
  if (!state.recipeImport) state.recipeImport = { previewed: false };
  return state.recipeImport;
}

async function sendImport(apply) {
  const input = document.getElementById('import-file');
  const summary = document.querySelector('[data-card="recipe-import"] [data-slot="summary"]');
  const detail = document.querySelector('[data-card="recipe-import"] [data-slot="detail"]');
  const applyBtn = document.getElementById('import-apply');

  if (!input.files || !input.files.length) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'Önce bir .xlsx dosyası seçin.';
    return;
  }

  summary.className = 'cleanup-summary';
  summary.textContent = apply ? 'İçe aktarılıyor…' : 'Okunuyor, hiçbir şey yazılmıyor…';
  clear(detail);

  const body = new FormData();
  body.append('dosya', input.files[0]);
  body.append('uygula', apply ? 'true' : 'false');

  try {
    const response = await fetch('/panel/api/recete-ice-aktar', {
      method: 'POST',
      headers: { Accept: 'application/json' },
      body: body,
    });
    const payload = await response.json();
    if (!response.ok) {
      summary.className = 'cleanup-summary is-error';
      summary.textContent = payload.error || payload.detail || 'İçe aktarma başarısız.';
      applyBtn.disabled = true;
      return;
    }

    renderImportReport(payload);
    summary.className = 'cleanup-summary ' + (payload.applied ? 'is-done' : '');
    summary.textContent =
      (payload.applied ? 'Uygulandı: ' : 'ÖNİZLEME (hiçbir şey yazılmadı): ') +
      payload.summary;

    /* Uygula düğmesi yalnızca önizlemeden SONRA açılıyor: ne olacağını
       görmeden yazmayı zorlaştırmak, onay/ret akışındaki aynı kural. */
    importState().previewed = !payload.applied;
    applyBtn.disabled = payload.applied;

    if (payload.applied) {
      await load(state.period, 'recipes');
      await loadCuration();
    }
  } catch (error) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'İçe aktarma başarısız: ' + error.message;
  }
}

function renderImportReport(p) {
  const detail = document.querySelector('[data-card="recipe-import"] [data-slot="detail"]');
  clear(detail);

  const rows = [
    { label: 'Dosyada okunan', value: p.read.recipes + ' reçete · ' + p.read.products + ' malzeme' },
    { label: 'Yeni reçete', value: String(p.recipes_created) },
    { label: 'Güncellenen reçete', value: String(p.recipes_updated) },
    { label: 'Yeni ürün kartı', value: String(p.products_created) },
    { label: 'Eşleşen malzeme satırı', value: String(p.items_linked) },
  ];
  const kv = h('div', 'kv-list');
  rows.forEach((row) => {
    const line = h('div', 'kv-row');
    line.appendChild(h('span', 'kv-label', row.label));
    line.appendChild(h('span', 'kv-value', row.value));
    kv.appendChild(line);
  });
  detail.appendChild(kv);

  if (p.file_warnings && p.file_warnings.length) {
    detail.appendChild(h('p', 'card-note is-error',
      'Dosya uyarıları: ' + p.file_warnings.join(' · ')));
  }

  if (p.quantity_problem_count) {
    detail.appendChild(h('p', 'card-note',
      p.quantity_problem_count + ' satırın miktarı okunamadı; o satırlar ' +
      'miktarsız yazılır ve maliyete girmez.'));
  }

  /* Eşleşmeyenler en çok kullanılandan başlıyor ve öneriler yanında:
     "DOMATES 6 reçetede ~ DOMATES SALKIM" satırı Excel'i düzeltmek için
     doğrudan eyleme dönüşüyor. Eşleşmeyen malzeme maliyeti eksik bırakır. */
  if (p.unmatched && p.unmatched.length) {
    detail.appendChild(h('p', 'card-note',
      p.unmatched.length + ' malzeme adı ana listede bulunamadı — bunlar ' +
      'ürün kartına bağlanmaz ve reçetenin maliyeti eksik kalır. Çoğu yazım ' +
      'farkı; Excel’de düzeltip yeniden aktarabilir ya da aşağıdaki ' +
      '“bağlanmamış malzemeler” kartından elle eşleştirebilirsiniz.'));
    detail.appendChild(
      buildTable(
        [
          { title: 'Malzeme', render: (r) => r.name },
          { title: 'Kaç reçetede', num: true, render: (r) => String(r.uses) },
          {
            title: 'Benzer ürün kartı',
            render: (r) => (r.suggestions.length ? r.suggestions.join(', ') : '—'),
          },
        ],
        p.unmatched,
        null
      )
    );
  }
}

function initRecipeImport() {
  const input = document.getElementById('import-file');
  const preview = document.getElementById('import-preview');
  const applyBtn = document.getElementById('import-apply');
  if (!input || !preview || !applyBtn) return;

  /* Dosya değişince Uygula tekrar kilitleniyor: bir dosyayı önizleyip
     başkasını uygulamak, gördüğünüzden farklı bir şey yazmak olurdu. */
  input.addEventListener('change', () => {
    applyBtn.disabled = true;
    const summary = document.querySelector('[data-card="recipe-import"] [data-slot="summary"]');
    summary.className = 'cleanup-summary';
    summary.textContent = input.files.length
      ? input.files[0].name + ' seçildi. “Önizle” ile ne olacağını görün.'
      : '';
    clear(document.querySelector('[data-card="recipe-import"] [data-slot="detail"]'));
  });

  preview.addEventListener('click', () => sendImport(false));
  applyBtn.addEventListener('click', () => sendImport(true));
}

/* --------------------------------------------------------------------- */
/* Düzeltme kuyruğu: kategori ve malzeme eşleştirme                       */
/* --------------------------------------------------------------------- */

/* Tek endpoint iki kartı besliyor (Giderler'de kategori, Reçeteler'de
   malzeme): ikisi de "veriyi düzelt" işi ve aynı sorgudan çıkıyor. */
async function loadCuration() {
  try {
    const response = await fetch('/panel/api/duzeltme', {
      headers: { Accept: 'application/json' },
    });
    if (response.status === 401) {
      window.location.href = '/panel/giris';
      return;
    }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    state.curation = await response.json();
    renderCategorize(state.curation);
    renderIngredients(state.curation);
  } catch (error) {
    /* Sessiz: kartlar hidden kalır. Düzeltme kuyruğu yardımcı bir yüzey,
       yüklenmemesi asıl ekranı bozmamalı. */
  }
}

function categorySelect(selected) {
  const select = h('select', 'curation-select');
  const empty = h('option', null, 'Kategori seç…');
  empty.value = '';
  select.appendChild(empty);
  (state.curation.categories || []).forEach((category) => {
    const option = h('option', null, category.name);
    option.value = String(category.id);
    if (selected && category.id === selected) option.selected = true;
    select.appendChild(option);
  });
  return select;
}

function curationStatus(card, message, kind) {
  const slot = document.querySelector('[data-card="' + card + '"] [data-slot="status"]');
  if (!slot) return;
  slot.textContent = message || '';
  slot.className = 'card-note' + (kind ? ' is-' + kind : '');
}

function renderCategorize(data) {
  const card = document.querySelector('[data-card="categorize"]');
  const block = data.uncategorized;
  card.hidden = block.count === 0;
  if (card.hidden) return;

  document.querySelector('[data-card="categorize"] [data-slot="note"]').textContent =
    block.count + ' kayıt · ' + block.suppliers +
    ' tedarikçi — tedarikçi başına tek seçim yeterli';

  const list = cardSlot('categorize', 'list');
  clear(list);

  block.groups.forEach((group) => {
    const row = h('div', 'curation-row');

    const info = h('div', 'curation-info');
    info.appendChild(h('span', 'curation-name', group.supplier));
    info.appendChild(
      h('span', 'curation-meta', group.count + ' kayıt · ' + group.total.text)
    );
    row.appendChild(info);

    const select = categorySelect(group.default_category_id);
    row.appendChild(select);

    /* "Sonraki fişlere de uygula" kartın asıl değeri: tek seçim hem geçmişi
       düzeltir hem gelecek fişleri otomatik kategoriler. Tedarikçi kimliğe
       bağlanmamışsa varsayılan yazılamaz, kutu da gösterilmez. */
    let applyFuture = null;
    if (group.can_set_default) {
      const label = h('label', 'curation-check');
      applyFuture = document.createElement('input');
      applyFuture.type = 'checkbox';
      applyFuture.checked = true;
      label.appendChild(applyFuture);
      label.appendChild(h('span', null, 'sonraki fişlere de uygula'));
      row.appendChild(label);
    }

    const button = h('button', 'primary-btn small', 'Ata');
    button.type = 'button';
    button.addEventListener('click', async () => {
      if (!select.value) {
        curationStatus('categorize', 'Önce kategori seçin.', 'error');
        return;
      }
      button.disabled = true;
      await assignCategory(
        group.receipt_ids,
        Number(select.value),
        applyFuture ? applyFuture.checked : false
      );
      button.disabled = false;
    });
    row.appendChild(button);

    list.appendChild(row);
  });
}

async function assignCategory(receiptIds, categoryId, setDefault) {
  try {
    const response = await fetch('/panel/api/kategori-ata', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({
        receipt_ids: receiptIds,
        category_id: categoryId,
        set_default: setDefault,
      }),
    });
    const payload = await response.json();
    if (!response.ok) {
      curationStatus(
        'categorize', payload.error || payload.detail || 'Atanamadı.', 'error'
      );
      return;
    }
    curationStatus('categorize', payload.message, 'done');
    await Promise.all([loadCuration(), load(state.period, state.tab)]);
  } catch (error) {
    curationStatus('categorize', 'Atanamadı: ' + error.message, 'error');
  }
}

function renderIngredients(data) {
  const card = document.querySelector('[data-card="ingredients"]');
  const block = data.ingredients;
  card.hidden = block.rows === 0;
  if (card.hidden) return;

  document.querySelector('[data-card="ingredients"] [data-slot="note"]').textContent =
    block.rows + ' satır · ' + block.names +
    ' ayrı isim — bir isim bir kez eşleştirilince tüm satırları bağlanır';

  const list = cardSlot('ingredients', 'list');
  clear(list);

  block.items.forEach((item) => {
    const row = h('div', 'curation-row');

    const info = h('div', 'curation-info');
    info.appendChild(h('span', 'curation-name', item.raw_name));
    let meta = item.rows + ' satır · ' + item.recipes.join(', ');
    if (item.more_recipes) meta += ' +' + item.more_recipes;
    info.appendChild(h('span', 'curation-meta', meta));
    row.appendChild(info);

    const select = h('select', 'curation-select');
    const empty = h(
      'option', null,
      item.candidates.length ? 'Ürün kartı seç…' : 'Benzer kart bulunamadı'
    );
    empty.value = '';
    select.appendChild(empty);
    /* Yalnızca eşiği geçen adaylar. Fiyatı olup olmadığı da yazıyor: fiyatsız
       karta bağlamak satırı bağlar ama maliyeti açmaz — kullanıcı bunu
       bilerek seçmeli. */
    item.candidates.forEach((candidate) => {
      /* Zayıf benzerlik AÇIKÇA işaretli. Gerçek veride "TAZE NANE" için
         "TAZE KEKİK" %63 ile öneriliyor — nane ile kekik ayrı bitki. Skoru
         yazmak yetmiyor, acele eden kullanıcı listenin başındakine basıyor;
         etiketin kendisi uyarmak zorunda. */
      const weak = candidate.score < 75;
      const option = h(
        'option', null,
        (weak ? '⚠ zayıf: ' : '') + candidate.name +
          ' (%' + candidate.score + ')' +
          (candidate.has_price ? ' · fiyatlı' : ' · fiyat yok')
      );
      option.value = String(candidate.product_id);
      select.appendChild(option);
    });
    row.appendChild(select);

    const button = h('button', 'primary-btn small', 'Bağla');
    button.type = 'button';
    button.disabled = item.candidates.length === 0;
    button.addEventListener('click', async () => {
      if (!select.value) {
        curationStatus('ingredients', 'Önce ürün kartı seçin.', 'error');
        return;
      }
      button.disabled = true;
      await linkIngredient(item.raw_name, Number(select.value));
      button.disabled = false;
    });
    row.appendChild(button);

    list.appendChild(row);
  });
}

async function linkIngredient(rawName, productId) {
  try {
    const response = await fetch('/panel/api/malzeme-esle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ raw_name: rawName, product_id: productId }),
    });
    const payload = await response.json();
    if (!response.ok) {
      curationStatus(
        'ingredients', payload.error || payload.detail || 'Bağlanamadı.', 'error'
      );
      return;
    }
    curationStatus('ingredients', payload.message, 'done');
    await Promise.all([loadCuration(), load(state.period, state.tab)]);
  } catch (error) {
    curationStatus('ingredients', 'Bağlanamadı: ' + error.message, 'error');
  }
}

/* Tedarikçi birleştirme kararı — Telegram butonlarıyla aynı sonucu doğurur.
   Kararın Telegram mesajına bağlı kalması, aylar önceki bir fişin mesajını
   bulmak demekti; sorular bu yüzden süresiz bekliyordu. */
async function decideMerge(suggestionId, accept) {
  try {
    const response = await fetch('/panel/api/tedarikci-birlestir', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ suggestion_id: suggestionId, accept: accept }),
    });
    const payload = await response.json();
    if (!response.ok) {
      curationStatus(
        'merge-queue', payload.error || payload.detail || 'Karar uygulanamadı.', 'error'
      );
      return;
    }
    curationStatus('merge-queue', payload.message, 'done');
    await load(state.period, 'suppliers');
  } catch (error) {
    curationStatus('merge-queue', 'Karar uygulanamadı: ' + error.message, 'error');
  }
}

/* --------------------------------------------------------------------- */
/* Arşivle ve temizle (yalnızca admin)                                    */
/* --------------------------------------------------------------------- */

/* Kart yalnızca admin'e görünür. Görünürlüğü sunucu belirliyor: yetkisiz
   kullanıcıda endpoint 403 döner ve kart hidden kalır. Yetkiyi JS'te karar
   vermek, rolü tarayıcıya sormak olurdu. */
async function loadCleanup(before) {
  const card = document.querySelector('[data-card="cleanup"]');
  const query = before ? '?before=' + encodeURIComponent(before) : '';
  try {
    const response = await fetch('/panel/api/temizlik' + query, {
      headers: { Accept: 'application/json' },
    });
    if (response.status === 403) {
      card.hidden = true;      // admin değil
      document.getElementById('month-access-note').textContent = 'Arşiv indirmek için işletme sahibi yetkisi gerekiyor.';
      return;
    }
    if (response.status === 401) {
      window.location.href = '/panel/giris';
      return;
    }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    renderCleanup(await response.json());
    card.hidden = false;
    document.getElementById('month-access-note').textContent = 'Arşiv indirme hazır. Aşağıdan tarihini seçebilirsin.';
  } catch (error) {
    card.hidden = true;
    const note = document.getElementById('month-access-note');
    note.textContent = 'Arşiv bilgileri alınamadı. ';
    const retry = h('button', 'ghost-btn', 'Tekrar dene'); retry.type = 'button';
    retry.addEventListener('click', () => loadCleanup(before)); note.appendChild(retry);
  }
}

function renderCleanup(data) {
  state.cleanup = data;
  const input = document.getElementById('cleanup-before');
  if (document.activeElement !== input) input.value = data.before;

  const note = document.querySelector('[data-card="cleanup"] [data-slot="note"]');
  note.textContent =
    'Belgeler ZIP olarak arşivlenir; kayıtlar veritabanında kalır. ' +
    'Silmek ayrı bir işlem — aşağıdaki bölümden, onay yazarak.';

  const summary = document.querySelector('[data-card="cleanup"] [data-slot="summary"]');
  summary.className = 'cleanup-summary';
  const button = document.getElementById('cleanup-run');
  const purgeButton = document.getElementById('cleanup-purge');
  if (!data.count) {
    summary.textContent = 'Bu tarihten önce kayıt yok.';
    button.disabled = true;
    if (purgeButton) purgeButton.disabled = true;
  } else {
    button.disabled = false;
    if (purgeButton) purgeButton.disabled = false;
    summary.textContent =
      data.count + ' kayıt (' + data.expense_count + ' gider, ' +
      data.income_count + ' gün sonu) · ' + data.files + ' belge dosyası' +
      (data.range ? ' · ' + data.range : '') +
      ' · onaylı gider ' + data.approved_total.text +
      (data.income_count ? ' · onaylı ciro ' + data.approved_income_total.text : '');
  }

  /* Arşive girecek kayıtların TAMAMI listelenir: ne olduğunu basmadan önce
     görmek, "emin misiniz?" sorusundan fazla bilgi verir. */
  const table = document.querySelector('[data-card="cleanup"] [data-slot="table"]');
  clear(table);
  if (data.items.length) {
    table.appendChild(
      buildTable(
        [
          { title: 'Fiş', num: true, render: (r) => String(r.receipt_id) },
          { title: 'Tarih', render: (r) => r.date },
          { title: 'Kayıt', render: (r) => r.label },
          { title: 'Tutar', num: true, render: (r) => r.total.text },
          { title: 'Durum', render: (r) => r.status },
          { title: 'Belge', render: (r) => (r.has_file ? 'var' : 'yok') },
        ],
        data.items,
        null
      )
    );
  }

  const archives = document.querySelector('[data-card="cleanup"] [data-slot="archives"]');
  clear(archives);
  if (data.archives.length) {
    archives.appendChild(document.createTextNode('Önceki arşivler: '));
    data.archives.forEach((archive, index) => {
      if (index) archives.appendChild(document.createTextNode(' · '));
      const link = h('a', 'archive-link', archive.name + ' (' + archive.size + ')');
      link.href = '/panel/arsiv/' + encodeURIComponent(archive.name);
      archives.appendChild(link);
    });
  }
}

/* purge=false (varsayılan): yalnızca arşiv üretilir, hiçbir kayıt silinmez.
   purge=true: onay metni sunucuya gönderilir; sunucu da ayrıca doğruluyor —
   tarayıcıdaki kontrol kolaylık, karar sunucuda. */
async function runCleanup(purge) {
  const button = document.getElementById(purge ? 'cleanup-purge' : 'cleanup-run');
  const summary = document.querySelector('[data-card="cleanup"] [data-slot="summary"]');
  const before = document.getElementById('cleanup-before').value;
  const confirmInput = document.getElementById('cleanup-confirm');
  const confirmText = confirmInput ? confirmInput.value.trim() : '';

  if (purge && confirmText !== CLEANUP_CONFIRM) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent =
      'Silme onaylanmadı. Onay alanına tam olarak "' + CLEANUP_CONFIRM +
      '" yazın. Hiçbir şey yapılmadı.';
    return;
  }

  button.disabled = true;
  summary.className = 'cleanup-summary';
  summary.textContent = purge ? 'Arşivleniyor ve silinecek…' : 'Arşiv hazırlanıyor…';

  try {
    const response = await fetch('/panel/api/temizlik', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(
        purge
          ? { before: before, purge: true, confirm: confirmText }
          : { before: before }
      ),
    });
    const payload = await response.json();
    if (!response.ok) {
      summary.className = 'cleanup-summary is-error';
      summary.textContent = payload.error || payload.detail || 'Arşiv başarısız.';
      button.disabled = false;
      return;
    }

    summary.className = 'cleanup-summary is-done';
    summary.textContent = payload.summary;
    if (confirmInput) confirmInput.value = '';
    /* Arşiv sunucuda duruyor; indirme kolaylık. Tarayıcı indirmeyi kaçırsa
       bile veri kaybı yok — dosya diskte. */
    window.location.href = payload.download;
    await refreshAll();
    await loadCleanup(before);
  } catch (error) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'Arşiv başarısız: ' + error.message;
    button.disabled = false;
  }
}

/** Karar/düzeltme sonrası: kuyruk ve açık sekme birlikte tazelenir.
 *
 *  Özet sekmesindeyken kuyruğu ayrıca çekmiyoruz — dashboard yanıtı aksiyon
 *  merkezini zaten taşıyor; ikinci istek aynı sorguyu tekrarlardı. */
async function refreshAll() {
  const jobs = [load(state.period, state.tab)];
  if (state.tab === 'expenses') {
    jobs.push(loadInbox());
    jobs.push(loadCleanup(document.getElementById('cleanup-before').value));
  }
  if (state.tab === 'expenses' || state.tab === 'recipes') jobs.push(loadCuration());
  await Promise.all(jobs);
}


/* --------------------------------------------------------------------- */
/* Cari hesap                                                             */
/* --------------------------------------------------------------------- */
/* Bakiye saklanmıyor, hareketlerden hesaplanıyor:
     bakiye = açılış bakiyesi + veresiye alışlar − ödemeler

   Bu modülün başarısızlık biçimi çökmek değil, sessizce güncelliğini
   yitirmek: ödeme girilmezse bakiye yanlış olur ve DOĞRU GÖRÜNÜR. Bu yüzden
   her satır neyin bilinmediğini de taşıyor ve uyarı tutarın yanında duruyor,
   dipnotta değil. */

function ledgerTile(label, value, note) {
  const tile = h('div', 'tile');
  tile.appendChild(h('p', 'tile-label', label));
  tile.appendChild(h('p', 'tile-value', value));
  if (note) tile.appendChild(h('p', 'tile-label', note));
  return tile;
}

let supplierGeneration = 0;
function supplierIssues(row) {
  const issues = [];
  if (row.never_paid && row.balance.value > 0) issues.push('Son ödeme kaydı bulunmuyor.');
  else if (row.stale) issues.push('Ödeme kayıtlarının güncelliğini kontrol edin.');
  if (row.duplicate_suspects) issues.push('Mükerrer belge şüphesi var.');
  return issues;
}

function renderLedger(data) {
  state.ledger = data;
  const generation = ++supplierGeneration;
  document.getElementById('supplier-debt').textContent = data.total_debt.text;
  document.getElementById('supplier-debt-note').textContent = data.total_credit.value > 0
    ? 'Ayrıca ' + data.total_credit.text + ' kayıtlı alacak · borçtan düşülmedi'
    : 'Alacaklar hariç · kayıtlı borçların toplamı';
  const needsReview = data.rows.filter(row => supplierIssues(row).length);
  document.getElementById('supplier-review').textContent = String(needsReview.length);
  document.getElementById('supplier-attention-count').textContent = needsReview.length + ' hesap';
  const alerts = document.getElementById('supplier-alerts'); clear(alerts);
  if (!needsReview.length) alerts.appendChild(h('p', 'supplier-clear', 'Mevcut kayıtlarda kontrol uyarısı yok. Bu, hesapların dışarıdan doğrulandığı anlamına gelmez.'));
  needsReview.slice(0,3).forEach(row => {
    const alert = h('div', 'supplier-alert');
    alert.appendChild(h('span', 'warning-icon', '!'));
    const body = h('div', 'supplier-alert-copy'); body.appendChild(h('strong', '', row.name));
    supplierIssues(row).forEach(text => body.appendChild(h('p', '', text)));
    alert.appendChild(body);
    const button = h('button', 'ghost-btn', 'Hesabı aç →'); button.type = 'button';
    button.addEventListener('click', () => loadLedgerDetail(row.supplier_id)); alert.appendChild(button); alerts.appendChild(alert);
  });
  if (needsReview.length > 3) alerts.appendChild(h('p', 'card-note', 'Diğer ' + (needsReview.length - 3) + ' hesabın uyarısı aşağıdaki listede.'));
  renderSupplierAccounts(data, null);
  document.getElementById('supplier-month').textContent = '—';
  document.getElementById('supplier-month-note').textContent = 'Bu ayın alışları yükleniyor…';
  dashboardJSON('/panel/api/tedarikciler?period=this_month').then(month => {
    if (generation !== supplierGeneration) return;
    document.getElementById('supplier-month').textContent = month.total.text;
    document.getElementById('supplier-month-note').textContent = month.period.label + ' · onaylı giderler';
    renderSupplierAccounts(data, new Map(month.items.map(row => [row.id, row.amount.text])));
  }).catch(() => {
    if (generation !== supplierGeneration) return;
    document.getElementById('supplier-month-note').textContent = 'Alış bilgileri alınamadı.';
    const retry = h('button', 'metric-link', 'Tekrar dene'); retry.type = 'button';
    retry.addEventListener('click', () => renderLedger(data)); document.getElementById('supplier-month-note').appendChild(retry);
  });
}

function renderSupplierAccounts(data, monthly) {
  const slot = cardSlot('ledger-list', 'table'); clear(slot);
  document.querySelector('[data-card="ledger-list"] [data-slot="summary"]').textContent = data.rows.length + ' tedarikçi · bakiye tüm kayıtları, alış sütunu bu ayı kapsar';
  if (!data.rows.length) { slot.appendChild(h('h3', '', 'Henüz tedarikçi hesabı yok.')); slot.appendChild(h('p', 'card-note', 'Alış belgeleri ve ödemeler eklendiğinde hesaplar burada görünecek.')); return; }
  const columns = [
    {title:'Tedarikçi', render:r=>r.name},
    {title:'Bakiye', num:true, render:r=>r.balance.text},
    {title:'Bu ay alış', num:true, render:r=>monthly ? (monthly.get(r.supplier_id) || '0,00 TL') : '—'},
    {title:'Son ödeme', render:r=>r.last_payment_on || 'Kayıt yok'},
    {title:'Durum', render:r=>(r.never_paid && r.balance.value > 0) ? 'Ödeme kaydı yok' : supplierIssues(r).length ? 'Kontrol gerekiyor' : 'Uyarı yok'},
    {title:'Detay', render:()=> 'Hesabı aç →'}
  ];
  const table = buildTable(columns,data.rows,null,r=>loadLedgerDetail(r.supplier_id)); table.classList.add('supplier-table');
  table.querySelectorAll('tbody tr').forEach((tr,i)=> {
    Array.from(tr.children).forEach((td,j)=>td.dataset.label=columns[j].title);
    const cell=tr.children[4], text=cell.textContent; clear(cell);
    cell.appendChild(h('span','status-pill '+(supplierIssues(data.rows[i]).length ? 'attention':'success'),text));
  });
  slot.appendChild(table);
}

let accountRequest = 0;
let accountOrigin = null;
function closeSupplierAccount() {
  accountRequest++;
  const panel = document.querySelector('[data-tab-panel="ledger"]');
  panel.classList.remove('account-open');
  panel.querySelector('[data-card="ledger-detail"]').hidden = true;
  state.ledgerDetail = null;
  if (accountOrigin && accountOrigin.isConnected) accountOrigin.focus();
}
async function loadLedgerDetail(supplierId) {
  const request = ++accountRequest;
  accountOrigin = document.activeElement;
  const card = document.querySelector('[data-card="ledger-detail"]');
  // Never leave the previous supplier's payment form active while loading.
  state.ledgerDetail = null;
  card.hidden = true;
  try {
    const response = await fetch('/panel/api/cari/' + supplierId, {
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) throw new Error('Hesap bilgileri alınamadı.');
    const payload = await response.json();
    if (request !== accountRequest || state.tab !== 'ledger') return;
    ['pay-amount', 'pay-date', 'pay-note', 'opening-amount', 'opening-date', 'opening-note'].forEach(id => {
      document.getElementById(id).value = '';
    });
    renderLedgerDetail(payload);
    document.getElementById('pay-method').value = '';
    document.getElementById('entry-kind').value = 'payment';
    updateLedgerEntryKind();
    card.querySelector('[data-slot=opening-box]').open = false;
    document.querySelector('[data-tab-panel="ledger"]').classList.add('account-open');
    card.hidden = false;
    card.querySelector('[data-slot="title"]').focus({preventScroll:true});
    card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  } catch (error) {
    if (request !== accountRequest) return;
    closeSupplierAccount();
    showError('Tedarikçi hesabı alınamadı. Lütfen yeniden deneyin.');
  }
}

function renderLedgerDetail(data) {
  state.ledgerDetail = data;
  const balance = data.balance;
  document.getElementById('account-balance').textContent = balance.balance.text;
  document.getElementById('account-balance-label').textContent = balance.balance.value < 0 ? 'Alacak bakiyemiz (eksi)' : 'Kalan borcumuz';
  document.getElementById('account-purchases').textContent = data.month.purchases.text;
  document.getElementById('account-paid').textContent = data.month.payments.text;

  document.querySelector('[data-card="ledger-detail"] [data-slot="title"]').textContent =
    balance.name;

  const note = document.querySelector('[data-card="ledger-detail"] [data-slot="note"]');
  let text = 'Bakiye ' + balance.balance.text;
  if (balance.opening.value !== null) {
    text += ' · açılış ' + balance.opening.text +
      (balance.opening_date ? ' (' + balance.opening_date + ')' : '');
  }
  text += ' · Veresiye alış: ' + balance.purchases.text + ' · Elle eklenen borç: ' + balance.manual_debt.text + ' · Girilen ödeme: ' + balance.paid.text;
  if (balance.opening.value === null) text += ' · Önceden kalan borç isteğe bağlıdır; bakiye kayıtlı hareketlere göredir.';
  note.textContent = text;
  note.appendChild(h('p','','Son alış: '+(balance.last_purchase_on||'—')+' · Son ödeme: '+(balance.last_payment_on||'—')));
  note.appendChild(controlButton('Tedarikçiyi Düzenle',()=>editSupplierCard(data)));
  ['payment','debt'].forEach(kind=>note.appendChild(controlButton(kind==='payment'?'+ Ödeme':'+ Manuel Borç / Düzeltme',()=>{
    document.getElementById('entry-kind').value=kind;updateLedgerEntryKind();document.getElementById('pay-amount').focus();
  })));
  note.appendChild(controlButton('Açılış Bakiyesi',()=>{const box=document.querySelector('[data-slot="opening-box"]');box.open=true;document.getElementById('opening-amount').focus();}));

  const summary = document.querySelector('[data-card="ledger-detail"] [data-slot="summary"]');
  const issues = supplierIssues(balance);
  summary.className = issues.length ? 'cleanup-summary is-error' : 'cleanup-summary';
  summary.textContent = issues.join(' ');

  /* Ödeme şekli seçicisi: "veresiye" ve "ödenmedi" YOK. Bir ödemeyi veresiye
     yapmak diye bir şey olmadığı için sunucu da reddediyor; seçeneği hiç
     göstermemek reddedilen bir tıklamadan iyi. */
  const method = document.getElementById('pay-method');
  if (method && !method.options.length) {
    [
      ['', 'Ödeme şekli'],
      ['cash', 'Nakit'],
      ['bank_transfer', 'Banka'],
      ['business_card', 'İşletme kartı'],
      ['personal_card', 'Kişisel kart'],
      ['other', 'Diğer'],
    ].forEach(([value, label]) => {
      const option = h('option', null, label);
      option.value = value;
      method.appendChild(option);
    });
  }

  /* Açılış bakiyesi zaten girilmişse bölüm kapalı kalsın ama mevcut değer
     görünsün: üstüne yazmak isteyen bilerek yazsın. */
  const box = document.querySelector('[data-card="ledger-detail"] [data-slot="opening-box"]');
  if (box) {
    const openSummary = box.querySelector('summary');
    openSummary.textContent = balance.opening.value === null
      ? 'Önceden kalan borç (isteğe bağlı)'
      : 'Önceden kalan borç: ' + balance.opening.text +
        (balance.opening_date ? ' (' + balance.opening_date + ')' : '');

  }

  const rows = data.statement;

  const statement = cardSlot('ledger-detail', 'statement');
  clear(statement);
  if (!rows.length) {
    statement.appendChild(
      h('p', 'card-note', 'Henüz hareket yok. Yukarıdaki kutudan borç veya ödeme ekleyebilirsiniz.')
    );
    return;
  }

  statement.appendChild(
    buildTable(
      [
        { title: 'Tarih', render: (r) => r.date },
        { title: 'Hareket', render: (r) => r.kind },
        { title: 'Ayrıntı', render: r => r.note || '—' },
        { title: 'Borç', num: true, render: r => r.debit.text },
        { title: 'Ödeme', num: true, render: r => r.credit.text },
        { title: 'Bakiye', num: true, render: r => r.balance.text },
        { title: 'Belge', render: r => r.receipt_id ? controlButton('#'+r.receipt_id,()=>openDetail(r.receipt_id)) : '—' },
      ], rows, null
    )
  );

  if (data.debts && data.debts.length) {
    const wrap = h('details', 'cleanup-danger');
    wrap.appendChild(h('summary', null, 'Yanlış girilen borcu sil'));
    data.debts.forEach(d => {
      const line = h('div', 'kv-row');
      line.appendChild(h('span', 'kv-label', d.date + ' — ' + d.amount.text + (d.note ? ' · ' + d.note : '')));
      const remove = h('button', 'ghost-btn small', 'Sil');
      remove.type = 'button';
      remove.addEventListener('click', () => {
        if (window.confirm(d.amount.text + ' borç kaydı silinsin mi? Kalan borç azalacak.')) {
          ledgerPost('/panel/api/cari/borc/' + d.id + '/sil', {}, remove);
        }
      });
      line.appendChild(remove);
      wrap.appendChild(line);
    });
    statement.appendChild(wrap);
  }

  /* Ödeme silme: yalnızca ödemelerde ve ayrı bir satır listesi olarak.
     Tablo satırına gömülü bir çöp kutusu yanlışlıkla tıklanıyor. */
  if (data.payments.length) {
    const list = h('div', 'kv-list');
    data.payments.forEach((p) => {
      const line = h('div', 'kv-row');
      line.appendChild(h('span', 'kv-label', p.date + ' — ' + p.amount.text));
      const remove = h('button', 'ghost-btn small', 'Sil');
      remove.type = 'button';
      remove.addEventListener('click', () => deletePayment(p.id, p.amount.text));
      const value = h('span', 'kv-value');
      value.appendChild(remove);
      line.appendChild(value);
      list.appendChild(line);
    });
    const wrap = h('details', 'cleanup-danger');
    wrap.appendChild(h('summary', null, 'Yanlış girilen ödemeyi sil'));
    wrap.appendChild(list);
    statement.appendChild(wrap);
  }
}

async function ledgerPost(url, body, button) {
  const activeRequest = accountRequest;
  if (!state.ledgerDetail) return false;
  const summary = document.querySelector('[data-card="ledger-detail"] [data-slot="summary"]');
  if (button) button.disabled = true;
  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body),
    });
    const payload = await response.json();
    if (activeRequest !== accountRequest || state.tab !== 'ledger') return false;
    if (!response.ok) {
      summary.className = 'cleanup-summary is-error';
      summary.textContent = payload.error || payload.detail || 'İşlem başarısız.';
      return false;
    }
    renderLedgerDetail(payload);
    summary.className = 'cleanup-summary is-done';
    summary.textContent = payload.message || 'Kaydedildi.';
    /* Liste ve toplamlar da tazelenir: bakiye türetildiği için tek doğru
       kaynak sunucu, tarayıcıda toplam güncellemiyoruz. */
    await load(state.period, 'ledger');
    return true;
  } catch (error) {
    summary.className = 'cleanup-summary is-error';
    summary.textContent = 'İşlem başarısız: ' + error.message;
    return false;
  } finally {
    if (button) button.disabled = false;
  }
}

function updateLedgerEntryKind() {
  const debt = document.getElementById('entry-kind').value === 'debt';
  document.getElementById('pay-method').hidden = debt;
  document.getElementById('pay-save').textContent = debt ? 'Borç ekle' : 'Ödeme ekle';
  document.getElementById('entry-help').textContent = debt
    ? 'Borç kaydı, borcunuzu artırır. Sistemde zaten bulunan bir faturayı tekrar eklemeyin. Tarih boşsa bugün kullanılır.'
    : 'Ödeme, tedarikçiye olan borcunuzu azaltır. Tarihi boş bırakırsanız bugün kaydedilir.';
}
function initLedger() {
  document.getElementById('entry-kind').addEventListener('change', updateLedgerEntryKind);
  document.getElementById('account-back').addEventListener('click', closeSupplierAccount);
  const paySave = document.getElementById('pay-save');
  if (paySave) {
    paySave.addEventListener('click', async () => {
      if (!state.ledgerDetail) return;
      const amount = document.getElementById('pay-amount');
      const ok = await ledgerPost(
        document.getElementById('entry-kind').value === 'debt' ? '/panel/api/cari/borc' : '/panel/api/cari/odeme',
        {
          supplier_id: state.ledgerDetail.balance.supplier_id,
          amount: amount.value,
          paid_on: document.getElementById('pay-date').value,
          method: document.getElementById('pay-method').value,
          note: document.getElementById('pay-note').value,
        },
        paySave
      );
      if (ok) {
        amount.value = '';
        document.getElementById('pay-note').value = '';
      }
    });
  }

  const openingSave = document.getElementById('opening-save');
  if (openingSave) {
    openingSave.addEventListener('click', () => {
      if (!state.ledgerDetail) return;
      ledgerPost(
        '/panel/api/cari/' + state.ledgerDetail.balance.supplier_id + '/acilis',
        {
          amount: document.getElementById('opening-amount').value,
          as_of: document.getElementById('opening-date').value,
          note: document.getElementById('opening-note').value,
        },
        openingSave
      );
    });
  }
}

function deletePayment(paymentId, amountText) {
  /* Onay soruluyor: ödeme silmek bakiyeyi yükseltir ve yanlış tıklanırsa
     tedarikçiye ikinci kez ödeme yapılmasına yol açabilir. */
  const summary = document.querySelector('[data-card="ledger-detail"] [data-slot="summary"]');
  if (!window.confirm(amountText + ' tutarındaki ödeme silinsin mi? Bakiye artacak.')) {
    summary.className = 'cleanup-summary';
    summary.textContent = 'Silme iptal edildi.';
    return;
  }
  ledgerPost('/panel/api/cari/odeme/' + paymentId + '/sil', {}, null);
}


const RENDERERS = {
  dashboard: renderDashboard,
  expenses: render,
  suppliers: renderSuppliers,
  products: renderProducts,
  recipes: renderRecipes,
  incomes: renderIncomes,
  staff: renderStaff,
  ledger: renderLedger,
};

function showError(message) {
  const box = document.getElementById('load-error');
  box.textContent = message || '';
  box.hidden = !message;
  if (message) { const retry = h('button', 'ghost-btn', 'Tekrar dene'); retry.type = 'button'; retry.addEventListener('click', () => load(state.period, state.tab)); box.appendChild(retry); }
}

async function load(period, tab) {
  const target = tab || state.tab;
  const config = TABS[target];
  if (!config) return;
  if (target === 'expenses') return loadDocuments();
  const main = document.getElementById('content');
  const dashboardPanel = document.querySelector('[data-tab-panel="dashboard"]');
  if (target === 'dashboard') { dashboardPanel.classList.add('is-loading'); dashboardPanel.classList.remove('is-unavailable'); }
  document.getElementById('loading-status').hidden = false;
  main.setAttribute('aria-busy', 'true'); // önceki render soluk kalır, sıçrama yok
  try {
    // Dönemsiz sekmelerde parametre hiç gönderilmiyor: sunucu da beklemiyor.
    const url = config.periodless
      ? config.url
      : config.url + '?period=' + encodeURIComponent(period);
    const response = await fetch(url, { headers: { Accept: 'application/json' } });
    if (response.status === 401) {
      window.location.href = '/panel/giris';
      return;
    }
    if (!response.ok) throw new Error('HTTP ' + response.status);
    RENDERERS[target](await response.json());
    const loaded = state[config.key];
    if (loaded && loaded.period) {
      document.getElementById('period-label').textContent = loaded.period.label;
    }
    showError('');
  } catch (error) {
    // Hata sekmeden bağımsız bir şeritte: eskiden Giderler sekmesinin
    // hero satırına yazılıyordu ve başka sekmedeyken hiç görünmüyordu.
    if (target === 'dashboard') dashboardPanel.classList.add('is-unavailable');
    showError('Veriler alınamadı. Lütfen tekrar deneyin.');
  } finally {
    document.getElementById('loading-status').hidden = true;
    main.setAttribute('aria-busy', 'false');
    if (target === 'dashboard') dashboardPanel.classList.remove('is-loading');
  }
}

/** Sekme değiştirir ve verisini çeker. Aksiyon merkezi de bunu kullanıyor. */
function selectTab(name) {
  if (window.isletiyoAllowedPage && !window.isletiyoAllowedPage(name)) {
    showError('Bu modül işletmenizin paketinde kapalı.');
    return;
  }
  closeSupplierAccount();
  document.body.classList.toggle('management-active', name === 'management-summary');
  const label = document.querySelector('.tab[data-tab="' + name + '"]');
  if (label) {
    document.getElementById('page-crumb').textContent = label.textContent;
    const group=label.closest('details');if(group)group.open=true;
  }
  closeNavigation();
  if (['price-changes', 'month-end', 'help', 'finance', 'management-summary'].includes(name)) {
    state.tab = name;
    document.querySelectorAll('[data-tab-panel]').forEach(p => { p.hidden = p.dataset.tabPanel !== name; });
    document.querySelectorAll('.tab[data-tab]').forEach(b => { const active = b.dataset.tab === name; b.classList.toggle('is-active', active); if (active) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current'); });
    document.querySelector('.filters').hidden = true;
    showError('');
    if (name === 'finance') document.dispatchEvent(new CustomEvent('finance:open'));
    if (name === 'management-summary') {
      document.getElementById('content').setAttribute('aria-busy', 'false');
      document.dispatchEvent(new CustomEvent('management:open'));
    }
    if (name === 'month-end') { loadCleanup(); document.getElementById('month-access-note').textContent = 'Arşiv indirme işletme sahibine açıktır.'; }
    return;
  }
  if (!TABS[name]) return;
  const tabs = Array.from(document.querySelectorAll('.tab[data-tab]'));
  const already = name === state.tab;
  state.tab = name;

  tabs.forEach((tab) => {
    const active = tab.dataset.tab === name;
    tab.classList.toggle('is-active', active);
    if (active) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
    if (active && tab.closest('details')) tab.closest('details').open = true;
  });
  document.querySelectorAll('[data-tab-panel]').forEach((panel) => {
    panel.hidden = panel.dataset.tabPanel !== name;
  });
  document.querySelector('.filters').hidden = PERIODLESS_TABS.indexOf(name) !== -1;

  if (already) return;
  // Her sekme kendi verisini çeker; dönem filtresi (varsa) ortak.
  load(state.period, name);
  if (name === 'expenses') {
    loadInbox();
    loadCleanup();    // kart yalnızca admin'e açılır (403 -> hidden)
    loadCuration();   // kategorisiz kayıtlar kartı
  }
  if (name === 'recipes') loadCuration();   // eşleşmeyen malzemeler kartı
}

function initTabs() {
  document.querySelectorAll('.tab[data-tab]').forEach((tab) => {
    tab.addEventListener('click', () => {
      // Sekmeye elle gelen kullanıcı tam listeyi görmek istiyor. Kova
      // daraltması yalnızca Özet'ten inildiğinde sürer (openBucket onu
      // selectTab'dan SONRA değil, önce kurar ve buradan geçmez).
      state.inboxFilter = null;
      selectTab(tab.dataset.tab);
    });
  });
}

/* --------------------------------------------------------------------- */
/* Kontroller                                                             */
/* --------------------------------------------------------------------- */
function buildPeriodButtons(options) {
  const wrap = document.getElementById('period-buttons');
  clear(wrap);
  options.forEach((option) => {
    const button = h('button', 'period-btn', option.label);
    button.type = 'button';
    button.dataset.period = option.key;
    if (option.key === state.period) button.classList.add('is-active');
    button.addEventListener('click', () => {
      if (state.period === option.key) return;
      state.period = option.key;
      wrap.querySelectorAll('.period-btn').forEach((other) =>
        other.classList.toggle('is-active', other.dataset.period === option.key)
      );
      load(state.period);
    });
    wrap.appendChild(button);
  });
}

function initViewToggles() {
  document.querySelectorAll('[data-card]').forEach((card) => {
    const name = card.dataset.card;
    const buttons = card.querySelectorAll('.toggle-btn');
    if (!buttons.length) return;
    buttons.forEach((button) => {
      button.addEventListener('click', () => {
        const view = button.dataset.view;
        state.views[name] = view;
        buttons.forEach((other) => other.classList.toggle('is-active', other === button));
        card.querySelectorAll('[data-slot="chart"], [data-slot="table"]').forEach((slot) => {
          slot.hidden = slot.dataset.slot !== view;
        });
        // Gizliyken genişlik 0 ölçülür; grafiğe dönerken yeniden çiz.
        if (view === 'chart' && name === 'months' && state.data) {
          renderMonthChart(cardSlot('months', 'chart'), state.data.by_month);
        }
        if (view === 'chart' && name === 'product-spend' && state.products) {
          renderProducts(state.products);
        }
        if (view === 'chart' && name === 'trend' && state.dashboard) {
          renderTrend(state.dashboard.trend);
        }
      });
    });
  });
}

function initTheme() {
  const button = document.getElementById('theme-toggle');
  const label = document.getElementById('theme-label');
  const stored = localStorage.getItem(THEME_KEY);
  document.documentElement.dataset.theme = stored === 'dark' ? 'dark' : 'light';

  const isDark = () =>
    document.documentElement.dataset.theme === 'dark' ||
    (!document.documentElement.dataset.theme &&
      window.matchMedia('(prefers-color-scheme: dark)').matches);

  const sync = () => {
    label.textContent = isDark() ? 'Açık tema' : 'Koyu tema';
    button.setAttribute('aria-pressed', isDark() ? 'true' : 'false');
  };
  sync();

  button.addEventListener('click', () => {
    const next = isDark() ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    localStorage.setItem(THEME_KEY, next);
    sync();
    // SVG metin/çizgi renkleri CSS değişkeninden geliyor; yeniden çizim gerekmez.
  });
}

/* Arşiv kartı: tarih değişince önizleme tazelenir.
   - "Arşivle ve indir" → hiçbir şey silmez, tek tık.
   - "Arşivle ve sil"   → onay metni yazılmasını ister (ayrı düğme). */
function initCleanup() {
  const input = document.getElementById('cleanup-before');
  const button = document.getElementById('cleanup-run');
  if (!input || !button) return;
  input.addEventListener('change', () => loadCleanup(input.value));
  button.addEventListener('click', () => runCleanup(false));

  const purgeButton = document.getElementById('cleanup-purge');
  if (purgeButton) purgeButton.addEventListener('click', () => runCleanup(true));
}

function initResize() {
  let timer = null;
  window.addEventListener('resize', () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      if (state.data && state.views.months === 'chart') {
        renderMonthChart(cardSlot('months', 'chart'), state.data.by_month);
      }
      if (state.dashboard?.trend && state.views.trend === 'chart' && state.tab === 'dashboard') {
        renderTrend(state.dashboard.trend);
      }
    }, 150);
  });
}

async function boot() {
  tooltip.init();
  drawer.init();
  initTheme();
  initTabs();
  initNavigation();
  initDashboardLayout();
  initCommandMenu();
  initViewToggles();
  initCleanup();
  initLedger();
  initRecipeImport();
  initInvoiceImport();
  initStaff();
  initResize();

  // Dönem düğmeleri sunucudan gelen listeden kurulur — /rapor ile aynı dönemler.
  buildPeriodButtons([
    { key: 'today', label: 'Bugün' },
    { key: 'week', label: 'Son 7 gün' },
    { key: 'this_month', label: 'Bu ay' },
    { key: 'last_month', label: 'Geçen ay' },
    { key: 'all', label: 'Tüm zamanlar' },
  ]);
  // Açılış sekmesi Özet ve dönemsiz: filtre çubuğu baştan gizli.
  document.querySelector('.filters').hidden =
    PERIODLESS_TABS.indexOf(state.tab) !== -1;

  const platformPage = window.initializeIsletiyo ? await window.initializeIsletiyo() : null;
  if (window.location.hash === '#management-summary' && (!window.isletiyoAllowedPage || window.isletiyoAllowedPage('management-summary'))) selectTab('management-summary');
  else if (platformPage && platformPage !== state.tab) selectTab(platformPage);
  else await load(state.period, state.tab);
}

document.addEventListener('DOMContentLoaded', boot);
document.addEventListener('management:navigate', (event) => {
  const { tab, receiptId, supplierId } = event.detail || {};
  if (receiptId && Number.isInteger(receiptId) && receiptId > 0) openDetail(receiptId);
  else if (['ledger', 'products', 'finance', 'expenses'].includes(tab)) {
    selectTab(tab);
    if (tab === 'ledger' && Number.isInteger(supplierId) && supplierId > 0) loadLedgerDetail(supplierId);
  }
});


/* V1 presentation: all amounts come from existing authorized endpoints. */
function actionReason(key) {
  if (key.includes('payment')) return 'Ödeme bilgisi kayıt kontrolü için gerekli.';
  if (key.includes('amount')) return 'Eksik tutar veya tarih, toplamları etkileyebilir.';
  if (key.includes('duplicate')) return 'Aynı giderin iki kez sayılmadığını kontrol et.';
  if (key.includes('unreadable')) return 'Belge okunamadı; kaynağını kontrol et.';
  if (key.includes('supplier')) return 'Alışların doğru tedarikçide toplandığını doğrula.';
  return 'Belgeyi inceleyerek bilgilerini doğrula.';
}

function closeNavigation() {
  const sidebar = document.getElementById('sidebar');
  if (window.innerWidth <= 1200 && sidebar.contains(document.activeElement)) document.getElementById('nav-toggle').focus();
  sidebar.classList.remove('is-open');
  sidebar.removeAttribute('role');
  sidebar.removeAttribute('aria-modal');
  document.getElementById('nav-toggle').setAttribute('aria-expanded', 'false');
  document.getElementById('nav-backdrop').hidden = true;
  document.body.classList.remove('nav-open');
}

function initNavigation() {
  const toggle = document.getElementById('nav-toggle');
  const sidebar = document.getElementById('sidebar');
  toggle.addEventListener('click', () => {
    if (sidebar.classList.contains('is-open')) { closeNavigation(); return; }
    sidebar.classList.add('is-open');
    sidebar.setAttribute('role', 'dialog');
    sidebar.setAttribute('aria-modal', 'true');
    toggle.setAttribute('aria-expanded', 'true');
    document.getElementById('nav-backdrop').hidden = false;
    document.body.classList.add('nav-open');
    sidebar.querySelector('button').focus();
  });
  document.getElementById('nav-backdrop').addEventListener('click', () => { closeNavigation(); toggle.focus(); });
  document.addEventListener('keydown', event => {
    if (!sidebar.classList.contains('is-open')) return;
    if (event.key === 'Escape') { closeNavigation(); toggle.focus(); }
    if (event.key === 'Tab') {
      const nodes = Array.from(sidebar.querySelectorAll('button, summary')).filter(n => n.getClientRects().length);
      const first = nodes[0], last = nodes[nodes.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  });
  window.addEventListener('resize', () => { if (window.innerWidth > 1200) closeNavigation(); });
  document.querySelectorAll('[data-go]').forEach(b => b.addEventListener('click', () => selectTab(b.dataset.go)));
  document.querySelectorAll('[data-upload]').forEach(b => b.addEventListener('click', () => {
    selectTab('expenses');
    document.getElementById('document-upload').open = true;
    const heading = document.getElementById('upload-heading');
    heading.scrollIntoView({block: 'start'}); heading.focus();
  }));
}


function controlButton(text, action) {
  const button = h('button', 'ghost-btn small', text); button.type = 'button';
  button.addEventListener('click', action); return button;
}
function controlMoney(value) {
  return value === null || value === undefined ? '—' :
    new Intl.NumberFormat('tr-TR', {style:'currency', currency:'TRY', minimumFractionDigits:Number(value)%1?2:0, maximumFractionDigits:2}).format(Number(value));
}
function controlSlot(name) {
  const node = document.getElementById('control-' + name); clear(node); return node;
}
function controlAccount(id) { selectTab('ledger'); loadLedgerDetail(id); }
function controlIssue(row) {
  if (row.entity_type === 'receipt') return () => openDetail(row.entity_id);
  if (row.entity_type === 'supplier') return () => controlAccount(row.entity_id);
  return () => selectTab(row.entity_type === 'income_report' ? 'incomes' : 'expenses');
}
function controlDocuments(node, data) {
  if (!data.items.length) { controlEmpty(node,'Bekleyen belge yok','Yeni kayıtlar burada görünür.'); return; }
  let overflow;
  data.items.forEach((row,index) => {
    let destination=node;
    if(index>=5) {
      if(!overflow){overflow=h('details','ops-disclosure');overflow.appendChild(h('summary','', 'Diğer '+(data.items.length-5)+' belge'));node.appendChild(overflow);}
      destination=overflow;
    }
    const missing=row.required_fields?.length?row.required_fields:(row.missing||[]);
    const fields=missing.map(k=>({report_date:'Rapor tarihi',register_id:'Kasa kimliği',z_number:'Z no',gross_total:'Ciro'}[k]||k));
    destination.appendChild(controlWorkRow({
      title:row.kind==='income'?'Z raporu #'+row.receipt_id:row.supplier,
      description:row.status_text+(fields.length?' · Eksik / doğrulanmalı: '+fields.join(', '):''),
      amount:row.total.text,date:row.date_text,label:'Belgeyi aç',
      action:()=>openDetail(row.receipt_id),tone:fields.length?'warning':'neutral'
    }));
  });
  if(data.count>data.items.length)node.appendChild(controlButton('Tüm '+data.count+' belgeyi gör',()=>selectTab(data.items[0]?.kind==='income'?'incomes':'expenses')));
}

function renderUnmapped(data, node) {
  clear(node);
  node.appendChild(h('p', 'card-note', data.count + ' farklı fiş adı · Eşleştirme yalnızca yönetici seçimiyle yapılır.'));
  if (!data.items.length) node.appendChild(h('p', 'empty-note', 'Tanıtılması gereken ürün yok.'));
  data.items.forEach(row => {
    const item = h('article', 'control-product');
    item.append(h('h3', '', row.raw_name), h('small', '', row.normalized_name),
      h('p', '', (row.quantity_raw || row.quantity || 'Miktar eksik') + ' · Satır: ' + (row.amount || '—') +
        (row.unit_price ? ' · Birim fiyat: ' + row.unit_price : '')),
      h('p', 'card-note', (row.supplier || 'Tedarikçi eksik') + ' · ' + (row.date || 'Tarih eksik') +
        ' · #' + row.receipt_id + ' · ' + row.document_count + ' farklı belge'));
    const actions = h('div', 'control-actions');
    const leave = action => () => { node.closest('dialog')?.close(); action(); };
    actions.append(controlButton('Belgeyi gör', leave(() => openDetail(row.receipt_id))),
      controlButton('Ürüne bağla', leave(() => openProductMapping(row, false))));
    item.appendChild(actions); node.appendChild(item);
  });
  const page = async offset => {
    try { renderUnmapped(await dashboardJSON('/panel/api/urunler/tanitilmamis?offset=' + offset), node); }
    catch (error) { node.appendChild(h('p', 'error', 'Liste alınamadı. Yeniden deneyin.')); }
  };
  if (data.offset) node.appendChild(controlButton('Önceki', () => page(Math.max(0, data.offset - data.limit))));
  if (data.offset + data.limit < data.count) node.appendChild(controlButton('Sonraki', () => page(data.offset + data.limit)));
}

function controlJump(section) {
  const node = document.getElementById('control-section-' + section);
  if (!node) return;
  if (node.tagName === 'DETAILS') node.open = true;
  node.scrollIntoView({behavior:window.matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth', block:'start'});
  node.focus({preventScroll:true});
}
function controlQuality(kpi) {
  return ({complete:'Tam veri', partial:'Kısmi veri', unavailable:'Veri yetersiz'}[kpi?.quality_status] || 'Kayıtlı verilere göre');
}
function controlEmpty(node, title='Kontrol gerektiren kayıt yok', note='Her şey güncel görünüyor.') {
  const empty=h('div','ops-empty');
  empty.append(h('strong','',title),h('p','',note));node.appendChild(empty);
}
function controlWorkRow({title,description,amount,date,label='İncele',action,tone='neutral'}) {
  const row=h('div','ops-work-row');
  const mark=h('span','ops-mark '+tone, tone==='critical'?'!':tone==='warning'?'!':'·');
  mark.setAttribute('aria-hidden','true');
  const copy=h('div','ops-work-copy');
  copy.append(h('strong','',title),h('p','',description));
  const meta=h('div','ops-work-meta');
  if(amount)meta.appendChild(h('span','ops-money',amount));
  if(date)meta.appendChild(h('small','',date));
  const button=controlButton(label,action);
  const arrow=h('span','ops-action-arrow','↗');arrow.setAttribute('aria-hidden','true');button.appendChild(arrow);
  row.append(mark,copy,meta,button);return row;
}
function controlShortDate(value) {
  if(!value)return '—';
  const date=new Date(value);
  return Number.isNaN(date.getTime())?'—':date.toLocaleDateString('tr-TR',{day:'numeric',month:'short'});
}
function controlPriceChange(row) {
  if(!row.comparable || !row.unit || row.percentage_change===null || row.percentage_change===undefined)return 'Karşılaştırılamıyor';
  const value=Number(row.percentage_change);
  return (value>0?'+':'')+value.toLocaleString('tr-TR',{maximumFractionDigits:1})+'%';
}
function initDashboardLayout() {
  const compact=window.matchMedia('(max-width: 800px)');
  const kpis=document.getElementById('control-kpis');
  const overview=document.querySelector('.desk-overview');
  const finance=document.getElementById('control-section-finance');
  const compose=()=>{
    const focused=document.activeElement;
    const restore=kpis.contains(focused);
    if(compact.matches)overview.insertBefore(kpis,finance);
    else overview.before(kpis);
    if(restore)focused.focus({preventScroll:true});
  };
  compact.addEventListener('change',compose);compose();
}

function initCommandMenu() {
  const trigger=document.getElementById('desk-search');
  const open=()=>{
    if(document.querySelector('dialog[open]'))return;
    const {dialog,form}=controlDialog('Nereye gitmek istersiniz?');
    dialog.classList.add('desk-command');
    const input=controlField(form,'Sayfa veya işlem ara');
    input.placeholder='Örn. belgeler, ürün tanıt, gün sonu';
    input.autocomplete='off';
    const results=h('div','desk-command-results');
    results.setAttribute('aria-label','Eşleşen sayfa ve işlemler');form.appendChild(results);
    const entries=[['Belge ekle','Fiş ve fatura yükleme',()=>document.querySelector('[data-upload]').click()],
      ['Ürünleri tanıt','Fişteki adı ürün kartına bağla',openUnmappedWorkspace],
      ...Array.from(document.querySelectorAll('#sidebar [data-tab]')).filter(node=>!node.hidden).map(node=>[
        node.textContent.trim(),({dashboard:'Günlük kontrol listeniz',expenses:'Fişler, faturalar ve onaylar',incomes:'Z raporları ve ciro',ledger:'Tedarikçi borç ve ödemeleri',products:'Ürün kartları ve alış fiyatları'}[node.dataset.tab]||'Çalışma alanını aç'),
        ()=>{const group=node.closest('details');if(group)group.open=true;selectTab(node.dataset.tab);}
      ])];
    const normalize=text=>text.toLocaleLowerCase('tr-TR').normalize('NFD').replace(/[\u0300-\u036f]/g,'').replace(/ı/g,'i');
    const draw=()=>{
      clear(results);const query=normalize(input.value.trim());
      const matched=entries.filter(([name,note])=>normalize(name+' '+note).includes(query));
      matched.forEach(([name,note,action])=>{
        const button=controlButton('',()=>{dialog.close();action();});
        const copy=h('span');copy.append(h('strong','',name),h('small','',note));
        button.append(copy,h('span','desk-command-arrow','↗'));results.appendChild(button);
      });
      if(!matched.length)results.appendChild(h('p','card-note','Eşleşen sayfa bulunamadı. Başka bir kelime deneyin.'));
    };
    input.addEventListener('input',draw);
    input.addEventListener('keydown',event=>{if(event.key==='ArrowDown'){event.preventDefault();results.querySelector('button')?.focus();}});
    results.addEventListener('keydown',event=>{
      if(!['ArrowDown','ArrowUp'].includes(event.key))return;
      const buttons=Array.from(results.querySelectorAll('button'));
      const index=buttons.indexOf(document.activeElement);if(index<0)return;
      event.preventDefault();
      if(event.key==='ArrowUp'&&index===0)input.focus();
      else buttons[Math.min(buttons.length-1,index+(event.key==='ArrowDown'?1:-1))]?.focus();
    });
    form.addEventListener('submit',event=>{event.preventDefault();results.querySelector('button')?.click();});
    draw();input.focus();
  };
  trigger.addEventListener('click',open);
  document.addEventListener('keydown',event=>{
    if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'){
      event.preventDefault();open();
    }
  });
}

let controlQueueFilter='all';

// Presentation-only work queue. Every destination uses the existing workspaces.
function renderControlQueue(data) {
  const today=controlSlot('today');
  const categories=[
    ['all','Öncelikler'],['pending','Belgeler'],['prices','Fiyatlar'],
    ['income','Gün sonu'],['unmapped','Ürünler'],['suppliers','Hesaplar']
  ];
  const counts=controlSlot('counts');
  categories.forEach(([key,label])=>{
    const count=data.today.find(row=>row.section===key)?.count||0;
    const button=controlButton(label,()=>{
      controlQueueFilter=key;renderControlQueue(data);
      document.querySelector('[data-queue-filter="'+key+'"]')?.focus({preventScroll:true});
    });
    button.dataset.queueFilter=key;
    button.setAttribute('aria-pressed',String(controlQueueFilter===key));
    button.setAttribute('aria-controls','control-today');
    button.setAttribute('aria-label',key==='all'?label:label+': '+count+' kayıt');
    if(key!=='all')button.appendChild(h('span','desk-filter-count',String(count)));
    counts.appendChild(button);
  });
  const queue=[];
  const add=(section,item)=>queue.push({...item,section});
  if(controlQueueFilter==='all')data.issues.items.filter(row=>row.severity==='critical').slice(0,2)
    .forEach(row=>add('issues',{title:row.title,description:row.description,tone:'critical',action:controlIssue(row)}));
  data.prices.items.filter(row=>row.comparable&&row.unit&&row.percentage_change!==null&&row.percentage_change!==undefined).forEach(row=>add('prices',{
    title:row.product_name,description:(Number(row.percentage_change)>0?'Fiyat artışı':'Fiyat hareketi')+' · '+(row.supplier_name||'Tedarikçi belirtilmedi'),
    amount:controlMoney(row.previous_price)+' → '+controlMoney(row.current_price)+' / '+row.unit,
    date:controlPriceChange(row)+' · '+controlShortDate(row.current_date),tone:Number(row.percentage_change)>0?'warning':'neutral',action:()=>openProductInfo(row)
  }));
  data.pending.items.forEach(row=>add('pending',{
    title:row.supplier,description:row.status_text+' · Belge #'+row.receipt_id,
    amount:row.total.text,date:row.date_text,label:'Belgeyi aç',action:()=>openDetail(row.receipt_id)
  }));
  data.income.missing_days.forEach(day=>add('income',{
    title:'Gün sonu raporu eksik',description:controlShortDate(day)+' için onaylı Z raporu bulunamadı.',
    tone:'warning',label:'Kontrol et',action:()=>controlJump('income')
  }));
  data.income.items.forEach(row=>add('income',{
    title:'Z raporu #'+row.receipt_id,description:row.status_text,
    amount:row.total?.text,date:row.date_text,label:'Belgeyi aç',action:()=>openDetail(row.receipt_id)
  }));
  data.unmapped.items.forEach(row=>add('unmapped',{
    title:row.raw_name,description:'Tanıtılmamış ürün · '+(row.supplier||'Tedarikçi belirtilmedi'),
    date:controlShortDate(row.date),label:'Ürünü tanıt',action:()=>openProductMapping(row)
  }));
  data.suppliers.alerts.forEach(row=>add('suppliers',{
    title:row.title,description:row.description,tone:'warning',label:'Hesabı aç',action:controlIssue(row)
  }));
  if(!data.suppliers.alerts.length)data.suppliers.items.filter(row=>row.status!=='ready'||row.warnings.length).forEach(row=>add('suppliers',{
    title:row.supplier_name,description:row.status==='unavailable'?'Hesap verisi eksik':'Tedarikçi hesabını kontrol edin',
    amount:controlMoney(row.balance),label:'Hesabı aç',action:()=>controlAccount(row.supplier_id)
  }));
  const seen=new Set();
  const selected=controlQueueFilter==='all'?queue.filter(row=>{
    if(row.section==='issues')return true;
    if(seen.has(row.section))return false;seen.add(row.section);return true;
  }):queue.filter(row=>row.section===controlQueueFilter);
  selected.slice(0,6).forEach(item=>{
    const row=controlWorkRow(item);row.dataset.category=item.section;
    const paths={pending:'M6 3h8l4 4v14H6zM14 3v5h4M9 12h6M9 16h6',
      prices:'M4 17l5-5 4 2 7-9M14 5h6v6',income:'M4 5h16v16H4zM8 3v4M16 3v4M4 10h16M9 14h6',
      unmapped:'m12 3 9 5-9 5-9-5 9-5ZM3 8v9l9 5 9-5V8M12 13v9',suppliers:'M3 7h18v14H3zM8 7V3h8v4M3 12h18'};
    if(paths[item.section]) {
      const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
      svg.setAttribute('viewBox','0 0 24 24');
      const path=document.createElementNS(svg.namespaceURI,'path');path.setAttribute('d',paths[item.section]);
      svg.appendChild(path);row.querySelector('.ops-mark').replaceChildren(svg);
    }
    today.appendChild(row);
  });
  if(!selected.length)controlEmpty(today,
    controlQueueFilter==='all'?'Kontrol listeniz boş':'Bu başlıkta listelenecek kayıt yok',
    controlQueueFilter==='all'?'Kayıt kapsamını aşağıdan inceleyebilir veya yeni belge ekleyebilirsiniz.':'İlgili çalışma alanından tüm kayıtları inceleyebilirsiniz.');
  const footer=h('div','desk-queue-footer');
  footer.appendChild(h('span','',controlQueueFilter==='all'?'Öne çıkan kayıtlar · diğer işler için başlıkları kullanın':'İlk '+Math.min(selected.length,6)+' kayıt gösteriliyor'));
  const section=controlQueueFilter;
  const destinations={pending:'Tüm belgeleri kontrol et',prices:'Fiyatları incele',income:'Gün sonlarını kontrol et',unmapped:'Ürünleri tanıt',suppliers:'Tüm hesapları incele'};
  if(section!=='all')footer.appendChild(controlButton(destinations[section]+' →',()=>section==='unmapped'?openUnmappedWorkspace():controlJump(section)));
  today.appendChild(footer);
}
function renderDashboard(data) {
  state.dashboard=data;
  const openSections=data.today.filter(row=>row.count>0).length;
  document.getElementById('control-status').textContent=data.finance.pending_document_count>0
    ? data.finance.pending_document_count+' belge kararınızı bekliyor. Kontrol listeniz aşağıda.'
    : openSections?'Kontrol gerektiren kayıtlarınız var. Önceliklerden başlayın.'
    : 'Kayıtlı verilerde açık iş görünmüyor. Veri kapsamını aşağıdan kontrol edin.';
  document.getElementById('control-period').textContent=controlShortDate(data.period?.start_date)+' – '+controlShortDate(data.period?.end_date);
  const time=new Date(data.generated_at);
  const hour=Number(time.toLocaleTimeString('en-GB',{timeZone:'Europe/Istanbul',hour:'2-digit',hour12:false}));
  document.getElementById('control-greeting').textContent=Number.isNaN(hour)?'Merhaba':hour<12?'Günaydın':hour<18?'İyi günler':'İyi akşamlar';
  document.getElementById('control-updated').textContent=Number.isNaN(time.getTime())?'Güncelleme zamanı alınamadı':
    'Son güncelleme '+time.toLocaleTimeString('tr-TR',{hour:'2-digit',minute:'2-digit'});
  const kpis=controlSlot('kpis');
  const zQuality=data.income.quality;
  const zKnown=Boolean(zQuality?.coverage_start);
  const values=[
    ['Bu ay onaylı gider',controlMoney(data.finance.approved_expenses.amount),'Onaylı · '+controlQuality(data.finance.approved_expenses),()=>controlJump('finance')],
    ['Bekleyen belgeler',data.finance.pending_document_count+' belge','Tüm dönemler · onay bekliyor',()=>controlJump('pending')],
    ['Tedarikçi borç bakiyesi',controlMoney(data.finance.supplier_balance.amount),controlQuality(data.finance.supplier_balance)+' · güncel hesap',()=>controlJump('suppliers')],
    ['Gün sonu',zKnown?data.income.missing_days.length+' eksik gün':'Kapsam belirsiz',data.income.count+' bekleyen Z · '+controlQuality(zQuality),()=>controlJump('income')]
  ];
  values.forEach(([label,value,note,action])=>{
    const card=controlButton('',action);card.className='ops-kpi';
    card.append(h('span','ops-kpi-label',label),h('strong','',value),h('small','',note));kpis.appendChild(card);
  });

  renderControlQueue(data);


  const finance=controlSlot('finance');
  const approved=h('div','ops-finance-approved');
  approved.append(h('small','ops-eyebrow','ONAYLANMIŞ KAYITLAR'));
  [['Bu ay alış / gider',data.finance.approved_expenses],['Bu ay ciro',data.finance.revenue]].forEach(([label,kpi])=>{
    const row=h('div','ops-finance-line');const copy=h('div');
    copy.append(h('span','',label),h('small','',controlQuality(kpi)));
    row.append(copy,h('strong','ops-money',controlMoney(kpi.amount)));approved.appendChild(row);
  });
  const pending=h('div','ops-finance-pending');
  pending.append(h('small','ops-eyebrow','BEKLEYEN KAYITLAR'),h('strong','ops-money',controlMoney(data.finance.pending_expenses.amount)),
    h('p','',data.finance.pending_expenses.count+' gider belgesi · tüm dönemler'),
    h('small','',controlQuality(data.finance.pending_expenses)+'. Onaylı toplamlara dahil değildir.'));
  finance.append(approved,pending);

  const products=controlSlot('unmapped');
  products.append(h('strong','',data.unmapped.count+' tanıtılmamış ürün adı'),
    controlButton('Ürünleri tanıt',()=>openUnmappedWorkspace()));
  const prices=controlSlot('prices');
  prices.appendChild(h('p','card-note',data.prices.count+' değişim · '+data.prices.excluded_pairs+' karşılaştırılamayan çift. Aynı birimdeki onaylı alışlar.'));
  const comparablePrices=data.prices.items.filter(row=>row.comparable && row.unit && row.percentage_change!==null && row.percentage_change!==undefined);
  comparablePrices.forEach(row=>{
    const item=h('div','ops-price-row');const copy=h('div');
    copy.append(h('strong','',row.product_name),h('small','',row.supplier_name||'Tedarikçi belirtilmedi'));
    const numbers=h('div','ops-price-values');
    numbers.append(h('span','ops-money',controlMoney(row.previous_price)+' → '+controlMoney(row.current_price)+' / '+(row.unit||'—')),
      h('small',Number(row.percentage_change)>0?'ops-warning':'',controlPriceChange(row)));
    item.append(copy,numbers,controlButton('İncele',()=>openProductInfo(row)));prices.appendChild(item);
  });
  if(!comparablePrices.length)controlEmpty(prices,'Karşılaştırılabilir fiyat hareketi yok','Yalnızca güvenilir, aynı birimdeki alışlar gösterilir.');

  const suppliers=controlSlot('suppliers');
  const attention=data.suppliers.items.filter(row=>row.status!=='ready'||row.warnings.length).slice(0,5);
  if(attention.length) {
    const columns=[
      {title:'Tedarikçi',render:r=>r.supplier_name},
      {title:'Bu ay alış',num:true,render:r=>controlMoney(r.purchases)},
      {title:'Bakiye',num:true,render:r=>controlMoney(r.balance)},
      {title:'Son ödeme',render:r=>controlShortDate(r.last_payment_on)},
      {title:'Durum',render:r=>r.status==='unavailable'?'Veri yetersiz':'Kontrol et'},
      {title:'',render:r=>controlButton('Hesabı aç',()=>controlAccount(r.supplier_id))}
    ];
    const table=buildTable(columns,attention,null);table.classList.add('ops-table');
    table.querySelectorAll('tbody tr').forEach(tr=>Array.from(tr.children).forEach((td,i)=>td.dataset.label=columns[i].title));
    suppliers.appendChild(table);
  } else controlEmpty(suppliers,'Listelenen hesaplarda ek uyarı yok','Tüm hesapları tedarikçiler bölümünden inceleyebilirsiniz.');
  if(data.suppliers.alerts.length){
    const more=h('details','ops-disclosure');more.appendChild(h('summary','',data.suppliers.alerts.length+' hesap uyarısını göster'));
    data.suppliers.alerts.forEach(row=>more.appendChild(controlButton(row.title+' · '+row.description,controlIssue(row))));
    suppliers.appendChild(more);
  }
  suppliers.appendChild(h('p','card-note','Özette sunulan hesaplardan en fazla 5 dikkat kaydı gösterilir.'));

  document.getElementById('control-pending-count').textContent=data.pending.count+' belge';
  document.getElementById('control-income-count').textContent=data.income.missing_days.length+' eksik · '+data.income.count+' bekleyen';
  controlDocuments(controlSlot('pending'),data.pending);
  const income=controlSlot('income');
  income.appendChild(h('p','card-note',zKnown?'Kapsam: '+controlShortDate(zQuality.coverage_start)+' – '+controlShortDate(zQuality.coverage_through)+' · '+controlQuality(zQuality):
    'Onaylı Z kapsamı henüz belirlenemiyor. Yükleme tarihi rapor tarihi yerine kullanılmaz.'));
  if(data.income.missing_days.length){
    const days=h('div','ops-days');
    data.income.missing_days.forEach(day=>days.appendChild(controlButton(controlShortDate(day)+' · eksik',()=>selectTab('incomes'))));
    income.appendChild(days);
  }
  controlDocuments(income,data.income);
  data.income.alerts.forEach(row=>income.appendChild(controlButton(row.title+' · '+row.description,controlIssue(row))));
  const issues=controlSlot('issues');
  if(!data.issues.count)controlEmpty(issues);
  data.issues.items.forEach(row=>issues.appendChild(controlWorkRow({title:row.title,description:row.description,tone:row.severity,action:controlIssue(row)})));
  document.getElementById('control-issue-count').textContent=data.issues.count;
  if(data.issues.count>data.issues.items.length)issues.appendChild(h('p','card-note',data.issues.count+' kayıttan ilk '+data.issues.items.length+' kayıt gösteriliyor.'));
}
async function openUnmappedWorkspace() {
  const {dialog,form}=controlDialog('Tanıtılmamış ürünler');
  dialog.classList.add('ops-product-workspace');
  const node=h('div','ops-product-list');form.appendChild(node);
  node.appendChild(h('p','card-note','Ürünler yükleniyor…'));
  try {renderUnmapped(await dashboardJSON('/panel/api/urunler/tanitilmamis'),node);}
  catch(_){clear(node);controlEmpty(node,'Ürünler alınamadı','Bağlantınızı kontrol edip tekrar deneyin.');
    node.appendChild(controlButton('Tekrar dene',()=>{dialog.close();openUnmappedWorkspace();}));}
}

async function dashboardJSON(url) {
  const response = await fetch(url, {headers:{Accept:'application/json'}});
  if (response.status === 401) { location.href='/panel/giris'; throw new Error('Oturum sona erdi.'); }
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'İşlem tamamlanamadı.');
  return data;
}
let controlDialogId = 0;
function controlDialog(title) {
  const previous=document.activeElement.closest('dialog')?.returnFocus || document.activeElement;
  const dialog=h('dialog','control-dialog');const form=h('form');
  dialog.returnFocus=previous;
  const head=h('div','ops-dialog-head');const heading=h('h2','',title);
  heading.id='control-dialog-title-'+(++controlDialogId);
  dialog.setAttribute('aria-labelledby',heading.id);
  head.append(heading,controlButton('Kapat',()=>dialog.close()));
  form.appendChild(head);dialog.appendChild(form);
  dialog.addEventListener('keydown',event=>{
    if(event.key!=='Tab')return;
    const items=Array.from(dialog.querySelectorAll('button, input, select, textarea, a[href], [tabindex]'))
      .filter(node=>!node.disabled && node.tabIndex>=0 && node.getClientRects().length);
    const first=items[0],last=items[items.length-1];
    if(event.shiftKey && document.activeElement===first){event.preventDefault();last.focus();}
    else if(!event.shiftKey && document.activeElement===last){event.preventDefault();first.focus();}
  });
  dialog.addEventListener('close',()=>{dialog.remove();if(previous?.isConnected)previous.focus();});
  document.body.appendChild(dialog);dialog.showModal();return {dialog,form};
}

function controlField(form,label,type='text') {
  const wrapper=h('label','control-field',label);
  const input=h(type==='select'?'select':'input'); if(type!=='select') input.type=type;
  input.setAttribute('aria-label',label);
  wrapper.appendChild(input); form.appendChild(wrapper); return input;
}
async function openProductMapping(row, createNew=false) {
  const {dialog,form}=receiptActionDialog('Ürünü tanıt');
  const source=h('div','ops-source-name');source.append(h('small','','Belgedeki isim'),h('strong','',row.raw_name||row.name));form.appendChild(source);
  const context=[row.supplier||row.supplier_name,row.date||null,row.receipt_id?'Belge #'+row.receipt_id:null].filter(Boolean);
  if(context.length)source.appendChild(h('p','ops-source-meta',context.join(' · ')));
  const modes=h('div','ops-mapping-switch');modes.setAttribute('aria-label','Ürün tanıtma yöntemi');
  [[false,'Mevcut ürüne bağla'],[true,'Yeni ürün oluştur']].forEach(([mode,label])=>{
    const button=receiptActionButton(label,()=>{if(mode!==createNew){dialog.close();openProductMapping(row,mode);}});
    button.setAttribute('aria-pressed',String(mode===createNew));modes.appendChild(button);
  });form.appendChild(modes);
  const message=h('p','card-note'); message.setAttribute('role','status'); form.appendChild(message);
  let options;
  try { options=await receiptActionJSON('/panel/api/urunler/secenekler'); }
  catch(error) { message.textContent='Ürün seçenekleri alınamadı. Lütfen tekrar deneyin.';
    form.appendChild(receiptActionButton('Tekrar dene',()=>{dialog.close();openProductMapping(row,createNew);}));return; }
  if(!dialog.isConnected) return;
  let picker,name,unit,category,note,search;
  if(createNew) {
    name=receiptActionField(form,'Ürün adı'); name.required=true; name.maxLength=256;
    unit=receiptActionField(form,'Temel birim','select');
    options.units.forEach(value=>{const option=h('option','',value);option.value=value;unit.appendChild(option);});
    category=receiptActionField(form,'Kategori','select'); category.appendChild(h('option','','Seçilmedi'));
    category.options[0].value='';
    options.categories.forEach(row=>{const option=h('option','',row.name);option.value=row.id;category.appendChild(option);});
    note=receiptActionField(form,'Not (opsiyonel)');note.maxLength=255;
    form.appendChild(h('p','card-note','Temel birimi reçetede kullandığınız birim olarak seçin: krema için litre gibi.'));
  } else {
    search=receiptActionField(form,'Ürün ara');search.maxLength=120;
    picker=receiptActionField(form,'Ürün kartı','select');picker.required=true;
    const fill=rows=>{clear(picker);const blank=h('option','','Ürün seçin');blank.value='';picker.appendChild(blank);
      rows.forEach(row=>{const option=h('option','',row.name+' · '+(row.base_unit||'birim eksik')+(row.reviewed?'':' · henüz incelenmedi'));option.value=row.id;picker.appendChild(option);});};
    fill(options.products);
    let generation=0,timer;
    search.addEventListener('input',()=>{clearTimeout(timer);const own=++generation;timer=setTimeout(async()=>{
      try {const data=await receiptActionJSON('/panel/api/urunler/secenekler?q='+encodeURIComponent(search.value));if(own===generation)fill(data.products);}
      catch(error){message.textContent='Arama sonuçları alınamadı. Tekrar deneyin.';}
    },250);});
  }
  form.appendChild(h('p','card-note','Fişte okunan miktar: '+(row.quantity_raw||row.quantity||'Eksik')+' · Satır tutarı: '+(row.amount||'—')));
  const quantity=receiptActionField(form,'Bu satırın toplam miktarı (isteğe bağlı)');
  quantity.maxLength=64;quantity.placeholder='Örnek: 1000 ml veya 1 lt';
  form.appendChild(h('p','card-note','5 × 200 ml ambalaj için 1000 ml yazın. Yalnızca bu satır düzeltilir. Boş bırakılırsa mevcut miktar korunur.'));
  const remember=receiptActionField(form,'Bu fiş adını sonraki belgeler için hatırla','checkbox');
  remember.checked=createNew||row.unmapped!==false; remember.disabled=createNew;
  form.appendChild(h('p','card-note','Aynı fiş adı ileride bu ürüne bağlanır; ambalaj miktarı otomatik dönüştürülmez.'));
  const history=receiptActionField(form,'Geçmiş kayıtları da bu ürüne bağla (yalnızca aynı isim)','checkbox');
  history.checked=false;
  const sync=()=>{history.disabled=!remember.checked;if(!remember.checked)history.checked=false;};remember.addEventListener('change',sync);sync();
  form.appendChild(h('p','card-note','Geçmiş kayıtların miktarları değişmez.'));
  const save=h('button','primary-btn','Kaydet');save.type='submit';form.appendChild(save);
  form.addEventListener('submit',async event=>{
    event.preventDefault();save.disabled=true;message.textContent='Kaydediliyor…';
    const id=row.line_item_id;
    const body=createNew?{line_item_id:id,name:name.value,base_unit:unit.value,category_id:category.value?Number(category.value):null,note:note.value,include_history:history.checked}:
      {product_id:Number(picker.value),remember_alias:remember.checked,include_history:history.checked};
    if(quantity.value.trim())body.quantity_raw=quantity.value.trim();
    try {
      const response=await fetch(createNew?'/panel/api/urunler/satirdan':'/panel/api/satirlar/'+id+'/urun',{
        method:createNew?'POST':'PATCH',headers:{'Content-Type':'application/json',Accept:'application/json'},body:JSON.stringify(body)});
      const result=await response.json();
      if(!response.ok){const error=new Error(response.status<500&&typeof result.detail==='string'?result.detail:'Kaydedilemedi. Lütfen tekrar deneyin.');error.userFacing=true;throw error;}
      dialog.close();
      if(drawer.detail && drawer.detail.receipt_id===row.receipt_id) await openDetail(row.receipt_id);
      await refreshAll();
      if(result.warnings.length){const info=receiptActionDialog('Ürün bağlandı');info.form.appendChild(h('p','',result.warnings.join(' ')));}
      else if(drawer.detail?.receipt_id===row.receipt_id)drawerMessage('Satır '+result.product_name+' ürününe bağlandı. Onaylı alış ve geçerli miktar, bu ürünü kullanan reçetelerin maliyetine yansır.','ok');
    }catch(error){message.textContent=error.userFacing?error.message:'Kaydedilemedi. Bağlantınızı kontrol edip tekrar deneyin.';save.disabled=false;}
  });
}
function productLineActions(row,receiptId,editable) {
  const node=h('div','control-actions');
  node.appendChild(h('span','',row.unmapped?'Tanıtılmamış':row.product_name||'Ürün kartı yok'));
  if(editable){
    const input={...row,receipt_id:receiptId};
    node.appendChild(receiptActionButton(row.unmapped?'Ürüne Bağla':'Değiştir',()=>openProductMapping(input)));
    if(row.unmapped)node.appendChild(receiptActionButton('Yeni Ürün Kartı',()=>openProductMapping(input,true)));
  }
  return node;
}
function openProductInfo(row) {
  const {dialog,form}=controlDialog(row.product_name);
  form.append(h('p','card-note',(row.supplier_name||'Tedarikçi belirtilmedi')+' · '+controlShortDate(row.current_date)),
    h('p','ops-money',controlMoney(row.previous_price)+' → '+controlMoney(row.current_price)+' / '+(row.unit||'—')),
    h('p','',controlPriceChange(row)));
  const actions=h('div','control-actions');
  const leave=action=>()=>{dialog.close();action();};
  actions.append(controlButton('Önceki belge',leave(()=>openDetail(row.previous_receipt_id))),
    controlButton('Son belge',leave(()=>openDetail(row.current_receipt_id))));
  if(row.supplier_id)actions.appendChild(controlButton('Tedarikçiyi gör',leave(()=>controlAccount(row.supplier_id))));
  actions.appendChild(controlButton('Ürünler',leave(()=>selectTab('products'))));form.appendChild(actions);
}

// Document workspace uses existing read endpoints; it does not change receipt states.
let documentGeneration = 0, documentFilter = 'all', documentRows = [];
function documentStage(status) {
  if (status === 'approved') return ['approved','Onaylandı','success','Detay'];
  if (status === 'processing_failed') return ['failed','İşlenemedi','error','İncele'];
  if (status === 'processing') return ['processing','İşleniyor','','Durumu gör'];
  if (status === 'received') return ['processing','Alındı','','Durumu gör'];
  return ['review','Kontrol gerekiyor','attention','İncele'];
}
async function loadDocuments() {
  const generation = ++documentGeneration, list = document.getElementById('documents-list');
  documentRows = [];
  clear(list); list.appendChild(h('p','empty-note','Belgeler yükleniyor…')); list.setAttribute('aria-busy','true');
  ['docs-review','docs-approved','docs-failed'].forEach(id=>document.getElementById(id).textContent='—');
  document.getElementById('docs-scope').textContent='';
  try {
    const [inbox, approved, month] = await Promise.all([
      dashboardJSON('/panel/api/kuyruk'), dashboardJSON('/panel/api/ozet?period=all'), dashboardJSON('/panel/api/ozet?period=this_month')
    ]);
    if (generation !== documentGeneration) return;
    render(approved); // Existing reports remain available in the secondary disclosure.
    const tools = document.querySelector('.document-tools:not(#document-upload)');
    if (!document.getElementById('document-report-period')) {
      const label = h('label', 'document-scope', 'Rapor dönemi ');
      const select = h('select', 'curation-select'); select.id = 'document-report-period';
      approved.period.options.forEach(option => { const item = h('option', '', option.label); item.value = option.key; select.appendChild(item); });
      select.value = 'all';
      select.addEventListener('change', async () => { select.disabled = true; try { render(await dashboardJSON('/panel/api/ozet?period=' + encodeURIComponent(select.value))); } catch (_) { showError('Rapor alınamadı.'); } finally { select.disabled = false; } });
      label.appendChild(select); tools.querySelector('summary').after(label);
    } else document.getElementById('document-report-period').value = 'all';
    const records = new Map(approved.rows.map(row=>[row.receipt_id,{...row,status:'approved'}]));
    inbox.items.forEach(row=>records.set(row.receipt_id,row));
    documentRows = [...records.values()].sort((a,b)=>b.receipt_id-a.receipt_id);
    document.getElementById('docs-review').textContent=inbox.items.filter(r=>documentStage(r.status)[0]==='review').length;
    document.getElementById('docs-failed').textContent=inbox.items.filter(r=>r.status==='processing_failed').length;
    document.getElementById('docs-approved').textContent=month.totals.count;
    document.getElementById('docs-scope').textContent='Tüm dönemlerden '+documentRows.length+' kayıt · Yeni eklenenler önce.'+(approved.rows_truncated ? ' Onaylı kayıtların '+approved.rows_truncated+' tanesi liste sınırı nedeniyle gösterilmiyor.' : '');
    renderDocuments();
  } catch (_) {
    if (generation !== documentGeneration) return;
    clear(list); list.appendChild(h('p','empty-note','Belgeler alınamadı.'));
    const retry=h('button','ghost-btn','Tekrar dene'); retry.addEventListener('click',loadDocuments); list.appendChild(retry);
  } finally { if(generation===documentGeneration) list.setAttribute('aria-busy','false'); }
}
function renderDocuments() {
  const list=document.getElementById('documents-list'); clear(list);
  document.querySelectorAll('[data-doc-filter]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.docFilter===documentFilter)));
  const rows=documentRows.filter(r=>documentFilter==='all'||documentStage(r.status)[0]===documentFilter);
  if (!rows.length) {
    const box=h('div','empty-state');
    box.appendChild(h('h3','',documentFilter==='processing'?'İşlem durumu henüz listelenemiyor.':documentFilter==='all'?'Henüz belge yok.':'Bu durumda belge yok.'));
    box.appendChild(h('p','',documentFilter==='processing'?'Yeni alınan ve işlenen belgeleri şu an Telegram üzerinden takip edebilirsin.':documentFilter==='all'?'İlk fiş veya faturanı eklediğinde burada takip edebilirsin.':'Diğer kayıtlar için Tümü filtresini seçebilirsin.'));
    if(documentFilter==='all') { const add=h('button','primary-btn','+ Belge Ekle'); add.addEventListener('click',()=>document.querySelector('[data-tab-panel="expenses"] [data-upload]').click()); box.appendChild(add); }
    list.appendChild(box); return;
  }
  const columns=[
    {title:'Tedarikçi / Belge no',render:r=>r.supplier},
    {title:'Belge tarihi',render:r=>r.date_text||'—'},
    {title:'Toplam',num:true,render:r=>r.total.text},
    {title:'Yüklenme',render:r=>r.uploaded_text||'—'},
    {title:'Durum / Beklenen işlem',render:r=>documentStage(r.status)[1]},
    {title:'Detay',render:r=>documentStage(r.status)[3]+' →'}
  ];
  const table=buildTable(columns,rows,null,r=>openDetail(r.receipt_id)); table.classList.add('document-table');
  table.querySelectorAll('tbody tr').forEach((tr,i)=>{
    const row=rows[i], stage=documentStage(row.status);
    Array.from(tr.children).forEach((td,j)=>td.dataset.label=columns[j].title);
    tr.children[0].appendChild(h('small','document-secondary','Belge no: '+(row.document_number||'—')));
    const cell=tr.children[4]; clear(cell); cell.appendChild(h('span','status-pill '+stage[2],stage[1]));
    cell.appendChild(h('small','document-secondary',stage[0]==='failed'?'Panelden yeniden okuma henüz yok.':stage[0]==='review'?(row.status==='duplicate_suspected'?'Mükerrer olasılığını kontrol et.':row.status==='quality_check_failed'?'Belge görüntüsünü kontrol et.':'Okunan bilgileri kontrol et.'):'İşlem gerekmiyor.'));
  }); list.appendChild(table);
}
document.querySelectorAll('[data-doc-filter]').forEach(b=>b.addEventListener('click',()=>{documentFilter=b.dataset.docFilter;renderDocuments();}));
document.getElementById('docs-refresh').addEventListener('click',loadDocuments);

async function editSupplierCard(data) {
  const {dialog,form}=controlDialog('Tedarikçiyi Düzenle');
  const name=controlField(form,'Tedarikçi adı');name.value=data.supplier.name;name.required=true;name.maxLength=256;
  const tax=controlField(form,'Vergi numarası');tax.value=data.supplier.tax_number||'';tax.maxLength=32;
  const message=h('p','card-note');message.setAttribute('role','status');form.appendChild(message);
  const save=h('button','primary-btn','Kaydet');save.type='submit';form.appendChild(save);
  form.addEventListener('submit',async event=>{
    event.preventDefault();save.disabled=true;
    try {
      const response=await fetch('/panel/api/tedarikciler/'+data.balance.supplier_id,{
        method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name.value,tax_number:tax.value||null})});
      const result=await response.json();if(!response.ok){const error=new Error(response.status<500&&typeof result.detail==='string'?result.detail:'Kaydedilemedi. Lütfen tekrar deneyin.');error.userFacing=true;throw error;}
      dialog.close();await loadLedgerDetail(data.balance.supplier_id);await refreshAll();
    }catch(error){message.textContent=error.userFacing?error.message:'Kaydedilemedi. Bağlantınızı kontrol edip tekrar deneyin.';save.disabled=false;}
  });
}
