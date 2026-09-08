"""Admin-only monthly statement reporting, independent of receipt workflows."""
import csv
from io import StringIO
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.session import get_session
from app.web import auth
from app.services import finance_report as svc


def no_cache(response: Response):
    response.headers['Cache-Control']='no-store'


router=APIRouter(prefix='/api/finans',dependencies=[Depends(no_cache)])


@router.get('/secenekler')
async def options(session: AsyncSession=Depends(get_session), user=Depends(auth.require_api_user)):
    return await svc.options(session,user.id)


async def get_report(session,user,month,statement_id,currency):
    try: return await svc.monthly(session,user.id,month,statement_id,currency)
    except ValueError as exc: raise HTTPException(422,str(exc)) from None


@router.get('/rapor')
async def report(month: str=Query(max_length=7),statement_id: int=Query(gt=0),currency: str=Query(max_length=3),
    session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    return await get_report(session,user,month,statement_id,currency)


class RuleInput(BaseModel):
    movement_id: int=Field(gt=0)
    pattern: str=Field(min_length=3,max_length=120)
    counterparty: str=Field(min_length=2,max_length=120)
    category: str=Field(max_length=32)


@router.post('/kurallar')
async def save_rule(body: RuleInput,session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    try: return await svc.save_rule(session,user.id,body.movement_id,body.pattern,body.counterparty,body.category)
    except ValueError as exc: raise HTTPException(422,str(exc)) from None


@router.delete('/kurallar/{rule_id}')
async def delete_rule(rule_id: str,session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    await svc.delete_rule(session,user.id,rule_id)
    return {'ok':True}


def safe_cell(value):
    text=str(value or '')
    return "'"+text if text.lstrip().startswith(('=','+','-','@')) or text.startswith(('\t','\r','\n')) else text


@router.get('/export.csv')
async def export(month: str=Query(max_length=7),statement_id: int=Query(gt=0),currency: str=Query(max_length=3),
    session: AsyncSession=Depends(get_session),user=Depends(auth.require_api_user)):
    data=await get_report(session,user,month,statement_id,currency)
    stream=StringIO();writer=csv.writer(stream,delimiter=';')
    writer.writerow(['Finans Raporu',month,safe_cell(data['account']),currency])
    writer.writerow(['Kapsam','Yalnızca yüklenen ekstreler; kâr/zarar veya hesap bakiyesi değildir.'])
    writer.writerow(['Giriş',data['totals']['incoming'],'Çıkış',data['totals']['outgoing'],'Net hareket',data['totals']['net']])
    writer.writerow(['Örtüşen yüklemelerden çıkarılan aynı bilgili hareket',data['duplicates_excluded']])
    writer.writerow([])
    writer.writerow(['Tarih','Açıklama','Karşı taraf','Kategori','Yön','Tutar','Para birimi','Kaynak ekstre'])
    for row in data['rows']:
        writer.writerow([row['date'],safe_cell(row['description']),safe_cell(row['counterparty']),svc.CATEGORIES[row['category']],
            'Çıkış' if row['direction']=='outgoing' else 'Giriş',row['amount'].replace('.',','),currency,row['statement_id']])
    return Response(stream.getvalue().encode('utf-8-sig'),media_type='text/csv; charset=utf-8',
        headers={'Content-Disposition':f'attachment; filename=finans-{month}-{currency}.csv','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
