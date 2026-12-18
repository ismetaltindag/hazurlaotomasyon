"""Receipt spelling -> manager mapping -> approved purchase -> dish cost."""
import asyncio
from decimal import Decimal

from sqlalchemy import select

from app.core.enums import ReceiptStatus, RecipeType
from app.db.models import LineItem, Product, ProductAlias, Receipt, Recipe, RecipeItem
from app.services import line_items, product, recipe
from tests.test_document_control import database, person


def test_manager_maps_receipt_product_and_verified_volume_reaches_dish_cost():
    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s)
                receipt = Receipt(uploader_id=owner.id, status=ReceiptStatus.approved)
                older = Receipt(uploader_id=owner.id, status=ReceiptStatus.approved)
                s.add_all([receipt, older])
                await s.flush()
                raw = "SÜTAŞ 200ML %18 YAĞ.KR"
                data = {"line_items": [{"name": raw, "quantity": "5 X 64,50", "amount_raw": "322,50"}]}
                current = (await line_items.store(s, receipt_id=receipt.id, raw_extraction=data,
                    subtotal=Decimal('293.18'), vat_total=Decimal('29.32'), grand_total=Decimal('322.50')))[0]
                previous = (await line_items.store(s, receipt_id=older.id, raw_extraction=data))[0]
                assert current.product_id is not None  # Automatically created raw product card.
                assert current.quantity is None  # A multiplication is not silently treated as litres.
                raw_product_id = current.product_id
                cream = Product(name="Krema", normalized_name=product.normalize_product_name("Krema"), base_unit="lt")
                s.add(cream)
                await s.flush()
                dish = Recipe(name="Kremalı tabak", normalized_name="KREMALI TABAK", portions=1, recipe_type=RecipeType.dish)
                s.add(dish)
                await s.flush()
                s.add(RecipeItem(recipe_id=dish.id, line_no=1, product_id=cream.id, raw_name="Krema",
                    quantity=Decimal('0.1'), unit="lt", waste_percent=0))
                await s.commit()
                assert not (await recipe.cost(s, dish)).complete
                result = await product.map_line_item(s, line_item_id=current.id, actor=owner,
                    product_id=cream.id, remember_alias=True, quantity_raw="1000 ml")
                assert result['affected_line_item_count'] == 1
                assert result['include_history'] is False
                assert current.product_id == cream.id
                assert current.quantity == Decimal('1') and current.unit == 'lt'
                assert current.unit_price == Decimal('322.5000')
                assert current.amount == Decimal('322.50')  # Receipt money is unchanged.
                assert previous.product_id == raw_product_id and previous.quantity is None
                assert (await product.resolve(s, raw_name=raw)).id == cream.id
                cost = await recipe.cost(s, dish)
                assert cost.complete, cost.problems
                assert cost.per_portion_incl == Decimal('32.25')
                receipt.status = ReceiptStatus.pending_approval
                await s.commit()
                assert not (await recipe.cost(s, dish)).complete
        finally:
            await engine.dispose()
    asyncio.run(check())


def test_invalid_quantity_does_not_partially_save_alias_or_product_link():
    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s)
                r = Receipt(uploader_id=owner.id, status=ReceiptStatus.approved)
                s.add(r)
                await s.flush()
                item = (await line_items.store(s, receipt_id=r.id, raw_extraction={"line_items":[
                    {"name":"Sutas cream", "quantity":"5 adet", "amount_raw":"322,50"}]}))[0]
                cream = Product(name="Krema", normalized_name="KREMA", base_unit="lt")
                s.add(cream)
                await s.commit()
                item_id, original_id, cream_id = item.id, item.product_id, cream.id
                for invalid in ("5 kg", "0 ml", "5 X 64,50"):
                    try:
                        await product.map_line_item(s, line_item_id=item_id, actor=owner,
                            product_id=cream_id, quantity_raw=invalid)
                    except product.ProductMappingError:
                        pass
                    else:
                        raise AssertionError('Invalid quantity accepted')
                    await s.refresh(owner)
                    item = await s.get(LineItem, item_id)
                    assert item.product_id == original_id
                    assert await s.scalar(select(ProductAlias.id)) is None
        finally:
            await engine.dispose()
    asyncio.run(check())


def test_manager_can_create_product_and_confirm_volume_through_panel_api():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.db.session import get_session
    from app.web import auth, routes

    async def check():
        engine, sessions = await database()
        try:
            async with sessions() as s:
                owner = await person(s)
                r = Receipt(uploader_id=owner.id, status=ReceiptStatus.approved)
                s.add(r)
                await s.flush()
                item = (await line_items.store(s, receipt_id=r.id, raw_extraction={"line_items":[
                    {"name":"SUTAS 200ML", "quantity":"5 adet", "amount_raw":"322,50"}]}))[0]
                await s.commit()
                app = FastAPI()
                app.include_router(routes.router)
                async def session_override():
                    yield s
                app.dependency_overrides[get_session] = session_override
                identity = auth.PanelUser(id=owner.id, telegram_user_id=owner.telegram_user_id, name=owner.name, role=owner.role)
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
                    client.cookies.set(auth.COOKIE_NAME, auth.sign_session(identity))
                    response = await client.post('/panel/api/urunler/satirdan', json={
                        "line_item_id": item.id, "name":"Krema", "base_unit":"lt", "quantity_raw":"1000 ml"})
                    assert response.status_code == 200, response.text
                    assert response.json()['quantity']['unit'] == 'lt'
                    assert response.json()['include_history'] is False
                    assert item.unit_price == Decimal('322.5000')
                    response = await client.get(f'/panel/api/fis/{r.id}')
                    assert response.status_code == 200, response.text
                    row = response.json()['lines'][0]
                    assert row['product_name'] == 'Krema'
                    assert row['quantity'] == '1 lt'
                    assert row['quantity_raw'] == '1000 ml'
        finally:
            await engine.dispose()
    asyncio.run(check())
