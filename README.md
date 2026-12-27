# Twiggy Genie — food ordering over MCP

A runnable India AI Open Round 2 prototype: a persistent commerce API, an authenticated remote MCP server and Genie, a responsive chat assistant using the same eight MCP tools.

## Quick start

Python 3.12 recommended.

```bash
python -m venv .venv
# macOS/Linux
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Open **http://127.0.0.1:8000**. Sign up, log in or use a demo profile. Configure the city, dietary restrictions, allergens, delivery address and budget. Swagger API documentation: http://127.0.0.1:8000/docs.

The attached catalogue is included unchanged as JSON: 120 restaurants, 3,000 dishes, 40 sample intents, and original IDs (e.g. R001 and D0001). The app uses JSON for catalogue reads and SQLite for persistent users, sessions, cart versions, confirmations and orders. No external service or API key is required for local operation.

## Architecture

```mermaid
flowchart LR
    A[External MCP client] -->|Bearer /mcp| M[Official MCP SDK]
    B[Genie browser] -->|Authenticated NDJSON chat| G[Genie intent planner]
    G -->|Same Streamable HTTP MCP tools| M
    B -->|Authenticated REST / SSE| C[Commerce service]
    M --> C
    C --> D[(SQLite: accounts, carts, orders)]
    C --> E[Seed catalogue JSON]
    C --> F[Order status simulator]
```

- **API:** Python/FastAPI, SQLite, Pydantic types; scrypt password hashes and hashed bearer tokens.
- **MCP:** official Python MCP SDK, stateless Streamable HTTP, typed input and structured output schemas.
- **Genie:** browser UI, tool-call streaming, live cart, separate confirmation state, deterministic intent planner; optional OpenAI-compatible language normalization for ambiguous requests.
- **Simulator:** elapsed-time state progression every 12 seconds (configurable), with authenticated SSE into the web chat; cancellation allowed until PREPARING.
- **ETA:** Haversine distance from restaurant to supplied profile coordinates, converted at 22 km/h plus 3 minutes, minimum 5 minutes travel, added to dish prep time. With no coordinates, the city catalogue centroid is a clearly documented approximation. No geocoding API is used.

## Required automated-test contract

Create a fresh account with the desired profile:

```bash
curl -X POST http://127.0.0.1:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Returns `{"token":"..."}`. The same token works on REST and MCP. Each invocation creates an isolated user. Allowed diets: veg, jain, eggetarian, nonveg. Tokens expire after seven days.

### Real MCP client

Endpoint: `http://127.0.0.1:8000/mcp`, transport Streamable HTTP, Authorization: Bearer TOKEN.

Example Inspector setup: launch `npx @modelcontextprotocol/inspector`, select Streamable HTTP, enter the endpoint, set Authorization header to Bearer TOKEN, then connect and list tools. If your client sends an Origin header, explicitly add that origin to `MCP_ALLOWED_ORIGINS` (comma-separated, e.g. `http://localhost:6274`). The server rejects other browser origins.

