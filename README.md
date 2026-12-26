# Shop MCP server demo

An MCP server that lets an AI assistant search a shop's products, check live stock, and create, change or cancel orders.

This is a practice project, not client work. The shop, its products and its API are made up. I built it to learn how to give an assistant write access to a business system without letting it do damage.

## Tools

| Tool | What it does | Changes data? |
|---|---|---|
| `search_products` | Search by words, highest price and availability | No |
| `check_stock` | Current price and stock for one product | No |
| `get_order` | Look up an order; the email must match | No |
| `draft_order` | Preview a new order and its total | No |
| `draft_order_change` | Preview new items or a cancellation | No |
| `confirm_draft` | Carry out a draft | Yes |

## How writes stay safe

- **Two steps.** A draft shows what would happen. Only `confirm_draft` changes anything.
- **No double orders.** Confirming twice returns the same order.
- **Checked again at confirmation.** If the price has changed or stock has run out, nothing is placed. Drafts expire after 15 minutes.
- **Orders are private.** A wrong email and a missing order get the same answer.
- **Token access.** The hosted version refuses requests without the right token.

## Run it on your computer

Needs Python 3.11 or newer.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest                 # run the tests
python -m shop_mcp.shop_api      # start the demo shop, leave it running
```

Then add the server to your MCP client. For Claude Desktop, put this in `claude_desktop_config.json`, with your own full paths:

```json
{
  "mcpServers": {
    "demo-shop": {
      "command": "/full/path/shop-mcp-demo/.venv/bin/python",
      "args": ["-m", "shop_mcp.server"],
      "env": { "PYTHONPATH": "/full/path/shop-mcp-demo" }
    }
  }
}
```

Try asking: "Which backpacks do you have under $80?" and then "Order two of them for asha@example.com."

## Run the hosted version

Copy `.env.example` to `.env`, fill in two random values, then:

```bash
docker compose up --build
```

The server listens at `http://127.0.0.1:8000/mcp` and expects `Authorization: Bearer <MCP_TOKEN>`. On a public server, put it behind HTTPS and set `ALLOWED_HOSTS` to your domain.

## Connecting a real shop

`shop_mcp/shop_api.py` stands in for the shop's own API. For a real shop, delete it and change the paths and field names in `server.py` to match the real service.

## Known limits

- The server cannot prove a person said yes. It tells the assistant to ask and marks `confirm_draft` as a write, so MCP clients can show their own approval prompt.
- One token is shared by everyone who connects. Separate users would need OAuth.
- An email address is a light check for order lookups. A real shop should use its customer login.
- Drafts are kept in memory, so a restart clears them.
