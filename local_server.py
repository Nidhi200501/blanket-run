"""
Run Blanket Run on your own laptop, with NO AWS account.

It runs the exact same Lambda code (src/app.py). The only difference is that
DynamoDB is emulated in memory by the open-source 'moto' library, and a tiny
web server plays the role of API Gateway.

Usage:   python local_server.py --demo
Then open http://localhost:8000
(Data lives in memory and is reset every time you stop the server.)
"""
import argparse
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.update(
    AWS_ACCESS_KEY_ID="local",
    AWS_SECRET_ACCESS_KEY="local",
    AWS_DEFAULT_REGION="ap-south-1",
    STOCK_TABLE="stock",
    REQUESTS_TABLE="requests",
    EVENTS_TABLE="events",
    USERS_TABLE="users",
)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

import boto3
from moto import mock_aws


def create_tables():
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


def add_demo_data(app):
    stock_seed = [
        ("Virar Community Hall", "blanket", 35),
        ("Virar Community Hall", "jacket", 12),
        ("Vasai Public Library", "blanket", 30),
        ("Vasai Public Library", "jacket", 8),
        ("Nalasopara Temple Hall", "blanket", 20),
        ("Nalasopara Temple Hall", "jacket", 6),
    ]
    for place, kind, qty in stock_seed:
        app.add_stock({"place": place, "kind": kind, "qty": qty})

    # Asha needs 45 blankets (no single hall has 45 -> demonstrates atomic split pickup!)
    # Seva needs 20 blankets (single point ready -> great for normal claim or 8-volunteer race)
    # Snehalaya needs 10 jackets (urgent cold-wave priority)
    req_seed = [
        ("Asha Night Shelter", "Virar West", "blanket", 45, "urgent"),
        ("Seva Old Age Home", "Vasai East", "blanket", 20, "normal"),
        ("Snehalaya Children Home", "Nalasopara", "jacket", 10, "urgent"),
    ]
    for shelter, area, kind, qty, priority in req_seed:
        app.create_request({"shelter": shelter, "area": area, "kind": kind, "qty": qty, "priority": priority})


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8") if length else None
            event = {
                "requestContext": {"http": {"method": self.command}},
                "rawPath": self.path.split("?")[0],
                "headers": {k: v for k, v in self.headers.items()},
                "body": body,
            }
            result = app.handler(event)
            data = result["body"].encode("utf-8")
            self.send_response(result["statusCode"])
            for k, v in result["headers"].items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = respond

        def log_message(self, fmt, *args):
            print(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")
    return Handler


def wrap_moto_serializability(app):
    """Real DynamoDB serializes transact_write_items and conditional writes on the server.
    Moto's in-memory Python store lacks a mutex across threads, so we wrap only the
    mutating calls inside local_server.py to mirror DynamoDB's ACID isolation."""
    client = app.ddb()
    lock = threading.Lock()
    for method_name in ("transact_write_items", "update_item", "put_item"):
        orig = getattr(client, method_name)

        def make_locked(fn):
            def locked(*args, **kwargs):
                with lock:
                    return fn(*args, **kwargs)
            return locked

        setattr(client, method_name, make_locked(orig))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--demo", action="store_true", help="start with demo data")
    args = parser.parse_args()
    with mock_aws():
        import app
        create_tables()
        wrap_moto_serializability(app)
        if args.demo:
            add_demo_data(app)
        print(f"Blanket Run is running at http://localhost:{args.port}  (press Ctrl+C to stop)")
        ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app)).serve_forever()


if __name__ == "__main__":
    main()
