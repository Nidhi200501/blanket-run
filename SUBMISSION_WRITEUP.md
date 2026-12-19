# Blanket Run — Submission Writeup (Copy-Paste Ready)

## Tagline
**Nobody should sleep cold this winter — atomic blanket and jacket delivery coordination on AWS.**

## Project Description
Every winter across India, volunteers collect blankets and jackets for night shelters and care homes — yet coordination often happens in chat threads. Two volunteers head to the same hall for the same bundle, a shelter changes its count mid-route, or no single hall holds enough stock for an urgent need.

**Blanket Run** solves this with a clean multi-page web app (Dashboard, Live Map, Requests, Stock, Race Lab, and optional Login/Register), 4 Indian languages (English, Hindi, Marathi, Gujarati), a rule-based multilingual voice helper chatbot, and **atomic DynamoDB transaction logic**.

### The Hard Part & How It Works
All stock deductions and request claims live inside **one atomic DynamoDB transaction** (`transact_write_items`):
1. **Zero double-claims** — marks the request `claimed` only if still `open` and unchanged, while deducting stock only if `qty >= needed`. Either both happen or neither does.
2. **Atomic split pickups** — when no single hall has enough stock (e.g., *Asha Night Shelter* needs `45` blankets while two halls hold `35` and `30`), one transaction deducts from up to 5 pickup points together. If any point falls short, the entire transaction rolls back.
3. **ABA-safe optimistic locking** — every mutation increments a monotonic `version` counter, and claims assert `status = open AND qty = :n AND version = :v` so `30 → 20 → 30` mid-route edits cannot slip past.
4. **Atomic release/cancel + hashed 4-digit Pickup PIN** — claiming issues a one-time 4-digit PIN (stored only as `SHA-256(rid:pin)` and verified with `hmac.compare_digest`). Releasing a run restores exact stock to every original hall atomically.
5. **Idempotency** — `X-Idempotency-Key` header is forwarded as DynamoDB `ClientRequestToken`.

> **Honest concurrency note:** Locally, `local_server.py` emulates DynamoDB with `moto` (and adds a thin mutex around mutating calls because `moto`'s Python store isn't thread-safe). So locally the Race Lab demonstrates the **application logic and rollback behavior**; on real AWS DynamoDB, the `transact_write_items` conditions enforce ACID isolation server-side.

## How AWS Is Used
- **AWS Lambda** (Python 3.12) — single handler (`src/app.py`) serving the web UI, SVG favicon, and JSON API.
- **Amazon API Gateway (HTTP API)** — HTTPS routing with throttling (`rate=10`, `burst=20`).
- **Amazon DynamoDB** — four `PAY_PER_REQUEST` tables (`StockTable`, `RequestsTable`, `EventsTable`, `UsersTable`) with Point-in-Time Recovery on stock and requests, atomic `ADD`, conditional updates, and `transact_write_items`.
- **AWS SAM / CloudFormation** (`template.yaml`) — least-privilege IAM scoped only to these four tables.
- **Current status:** Run and verified locally using `moto` (in-memory DynamoDB emulator). The exact same `src/app.py` and `template.yaml` are built to deploy directly to AWS (not yet deployed live).

## Security & Testing
- Strict server-side validation, `4096`-byte body limit, zero `innerHTML` (safe `textContent` DOM builder), fresh per-request **CSP nonce**.
- **No hardcoded secrets:** `SESSION_SECRET` reads from env var with a per-process random fallback (`secrets.token_bytes(32)`). Passwords use `PBKDF2-HMAC-SHA256` with per-user salt.
- **15/15 automated tests passing** (`python -m pytest -q tests`).

## AI Tools Used
- **Claude (Anthropic)** — initial draft and code review guidance.
- **Google Antigravity (Gemini)** — iterative feature upgrades, testing, bug fixes, and documentation.
