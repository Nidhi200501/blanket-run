import json
import os
import sys
import threading

os.environ.update(
    AWS_ACCESS_KEY_ID="x",
    AWS_SECRET_ACCESS_KEY="x",
    AWS_DEFAULT_REGION="ap-south-1",
    STOCK_TABLE="stock",
    REQUESTS_TABLE="requests",
    EVENTS_TABLE="events",
    USERS_TABLE="users",
)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import boto3
import pytest
from moto import mock_aws


@pytest.fixture()
def app():
    with mock_aws():
        import app as appmod
        appmod._client = None
        c = boto3.client("dynamodb", region_name="ap-south-1")
        c.create_table(
            TableName="stock",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "place", "AttributeType": "S"},
                {"AttributeName": "kind", "AttributeType": "S"},
            ],
            KeySchema=[
                {"AttributeName": "place", "KeyType": "HASH"},
                {"AttributeName": "kind", "KeyType": "RANGE"},
            ],
        )
        c.create_table(
            TableName="requests",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        )
        c.create_table(
            TableName="events",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        )
        c.create_table(
            TableName="users",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "email", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "email", "KeyType": "HASH"}],
        )
        yield appmod


def call(app, method, path, body=None, headers=None):
    ev = {
        "requestContext": {"http": {"method": method}},
        "rawPath": path,
        "headers": headers or {},
        "body": json.dumps(body) if body is not None else None,
    }
    r = app.handler(ev)
    ct = r["headers"]["Content-Type"]
    return r["statusCode"], (json.loads(r["body"]) if ct == "application/json" else r)


def setup(app, stock=40, qty=30, priority="normal"):
    call(app, "POST", "/api/stock", {"place": "Hall A", "kind": "blanket", "qty": stock})
    _, r = call(
        app,
        "POST",
        "/api/requests",
        {"shelter": "Asha", "area": "Virar", "kind": "blanket", "qty": qty, "priority": priority},
    )
    return r["id"]


def stock_of(app, place="Hall A", kind="blanket"):
    _, o = call(app, "GET", "/api/overview")
    return [s["qty"] for s in o["stock"] if s["place"] == place and s["kind"] == kind][0]


def test_home_page_has_csp_nonce_and_favicon(app):
    code, r = call(app, "GET", "/")
    assert code == 200
    nonce = r["headers"]["Content-Security-Policy"].split("'nonce-")[1].split("'")[0]
    assert f'nonce="{nonce}"' in r["body"] and "{{NONCE}}" not in r["body"]
    fcode, fr = call(app, "GET", "/favicon.ico")
    assert fcode == 200 and fr["headers"]["Content-Type"] == "image/svg+xml"


def test_claim_moves_stock_marks_claimed_and_issues_hashed_pin(app):
    rid = setup(app)
    code, claim_res = call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Nidhi", "place": "Hall A"})
    assert code == 200
    assert len(claim_res["claimPin"]) == 4 and claim_res["claimPin"].isdigit()
    assert stock_of(app) == 10
    _, o = call(app, "GET", "/api/overview")
    req = o["requests"][0]
    assert req["status"] == "claimed" and req["volunteer"] == "Nidhi"
    assert req["pinRequired"] is True
    assert "claimPinHash" not in req                  # hash is never leaked to clients


def test_second_volunteer_cannot_claim_same_request(app):
    rid = setup(app)
    call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Nidhi", "place": "Hall A"})
    code, r = call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Riya", "place": "Hall A"})
    assert code == 409 and "already claimed" in r["error"]
    assert stock_of(app) == 10                      # stock was NOT taken twice


def test_not_enough_stock_blocks_claim_and_keeps_request_open(app):
    rid = setup(app, stock=5, qty=30)
    code, r = call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Nidhi", "place": "Hall A"})
    assert code == 409 and "enough" in r["error"]
    assert stock_of(app) == 5
    _, o = call(app, "GET", "/api/overview")
    assert o["requests"][0]["status"] == "open"     # transaction rolled back as one unit


def test_split_pickup_deducts_across_points_atomically(app):
    call(app, "POST", "/api/stock", {"place": "Hall A", "kind": "blanket", "qty": 20})
    call(app, "POST", "/api/stock", {"place": "Library B", "kind": "blanket", "qty": 15})
    _, r = call(app, "POST", "/api/requests", {"shelter": "Asha", "area": "Virar", "kind": "blanket", "qty": 30})
    rid = r["id"]

    code, claim_res = call(
        app,
        "POST",
        f"/api/requests/{rid}/claim",
        {"volunteer": "Kabir", "pickups": [{"place": "Hall A", "qty": 20}, {"place": "Library B", "qty": 10}]},
    )
    assert code == 200
    assert stock_of(app, "Hall A") == 0
    assert stock_of(app, "Library B") == 5
    assert "Hall A (20)" in claim_res["pickup"] and "Library B (10)" in claim_res["pickup"]


