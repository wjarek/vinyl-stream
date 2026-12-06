#!/usr/bin/env python3

import json
import time
import urllib.request

BASE = "http://localhost:3689/api"

HOMEPODS = [
    "258099971807693",
    "165209775532052"
]

while True:
    try:
        with urllib.request.urlopen(
            BASE + "/outputs", timeout=5
        ) as response:
            outputs = json.load(response)["outputs"]

        available = {o["id"] for o in outputs}

        if all(h in available for h in HOMEPODS):
            request = urllib.request.Request(
                BASE + "/outputs/set",
                data=json.dumps({
                    "outputs": HOMEPODS
                }).encode(),
                headers={"Content-Type": "application/json"},
                method="PUT"
            )

            with urllib.request.urlopen(
                request, timeout=5
            ) as response:
                if response.status == 204:
                    print("Both HomePods selected successfully")
                    break

    except Exception as error:
        print(error, flush=True)

    print("Waiting for HomePods...", flush=True)
    time.sleep(5)
