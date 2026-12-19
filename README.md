# Blanket Run

**Nobody should sleep cold this winter.** Blanket Run helps a volunteer group turn donated blankets and jackets into coordinated deliveries: collection points log stock, shelters post urgent needs, and volunteers claim **single or split pickups** — backed by **atomic DynamoDB transactions**.

Built for **AWS Winter Hacks (WeMakeDevs × AWS Builder Center)**.

> **Status:** This app currently runs locally with DynamoDB emulated in memory by `moto`. The same Lambda code (`src/app.py`) and `template.yaml` are built to deploy directly to AWS (it is not yet deployed live on AWS).

## Who it is for
- **Shelters and care homes** that need blankets or jackets urgently during cold-wave nights.
- **Volunteers** who want a clear, conflict-free pickup run (with zero wasted trips).
- **Collection points** (community halls, libraries, temples) tracking donated inventory in real time.

## Architecture

```mermaid
flowchart LR
    B["Browser (6 Pages · 4 Languages · Leaflet + Esri Map · CSP Nonce)"] -->|HTTPS / JSON| A["Amazon API Gateway (HTTP API, throttled)"]
    A --> L["AWS Lambda (Python 3.12 · src/app.py)"]
    L -->|transact_write_items| S[("DynamoDB: StockTable\n(place + kind → qty)")]
    L -->|transact_write_items\n+ version guard| R[("DynamoDB: RequestsTable\n(id → status, version, claimPinHash)")]
    L -->|best-effort audit| E[("DynamoDB: EventsTable\n(id → activity & conflict log)")]
    L -->|optional PBKDF2 auth| U[("DynamoDB: UsersTable\n(email → role, salt, passwordHash)")]
```

## What is inside (6 pages + helpers)
1. **Dashboard** — KPI overview, Tonight's Warmth Progress bar, quick actions, urgent preview, and recent activity.
2. **Live Map (`#map`)** — Interactive **Leaflet + Esri World Street Map** showing Virar–Nalasopara–Vasai streets, collection points, urgent shelter beacons, and claimed/delivered route lines (with automatic offline SVG fallback). Requires internet for map tiles; attribution is shown on the map.
3. **Requests (`#requests`)** — Status/item filters, urgency sorting, coverage badges, **Single & Atomic Split Pickup**, 4-digit Pickup PIN, WhatsApp-ready printable **Run Sheet**, Deliver, Release, and Edit Quantity.
4. **Stock (`#stock`)** — Collection point cards with stock fill bars and Log a Donation form.
5. **Race Lab (`#race`)** — Fires 8 parallel HTTP `POST /claim` requests from the browser with millisecond latency + full Activity & conflict log.
6. **Login / Register (`#auth`, optional)** — Real DynamoDB-backed accounts (`volunteer`, `shelter`, `hub`) with salted `PBKDF2-HMAC-SHA256` password hashing and `HMAC-SHA256` signed tokens. Optional so judges can explore immediately without a login wall.
- **4 Languages:** English, हिंदी (Hindi), मराठी (Marathi), ગુજરાતી (Gujarati).
- **Winter Helper Chatbot (rule-based, zero external AI keys):** Live-data guided assistant with natural English/Hinglish/HI/MR/GU intent matching, dynamic shelter/hall lookups, 1-click page links, `SpeechRecognition` mic input, and `speechSynthesis` voice readout.

## The hard part, and how Blanket Run solves it
| Guarantee | How it is implemented |
|---|---|
| **Zero double-claims** | Single DynamoDB `transact_write_items` marks the request `claimed` only if still `open` and deducts stock only if `qty >= needed`. |
| **Atomic split-pickup** | When no single hall has enough stock (e.g., *Asha Night Shelter* needs `45` blankets while *Virar Hall* has `35` and *Vasai Library* has `30`), one transaction deducts from up to 5 pickup points atomically — all succeed or all roll back. |
| **ABA-safe optimistic locking** | Every edit, claim, release, and delivery increments a monotonic `version` counter. Claims assert `status = open AND qty = :n AND version = :v`, catching `30 → 20 → 30` mid-route edits. |
| **Atomic release / cancel** | Releasing a claim reopens the request **and** restores the exact quantities to every pickup point in one transaction. |
| **Hashed 4-digit Pickup PIN** | Claiming issues a 4-digit PIN once; DynamoDB stores only `SHA-256(rid:pin)` (checked with `hmac.compare_digest`). |
| **Idempotency support** | Claim requests send an `X-Idempotency-Key` header forwarded as DynamoDB `ClientRequestToken`. |

