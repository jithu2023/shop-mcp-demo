"""MCP server that lets an AI assistant search a shop and manage its orders.

Reading is direct. Writing takes two steps: a draft tool returns a preview and
changes nothing, then confirm_draft carries it out.
"""
import asyncio
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

DRAFT_LIFETIME = 15 * 60  # seconds
READ_ONLY = ToolAnnotations(read_only_hint=True)
PREVIEW = ToolAnnotations(read_only_hint=False, destructive_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True)

Sku = Annotated[str, Field(pattern=r"^[A-Z]{3}-\d{2}$", description="Product code, for example BAG-01")]
OrderId = Annotated[str, Field(pattern=r"^ORD-\d+$", description="Order number, for example ORD-1001")]
Email = Annotated[str, Field(max_length=254, description="Email address the order is under")]


class Item(BaseModel):
    sku: Sku
    quantity: int = Field(ge=1, le=20)


Items = Annotated[list[Item], Field(min_length=1, max_length=20)]


@dataclass
class Draft:
    method: str
    path: str
    body: dict[str, Any]
    expected_total: int | None
    expires: float
    result: dict | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def show_product(p: dict) -> dict[str, Any]:
    return {"sku": p["sku"], "name": p["name"], "description": p["description"],
            "price": money(p["price_cents"]), "in_stock": p["stock"]}


def show_order(o: dict) -> dict[str, Any]:
    return {"order_id": o["id"], "status": o["status"],
            "items": [{"sku": i["sku"], "name": i["name"], "quantity": i["quantity"],
                       "price": money(i["price_cents"])} for i in o["items"]],
            "total": money(o["total_cents"])}


def clean_email(email: str) -> str:
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ToolError("That does not look like an email address.")
    return email


