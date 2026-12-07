"""Mixed authenticated buyer traffic against the synthetic benchmark database."""
from itertools import cycle
import json
import os
from pathlib import Path
from uuid import uuid4

from locust import HttpUser, between, task


_actors = cycle(json.loads(Path(os.environ["VENTUREOS_BENCH_ACTORS"]).read_text(encoding="utf-8")))


class Buyer(HttpUser):
    wait_time = between(0.5, 1.5)

    def on_start(self):
        actor = next(_actors)
        self.item = actor["item_id"]
        self.client.headers["Authorization"] = f"Bearer {actor['access_token']}"

    @task(4)
    def read(self):
        self.client.get(f"/items/{self.item}", name="inventory read")

    @task(2)
    def write(self):
        self.client.post(f"/items/{self.item}/movements", name="ledger write",
                         headers={"Idempotency-Key": str(uuid4())},
                         json={"kind": "consumption", "quantity": "-0.01", "unit": "kg"})

    @task(3)
    def search(self):
        with self.client.get("/suppliers/search", name="catalog search", catch_response=True, params={
            "q": "arabica", "category_code": "bench-coffee", "base_unit": "kg", "quantity": 10,
        }) as response:
            if response.ok and not response.json().get("products"):
                response.failure("The expected fixture products were absent")
