"use strict";
(async()=>{
  const token=new URLSearchParams(location.hash.slice(1)).get("token");
  history.replaceState(null,"",location.pathname);
  const status=document.querySelector("#support-status");
  if(!token){status.textContent="Destek bağlantısı eksik. Platformdan yeni oturum açın.";return;}
  try{
    const response=await fetch("/panel/platform/support/redeem",{method:"POST",headers:{"Content-Type":"application/json","X-Isletiyo-Request":"1"},body:JSON.stringify({token})});
    if(!response.ok)throw new Error("Bağlantı kullanılmış, iptal edilmiş veya süresi dolmuş olabilir.");
    location.replace("/panel");
  }catch(e){status.textContent=e.message;}
})();
