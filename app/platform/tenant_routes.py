"""Tenant-local branding/support routes. The business key never reaches browsers."""
import html
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field


class SupportToken(BaseModel):
    token: str = Field(min_length=30,max_length=128)


class Ticket(BaseModel):
    title: str = Field(min_length=2,max_length=160)
    body: str = Field(min_length=2,max_length=4000)


def router_for(control):
    from app.web import auth
    router=APIRouter(prefix="/panel/platform")

    def same_origin(request):
        if (request.headers.get("origin")!=control.settings.panel_base_url.rstrip("/")
                or request.headers.get("X-Isletiyo-Request")!="1"):
            raise HTTPException(403,"İstek kaynağı doğrulanamadı.")

    @router.get("/settings")
    async def settings(request:Request,user=Depends(auth.require_api_user)):
        await control.check()
        return JSONResponse({**control.policy,"support":getattr(request.state,"platform_support",None)},headers={"Cache-Control":"no-store"})

    @router.get("/logo")
    async def logo():
        await control.check()
        version=control.policy.get("logo_version",0)
        if not version:raise HTTPException(404,"Logo yok.")
        if getattr(control,"logo_version",None)!=version:
            control.logo_bytes=await control.call("/internal/logo",{},binary=True)
            control.logo_version=version
        return Response(control.logo_bytes,media_type="image/png",headers={"Cache-Control":"private, max-age=30","X-Content-Type-Options":"nosniff"})

    @router.get("/support")
    async def support_page():
        return HTMLResponse((Path(__file__).parent/"support.html").read_text(encoding="utf-8"),headers={
            "Cache-Control":"no-store","Referrer-Policy":"no-referrer",
            "Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'"})

    @router.post("/support/redeem")
    async def support_redeem(payload:SupportToken,request:Request):
        same_origin(request)
        data=await control.call("/internal/support/redeem",payload.model_dump())
        response=JSONResponse({"ok":True})
        response.set_cookie("isletiyo_support",data["token"],httponly=True,secure=control.settings.panel_cookie_secure,
                            samesite="lax",path="/panel",max_age=max(1,data["expires_at"]-int(time.time())))
        return response

    @router.get("/support/end")
    async def end_support(request:Request):
        token=request.cookies.get("isletiyo_support")
        if token:
            try:await control.call("/internal/support/end",{"token":token})
            except HTTPException:pass
        response=RedirectResponse("/panel/giris",status_code=303)
        response.delete_cookie("isletiyo_support",path="/panel")
        return response

    @router.get("/tickets")
    async def tickets(user=Depends(auth.require_api_user)):
        return await control.call("/internal/tickets/list",{})

    @router.post("/tickets")
    async def ticket(payload:Ticket,request:Request,user=Depends(auth.require_api_user)):
        same_origin(request)
        return await control.call("/internal/tickets",{**payload.model_dump(),"actor":user.name})

    return router
