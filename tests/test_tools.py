import asyncio

import httpx
import pytest
from mcp import Client

from shop_mcp import server as server_module
from shop_mcp.server import RequireToken, create_server
from shop_mcp.shop_api import create_app

EMAIL = "asha@example.com"


class Shop:
    def __init__(self, client, api, db=None):
        self.client, self.api, self.db = client, api, db

    async def ok(self, tool, **args):
        result = await self.client.call_tool(tool, args)
        assert not result.is_error, result.content
        return result.structured_content

    async def fails(self, tool, **args):
        result = await self.client.call_tool(tool, args)
        assert result.is_error
        return result.content[0].text

    async def stock(self, sku):
        return (await self.ok("check_stock", sku=sku))["in_stock"]

    async def order(self, sku="BAG-01", quantity=2):
        draft = await self.ok("draft_order", email=EMAIL, items=[{"sku": sku, "quantity": quantity}])
        return await self.ok("confirm_draft", draft_id=draft["draft_id"])


@pytest.fixture
def run():
    def runner(scenario):
        async def go():
            app = create_app()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://shop", headers={"X-API-Key": "demo-shop-key"}
            ) as api:
                async with Client(create_server(api)) as client:
                    await scenario(Shop(client, api, app.state.db))

        asyncio.run(go())

    return runner


def test_tool_list(run):
    async def scenario(shop):
        tools = {t.name: t for t in (await shop.client.list_tools()).tools}
        assert set(tools) == {
            "search_products", "check_stock", "get_order", "draft_order", "draft_order_change", "confirm_draft"}
        assert tools["search_products"].annotations.read_only_hint
        assert tools["confirm_draft"].annotations.destructive_hint

    run(scenario)


def test_search_filters(run):
    async def scenario(shop):
        async def skus(**args):
            return [p["sku"] for p in (await shop.ok("search_products", **args))["products"]]

        assert await skus(query="backpacks") == ["BAG-01", "BAG-02"]
        assert await skus(query="backpack", max_price=70) == ["BAG-01"]
        assert await skus(query="tote") == ["BAG-03"]
        assert await skus(query="tote", in_stock_only=True) == []

    run(scenario)


def test_draft_changes_nothing_until_confirmed(run):
    async def scenario(shop):
        draft = await shop.ok("draft_order", email=EMAIL, items=[{"sku": "BAG-01", "quantity": 2}])
        assert draft["total"] == "$138.00"
        assert await shop.stock("BAG-01") == 12
        order = await shop.ok("confirm_draft", draft_id=draft["draft_id"])
        assert (order["order_id"], order["total"]) == ("ORD-1001", "$138.00")
        assert await shop.stock("BAG-01") == 10

    run(scenario)


def test_confirming_twice_places_one_order(run):
    async def scenario(shop):
        draft = await shop.ok("draft_order", email=EMAIL, items=[{"sku": "BAG-01", "quantity": 1}])
        both = await asyncio.gather(*[shop.ok("confirm_draft", draft_id=draft["draft_id"]) for _ in range(2)])
        assert both[0] == both[1]
        assert await shop.stock("BAG-01") == 11

    run(scenario)


def test_cannot_oversell(run):
    async def scenario(shop):
        assert "Only 3" in await shop.fails("draft_order", email=EMAIL, items=[{"sku": "BAG-02", "quantity": 4}])
        # Two lines of the same product count together.
        split = [{"sku": "BAG-02", "quantity": 2}, {"sku": "BAG-02", "quantity": 2}]
        assert "Only 3" in await shop.fails("draft_order", email=EMAIL, items=split)
        # Stock that sells out between the preview and the confirmation.
        late = await shop.ok("draft_order", email=EMAIL, items=[{"sku": "BAG-02", "quantity": 3}])
        await shop.order("BAG-02", 1)
        assert "Only 2" in await shop.fails("confirm_draft", draft_id=late["draft_id"])
        assert await shop.stock("BAG-02") == 2

    run(scenario)


