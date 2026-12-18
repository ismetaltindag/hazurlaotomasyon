"use strict";
(async()=>{
  const status=document.querySelector("#onboarding-status");
  const token=new URLSearchParams(location.hash.slice(1)).get("token");
  history.replaceState(null,"",location.pathname);
  if(!token){status.textContent="Davet bağlantısı eksik. Size iletilen bağlantıyı yeniden açın.";return;}
  try{
    const response=await fetch("/panel/onboarding/prepare",{method:"POST",headers:{"Content-Type":"application/json","X-Isletiyo-Request":"1"},body:JSON.stringify({token})});
    if(!response.ok)throw new Error("Davet hazırlanamadı. Bağlantıyı yeniden açın.");
    const target=document.querySelector("#telegram-login");const script=document.createElement("script");
    script.src="https://telegram.org/js/telegram-widget.js?22";script.async=true;
    script.setAttribute("data-telegram-login",target.dataset.bot);script.setAttribute("data-size","large");script.setAttribute("data-auth-url",target.dataset.callback);script.setAttribute("data-radius","8");
    target.hidden=false;target.append(script);status.textContent="Bu bağlantı tek kullanımlıktır. Giriş yaptığınız hesap işletme sahibi olarak tanımlanır.";
  }catch(e){status.textContent=e.message;}
})();
