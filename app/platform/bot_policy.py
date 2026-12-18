"""Apply module entitlements before Telegram handlers, including old callbacks."""
async def required_module(update,context):
    if update is None:return None
    message=update.effective_message
    text=(getattr(message,"text",None) or "").strip()
    if text.startswith("/"):
        command=text.split()[0].split("@")[0]
        return {"/rapor":"reports","/muhasebe":"archive","/temizle":"archive",
                "/gunsonu":"incomes","/cari":"ledger","/odeme":"ledger",
                "/tedarikci":"suppliers","/recete":"recipes","/receteekle":"recipes",
                "/tablo":"reports","/senkronize":"documents"}.get(command)
    query=getattr(update,"callback_query",None)
    if query:
        parts=(query.data or "").split(":")
        action=parts[0]
        direct={"rep":"reports","acc":"archive","accgo":"archive","purge":"archive",
                "purgeno":"archive","mrg":"suppliers","toinc":"incomes"}
        if action in direct:return direct[action]
        if len(parts)>1 and parts[1].isdigit():
            from app.db.session import SessionLocal
            from app.db.models import Receipt
            async with SessionLocal() as session:
                receipt=await session.get(Receipt,int(parts[1]))
                if receipt and receipt.kind.value=="income":return "incomes"
        return "documents"
    from app.bot.handlers import AWAITING_INCOME, AWAITING_INCOME_FIELD
    if context.user_data.get(AWAITING_INCOME) or context.user_data.get(AWAITING_INCOME_FIELD):return "incomes"
    return "documents" if message else None
