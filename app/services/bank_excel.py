"""Read the Ziraat account export without depending on its invalid Excel styles.

This adapter is deliberately format-specific. Unknown workbooks continue through
our existing template reader; uncertain bank rows fail the whole import.
"""
from decimal import Decimal, InvalidOperation
import re
from xml.etree.ElementTree import iterparse, ParseError

NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


def read_bank_export(archive, clean_row, folded, max_rows):
    names = [n for n in archive.namelist() if n.startswith('xl/worksheets/') and n.endswith('.xml')]
    if len(names) != 1:
        return None
    strings = []
    if 'xl/sharedStrings.xml' in archive.namelist():
        with archive.open('xl/sharedStrings.xml') as stream:
            for _, element in iterparse(stream, events=('end',)):
                if element.tag == NS+'si':
                    strings.append(''.join(n.text or '' for n in element.iter(NS+'t')))
                    element.clear()
    sheet_rows = []
    try:
        with archive.open(names[0]) as stream:
            for _, element in iterparse(stream, events=('end',)):
                if element.tag != NS+'row':
                    continue
                if len(sheet_rows) >= max_rows+100 or int(element.get('r', '0')) > max_rows+100:
                    raise ValueError('Excel en fazla 300 hareket satırı içermeli.')
                values = []
                for cell in element.findall(NS+'c'):
                    if cell.find(NS+'f') is not None:
                        raise ValueError('Excel hareketlerinde formül kullanılamaz.')
                    coordinate = cell.get('r')
                    index = len(values)
                    if coordinate:
                        from openpyxl.utils.cell import column_index_from_string
                        match = re.fullmatch(r'([A-Z]+)[1-9][0-9]*', coordinate)
                        if not match:
                            raise ValueError('Excel hücre konumu geçersiz.')
                        index = column_index_from_string(match[1])-1
                    if index < len(values) or index >= 10:
                        raise ValueError('Excel kolon düzeni desteklenmiyor.')
                    values.extend(['']*(index-len(values)))
                    value = cell.findtext(NS+'v', '')
                    if cell.get('t') == 's':
                        value = strings[int(value)]
                    elif cell.get('t') == 'inlineStr':
                        value = ''.join(n.text or '' for n in cell.iter(NS+'t'))
                    values.append(value.strip())
                sheet_rows.append(values)
                element.clear()
    except (ParseError, IndexError, KeyError):
        raise ValueError('Excel içeriği okunamadı; bankadan yeniden indirip yükleyin.') from None

    header = [folded(x) for x in ('Tarih','Fiş No','Açıklama','İşlem Tutarı','Bakiye')]
    header_indices = [i for i,r in enumerate(sheet_rows) if [folded(x) for x in r] == header]
    if not header_indices:
        return None
    if len(header_indices) != 1 or header_indices[0] > 30:
        raise ValueError('Banka Excel başlığı bir kez ve ilk 30 satırda bulunmalı.')
    if not any('www.ziraatbank.com.tr' in r for r in sheet_rows):
        raise ValueError('Bu banka Excel biçimi henüz desteklenmiyor; Excel şablonunu kullanın.')
    start = header_indices[0]
    currencies = []
    for r in sheet_rows[:start]:
        if r and folded(r[0]) == 'hesap numarasi':
            token = ' '.join(r[1:]).split()[-1:]
            if token:
                currencies.append({'TL':'TRY','TRY':'TRY','USD':'USD','EUR':'EUR','GBP':'GBP'}.get(token[0]))
    if len(currencies) != 1 or not currencies[0]:
        raise ValueError('Hesabın para birimi okunamadı veya desteklenmiyor. Excel şablonunda açıkça belirtin.')

    rows = []
    summary = None
    for line, values in enumerate(sheet_rows[start+1:], start+2):
        if not any(values):
            continue
        values = values+['']*(5-len(values))
        if len(values) != 5:
            raise ValueError(f'{line}. satırda beklenmeyen kolon var.')
        if not any(values[:3]) and folded(values[3]).startswith('borc:') and folded(values[4]).startswith('alacak:'):
            if summary is not None:
                raise ValueError('Banka dosyasında birden fazla toplam satırı var.')
            try:
                summary = tuple(Decimal(v.split(':',1)[1].replace('.','').replace(',','.')) for v in values[3:])
                if any(not v.is_finite() for v in summary): raise InvalidOperation()
            except InvalidOperation:
                raise ValueError('Banka dosyasındaki kontrol toplamları okunamadı.') from None
            continue
        if summary is not None:
            allowed = ('taraflar arasinda ', 'merkez:', 'ticaret sicil no:', 'www.ziraatbank.com.tr')
            if not any(values[1:]) and folded(values[0]).startswith(allowed):
                continue
            raise ValueError(f'{line}. satırda toplam sonrasında beklenmeyen veri var.')
        try:
            # Numeric XML cells use a dot decimal separator, never thousands grouping.
            if not re.fullmatch(r'-?\d+(?:\.\d{1,2})?',values[3]): raise ValueError()
            amount = Decimal(values[3])
            rows.append(clean_row(dict(date=values[0], description=values[2], amount=str(abs(amount)),
                currency=currencies[0], direction='outgoing' if amount<0 else 'incoming', reference=None)))
        except (ValueError, InvalidOperation):
            raise ValueError(f'{line}. hareket satırı okunamadı; tarih, açıklama ve tutarı kontrol edin.') from None
    if not rows or len(rows)>max_rows:
        raise ValueError('Dosya 1–300 hareket içermeli.')
    totals = (sum(-r['amount'] for r in rows if r['direction']=='outgoing'),
              sum(r['amount'] for r in rows if r['direction']=='incoming'))
    if summary is None or totals != summary:
        raise ValueError('Okunan hareketler bankanın borç/alacak toplamlarıyla uyuşmuyor. Dosya aktarılmadı.')
    return rows