def test_split_pickup_rolls_back_all_if_one_point_short(app):
    call(app, "POST", "/api/stock", {"place": "Hall A", "kind": "blanket", "qty": 25})
    call(app, "POST", "/api/stock", {"place": "Library B", "kind": "blanket", "qty": 5})
    _, r = call(app, "POST", "/api/requests", {"shelter": "Asha", "area": "Virar", "kind": "blanket", "qty": 30})
    rid = r["id"]

    code, err = call(
        app,
        "POST",
        f"/api/requests/{rid}/claim",
        {"volunteer": "Kabir", "pickups": [{"place": "Hall A", "qty": 20}, {"place": "Library B", "qty": 10}]},
    )
    assert code == 409 and "Library B" in err["error"]
    assert stock_of(app, "Hall A") == 25            # Hall A was NOT partially deducted!
    assert stock_of(app, "Library B") == 5
    _, o = call(app, "GET", "/api/overview")
    assert o["requests"][0]["status"] == "open"


def test_split_pickup_rejects_mismatched_sum_or_duplicates(app):
    rid = setup(app, stock=40, qty=30)
    assert call(app, "POST", f"/api/requests/{rid}/claim", {
        "volunteer": "Nidhi",
        "pickups": [{"place": "Hall A", "qty": 10}, {"place": "Hall A", "qty": 20}],
    })[0] == 400
    assert call(app, "POST", f"/api/requests/{rid}/claim", {
        "volunteer": "Nidhi",
        "pickups": [{"place": "Hall A", "qty": 15}],
    })[0] == 400


def test_release_claim_restores_split_stock_and_checks_pin(app):
    call(app, "POST", "/api/stock", {"place": "Hall A", "kind": "blanket", "qty": 20})
    call(app, "POST", "/api/stock", {"place": "Library B", "kind": "blanket", "qty": 15})
    _, r = call(app, "POST", "/api/requests", {"shelter": "Asha", "area": "Virar", "kind": "blanket", "qty": 30})
    rid = r["id"]
    _, claim_res = call(
        app,
        "POST",
        f"/api/requests/{rid}/claim",
        {"volunteer": "Nidhi", "pickups": [{"place": "Hall A", "qty": 20}, {"place": "Library B", "qty": 10}]},
    )
    pin = claim_res["claimPin"]
    wrong_pin = "0000" if pin != "0000" else "9999"

    assert call(app, "POST", f"/api/requests/{rid}/release", {"volunteer": "Riya", "claimPin": pin})[0] == 409
    assert call(app, "POST", f"/api/requests/{rid}/release", {"volunteer": "Nidhi", "claimPin": wrong_pin})[0] == 403
    assert call(app, "POST", f"/api/requests/{rid}/release", {"volunteer": "Nidhi", "claimPin": pin})[0] == 200

    assert stock_of(app, "Hall A") == 20
    assert stock_of(app, "Library B") == 15
    _, o = call(app, "GET", "/api/overview")
    assert o["requests"][0]["status"] == "open"
    assert o["requests"][0]["pinRequired"] is False


def test_aba_version_guard_blocks_stale_claim(app):
    rid = setup(app, stock=40, qty=30)
    # Quantity changes 30 -> 20 -> 30 (ABA pattern); version increments 1 -> 2 -> 3
    assert call(app, "POST", f"/api/requests/{rid}/quantity", {"qty": 20})[0] == 200
    assert call(app, "POST", f"/api/requests/{rid}/quantity", {"qty": 30})[0] == 200

    # Claim carrying stale expectedVersion=1 must fail even though qty is 30 again
    code, _ = call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Nidhi", "place": "Hall A", "expectedVersion": 1})
    assert code == 409
    assert stock_of(app) == 40

    # Claim carrying current expectedVersion=3 succeeds
    code, _ = call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Nidhi", "place": "Hall A", "expectedVersion": 3})
    assert code == 200
    assert stock_of(app) == 10


def test_quantity_can_change_only_while_open(app):
    rid = setup(app)
    assert call(app, "POST", f"/api/requests/{rid}/quantity", {"qty": 12, "priority": "urgent"})[0] == 200
    call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Nidhi", "place": "Hall A"})
    code, _ = call(app, "POST", f"/api/requests/{rid}/quantity", {"qty": 50})
    assert code == 409