def create_server(shop: httpx.AsyncClient) -> MCPServer:
    """Build the server around an HTTP client that already points at the shop's API."""
    drafts: dict[str, Draft] = {}
    mcp = MCPServer(
        "Demo shop",
        instructions=(
            "Search products and check stock before answering questions about them. To create, change or cancel "
            "an order, call a draft tool, show the customer the preview, and call confirm_draft only after "
            "they say yes."
        ),
    )

    async def call(method: str, path: str, **kwargs) -> Any:
        try:
            response = await shop.request(method, path, **kwargs)
        except httpx.HTTPError:
            raise ToolError("The shop's API is not responding. Please try again shortly.") from None
        if response.status_code in (404, 409):
            raise ToolError(response.json()["detail"])
        if response.is_error:
            # Status only: the API's own error text could hold internal details.
            raise ToolError(f"The shop's API returned an error ({response.status_code}).")
        return response.json()

    async def own_order(order_id: str, email: str) -> dict[str, Any]:
        """Load an order only if the email matches, with one answer for both kinds of miss."""
        email = clean_email(email)
        try:
            order = await call("GET", f"/orders/{order_id}")
        except ToolError as error:
            if "not found" not in str(error):
                raise
            order = None
        if order is None or order["email"] != email:
            raise ToolError("No order with that number and email.")
        return order

    async def price(items: list[Item], already_held: dict[str, int] | None = None) -> tuple[list[dict], int]:
        wanted: dict[str, int] = {}
        for item in items:
            wanted[item.sku] = wanted.get(item.sku, 0) + item.quantity
        lines, total = [], 0
        for sku, quantity in wanted.items():
            product = await call("GET", f"/products/{sku}")
            available = product["stock"] + (already_held or {}).get(sku, 0)
            if available < quantity:
                raise ToolError(f"Only {available} of {product['name']} available.")
            lines.append({"sku": sku, "name": product["name"], "quantity": quantity,
                          "price": money(product["price_cents"])})
            total += quantity * product["price_cents"]
        return lines, total

    def save_draft(method: str, path: str, body: dict, expected_total: int | None) -> dict[str, Any]:
        now = time.monotonic()
        for key in [k for k, d in drafts.items() if d.expires < now]:
            del drafts[key]
        draft_id = secrets.token_urlsafe(9)
        drafts[draft_id] = Draft(method, path, body, expected_total, now + DRAFT_LIFETIME)
        return {"draft_id": draft_id, "status": "Nothing changed yet. Ask the customer to confirm.",
                "expires_in_minutes": DRAFT_LIFETIME // 60}

    @mcp.tool(annotations=READ_ONLY)
    async def search_products(
        query: Annotated[str, Field(max_length=100, description="Words to look for, or empty for everything")] = "",
        max_price: Annotated[float | None, Field(ge=0, le=1_000_000, description="Highest price in dollars")] = None,
        in_stock_only: bool = False,
    ) -> dict[str, Any]:
        """Search the shop's products by words, price and availability."""
        params: dict[str, Any] = {"q": query, "in_stock": in_stock_only}
        if max_price is not None:
            params["max_price_cents"] = round(max_price * 100)
        return {"products": [show_product(p) for p in await call("GET", "/products", params=params)]}

    @mcp.tool(annotations=READ_ONLY)
    async def check_stock(sku: Sku) -> dict[str, Any]:
        """Get one product's current price and stock."""
        return show_product(await call("GET", f"/products/{sku}"))

    @mcp.tool(annotations=READ_ONLY)
    async def get_order(order_id: OrderId, email: Email) -> dict[str, Any]:
        """Look up an order. The email must match the one on the order."""
        return show_order(await own_order(order_id, email))

    @mcp.tool(annotations=PREVIEW)
    async def draft_order(email: Email, items: Items) -> dict[str, Any]:
        """Preview a new order with its total. Does not place it."""
        email = clean_email(email)
        lines, total = await price(items)
        body = {"email": email, "items": [{"sku": x["sku"], "quantity": x["quantity"]} for x in lines]}
        return {"action": "Place new order", "items": lines, "total": money(total),
                **save_draft("POST", "/orders", body, total)}

    @mcp.tool(annotations=PREVIEW)
    async def draft_order_change(
        order_id: OrderId,
        email: Email,
        new_items: Annotated[Items | None, Field(description="The full new list of items")] = None,
        cancel: bool = False,
    ) -> dict[str, Any]:
        """Preview replacing an order's items, or cancelling it. Does not change the order."""
        order = await own_order(order_id, email)
        if order["status"] != "placed":
            raise ToolError(f"Order {order_id} is {order['status']} and can no longer be changed.")
        if cancel == bool(new_items):
            raise ToolError("Give either new_items or cancel, not both.")
        path = f"/orders/{order_id}"
        if cancel:
            return {"action": f"Cancel order {order_id}", "current_total": money(order["total_cents"]),
                    **save_draft("PATCH", path, {"cancel": True}, None)}
        lines, total = await price(new_items, {i["sku"]: i["quantity"] for i in order["items"]})
        body = {"items": [{"sku": x["sku"], "quantity": x["quantity"]} for x in lines]}
        return {"action": f"Change order {order_id}", "items": lines, "total": money(total),
                "current_total": money(order["total_cents"]), **save_draft("PATCH", path, body, total)}

    @mcp.tool(annotations=WRITES)
    async def confirm_draft(draft_id: Annotated[str, Field(max_length=40)]) -> dict[str, Any]:
        """Carry out a draft. Call this only after the customer has agreed to the preview."""
        draft = drafts.get(draft_id)
        if draft is None or draft.expires < time.monotonic():
            raise ToolError("That draft does not exist or has expired. Please make a new one.")
        async with draft.lock:
            if draft.result is not None:
                return draft.result  # Confirming twice returns the first result.
            if draft.expected_total is not None:
                total = 0
                for item in draft.body["items"]:
                    total += item["quantity"] * (await call("GET", f"/products/{item['sku']}"))["price_cents"]
                if total != draft.expected_total:
                    drafts.pop(draft_id, None)
                    raise ToolError(f"The price changed to {money(total)}. Please make a new draft.")
            # The draft ID doubles as the idempotency key, so a retry cannot place a second order.
            order = await call(draft.method, draft.path, json=draft.body, headers={"Idempotency-Key": draft_id})
            draft.result = show_order(order)
            return draft.result

    return mcp


class RequireToken:
    """Refuse any HTTP request that does not carry the right bearer token."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not secrets.compare_digest(given, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"www-authenticate", b"Bearer"), (b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"Missing or wrong access token"})
                return
        await self.app(scope, receive, send)


def main() -> None:
    shop = httpx.AsyncClient(
        base_url=os.getenv("SHOP_API_URL", "http://127.0.0.1:8100"),
        headers={"X-API-Key": os.getenv("SHOP_API_KEY", "demo-shop-key")},
        timeout=10,
    )
    server = create_server(shop)
    if os.getenv("MCP_TRANSPORT", "stdio") == "stdio":
        server.run("stdio")
        return

    import uvicorn

    token = os.getenv("MCP_TOKEN", "")
    if len(token) < 24:
        raise SystemExit("Set MCP_TOKEN to a random value of at least 24 characters.")
    allowed = os.getenv("ALLOWED_HOSTS", "127.0.0.1:8000,localhost:8000").split(",")
    app = server.streamable_http_app(
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed)
    )
    uvicorn.run(RequireToken(app, token), host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")))


if __name__ == "__main__":
    main()