def test_change_and_cancel_return_stock(run):
    async def scenario(shop):
        order = await shop.order("BAG-01", 2)
        who = {"order_id": order["order_id"], "email": EMAIL}
        new = [{"sku": "BAG-01", "quantity": 1}, {"sku": "BTL-01", "quantity": 1}]
        draft = await shop.ok("draft_order_change", **who, new_items=new)
        assert (draft["current_total"], draft["total"]) == ("$138.00", "$98.00")
        assert (await shop.ok("get_order", **who))["total"] == "$138.00"
        await shop.ok("confirm_draft", draft_id=draft["draft_id"])
        assert (await shop.stock("BAG-01"), await shop.stock("BTL-01")) == (11, 39)

        draft = await shop.ok("draft_order_change", **who, cancel=True)
        assert (await shop.ok("confirm_draft", draft_id=draft["draft_id"]))["status"] == "cancelled"
        assert (await shop.stock("BAG-01"), await shop.stock("BTL-01")) == (12, 40)
        assert "no longer" in await shop.fails("draft_order_change", **who, cancel=True)

    run(scenario)


def test_failed_change_keeps_the_order(run):
    async def scenario(shop):
        order = await shop.order("BAG-02", 1)
        response = await shop.api.patch(
            f"/orders/{order['order_id']}", json={"items": [{"sku": "BAG-02", "quantity": 9}]})
        assert response.status_code == 409
        kept = await shop.ok("get_order", order_id=order["order_id"], email=EMAIL)
        assert kept["items"][0]["quantity"] == 1
        assert await shop.stock("BAG-02") == 2

    run(scenario)


def test_orders_are_private(run):
    async def scenario(shop):
        order = await shop.order()
        wrong_email = await shop.fails("get_order", order_id=order["order_id"], email="other@example.com")
        no_such_order = await shop.fails("get_order", order_id="ORD-9999", email="other@example.com")
        assert wrong_email == no_such_order

    run(scenario)


def test_expired_draft_is_refused(run, monkeypatch):
    async def scenario(shop):
        monkeypatch.setattr(server_module, "DRAFT_LIFETIME", -1)
        draft = await shop.ok("draft_order", email=EMAIL, items=[{"sku": "BAG-01", "quantity": 1}])
        assert "expired" in await shop.fails("confirm_draft", draft_id=draft["draft_id"])

    run(scenario)


def test_price_change_needs_a_new_draft(run):
    async def scenario(shop):
        draft = await shop.ok("draft_order", email=EMAIL, items=[{"sku": "BAG-01", "quantity": 1}])
        shop.db.execute("UPDATE products SET price_cents = 7500 WHERE sku = 'BAG-01'")
        assert "$75.00" in await shop.fails("confirm_draft", draft_id=draft["draft_id"])
        assert await shop.stock("BAG-01") == 12

    run(scenario)


@pytest.mark.parametrize("args", [
    {"email": EMAIL, "items": []},
    {"email": EMAIL, "items": [{"sku": "BAG-01", "quantity": 0}]},
    {"email": EMAIL, "items": [{"sku": "BAG-01", "quantity": -5}]},
    {"email": EMAIL, "items": [{"sku": "../orders/ORD-1001", "quantity": 1}]},
    {"email": "not an email", "items": [{"sku": "BAG-01", "quantity": 1}]},
])
def test_bad_input_is_refused(run, args):
    async def scenario(shop):
        await shop.fails("draft_order", **args)

    run(scenario)


def test_shop_api_down():
    async def go():
        def refuse(request):
            raise httpx.ConnectError("secret-internal-host refused")

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url="http://shop") as api:
            async with Client(create_server(api)) as client:
                message = await Shop(client, api).fails("search_products")
                assert "not responding" in message and "secret" not in message

    asyncio.run(go())


@pytest.mark.parametrize("header, status", [(None, 401), ("Bearer wrong", 401), ("Bearer right", 200)])
def test_access_token(header, status):
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def go():
        transport = httpx.ASGITransport(RequireToken(inner, "right"))
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
            response = await client.get("/mcp", headers={"Authorization": header} if header else {})
            assert response.status_code == status

    asyncio.run(go())
