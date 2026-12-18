"use strict";
window.initializeIsletiyo = async function () {
  if (document.body.dataset.platformEnabled !== "true") return null;
  const node = (tag, cls, text) => {const e=document.createElement(tag);if(cls)e.className=cls;if(text)e.textContent=text;return e;};
  const modules={expenses:"documents",incomes:"incomes",products:"products","price-changes":"products",ledger:"ledger",finance:"finance",suppliers:"suppliers",recipes:"recipes","management-summary":"reports","month-end":"archive"};
  try {
    const response=await fetch("/panel/platform/settings");if(!response.ok)throw new Error("İşletme ayarları yüklenemedi.");
    const cfg=await response.json();
    window.isletiyoAllowedPage=page=>!modules[page]||cfg.modules.includes(modules[page]);
    const root=document.documentElement;const shell=document.querySelector('.astra-shell');
    if(shell){shell.style.setProperty('--accent',cfg.accent);shell.style.setProperty('--accent-subtle',cfg.accent+'16');}
    root.style.setProperty('--tenant-accent',cfg.accent);
    const rgb=cfg.accent.slice(1).match(/../g).map(v=>parseInt(v,16)/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4);
    root.style.setProperty('--tenant-accent-text',rgb[0]*.2126+rgb[1]*.7152+rgb[2]*.0722>.179?'#142e25':'#ffffff');
    root.dataset.theme=cfg.theme==='system'?(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'):cfg.theme;
    const themeLabel=document.querySelector('#theme-label');if(themeLabel)themeLabel.textContent=root.dataset.theme==='dark'?'Açık tema':'Koyu tema';
    document.querySelector('#theme-toggle')?.setAttribute('aria-pressed',String(root.dataset.theme==='dark'));
    const mark=document.querySelector('.sidebar-brand');
    if(mark){
      mark.replaceChildren();
      if(cfg.logo_version){const image=node('img','tenant-logo');image.src='/panel/platform/logo?v='+cfg.logo_version;image.alt=cfg.display_name+' logosu';mark.append(image);}
      const copy=node('div','tenant-brand-name',cfg.display_name);copy.append(node('small','', 'isletiyo'));mark.append(copy);
    }
    document.title=cfg.display_name+' · İşletiyo';
    const hideModules=()=>document.querySelectorAll('[data-tab],[data-go],[data-ms-go]').forEach(e=>{
      const page=e.dataset.tab||e.dataset.go||e.dataset.msGo;if(!window.isletiyoAllowedPage(page))e.classList.add('tenant-module-hidden');
    });hideModules();
    if(!cfg.modules.includes('documents'))document.querySelectorAll('[data-upload]').forEach(e=>e.classList.add('tenant-module-hidden'));
    const dashboard=document.querySelector('[data-tab-panel="dashboard"]');
    if(dashboard){
      const grid=node('div','tenant-dashboard-grid');
      const elements={kpis:dashboard.querySelector('#control-kpis'),today:dashboard.querySelector('#control-section-today'),finance:dashboard.querySelector('#control-section-finance'),products:dashboard.querySelector('#control-section-unmapped'),suppliers:dashboard.querySelector('#control-section-suppliers'),prices:dashboard.querySelector('#control-section-prices'),records:dashboard.querySelector('.desk-records')};
      const cardModule={today:'documents',products:'products',suppliers:'ledger',prices:'products'};
      const order=[...cfg.cards,...Object.keys(elements).filter(k=>!cfg.cards.includes(k))];
      order.forEach(key=>{const e=elements[key];if(!e)return;e.dataset.tenantCard=key;e.classList.toggle('tenant-card-hidden',!cfg.cards.includes(key)||(cardModule[key]&&!cfg.modules.includes(cardModule[key])));grid.append(e);});
      dashboard.querySelector('.desk-heading').after(grid);
      dashboard.querySelectorAll('.desk-overview,.astra-purchasing').forEach(e=>e.hidden=true);
      if(!cfg.modules.includes('documents'))dashboard.querySelector('#control-section-pending')?.classList.add('tenant-card-hidden');
      if(!cfg.modules.includes('incomes'))dashboard.querySelector('#control-section-income')?.classList.add('tenant-card-hidden');
      if(!cfg.cards.length)grid.append(node('p','tenant-empty','Dashboard kartları platform ayarlarında kapalı. Menüden açık modüllere geçebilirsiniz.'));
    }
    if(cfg.announcements?.length){const box=node('section','tenant-announcements');box.setAttribute('aria-label','İşletiyo duyuruları');for(const item of cfg.announcements){const d=node('details');d.append(node('summary','',item.title),node('p','',item.body));box.append(d);}document.querySelector('#content').before(box);}
    if(cfg.support){
      document.body.classList.add('tenant-support-mode');
      const banner=node('div','tenant-support-banner',`Salt okunur destek oturumu · ${cfg.support.operator} · Bitiş: ${new Date(cfg.support.expires_at*1000).toLocaleTimeString('tr-TR')}`);
      const exit=node('a','', 'Oturumu kapat');exit.href='/panel/platform/support/end';banner.append(exit);document.querySelector('#content').before(banner);
      document.querySelectorAll('[data-upload]').forEach(e=>e.classList.add('tenant-module-hidden'));
      setTimeout(()=>location.replace('/panel/platform/support/end'),Math.max(0,cfg.support.expires_at*1000-Date.now()));
    } else {
      const help=document.querySelector('[data-tab-panel="help"]');
      if(help){
        const section=node('section','card tenant-help');section.append(node('h2','', 'İşletiyo desteği'));
        const form=node('form');const title=node('input');title.required=true;title.minLength=2;title.maxLength=160;
        const titleLabel=node('label','', 'Konu');titleLabel.append(title);const body=node('textarea');body.required=true;body.minLength=2;body.maxLength=4000;body.rows=4;const bodyLabel=node('label','', 'Açıklama');bodyLabel.append(body);
        const button=node('button','primary-btn','Destek talebi oluştur');button.type='submit';const message=node('p');message.setAttribute('role','status');
        form.append(titleLabel,bodyLabel,button,message);section.append(form);const list=node('div','tenant-ticket-list');section.append(list);help.append(section);
        async function refreshTickets(){const r=await fetch('/panel/platform/tickets');if(!r.ok)return;const data=await r.json();list.replaceChildren();for(const t of data.tickets){const p=node('p','',`${t.title} · ${t.status==='resolved'?'Çözüldü':t.status==='archived'?'Arşivlendi':'Açık'}`);list.append(p);}}
        form.addEventListener('submit',async e=>{e.preventDefault();button.disabled=true;try{const r=await fetch('/panel/platform/tickets',{method:'POST',headers:{'Content-Type':'application/json','X-Isletiyo-Request':'1'},body:JSON.stringify({title:title.value,body:body.value})});if(!r.ok)throw new Error('Talep gönderilemedi.');message.textContent='Talebiniz alındı.';form.reset();await refreshTickets();}catch(e){message.textContent=e.message;}finally{button.disabled=false;}});
        refreshTickets().catch(()=>{});
      }
    }
    const observer=new MutationObserver(hideModules);observer.observe(document.querySelector('#content'),{childList:true,subtree:true});
    return cfg.default_page;
  } catch(error) {
    const status=document.querySelector('#load-error');if(status){status.hidden=false;status.textContent=error.message;}
    return null;
  }
};
