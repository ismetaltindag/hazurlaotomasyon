"""Actionable recipe cost gaps, backed by the existing costing engine."""
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.db.models import Product, RecipeItem
from app.db.session import get_session
from app.services import expense
from app.web import api, auth

router = APIRouter()


@router.get('/api/receteler/calisma')
async def workspace(period: str = 'this_month', session=Depends(get_session), user=Depends(auth.require_api_user)):
    from app.web.routes import _check_period
    _check_period(period)
    data = await api.build_recipes(session, period)
    products = {p.id: p for p in (await session.scalars(select(Product).where(Product.merged_into_id.is_(None)))).all()}
    items = (await session.scalars(select(RecipeItem).order_by(RecipeItem.recipe_id, RecipeItem.line_no))).all()
    groups = {}
    for recipe in data['items']:
        # Both the engine and API preserve the stored line order.
        stored = [i for i in items if i.recipe_id == recipe['id']]
        for line, item in zip(recipe['lines'], stored):
            product = products.get(item.product_id)
            line.update({'item_id': item.id, 'product_id': item.product_id,
                         'raw_quantity': str(item.quantity), 'raw_unit': item.unit,
                         'product_unit': product.base_unit if product else None})
            if product and line['source'] == 'elle':
                verified = product.manual_price_by_id is None and 'PDF dogrulandi' in (product.manual_price_note or '')
                line['source_label'] = 'Faturadan doğrulandı' if verified else 'Referans fiyat'
                line['source_note'] = product.manual_price_note or ''
                line['price_date'] = product.manual_price_at.date().isoformat() if product.manual_price_at else None
            if not line['problem']:
                continue
            key = (item.product_id or item.raw_name, line['problem'])
            group = groups.setdefault(key, {'name': product.name if product else item.raw_name,
                'product_id': item.product_id, 'unit': product.base_unit if product else item.unit,
                'problem': line['problem'], 'can_price': bool(product and line['problem'] == 'bu ürün için hiç birim fiyat yok'),
                'recipes': [], 'lines': []})
            if recipe['name'] not in group['recipes']:
                group['recipes'].append(recipe['name'])
            group['lines'].append({'recipe': recipe['name'], **line, 'is_prep': item.sub_recipe_id is not None})
    data['gaps'] = sorted(groups.values(), key=lambda g: (-len(g['recipes']), g['name']))
    data['product_choices'] = [{'id': p.id, 'name': p.name, 'unit': p.base_unit}
                               for p in sorted(products.values(), key=lambda p: p.name)]
    return JSONResponse(data, headers={'Cache-Control': 'no-store'})


class IngredientFix(BaseModel):
    product_id: int
    quantity: Decimal = Field(gt=0, le=1000000, allow_inf_nan=False)
    unit: str
    previous_product_id: int | None
    previous_quantity: str
    previous_unit: str
    reason: str = Field(min_length=3, max_length=300)


@router.post('/api/receteler/malzeme/{item_id}')
async def fix(item_id: int, body: IngredientFix, session=Depends(get_session), user=Depends(auth.require_api_user)):
    actor = await auth.require_personnel(session, user)
    item = await session.scalar(select(RecipeItem).where(RecipeItem.id == item_id).with_for_update())
    if item is None or item.sub_recipe_id:
        raise HTTPException(404, 'Malzeme satırı bulunamadı; ara reçete burada değiştirilemez.')
    if (item.product_id != body.previous_product_id or str(item.quantity) != body.previous_quantity or item.unit != body.previous_unit):
        raise HTTPException(409, 'Malzeme başka bir işlemde değişti. Ekranı yenileyin.')
    product = await session.get(Product, body.product_id)
    if product is None or product.merged_into_id is not None:
        raise HTTPException(422, 'Geçerli bir ürün seçin.')
    if body.unit not in ('kg', 'lt', 'adet') or product.base_unit != body.unit:
        raise HTTPException(422, 'Reçete miktarını ürünün kg, lt veya adet birimine göre girin.')
    old = {'product_id': item.product_id, 'quantity': str(item.quantity), 'unit': item.unit}
    item.product_id, item.quantity, item.unit = product.id, body.quantity, body.unit
    await expense.audit(session, actor_id=actor.id, action='recipe_ingredient_fix', source='panel',
        old=old, new={'item_id': item.id, 'recipe_id': item.recipe_id, 'product_id': product.id,
                     'quantity': str(body.quantity), 'unit': body.unit, 'reason': body.reason})
    await session.commit()
    return {'ok': True, 'message': 'Malzeme düzeltildi. Maliyetler yeniden hesaplanıyor.'}