def test_only_claiming_volunteer_with_pin_can_deliver(app):
    rid = setup(app)
    _, claim_res = call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": "Nidhi", "place": "Hall A"})
    pin = claim_res["claimPin"]
    wrong_pin = "0000" if pin != "0000" else "9999"

    assert call(app, "POST", f"/api/requests/{rid}/deliver", {"volunteer": "Riya", "claimPin": pin})[0] == 409
    assert call(app, "POST", f"/api/requests/{rid}/deliver", {"volunteer": "Nidhi", "claimPin": wrong_pin})[0] == 403
    assert call(app, "POST", f"/api/requests/{rid}/deliver", {"volunteer": "Nidhi", "claimPin": pin})[0] == 200
    _, o = call(app, "GET", "/api/overview")
    assert o["requests"][0]["status"] == "delivered"


def test_urgent_requests_sort_first_and_events_logged(app):
    call(app, "POST", "/api/requests", {"shelter": "Normal Home", "area": "A", "kind": "blanket", "qty": 5, "priority": "normal"})
    call(app, "POST", "/api/requests", {"shelter": "Urgent Home", "area": "B", "kind": "blanket", "qty": 5, "priority": "urgent"})
    _, o = call(app, "GET", "/api/overview")
    assert o["requests"][0]["shelter"] == "Urgent Home"
    assert len(o["events"]) >= 2


def test_validation_rejects_bad_input(app):
    assert call(app, "POST", "/api/stock", {"place": "<script>", "kind": "blanket", "qty": 5})[0] == 400
    assert call(app, "POST", "/api/stock", {"place": "Hall", "kind": "tv", "qty": 5})[0] == 400
    assert call(app, "POST", "/api/stock", {"place": "Hall", "kind": "blanket", "qty": 0})[0] == 400
    assert call(app, "POST", "/api/stock", {"place": "Hall", "kind": "blanket", "qty": "abc"})[0] == 400
    assert call(app, "POST", "/api/stock", {"place": "Hall", "kind": "blanket", "qty": True})[0] == 400
    assert call(app, "POST", "/api/requests", {"shelter": "S", "area": "A", "kind": "blanket", "qty": 5, "priority": "mega"})[0] == 400
    assert call(app, "POST", "/api/requests/zzzz/claim", {})[0] == 404
    ev = {"requestContext": {"http": {"method": "POST"}}, "rawPath": "/api/stock", "body": "x" * 5000}
    assert app.handler(ev)["statusCode"] == 413


def test_many_volunteers_at_once_only_one_wins(app):
    rid = setup(app, stock=100, qty=30)
    results = []

    def go(n):
        results.append(call(app, "POST", f"/api/requests/{rid}/claim", {"volunteer": f"V{n}", "place": "Hall A"})[0])

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(200) == 1 and results.count(409) == 7
    assert stock_of(app) == 70                      # taken exactly once


def test_auth_register_login_me_and_errors(app):
    # Register new user
    code, reg = call(app, "POST", "/api/auth/register", {
        "name": "Nidhi Patil",
        "email": "nidhi@example.com",
        "password": "secretpassword",
        "role": "volunteer",
    })
    assert code == 200 and reg["user"]["email"] == "nidhi@example.com" and "token" in reg

    # Duplicate email rejected
    assert call(app, "POST", "/api/auth/register", {
        "name": "Nidhi",
        "email": "nidhi@example.com",
        "password": "secretpassword",
        "role": "volunteer",
    })[0] == 409

    # Bad email / short password rejected
    assert call(app, "POST", "/api/auth/register", {"name": "A", "email": "bad", "password": "secretpassword"})[0] == 400
    assert call(app, "POST", "/api/auth/register", {"name": "A", "email": "a@b.com", "password": "123"})[0] == 400

    # Wrong password rejected
    assert call(app, "POST", "/api/auth/login", {"email": "nidhi@example.com", "password": "wrong"})[0] == 401

    # Valid login + /api/auth/me
    code, login_res = call(app, "POST", "/api/auth/login", {"email": "nidhi@example.com", "password": "secretpassword"})
    assert code == 200
    token = login_res["token"]
    assert call(app, "GET", "/api/auth/me")[0] == 401
    mcode, me = call(app, "GET", "/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert mcode == 200 and me["user"]["name"] == "Nidhi Patil" and me["user"]["role"] == "volunteer"
    assert call(app, "GET", "/api/auth/me", headers={"Authorization": "Bearer tampered.token"})[0] == 401