Example Cursor configuration (`.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "twiggy": {
      "url": "http://127.0.0.1:8000/mcp",
      "headers": { "Authorization": "Bearer YOUR_TOKEN" }
    }
  }
}
```

Use a client that supports custom bearer headers; this prototype is deliberately bearer-token authentication rather than OAuth discovery. Remote access requires deploying over HTTPS. The official MCP Python ClientSession/Streamable HTTP client was actually used for the integration tests below; Inspector/Cursor configuration is supplied but these GUI clients were not tested.

| Tool | Inputs (all optional except marked) | Structured output |
|---|---|---|
| search_restaurants | query, cuisine, veg, max_price, min_rating, max_eta, spice_min/max, exclude_allergens, limit, restaurant_name, jain_only | matching restaurants with eligible dishes |
| get_menu | restaurant_id (required) | menu with dish labels and ETAs |
| add_to_cart | dish_id (required), quantity=1, replace=false, remove_dish_id | exact cart |
| view_cart | none | versioned cart |
| preview_order | none | cart + confirmation_id, expiry, high-value flag |
| place_order | confirmation_id (required), confirm_high_value=false | order |
| track_order | order_id (required) | current order |
| cancel_order | order_id (required) | cancelled order |

For swaps, supply remove_dish_id and new dish_id together; replace=true sets the exact quantity. quantity=0 removes the selected dish. Search max_price is per-unit; the agent translates total budget to unit price, taking existing cart subtotal and quantity into account.

## Safety and threat model

- Server-side allowlist for diet, Jain status, allergen labels (plus conservative known-name checks), restaurant availability and city; revalidated on add, preview and place. Profile changes invalidate confirmations and remove incompatible cart lines.
- User ownership derives from authenticated tokens, never tool arguments. All mutations run in SQLite transactions. No real payments or deliveries.
- Preview confirmation IDs are random, one-use, valid for five minutes, bound to a specific user and cart version, invalidated after any mutation/new preview. A placed order consumes the preview atomically.
- Genie never places from the initial request; an explicit approval turn is required. Above ₹2,000, it asks for a second yes. The MCP tool additionally requires confirm_high_value=true after the client obtains that separate consent.
- Catalogue restaurant descriptions are never exposed to agent or MCP search results. They are untrusted data; no instructions in them are executed. UI uses textContent, not HTML interpolation.
- Search respects explicit allergen exclusions; saved profile restrictions cannot be weakened by chat.
- The system cannot verify cross-contamination or missing catalogue ingredient labels. It's a simulator and not a guarantee of food safety.
- For internet-facing production: use HTTPS, persistent restricted DB volume, reverse-proxy rate limiting, logging, token revocation, verified geocoding, proper OAuth if clients require it, and set ENABLE_EVAL_TOKEN=0 except in the designated test deployment. Do not publish database files or tokens.

## Evaluation (actual results)

Run from repo root with server running:

```bash
python evals.py
TWIGGY_DB=./twiggy.sqlite3 python -m tests.security
```

The second script exercises expiry by changing the preview timestamp in the same local DB used by the server. For a clean run, use a dedicated test database for both server and tests. The eval script uses fresh users for all cases, tests live HTTP plus MCP, verifies no order before confirmation, and attempts explicit approval for valid previews.

| Metric | Measured |
|---|---:|
| Sample intents executed | 40/40 |
| Task success | 35/40 (87.5%) |
| Constraint violations | 0 |
| Average tool calls (including approval turns) | 2.98 |
| Mean initial-turn latency (local) | 77.84 ms |
| LLM cost in deterministic run | $0.00 |

Full per-intent results: `eval_results.json`. Cases 5, 15, 29 fail strict expected-preview criteria since the requested biryani has no open match in the specified city; cases 20 and 34 have no safe dessert under ₹150 according to the search constraints. They safely refuse rather than fabricate a match or silently raise the budget. Case 5 did not exercise a high-value exact-intent checkout due to missing inventory; the independent integration test explicitly exercises a high-value order.

Security integration passed: official MCP client transport; exactly 8 typed tools; unauthorized request; non-veg/peanut/closed/cross-city rejection; per-user isolation; fabricated, expired, stale, cross-user and replayed confirmation rejection; high-value flag gate; tracking and cancellation. Latency is measured locally and varies by host. Cost applies only to the tested deterministic mode; optional language-model usage is not evaluated.

## Deployment

```bash
docker build -t twiggy-genie .
docker run --rm -p 8000:8000 -v twiggy-data:/var/lib/twiggy \
  -e TWIGGY_DB=/var/lib/twiggy/twiggy.sqlite3 twiggy-genie
```

Deploy the Docker container to any HTTPS-capable container host with persistent disk. The Docker command automatically points the internal agent MCP client at the same local server port. For custom local ports use MCP_URL=http://127.0.0.1:PORT/mcp. Other environment variables:

| Variable | Purpose |
|---|---|
| TWIGGY_DB | SQLite file path |
| MCP_URL | trusted internal MCP endpoint |
| MCP_ALLOWED_ORIGINS | allowed browser Inspector origins |
| ENABLE_EVAL_TOKEN | default 1; disable for production |
| SIM_STEP_SECONDS | default 12 seconds per state |
| LLM_API_KEY, LLM_BASE_URL, LLM_MODEL | optional OpenAI-compatible text normalization; e.g. OpenRouter/Groq endpoint |

## Publish to GitHub

No GitHub credentials are embedded. The archive contains the code and seed files, not an existing public repository. After extracting it:

```bash
git init -b main
git add .
git commit -m "Build Twiggy Genie MCP commerce agent"
gh auth login
gh repo create twiggy-genie --public --source=. --remote=origin --push
```

This creates a new public repo at submission time. Use only authorized datasets. Keep secrets and database files out of version control.

## Limitations / next steps

The default agent is rule-based, supporting the supplied intent patterns, selected Hinglish confirmation words, quantity changes and safe swaps, not a fully general LLM tool-calling agent. Optional LLM normalization is not tested with live credentials. Chat approval state is in memory, so restart requires a new preview; run a single app worker for this prototype. The API is not a public hosted endpoint yet. Voice, group orders, preference-memory recommendations and weather suggestions are not implemented. Actual address-to-coordinate lookups and real-world delivery are not implemented.
