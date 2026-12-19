"""
Blanket Run - backend.

One small Lambda function behind an API Gateway HTTP API.
It serves the web page (GET /), favicon, and a JSON API (/api/...).

Data lives in DynamoDB tables:
  StockTable     key: place + kind    -> qty            (what each collection point holds)
  RequestsTable  key: id              -> shelter, area, kind, qty, priority, version,
                                         status, volunteer, pickup, pickupsJson, claimPinHash, ...
  EventsTable    key: id              -> createdAt, type, message   (optional audit feed)
  UsersTable     key: email           -> name, role, passwordHash, salt, createdAt (optional auth)

Key engineering guarantees:
1. Double-claim & oversell prevention via ONE DynamoDB transaction (transact_write_items)
   that marks the request claimed AND deducts stock across 1..5 pickup points atomically.
2. ABA-safe optimistic locking: every mutation increments a monotonic `version` counter,
   and claims assert `status = open AND qty = :n AND version = :v`.
3. Atomic release/cancel: a volunteer with the matching 4-digit pickup PIN can release
   a claimed run, reopening the request AND restoring exact stock to every pickup point.
4. Hashed pickup PIN: claim returns a 4-digit PIN once; DynamoDB stores only its SHA-256
   hash (checked with hmac.compare_digest) for deliver/release.
5. Idempotency: optional `idempotencyKey` / `X-Idempotency-Key` is forwarded as
   DynamoDB `ClientRequestToken` on transactions.
6. User accounts: PBKDF2-HMAC-SHA256 password hashing (per-user salt) + HMAC-SHA256
   signed session tokens (stateless, verified server-side).
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

KINDS = ("blanket", "jacket")
PRIORITIES = ("normal", "urgent")
ROLES = ("volunteer", "shelter", "hub")
NAME_RE = re.compile(r"^[\w .,'&-]{1,40}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PIN_RE = re.compile(r"^\d{4}$")
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9_-]{8,36}$")
MAX_QTY = 500
MAX_PICKUPS = 5
MAX_BODY = 4096
MAX_EVENTS = 30
TOKEN_TTL_SEC = 7 * 24 * 3600
STATUS_ORDER = {"open": 0, "claimed": 1, "delivered": 2}
PRIORITY_ORDER = {"urgent": 0, "normal": 1}
HERE = os.path.dirname(os.path.abspath(__file__))

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#1f5fa8"/>'
    '<rect x="14" y="18" width="36" height="28" rx="6" fill="#eef5fb"/>'
    '<path d="M14 28h36M14 38h36M24 18v28M40 18v28" stroke="#2a7bc4" stroke-width="3"/>'
    '</svg>'
)

_client = None
_ephemeral_secret = secrets.token_bytes(32)


def ddb():
    global _client
    if _client is None:
        _client = boto3.client("dynamodb")
    return _client


def stock_table():
    return os.environ["STOCK_TABLE"]


def requests_table():
    return os.environ["REQUESTS_TABLE"]


def events_table():
    return os.environ.get("EVENTS_TABLE", "")


def users_table():
    return os.environ.get("USERS_TABLE", "")


def session_secret():
    env = os.environ.get("SESSION_SECRET", "")
    return env.encode("utf-8") if env else _ephemeral_secret


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------- input validation (never trust the browser) ----------
def clean_name(value, field):
    value = str(value or "").strip()
    if not NAME_RE.match(value):
        raise ApiError(400, f"{field} must be 1-40 characters: letters, numbers, spaces and . , ' & -")
    return value


def clean_email(value):
    email = str(value or "").strip().lower()
    if len(email) > 100 or not EMAIL_RE.match(email):
        raise ApiError(400, "Please enter a valid email address.")
    return email


def clean_password(value):
    pw = str(value or "")
    if len(pw) < 6 or len(pw) > 100:
        raise ApiError(400, "Password must be 6-100 characters.")
    return pw


def clean_role(value):
    role = str(value or "volunteer").strip().lower()
    if role not in ROLES:
        raise ApiError(400, "Role must be volunteer, shelter, or hub.")
    return role


def clean_kind(value):
    value = str(value or "").strip().lower()
    if value not in KINDS:
        raise ApiError(400, "Item must be 'blanket' or 'jacket'.")
    return value


def clean_priority(value):
    if value is None or str(value).strip() == "":
        return "normal"
    value = str(value).strip().lower()
    if value not in PRIORITIES:
        raise ApiError(400, "Priority must be 'normal' or 'urgent'.")
    return value


def clean_qty(value):
    if isinstance(value, bool):
        raise ApiError(400, "Quantity must be a whole number.")
    try:
        qty = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "Quantity must be a whole number.")
    if not 1 <= qty <= MAX_QTY:
        raise ApiError(400, f"Quantity must be between 1 and {MAX_QTY}.")
    return qty


def clean_pin(value):
    pin = str(value or "").strip()
    if not PIN_RE.match(pin):
        raise ApiError(400, "Pickup PIN must be 4 digits.")
    return pin


def hash_pin(rid, pin):
    return hashlib.sha256(f"{rid}:{pin}".encode("utf-8")).hexdigest()


def verify_pin(rid, req, supplied_pin):
    stored_hash = req.get("claimPinHash")
    if not stored_hash:
        return
    pin = clean_pin(supplied_pin)
    if not hmac.compare_digest(stored_hash, hash_pin(rid, pin)):
        raise ApiError(403, "Wrong pickup PIN. Use the 4-digit PIN issued when this run was claimed.")


def hash_password(password, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 100_000).hex()


def b64url_encode(raw_bytes):
    return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")


def b64url_decode(raw_str):
    pad = "=" * (-len(raw_str) % 4)
    return base64.urlsafe_b64decode(raw_str + pad)


def make_token(email, name, role):
    payload = {"email": email, "name": name, "role": role, "exp": int(time.time()) + TOKEN_TTL_SEC}
    part = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = b64url_encode(hmac.new(session_secret(), part.encode("ascii"), hashlib.sha256).digest())
    return f"{part}.{sig}"


def verify_token(headers):
    auth = (headers or {}).get("authorization", "")
    if not auth.startswith("Bearer "):
        raise ApiError(401, "Not signed in.")
    token = auth[7:].strip()
    parts = token.split(".")
    if len(parts) != 2:
        raise ApiError(401, "Invalid session token.")
    part, sig = parts
    expected = b64url_encode(hmac.new(session_secret(), part.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise ApiError(401, "Invalid session token.")
    try:
        payload = json.loads(b64url_decode(part).decode("utf-8"))
    except Exception:
        raise ApiError(401, "Invalid session token.")
    if payload.get("exp", 0) < int(time.time()):
        raise ApiError(401, "Session expired. Please sign in again.")
    return {"email": payload["email"], "name": payload["name"], "role": payload["role"]}


def clean_idempotency_key(value):
    if not value:
        return None
    token = str(value).strip()
    if not IDEMPOTENCY_RE.match(token):
        raise ApiError(400, "Idempotency key must be 8-36 letters, digits, underscores, or hyphens.")
    return token


def clean_pickups(body, required_qty):
    raw_pickups = body.get("pickups")
    if raw_pickups is None:
        place = clean_name(body.get("place"), "Pickup point")
        return [{"place": place, "qty": required_qty}]

    if not isinstance(raw_pickups, list) or not (1 <= len(raw_pickups) <= MAX_PICKUPS):
        raise ApiError(400, f"Choose between 1 and {MAX_PICKUPS} pickup points.")

    pickups = []
    seen = set()
    total = 0
    for entry in raw_pickups:
        if not isinstance(entry, dict):
            raise ApiError(400, "Each pickup must specify a collection point and quantity.")
        place = clean_name(entry.get("place"), "Pickup point")
        if place in seen:
            raise ApiError(400, f"Duplicate pickup point: {place}.")
        qty = clean_qty(entry.get("qty"))
        seen.add(place)
        pickups.append({"place": place, "qty": qty})
        total += qty

    if total != required_qty:
        raise ApiError(400, f"Pickup quantities add up to {total}, but this request needs {required_qty}.")
    return pickups


def format_pickups(pickups):
    if len(pickups) == 1:
        return pickups[0]["place"]
    return ", ".join(f"{p['place']} ({p['qty']})" for p in pickups)


def parse_pickups_from_req(req):
    raw = req.get("pickupsJson")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                return data
        except ValueError:
            pass
    if req.get("pickup"):
        return [{"place": req["pickup"], "qty": req["qty"]}]
    return []


def parse(item):
    out = {}
    for key, typed in item.items():
        kind, raw = next(iter(typed.items()))
        out[key] = int(raw) if kind == "N" else raw
    return out


def public_request(req):
    clean = {k: v for k, v in req.items() if k not in ("claimPinHash", "pickupsJson")}
    clean.setdefault("priority", "normal")
    clean.setdefault("version", 1)
    clean["pinRequired"] = bool(req.get("claimPinHash"))
    if req.get("status") in ("claimed", "delivered"):
        clean["pickups"] = parse_pickups_from_req(req)
    return clean


def scan_all(table):
    items = []
    for page in ddb().get_paginator("scan").paginate(TableName=table):
        items += [parse(i) for i in page["Items"]]
    return items


def log_event(event_type, message):
    table = events_table()
    if not table:
        return
    try:
        now = int(time.time())
        ddb().put_item(
            TableName=table,
            Item={
                "id": {"S": f"{now:010d}-{uuid.uuid4().hex[:6]}"},
                "createdAt": {"N": str(now)},
                "type": {"S": event_type},
                "message": {"S": message[:160]},
            },
        )
    except Exception:
        log.exception("Failed to write audit event")


# ---------- Auth API actions ----------
def auth_register(body):
    table = users_table()
    if not table:
        raise ApiError(503, "User accounts are not configured on this server.")
    name = clean_name(body.get("name"), "Full name")
    email = clean_email(body.get("email"))
    password = clean_password(body.get("password"))
    role = clean_role(body.get("role"))
    salt_hex = secrets.token_hex(16)
    pw_hash = hash_password(password, salt_hex)
    try:
        ddb().put_item(
            TableName=table,
            Item={
                "email": {"S": email},
                "name": {"S": name},
                "role": {"S": role},
                "salt": {"S": salt_hex},
                "passwordHash": {"S": pw_hash},
                "createdAt": {"N": str(int(time.time()))},
            },
            ConditionExpression="attribute_not_exists(email)",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise ApiError(409, "An account with this email already exists.")
        raise
    log_event("request", f"New {role} registered: {name}")
    return {"token": make_token(email, name, role), "user": {"email": email, "name": name, "role": role}}


def auth_login(body):
    table = users_table()
    if not table:
        raise ApiError(503, "User accounts are not configured on this server.")
    email = clean_email(body.get("email"))
    password = str(body.get("password") or "")
    if not password:
        raise ApiError(400, "Please enter your password.")
    got = ddb().get_item(TableName=table, Key={"email": {"S": email}}).get("Item")
    if not got:
        raise ApiError(401, "Invalid email or password.")
    user = parse(got)
    expected_hash = hash_password(password, user["salt"])
    if not hmac.compare_digest(user["passwordHash"], expected_hash):
        raise ApiError(401, "Invalid email or password.")
    return {
        "token": make_token(user["email"], user["name"], user["role"]),
        "user": {"email": user["email"], "name": user["name"], "role": user["role"]},
    }


def auth_me(headers):
    return {"user": verify_token(headers)}


# ---------- Core API actions ----------
def overview(_body=None):
    stock = sorted(scan_all(stock_table()), key=lambda s: (s["place"], s["kind"]))
    reqs = [public_request(r) for r in scan_all(requests_table())]
    reqs.sort(key=lambda r: (
        STATUS_ORDER.get(r["status"], 9),
        PRIORITY_ORDER.get(r.get("priority", "normal"), 1),
        r.get("createdAt", 0),
    ))
    events = []
    if events_table():
        raw_events = scan_all(events_table())
        raw_events.sort(key=lambda e: (e.get("createdAt", 0), e.get("id", "")), reverse=True)
        events = raw_events[:MAX_EVENTS]
    return {"stock": stock, "requests": reqs, "events": events}


def add_stock(body):
    place = clean_name(body.get("place"), "Collection point")
    kind = clean_kind(body.get("kind"))
    qty = clean_qty(body.get("qty"))
    ddb().update_item(
        TableName=stock_table(),
        Key={"place": {"S": place}, "kind": {"S": kind}},
        UpdateExpression="ADD #q :n SET #u = :t",
        ExpressionAttributeNames={"#q": "qty", "#u": "updatedAt"},
        ExpressionAttributeValues={":n": {"N": str(qty)}, ":t": {"N": str(int(time.time()))}},
    )
    log_event("donation", f"Added {qty} {kind}{'s' if qty != 1 else ''} at {place}")
    return {"ok": True}


def create_request(body):
    shelter = clean_name(body.get("shelter"), "Shelter name")
    area = clean_name(body.get("area"), "Area")
    kind = clean_kind(body.get("kind"))
    qty = clean_qty(body.get("qty"))
    priority = clean_priority(body.get("priority"))
    rid = uuid.uuid4().hex[:8]
    now = str(int(time.time()))
    ddb().put_item(
        TableName=requests_table(),
        Item={
            "id": {"S": rid},
            "shelter": {"S": shelter},
            "area": {"S": area},
            "kind": {"S": kind},
            "qty": {"N": str(qty)},
            "priority": {"S": priority},
            "version": {"N": "1"},
            "status": {"S": "open"},
            "createdAt": {"N": now},
        },
        ConditionExpression="attribute_not_exists(id)",
    )
    tag = "URGENT: " if priority == "urgent" else ""
    log_event("request", f"{tag}{shelter} requested {qty} {kind}{'s' if qty != 1 else ''} ({area})")
    return {"id": rid, "priority": priority, "version": 1}


def change_quantity(rid, body):
    qty = clean_qty(body.get("qty"))
    priority = clean_priority(body.get("priority")) if "priority" in body else None
    names = {"#q": "qty", "#s": "status", "#ver": "version"}
    values = {":q": {"N": str(qty)}, ":open": {"S": "open"}, ":one": {"N": "1"}}
    update_expr = "SET #q = :q, #ver = if_not_exists(#ver, :one) + :one"
    if priority is not None:
        names["#pr"] = "priority"
        values[":pr"] = {"S": priority}
        update_expr += ", #pr = :pr"
    try:
        ddb().update_item(
            TableName=requests_table(),
            Key={"id": {"S": rid}},
            UpdateExpression=update_expr,
            ConditionExpression="#s = :open",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise ApiError(409, "This request is already claimed (or no longer exists), so its quantity cannot change.")
        raise
    log_event("quantity", f"Updated request {rid} to {qty} item{'s' if qty != 1 else ''}" + (f" ({priority})" if priority else ""))
    return {"ok": True}


def claim(rid, body, headers=None):
    volunteer = clean_name(body.get("volunteer"), "Volunteer name")
    headers = headers or {}
    idem_key = clean_idempotency_key(body.get("idempotencyKey") or headers.get("x-idempotency-key"))

    got = ddb().get_item(TableName=requests_table(), Key={"id": {"S": rid}}).get("Item")
    if not got:
        raise ApiError(404, "Request not found.")
    req = parse(got)
    if req["status"] != "open":
        who = req.get("volunteer", "someone")
        log_event("conflict", f"Blocked {volunteer}: {req['shelter']} was already claimed by {who}")
        raise ApiError(409, f"Too late: this request was already claimed by {who}.")

    pickups = clean_pickups(body, req["qty"])
    pickup_summary = format_pickups(pickups)
    expected_version = req.get("version", 1)
    if body.get("expectedVersion") is not None:
        try:
            expected_version = int(body["expectedVersion"])
        except (TypeError, ValueError):
            raise ApiError(400, "expectedVersion must be a whole number.")

    pin = f"{secrets.randbelow(10000):04d}"
    pin_hash = hash_pin(rid, pin)
    now = str(int(time.time()))

    req_condition = "#s = :open AND #q = :n AND (#ver = :ev OR (attribute_not_exists(#ver) AND :ev = :one))"
    tx_items = [
        {"Update": {
            "TableName": requests_table(),
            "Key": {"id": {"S": rid}},
            "UpdateExpression": (
                "SET #s = :claimed, #v = :v, pickup = :p, pickupsJson = :pj, "
                "claimPinHash = :ph, claimedAt = :t, #ver = if_not_exists(#ver, :one) + :one"
            ),
            "ConditionExpression": req_condition,
            "ExpressionAttributeNames": {"#s": "status", "#v": "volunteer", "#q": "qty", "#ver": "version"},
            "ExpressionAttributeValues": {
                ":claimed": {"S": "claimed"},
                ":open": {"S": "open"},
                ":v": {"S": volunteer},
                ":p": {"S": pickup_summary},
                ":pj": {"S": json.dumps(pickups)},
                ":ph": {"S": pin_hash},
                ":t": {"N": now},
                ":n": {"N": str(req["qty"])},
                ":ev": {"N": str(expected_version)},
                ":one": {"N": "1"},
            },
        }}
    ]

    for p in pickups:
        tx_items.append({"Update": {
            "TableName": stock_table(),
            "Key": {"place": {"S": p["place"]}, "kind": {"S": req["kind"]}},
            "UpdateExpression": "SET #q = #q - :n, #u = :t",
            "ConditionExpression": "attribute_exists(#q) AND #q >= :n",
            "ExpressionAttributeNames": {"#q": "qty", "#u": "updatedAt"},
            "ExpressionAttributeValues": {":n": {"N": str(p["qty"])}, ":t": {"N": now}},
        }})

    kwargs = {"TransactItems": tx_items}
    if idem_key:
        kwargs["ClientRequestToken"] = idem_key

    try:
        ddb().transact_write_items(**kwargs)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "IdempotentParameterMismatchException":
            raise ApiError(409, "Idempotency key was already used with different request details.")
        if code != "TransactionCanceledException":
            raise
        reasons = e.response.get("CancellationReasons", [])
        codes = [r.get("Code") for r in reasons]
        if len(codes) > 0 and codes[0] == "ConditionalCheckFailed":
            log_event("conflict", f"Transaction blocked {volunteer} on {req['shelter']} (stale/claimed)")
            raise ApiError(409, "Someone else just claimed this request, or it was changed. Refresh and check again.")
        for idx, pickup in enumerate(pickups, start=1):
            if len(codes) > idx and codes[idx] == "ConditionalCheckFailed":
                log_event("conflict", f"Blocked {volunteer}: {pickup['place']} short on {req['kind']}s")
                raise ApiError(409, f"{pickup['place']} does not have enough {req['kind']}s for this pickup.")
        raise

    split_note = f" across {len(pickups)} points" if len(pickups) > 1 else ""
    log_event("claim", f"{volunteer} claimed {req['qty']} {req['kind']}s for {req['shelter']} from {pickup_summary}{split_note}")
    return {"ok": True, "claimPin": pin, "pickup": pickup_summary, "pickups": pickups, "version": expected_version + 1}


def release(rid, body):
    volunteer = clean_name(body.get("volunteer"), "Volunteer name")
    got = ddb().get_item(TableName=requests_table(), Key={"id": {"S": rid}}).get("Item")
    if not got:
        raise ApiError(404, "Request not found.")
    req = parse(got)
    if req["status"] != "claimed":
        raise ApiError(409, "Only a claimed (undelivered) request can be released.")
    if req.get("volunteer") != volunteer:
        raise ApiError(409, "Only the volunteer who claimed this request can release it.")
    verify_pin(rid, req, body.get("claimPin"))

    pickups = parse_pickups_from_req(req)
    expected_version = req.get("version", 1)
    now = str(int(time.time()))

    tx_items = [{
        "Update": {
            "TableName": requests_table(),
            "Key": {"id": {"S": rid}},
            "UpdateExpression": (
                "SET #s = :open, #ver = if_not_exists(#ver, :one) + :one "
                "REMOVE #v, pickup, pickupsJson, claimPinHash, claimedAt"
            ),
            "ConditionExpression": "#s = :claimed AND #v = :v AND (#ver = :ev OR (attribute_not_exists(#ver) AND :ev = :one))",
            "ExpressionAttributeNames": {"#s": "status", "#v": "volunteer", "#ver": "version"},
            "ExpressionAttributeValues": {
                ":open": {"S": "open"},
                ":claimed": {"S": "claimed"},
                ":v": {"S": volunteer},
                ":ev": {"N": str(expected_version)},
                ":one": {"N": "1"},
            },
        }
    }]
    for p in pickups:
        tx_items.append({
            "Update": {
                "TableName": stock_table(),
                "Key": {"place": {"S": p["place"]}, "kind": {"S": req["kind"]}},
                "UpdateExpression": "ADD #q :n SET #u = :t",
                "ExpressionAttributeNames": {"#q": "qty", "#u": "updatedAt"},
                "ExpressionAttributeValues": {":n": {"N": str(p["qty"])}, ":t": {"N": now}},
            }
        })

    try:
        ddb().transact_write_items(TransactItems=tx_items)
    except ClientError as e:
        if e.response["Error"]["Code"] == "TransactionCanceledException":
            raise ApiError(409, "Request state changed before release. Refresh and try again.")
        raise

    log_event("release", f"{volunteer} released {req['shelter']} — returned {req['qty']} {req['kind']}s to stock")
    return {"ok": True, "restored": pickups}


def deliver(rid, body):
    volunteer = clean_name(body.get("volunteer"), "Volunteer name")
    got = ddb().get_item(TableName=requests_table(), Key={"id": {"S": rid}}).get("Item")
    if not got:
        raise ApiError(404, "Request not found.")
    req = parse(got)
    if req["status"] != "claimed" or req.get("volunteer") != volunteer:
        raise ApiError(409, "Only the volunteer who claimed this request can mark it delivered.")
    verify_pin(rid, req, body.get("claimPin"))

    try:
        ddb().update_item(
            TableName=requests_table(),
            Key={"id": {"S": rid}},
            UpdateExpression="SET #s = :done, deliveredAt = :t, #ver = if_not_exists(#ver, :one) + :one REMOVE claimPinHash",
            ConditionExpression="#s = :claimed AND #v = :v",
            ExpressionAttributeNames={"#s": "status", "#v": "volunteer", "#ver": "version"},
            ExpressionAttributeValues={
                ":done": {"S": "delivered"},
                ":claimed": {"S": "claimed"},
                ":v": {"S": volunteer},
                ":t": {"N": str(int(time.time()))},
                ":one": {"N": "1"},
            },
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise ApiError(409, "Only the volunteer who claimed this request can mark it delivered.")
        raise
    log_event("deliver", f"{volunteer} delivered {req['qty']} {req['kind']}s to {req['shelter']}")
    return {"ok": True}


def route(method, path, body, headers=None):
    if method == "GET" and path == "/api/overview":
        return overview()
    if method == "POST" and path == "/api/auth/register":
        return auth_register(body)
    if method == "POST" and path == "/api/auth/login":
        return auth_login(body)
    if method == "GET" and path == "/api/auth/me":
        return auth_me(headers)
    if method == "POST" and path == "/api/auth/logout":
        return {"ok": True}
    if method == "POST" and path == "/api/stock":
        return add_stock(body)
    if method == "POST" and path == "/api/requests":
        return create_request(body)
    m = re.fullmatch(r"/api/requests/([0-9a-f]{8})/(claim|deliver|release|quantity)", path)
    if method == "POST" and m:
        rid, action = m.groups()
        if action == "claim":
            return claim(rid, body, headers)
        return {"deliver": deliver, "release": release, "quantity": change_quantity}[action](rid, body)
    raise ApiError(404, "Not found.")


# ---------- HTTP plumbing ----------
def json_response(data, status=200):
    return {"statusCode": status,
            "headers": {"Content-Type": "application/json", "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff"},
            "body": json.dumps(data)}


def favicon_response():
    return {"statusCode": 200,
            "headers": {"Content-Type": "image/svg+xml", "Cache-Control": "public, max-age=86400",
                        "X-Content-Type-Options": "nosniff"},
            "body": FAVICON_SVG}


def html_response():
    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as fh:
        page = fh.read()
    nonce = secrets.token_urlsafe(16)
    csp = (
        f"default-src 'none'; "
        f"script-src 'nonce-{nonce}' https://unpkg.com; "
        f"style-src 'nonce-{nonce}' https://unpkg.com; "
        "img-src 'self' data: https://server.arcgisonline.com https://unpkg.com; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return {"statusCode": 200,
            "headers": {"Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": csp,
                        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "strict-origin-when-cross-origin",
                        "Cache-Control": "no-store"},
            "body": page.replace("{{NONCE}}", nonce)}


def read_body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    if len(raw.encode("utf-8")) > MAX_BODY:
        raise ApiError(413, "Request too large.")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise ApiError(400, "Body must be valid JSON.")
    if not isinstance(data, dict):
        raise ApiError(400, "Body must be a JSON object.")
    return data


def handler(event, context=None):
    method = event["requestContext"]["http"]["method"]
    path = event.get("rawPath", "/")
    raw_headers = event.get("headers") or {}
    headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
    try:
        if method == "GET" and path == "/":
            return html_response()
        if method == "GET" and path == "/favicon.ico":
            return favicon_response()
        if path.startswith("/api/"):
            return json_response(route(method, path, read_body(event), headers))
        raise ApiError(404, "Not found.")
    except ApiError as e:
        return json_response({"error": e.message}, e.status)
    except Exception:
        log.exception("Unhandled error")
        return json_response({"error": "Something went wrong. Please try again."}, 500)
