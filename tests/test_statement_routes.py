"""Real HTTP authorization, bounded imports and persistent statement decisions."""
import pytest
from sqlalchemy import select
from app.db.models import Personnel
from tests.test_panel_authorization import panel
from tests.test_statements import excel


@pytest.mark.asyncio
async def test_upload_detail_and_original(panel):
    client,factory=panel
    response=await client.post('/panel/api/ekstreler',data={'tur':'card','hesap':'Business 1234'},files={'dosya':('test.xlsx',excel())})
    assert response.status_code==200
    sid=response.json()['id']
    assert (await client.get(f'/panel/api/ekstreler/{sid}')).json()['rows'][0]['reference']=='ABC123'
    assert (await client.get(f'/panel/api/ekstreler/{sid}/dosya')).status_code==200
    assert len((await client.get('/panel/api/ekstreler')).json()['items'])==1
    async with factory() as session:
        person=await session.get(Personnel,1); person.is_active=False; await session.commit()
    for path in ['/panel/api/ekstreler',f'/panel/api/ekstreler/{sid}',f'/panel/api/ekstreler/{sid}/dosya','/panel/api/ekstreler/sablon']:
        assert (await client.get(path)).status_code==401
    assert (await client.post('/panel/api/ekstreler',data={'tur':'card','hesap':'Business'},files={'dosya':('test.xlsx',excel())})).status_code==401


@pytest.mark.asyncio
async def test_upload_limits_and_bad_files(panel):
    client,_=panel
    bad=await client.post('/panel/api/ekstreler',data={'tur':'bank','hesap':'Business'},files={'dosya':('secret.txt',b'not a statement')})
    assert bad.status_code==422
    large=await client.post('/panel/api/ekstreler',data={'tur':'bank','hesap':'Business'},files={'dosya':('test.xlsx',b'0'*(8*1024*1024+1))})
    assert large.status_code==413
    assert (await client.get('/panel/api/ekstreler')).json()['items']==[]


@pytest.mark.asyncio
async def test_download_template(panel):
    from io import BytesIO
    from openpyxl import load_workbook
    client,_=panel
    response=await client.get('/panel/api/ekstreler/sablon')
    assert response.status_code==200
    workbook=load_workbook(BytesIO(response.content))
    assert workbook.active['A1'].value=='Tarih'

@pytest.mark.asyncio
async def test_request_limit_before_multipart_parsing(panel):
    client,_=panel
    response=await client.post('/panel/api/ekstreler',content=b'',headers={'Content-Length':str(9*1024*1024)})
    assert response.status_code==413


@pytest.mark.asyncio
async def test_chunked_request_limit(panel):
    client,_=panel
    async def content():
        yield b'--boundary\r\nContent-Disposition: form-data; name="dosya"; filename="test.xlsx"\r\nContent-Type: application/octet-stream\r\n\r\n'
        for _ in range(140): yield b'0'*(64*1024)
        yield b'\r\n--boundary--\r\n'
    response=await client.post('/panel/api/ekstreler',content=content(),headers={'Content-Type':'multipart/form-data; boundary=boundary'})
    assert response.status_code==413
