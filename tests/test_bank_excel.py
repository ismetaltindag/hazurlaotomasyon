from io import BytesIO
from decimal import Decimal
from xml.etree import ElementTree as ET
from zipfile import ZipFile
import pytest
from app.services import statements as svc
from tests.test_statements import db
from sqlalchemy import select, func
from app.db.models import BankMovement, BankStatement, ExpenseRecord


def bank_excel(amounts=('-600', '1250.25'), currency='TL', mismatch=False, formula=False, extra=False):
    ns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    root=ET.Element('worksheet', xmlns=ns)
    data=ET.SubElement(root,'sheetData')
    def row(values):
        node=ET.SubElement(data,'row')  # Bank export omits cell/row coordinates.
        for value in values:
            cell=ET.SubElement(node,'c',t='str',s='0')
            ET.SubElement(cell,'v').text=str(value)
        return node
    row([])
    row(['Hesap Numarası','','000-00000000-0000 TEST ŞUBESİ '+currency])
    row(['Hesap Hareketleri'])
    row(['Tarih','Fiş No','Açıklama','İşlem Tutarı','Bakiye'])
    for amount in amounts:
        node=row(['07.09.2026','000123','Test market',amount,'0'])
        if formula: ET.SubElement(node[3],'f').text='1+1'
    if extra: row(['bozuk tarih','123','Kaybolmamalı','-5','0'])
    neg=sum(Decimal(a) for a in amounts if Decimal(a)<0)
    pos=sum(Decimal(a) for a in amounts if Decimal(a)>0)
    row(['','','','Borç:'+str(neg-(1 if mismatch else 0)).replace('.',','),'Alacak:'+str(pos).replace('.',',')])
    row(['Taraflar arasında tüm uyuşmazlıklarda, Bankanın defter kayıtları ve belgeleri, delildir.',''])
    row(['www.ziraatbank.com.tr',''])
    out=BytesIO()
    with ZipFile(out,'w') as z:
        z.writestr('xl/worksheets/sheet.xml',ET.tostring(root))
        z.writestr('xl/workbook.xml',f'<workbook xmlns="{ns}"><sheets><sheet name="Hareketler" sheetId="1"/></sheets></workbook>')
        z.writestr('xl/styles.xml',f'<styleSheet xmlns="{ns}"><fills><fill/></fills></styleSheet>')
    return out.getvalue()


def test_native_bank_export_ignores_broken_styles_and_reads_signed_amounts():
    rows=svc.read_excel(bank_excel())
    assert len(rows)==2
    assert [(r['amount'],r['direction'],r['currency']) for r in rows]==[(Decimal('600'),'outgoing','TRY'),(Decimal('1250.25'),'incoming','TRY')]
    assert rows[0]['transacted_on'].isoformat()=='2026-09-07T00:00:00+00:00'
    assert rows[0]['reference'] is None  # Bank voucher number is NOT card authorization.


@pytest.mark.parametrize('kwargs',[
    {'currency':'JPY'}, {'currency':''}, {'mismatch':True}, {'formula':True},
    {'extra':True}, {'amounts':('0',)}, {'amounts':('-1.001',)},
    {'amounts':('-1',)*301},
])
def test_bank_export_rejects_ambiguous_or_incomplete_data(kwargs):
    with pytest.raises(ValueError): svc.read_excel(bank_excel(**kwargs))


def test_bank_export_accepts_explicit_foreign_currency():
    assert svc.read_excel(bank_excel(currency='USD'))[0]['currency']=='USD'


@pytest.mark.asyncio
async def test_native_bank_import_is_idempotent_and_does_not_create_expenses(db):
    content=bank_excel()
    sid=await svc.import_file(db,1,'bank','Test bank','bank.xlsx',content)
    assert await svc.import_file(db,1,'bank','Test bank','bank.xlsx',content)==sid
    assert await db.scalar(select(func.count()).select_from(BankStatement))==1
    assert await db.scalar(select(func.count()).select_from(BankMovement))==2
    assert await db.scalar(select(func.count()).select_from(ExpenseRecord))==1


def rewrite_sheet(content, change):
    source=ZipFile(BytesIO(content)); out=BytesIO()
    with ZipFile(out,'w') as target:
        for name in source.namelist():
            data=source.read(name)
            if name=='xl/worksheets/sheet.xml': data=change(data)
            target.writestr(name,data)
    return out.getvalue()


def test_missing_summary_rejected():
    data=rewrite_sheet(bank_excel(),lambda b:b.replace(b'Bor',b'Unknown'))
    with pytest.raises(ValueError): svc.read_excel(data)


def test_bank_export_300_rows_allowed():
    assert len(svc.read_excel(bank_excel(amounts=('-1',)*300)))==300


def test_unknown_bank_rejected():
    data=rewrite_sheet(bank_excel(),lambda b:b.replace(b'www.ziraatbank.com.tr',b'www.unknown.test'))
    with pytest.raises(ValueError): svc.read_excel(data)


from tests.test_panel_authorization import panel

@pytest.mark.asyncio
async def test_bank_upload_through_panel(panel):
    client,_=panel
    content=bank_excel()
    response=await client.post('/panel/api/ekstreler',data={'tur':'bank','hesap':'Test bank'},files={'dosya':('Hesap_Hareketleri.xlsx',content)})
    assert response.status_code==200
    sid=response.json()['id']
    detail=(await client.get(f'/panel/api/ekstreler/{sid}')).json()
    assert len(detail['rows'])==2
    assert (await client.get(f'/panel/api/ekstreler/{sid}/dosya')).content==content
