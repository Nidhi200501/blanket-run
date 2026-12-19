# Blanket Run — Focused 3-Minute Demo Video Script

> **Tip:** Keep it tight, clear, and honest. Show **4 core things** so judges remember your engineering!

---

## 0:00 – 0:25 · Dashboard & Problem
- Open `http://localhost:8000` (Dashboard).
- Say:
  > "Every winter, volunteers lose hours over WhatsApp — two volunteers head to the same hall for the same blankets, or a shelter updates its need mid-route. **Blanket Run** fixes that so nobody sleeps cold and no volunteer wastes a trip."

## 0:25 – 1:25 · Claim a Request + Refused Double-Claim (Live Proof!)
- Keep your **terminal running `local_server.py --demo` visible** beside the browser (or switch quickly so the `409` shows!).
- Go to **Requests**, click **Claim this run** on **Asha Night Shelter** (`45 blankets`, split pickup `35 + 10`) → claim as `Nidhi` → show the **4-digit Pickup PIN** and **Run sheet**.
- Go to **Race Lab**, select **Seva Old Age Home** (`20 blankets`), click **Run 8-volunteer race** → pause on **`1 won (200 OK)`, `7 blocked (409)`**, and stock deducted once.
- **Say honestly:**
  > "Locally DynamoDB is emulated by `moto`, so this demonstrates the application logic and rollback handling. On real AWS DynamoDB, the `transact_write_items` condition expressions enforce ACID isolation on the server."

## 1:25 – 2:10 · Code of `claim()` Explained Simply
- Open [src/app.py](src/app.py) around `def claim(`.
- Point to the two items inside `transact_write_items`:
  1. Update `RequestsTable` **only if** `status = open AND qty = :n AND version = :ev` (prevents double-claims and ABA edits like `30 → 20 → 30`).
  2. Update `StockTable` for every pickup point **only if** `qty >= :n` (prevents going below zero; split pickups roll back together if any hall falls short).
- Mention the 4-digit PIN is stored only as a `SHA-256` hash (`hmac.compare_digest`).

## 2:10 – 2:45 · Architecture, AWS Fit & 15 Passing Tests
- Show the Mermaid diagram in [README.md](README.md) (`Lambda`, `API Gateway`, `4 DynamoDB tables`, `template.yaml`).
- Briefly show terminal output of `python -m pytest -q tests` (**`15 passed`**).
- Close with one line:
  > "It runs locally with zero AWS credentials via `moto`, and the exact same Lambda code and SAM `template.yaml` are built to deploy directly to AWS. That's **Blanket Run**."

---

*(If you still have 10–15 extra seconds at the end, briefly click **Live Map** or switch language to **हिंदी / मराठी / ગુજરાતી**!)*
