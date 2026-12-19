"""Fills a deployed Blanket Run with demo data so you can record the video.
Usage:  python seed_demo.py https://xxxx.execute-api.ap-south-1.amazonaws.com
"""
import json
import sys
import urllib.request

base = sys.argv[1].rstrip("/")


def post(path, body):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as r:
        return json.load(r)


for place, kind, qty in [
    ("Virar Community Hall", "blanket", 35),
    ("Virar Community Hall", "jacket", 12),
    ("Vasai Public Library", "blanket", 30),
    ("Vasai Public Library", "jacket", 8),
    ("Nalasopara Temple Hall", "blanket", 20),
    ("Nalasopara Temple Hall", "jacket", 6),
]:
    post("/api/stock", {"place": place, "kind": kind, "qty": qty})

for shelter, area, kind, qty, priority in [
    ("Asha Night Shelter", "Virar West", "blanket", 45, "urgent"),
    ("Seva Old Age Home", "Vasai East", "blanket", 20, "normal"),
    ("Snehalaya Children Home", "Nalasopara", "jacket", 10, "urgent"),
]:
    post("/api/requests", {"shelter": shelter, "area": area, "kind": kind, "qty": qty, "priority": priority})

print("Demo data added. Refresh the page.")
