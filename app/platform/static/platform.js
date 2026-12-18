"use strict";
(() => {
  const $ = (selector) => document.querySelector(selector);
  const state = {csrf: "", businesses: [], plans: [], view: "overview"};
  const labels = {overview: "Genel bakış", businesses: "İşletmeler", plans: "Paketler", audit: "İşlem geçmişi"};
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const dateText = value => value ? new Date(value.length === 10 ? value + "T12:00:00Z" : value).toLocaleDateString("tr-TR") : "—";
  const timestamp = value => new Date(value * 1000).toLocaleString("tr-TR", {dateStyle:"short",timeStyle:"short"});
  const money = value => new Intl.NumberFormat("tr-TR", {style:"currency",currency:"TRY",maximumFractionDigits:2}).format(value / 100);
  const planName = code => state.plans.find(p => p.code === code)?.name || code;
  const today = () => new Date().toISOString().slice(0,10);
  function notice(text, error=false) { const box=$("#notification"); box.textContent=text;box.hidden=false;box.className=error?"error":""; }
  async function api(path, options={}) {
    const response = await fetch("/platform/api" + path, {...options, headers:{...(options.body instanceof FormData?{}:{"Content-Type":"application/json"}),"X-Isletiyo-Request":"1","X-CSRF-Token":state.csrf,...options.headers}});
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      if(response.status===401 && path!=="/login") showLogin();
      throw new Error(body.detail || "İşlem tamamlanamadı. Yeniden deneyin.");
    }
    return body;
  }
  function showLogin(){state.csrf="";state.businesses=[];state.plans=[];window.BusinessDetails?.clear();document.querySelectorAll("dialog[open]").forEach(d=>d.close());$("#workspace").hidden=true;$("#login").hidden=false;}
  function status(b){
    if(b.status==="suspended") return ["Askıda","suspended"];
    if(b.subscription_end < today()) return ["Süresi doldu","warning"];
    return b.status==="trial" ? ["Deneme","warning"] : ["Aktif","active"];
  }
  function connection(b){return !b.connected?"Kurulum bekliyor":b.online?"Bağlı":"Bağlantı kontrolü gerekli";}
  function issue(b){
    if(b.status==="suspended")return "Erişim askıya alındı.";
    if(b.subscription_end<today())return "Abonelik süresi doldu.";
    if(!b.connected)return "İşletme bağlantısının kurulması gerekiyor.";
    if(!b.online)return "Son bağlantı 3 dakikadan eski.";
    const days=Math.ceil((new Date(b.subscription_end+"T00:00:00Z")-new Date(today()+"T00:00:00Z"))/86400000);
    if(days<=7)return `Aboneliğin bitmesine ${days} gün kaldı.`;
    return "";
  }
  function table(rows, filtered=false){
    if(!rows.length)return `<div class="empty"><strong>${filtered?"Eşleşen işletme bulunamadı":"İlk işletmeni ekle"}</strong><p>${filtered?"Arama veya durum filtresini değiştirebilirsin.":"Yeni bir çalışma alanı oluşturmak için işletme bilgilerini ve paketini tanımla."}</p>${filtered?"":'<button class="primary" data-create>+ Yeni işletme</button>'}</div>`;
    return `<div class="table-wrap"><table><thead><tr><th>İşletme</th><th>Paket</th><th>Abonelik</th><th>Bağlantı</th><th>Son gün</th><th><span class="sr-only">İşlemler</span></th></tr></thead><tbody>${rows.map(b=>{const [label,cls]=status(b);return `<tr><td><div class="business-cell"><span class="business-avatar">${esc(b.name.charAt(0).toLocaleUpperCase("tr"))}</span><div><strong>${esc(b.name)}</strong><small>${esc(b.slug)}</small></div></td><td>${esc(planName(b.plan_code))}</td><td><span class="pill ${cls}">${label}</span></td><td>${connection(b)}</td><td>${dateText(b.subscription_end)}</td><td><button class="table-action" data-edit="${b.id}">Yönet →</button></td></tr>`}).join("")}</tbody></table></div>`;
  }
  function render(){
    const rows=state.businesses;
    $("#nav-count").textContent=rows.length;
    const metrics=[["Toplam işletme",rows.length,"Tüm çalışma alanları"],["Aktif abonelik",rows.filter(b=>b.status==="active"&&b.access_allowed).length,"Süresi devam eden"],["Deneme sürecinde",rows.filter(b=>b.status==="trial"&&b.access_allowed).length,"İlk adımlarını atan"],["Kurulum bekleyen",rows.filter(b=>!b.connected).length,"Bağlantısı kurulacak"]];
    $("#metrics").innerHTML=metrics.map(([label,value,detail])=>`<div class="metric"><span>${label}</span><strong>${value}</strong><small>${detail}</small></div>`).join("");
    const attention=rows.filter(issue);$("#attention-count").textContent=attention.length;
    $("#attention").innerHTML=attention.length?attention.slice(0,4).map(b=>`<div class="attention-row"><span class="business-avatar">${esc(b.name.charAt(0))}</span><div><strong>${esc(b.name)}</strong><p>${esc(issue(b))}</p></div><button class="text-button" data-edit="${b.id}" aria-label="${esc(b.name)} işletmesini yönet">→</button></div>`).join(""):'<div class="empty"><strong>Takip listesi temiz.</strong><p>İlgi bekleyen işletmeler burada görünecek.</p></div>';
    $("#recent").innerHTML=table(rows.slice(0,5));renderBusinesses();renderPlans();
  }
  function renderBusinesses(){
    const query=$("#search").value.trim().toLocaleLowerCase("tr");const filter=$("#status-filter").value;
    const rows=state.businesses.filter(b=>(!query||`${b.name} ${b.slug} ${b.owner_email}`.toLocaleLowerCase("tr").includes(query))&&(!filter||(filter==="setup"?!b.connected:filter==="expired"?b.subscription_end<today():b.status===filter)));
    $("#business-list").innerHTML=table(rows,!!query||!!filter);
  }
  function renderPlans(){
    $("#plan-list").innerHTML=state.plans.map(p=>`<section class="card plan-card"><span class="pill">${state.businesses.filter(b=>b.plan_code===p.code).length} işletme</span><h2>${esc(p.name)}</h2><p>${esc(p.description)}</p><div class="plan-price">${money(p.monthly_price)} <small>/ ay</small></div><button class="secondary" data-plan="${esc(p.code)}">Ad ve fiyat</button><button class="text-button" data-plan-policy="${esc(p.code)}">Modüller ve kullanıcı sınırı →</button></section>`).join("");
  }
  async function refresh(){
    const [businesses,plans]=await Promise.all([api("/businesses"),api("/plans")]);state.businesses=businesses.businesses;state.plans=plans.plans;render();
  }
  const actionNames={business_created:"İşletme oluşturuldu",business_updated:"İşletme güncellendi",plan_updated:"Paket güncellendi",connection_key_rotated:"Bağlantı anahtarı üretildi",invitation_created:"Sahip daveti oluşturuldu",invitation_accepted:"Sahip daveti kabul edildi",login:"Giriş yapıldı",logout:"Çıkış yapıldı",login_failed:"Başarısız giriş",operator_created:"Platform hesabı oluşturuldu",password_reset:"Şifre yenilendi"};
  async function loadAudit(){
    $("#audit-list").innerHTML='<div class="empty">İşlem geçmişi yükleniyor…</div>';
    const data=await api("/audit");
    $("#audit-list").innerHTML=data.events.length?`<div class="table-wrap"><table><thead><tr><th>Zaman</th><th>İşlem</th><th>Hesap</th><th>İşletme</th><th>Detay</th></tr></thead><tbody>${data.events.map(e=>`<tr><td>${timestamp(e.created_at)}</td><td>${esc(actionNames[e.action]||e.action)}</td><td>${esc(e.actor)}</td><td>${esc(state.businesses.find(b=>b.id===e.business_id)?.name||"—")}</td><td class="audit-detail">${e.detail?`<details><summary>Görüntüle</summary><pre>${esc(e.detail)}</pre></details>`:"—"}</td></tr>`).join("")}</tbody></table></div>`:'<div class="empty">Henüz işlem yok.</div>';
  }
  async function navigate(view){
    state.view=view;document.querySelectorAll(".view").forEach(el=>el.hidden=el.id!=="view-"+view);
    document.querySelectorAll("[data-view]").forEach(el=>{el.classList.toggle("selected",el.dataset.view===view);if(el.dataset.view===view)el.setAttribute("aria-current","page");else el.removeAttribute("aria-current")});$("#breadcrumb").textContent=labels[view];if(view==="audit")await loadAudit();
  }
  function openBusiness(id){
    const b=state.businesses.find(row=>row.id===Number(id));const form=$("#business-form");form.reset();
    form.elements.plan_code.innerHTML=state.plans.map(p=>`<option value="${esc(p.code)}">${esc(p.name)}</option>`).join("");
    $("#business-title").textContent=b?b.name:"Yeni işletme";$("#business-error").textContent="";
    for(const key of ["id","version","name","slug","owner_name","owner_email","plan_code","status","subscription_end","panel_url"]){
      form.elements[key].value=b?.[key]??({status:"trial",plan_code:"starter",subscription_end:new Date(Date.now()+14*86400000).toISOString().slice(0,10)}[key]||"");
    }
    form.elements.slug.disabled=!!b;form.elements.panel_url.disabled=false;
    $("#connection-button").hidden=!b;$("#invite-button").hidden=!b;$("#invite-button").disabled=!b?.connected||!b?.access_allowed;
    $("#business-state").textContent=b?`${connection(b)}. ${b.last_seen?"Son bağlantı: "+timestamp(b.last_seen)+". ":""}Askıya alma ve abonelik bitişi bağlı işletmenin panel erişimini kapatır.`:"Kayıt sonrasında işletmeye özel kurulum bağlanır ve sahibini davet edebilirsin.";
    $("#business-dialog").showModal();
  }
  function showSecret(title,note,value){$("#secret-title").textContent=title;$("#secret-note").textContent=note;$("#secret-value").value=value;$("#copy-secret").textContent="Kopyala";$("#secret-dialog").showModal();}
  async function busy(button,work){button.disabled=true;try{await work()}finally{button.disabled=false}}
  $("#login-form").addEventListener("submit",async event=>{event.preventDefault();const form=event.currentTarget;$("#login-error").textContent="";try{await busy(form.querySelector("button"),async()=>{const person=await api("/login",{method:"POST",body:JSON.stringify({email:form.elements.email.value,password:form.elements.password.value})});form.elements.password.value="";await enter(person)})}catch(e){$("#login-error").textContent=e.message}});
  async function enter(person){state.csrf=person.csrf;$("#operator-name").textContent=person.name;$("#login").hidden=true;$("#workspace").hidden=false;await refresh();await navigate("overview")}
  $("#logout").addEventListener("click",async()=>{try{await api("/logout",{method:"POST"});showLogin()}catch(e){notice(e.message,true)}});
  document.addEventListener("click",async event=>{
    const button=event.target.closest("button");if(!button)return;
    try{if(button.hasAttribute("data-create"))openBusiness();if(button.dataset.edit)await window.BusinessDetails.open(Number(button.dataset.edit));if(button.dataset.view||button.dataset.go)await navigate(button.dataset.view||button.dataset.go);if(button.hasAttribute("data-close"))button.closest("dialog").close();
      if(button.dataset.plan){const p=state.plans.find(p=>p.code===button.dataset.plan);const f=$("#plan-form");f.elements.code.value=p.code;f.elements.name.value=p.name;f.elements.description.value=p.description;f.elements.price.value=(p.monthly_price/100).toFixed(2);$("#plan-error").textContent="";$("#plan-dialog").showModal()}
    }catch(e){notice(e.message,true)}
  });
  $("#business-form").addEventListener("submit",async event=>{
    event.preventDefault();const f=event.currentTarget;const id=f.elements.id.value;
    const payload={};for(const key of ["name","owner_name","owner_email","plan_code","status","subscription_end","panel_url"])payload[key]=f.elements[key].value;
    payload.panel_url=payload.panel_url||null;if(id)payload.version=Number(f.elements.version.value);else payload.slug=f.elements.slug.value;
    $("#business-error").textContent="";
    try{await busy(f.querySelector('[type="submit"]'),async()=>{await api("/businesses"+(id?"/"+id:""),{method:id?"PUT":"POST",body:JSON.stringify(payload)});$("#business-dialog").close();await refresh();notice(id?"İşletme güncellendi.":"İşletme oluşturuldu. Bağlantı kurulumu için işletmenin Yönet ekranını açabilirsin.")})}catch(e){$("#business-error").textContent=e.message}
  });
  $("#connection-button").addEventListener("click",async event=>{
    const id=$("#business-form").elements.id.value;const b=state.businesses.find(b=>b.id===Number(id));
    if(!confirm("Yeni bağlantı anahtarı üretilecek. Varsa önceki anahtar hemen geçersiz olur; işletme kurulumu yeni anahtarla güncellenene kadar erişim kesilir. Devam edilsin mi?"))return;
    try{await busy(event.currentTarget,async()=>{const data=await api(`/businesses/${id}/connection`,{method:"POST"});await refresh();$("#business-form").elements.version.value=state.businesses.find(b=>b.id===Number(id)).version;showSecret("İşletme bağlantısı","Bu anahtar yalnızca şimdi gösterilir. İşletmenin kurulum ayarlarına ekleyin; müşteriye göndermeyin.",`PLATFORM_CONTROL_URL=${data.platform_url}\nPLATFORM_TENANT_SLUG=${data.slug}\nPLATFORM_TENANT_KEY=${data.key}\nPANEL_BASE_URL=${b.panel_url||""}`)})}catch(e){$("#business-error").textContent=e.message}
  });
  $("#invite-button").addEventListener("click",async event=>{const id=$("#business-form").elements.id.value;try{await busy(event.currentTarget,async()=>{const data=await api(`/businesses/${id}/invitation`,{method:"POST"});showSecret("İşletme sahibini davet et",`${data.email} adresindeki kişiye bu bağlantıyı güvenli şekilde ilet. Bağlantı 48 saat geçerli ve tek kullanımlıktır. Önceki davet geçersizdir. E-posta otomatik gönderilmedi.`,data.url)})}catch(e){$("#business-error").textContent=e.message}});
  $("#copy-secret").addEventListener("click",async()=>{try{await navigator.clipboard.writeText($("#secret-value").value);$("#copy-secret").textContent="Kopyalandı"}catch{ $("#secret-value").select();$("#copy-secret").textContent="Seçildi — Ctrl+C ile kopyala"}});
  $("#secret-dialog").addEventListener("close",()=>{$("#secret-value").value=""});
  $("#plan-form").addEventListener("submit",async event=>{event.preventDefault();const f=event.currentTarget;try{await busy(f.querySelector('[type="submit"]'),async()=>{await api("/plans/"+encodeURIComponent(f.elements.code.value),{method:"PUT",body:JSON.stringify({name:f.elements.name.value,description:f.elements.description.value,monthly_price:Math.round(Number(f.elements.price.value)*100)})});$("#plan-dialog").close();await refresh();notice("Paket güncellendi.")})}catch(e){$("#plan-error").textContent=e.message}});
  $("#search").addEventListener("input",renderBusinesses);$("#status-filter").addEventListener("change",renderBusinesses);
  $("#refresh").addEventListener("click",async()=>{try{await refresh();notice("İşletme listesi yenilendi.")}catch(e){notice(e.message,true)}});
  $("#refresh-audit").addEventListener("click",()=>loadAudit().catch(e=>notice(e.message,true)));
  $("#today").textContent=new Date().toLocaleDateString("tr-TR",{day:"numeric",month:"long",year:"numeric"});
  window.Platform={api,state,esc,notice,refresh,openBusiness,showSecret,navigate};
  api("/me").then(enter).catch(e=>{if(!state.csrf)showLogin();else notice(e.message,true)});
})();
