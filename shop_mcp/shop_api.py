"""A small stand-in for a shop's third-party product and order API.

It plays the part of the client's existing service, so the MCP server has
something realistic to talk to. The shop and all its data are made up.
"""
import os
import secrets
import sqlite3
from contextlib import closing

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

PRODUCTS = [
    # sku, name, category, description, price in cents, stock
    ("BAG-01", "Harbour Canvas Backpack", "bags", "18 L waxed canvas backpack with laptop sleeve", 6900, 12),
    ("BAG-02", "Ridge Roll-Top Backpack", "bags", "25 L waterproof roll-top backpack for cycling", 8900, 3),
    ("BAG-03", "Market Tote", "bags", "Heavy cotton tote with inner pocket", 2400, 0),
    ("BTL-01", "Trail Steel Bottle 750 ml", "bottles", "Insulated steel water bottle, keeps cold 24 h", 2900, 40),
    ("BTL-02", "Pocket Flask 350 ml", "bottles", "Small insulated flask for coffee", 2200, 7),
    ("LMP-01", "Clip-On Reading Lamp", "lamps", "Rechargeable warm light reading lamp", 1900, 25),
    ("LMP-02", "Camp Lantern", "lamps", "Dimmable waterproof lantern, 60 h battery", 3900, 5),
    ("NTB-01", "Dot Grid Notebook A5", "stationery", "160 page dot grid notebook, lies flat", 1400, 60),
]


class Line(BaseModel):
    sku: str
    quantity: int = Field(ge=1, le=100)


class NewOrder(BaseModel):
    email: str
    items: list[Line] = Field(min_length=1)


class OrderChange(BaseModel):
    items: list[Line] | None = Field(default=None, min_length=1)
    cancel: bool = False


def create_app(db_path: str = ":memory:", api_key: str = "demo-shop-key") -> FastAPI:
    db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (sku TEXT PRIMARY KEY, name TEXT, category TEXT,
            description TEXT, price_cents INTEGER, stock INTEGER CHECK (stock >= 0));
        CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, email TEXT, status TEXT,
            idempotency_key TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS lines (order_id TEXT, sku TEXT, quantity INTEGER,
            price_cents INTEGER, PRIMARY KEY (order_id, sku));
        """
    )
    db.executemany("INSERT OR IGNORE INTO products VALUES (?,?,?,?,?,?)", PRODUCTS)

    async def check_key(x_api_key: str = Header(default="")):
        if not secrets.compare_digest(x_api_key.encode(), api_key.encode()):
            raise HTTPException(401, "Invalid API key")

    app = FastAPI(title="Demo shop API", dependencies=[Depends(check_key)])
    app.state.db = db

    def load_order(order_id: str) -> dict:
        row = db.execute("SELECT id, email, status FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"Order {order_id} not found")
        lines = db.execute(
            "SELECT l.sku, p.name, l.quantity, l.price_cents FROM lines l JOIN products p USING (sku)"
            " WHERE order_id = ? ORDER BY l.sku",
            (order_id,),
        ).fetchall()
        items = [dict(line) for line in lines]
        return {**dict(row), "items": items, "total_cents": sum(i["quantity"] * i["price_cents"] for i in items)}

    def take_stock(order_id: str, items: list[Line]) -> None:
        wanted: dict[str, int] = {}
        for item in items:
            wanted[item.sku] = wanted.get(item.sku, 0) + item.quantity
        for sku, quantity in wanted.items():
            product = db.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
            if product is None:
                raise HTTPException(404, f"Product {sku} not found")
            if product["stock"] < quantity:
                raise HTTPException(409, f"Only {product['stock']} of {product['name']} in stock")
            db.execute("UPDATE products SET stock = stock - ? WHERE sku = ?", (quantity, sku))
            db.execute("INSERT INTO lines VALUES (?,?,?,?)", (order_id, sku, quantity, product["price_cents"]))

    def return_stock(order_id: str) -> None:
        db.execute(
            "UPDATE products SET stock = stock + (SELECT quantity FROM lines WHERE order_id = ? AND lines.sku ="
            " products.sku) WHERE sku IN (SELECT sku FROM lines WHERE order_id = ?)",
            (order_id, order_id),
        )

    class transaction:
        """All or nothing: a failed line never leaves half an order behind."""

        def __enter__(self):
            db.execute("BEGIN IMMEDIATE")

        def __exit__(self, exc_type, *_):
            db.execute("ROLLBACK" if exc_type else "COMMIT")

    # The handlers are async and never await, so each one runs start to finish
    # before the next begins. That keeps the single SQLite connection safe.

    @app.get("/products")
    async def list_products(q: str = "", max_price_cents: int | None = None, in_stock: bool = False):
        rows = db.execute("SELECT * FROM products ORDER BY sku").fetchall()
        # Match every word, and let a plural find the singular ("backpacks").
        words = [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in q.lower().split()]
        found = []
        for row in map(dict, rows):
            text = f"{row['name']} {row['category']} {row['description']}".lower()
            if not all(word in text for word in words):
                continue
            if max_price_cents is not None and row["price_cents"] > max_price_cents:
                continue
            if in_stock and row["stock"] == 0:
                continue
            found.append(row)
        return found

    @app.get("/products/{sku}")
    async def get_product(sku: str):
        row = db.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
        if row is None:
            raise HTTPException(404, f"Product {sku} not found")
        return dict(row)

    @app.post("/orders", status_code=201)
    async def create_order(order: NewOrder, idempotency_key: str = Header()):
        seen = db.execute("SELECT id FROM orders WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if seen:
            return load_order(seen["id"])
        with transaction():
            with closing(db.execute("SELECT COUNT(*) FROM orders")) as cursor:
                order_id = f"ORD-{1001 + cursor.fetchone()[0]}"
            db.execute("INSERT INTO orders VALUES (?,?,?,?)", (order_id, order.email, "placed", idempotency_key))
            take_stock(order_id, order.items)
        return load_order(order_id)

    @app.get("/orders/{order_id}")
    async def get_order(order_id: str):
        return load_order(order_id)

    @app.patch("/orders/{order_id}")
    async def change_order(order_id: str, change: OrderChange):
        if load_order(order_id)["status"] != "placed":
            raise HTTPException(409, f"Order {order_id} can no longer be changed")
        if not change.cancel and not change.items:
            raise HTTPException(422, "Nothing to change")
        with transaction():
            return_stock(order_id)
            if change.cancel:
                db.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (order_id,))
            else:
                db.execute("DELETE FROM lines WHERE order_id = ?", (order_id,))
                take_stock(order_id, change.items)
        return load_order(order_id)

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        create_app(os.getenv("SHOP_DB", ":memory:"), os.getenv("SHOP_API_KEY", "demo-shop-key")),
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8100")),
    )