> **Honest concurrency note:** Locally, `moto`'s in-memory Python store lacks an internal mutex across simultaneous threads, so `local_server.py` wraps mutating calls with a lock (`wrap_moto_serializability`) to mirror DynamoDB's serializable isolation. The local Race Lab therefore demonstrates the **application logic and rollback behavior**; on real AWS DynamoDB, the `transact_write_items` condition expressions in `src/app.py` enforce ACID isolation on the server.

## How AWS is used
| Service | Role |
|---|---|
| **AWS Lambda** | Single Python 3.12 function serving the UI, SVG favicon, and JSON API (`src/app.py`). |
| **Amazon API Gateway (HTTP API)** | Public HTTPS endpoint with throttling (`rate=10`, `burst=20`). |
| **Amazon DynamoDB** | Four `PAY_PER_REQUEST` tables (`StockTable`, `RequestsTable`, `EventsTable`, `UsersTable`), PITR on stock and requests, atomic `ADD`, conditional updates, and `transact_write_items`. |
| **AWS SAM / CloudFormation** | Declared in [template.yaml](template.yaml) with least-privilege IAM scoped only to those four tables. |

## Security choices
- Strict server-side allow-list validation on every field, `4096`-byte body limit, `expectedVersion` checks.
- **No hardcoded secrets:** `SESSION_SECRET` is read from the environment, falling back to a fresh per-process `secrets.token_bytes(32)` ephemeral key for local runs.
- Passwords hashed with `PBKDF2-HMAC-SHA256` (`100,000` iterations, unique 16-byte random salt per user); pickup PINs stored only as `SHA-256(rid:pin)`.
- Zero `innerHTML` — all dynamic DOM text uses `textContent`.
- Per-request **Content-Security-Policy nonce** (`script-src 'nonce-...' https://unpkg.com`, `style-src 'nonce-...' https://unpkg.com`, `img-src 'self' data: https://server.arcgisonline.com https://unpkg.com`).
- Internal errors are logged server-side and never leaked to the browser.

## Honest design tradeoffs
- **Table `Scan` vs GSI**: For a small city drive, `Scan` keeps the schema minimal with zero idle cost. At multi-city scale, add a GSI on `(status, priority, createdAt)`.
- **Optional accounts + 4-digit PIN vs mandatory Cognito**: Keeps emergency flows frictionless while preventing accidental spoofing. A production launch would add Amazon Cognito and set a persistent `SESSION_SECRET` (or move to AWS Secrets Manager).
- **Local `moto` emulator vs live AWS**: Runs locally without AWS credentials or credit card via `local_server.py`. The same `src/app.py` and `template.yaml` are built to deploy unmodified to AWS.

## Run the tests (no AWS account needed)
```bash
pip install -r requirements-dev.txt
python -m pytest -q tests
```
All **15 tests** cover CSP nonce + favicon, single & split-pickup transactions, full atomic rollback, release-claim stock restoration, PIN verification, ABA version locking, urgency sorting, audit events, input validation, 8-thread concurrency, and auth (`register`/`login`/`me`/tampered token).

## Run it locally (no AWS account needed)
```bash
pip install -r requirements-dev.txt
python local_server.py --demo
```
Open **http://localhost:8000**.

## Deploy to AWS
Not yet deployed live — when ready, deploy using AWS CloudShell or SAM CLI:
```bash
sam deploy --stack-name blanket-run --region ap-south-1 --resolve-s3 --capabilities CAPABILITY_IAM
python seed_demo.py <AppUrl>
```
Remove everything afterwards: `sam delete --stack-name blanket-run`.

## Built with
Python 3.12, AWS Lambda, Amazon API Gateway, Amazon DynamoDB, AWS SAM, `moto` + `pytest`, Leaflet + Esri World Street Map, plain HTML/CSS/JS.

AI coding tools used: **Claude (Anthropic)** for the initial draft and code review guidance, and **Google Antigravity (Gemini)** for iterative feature upgrades, testing, bug fixes, and documentation.
