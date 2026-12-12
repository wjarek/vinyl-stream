#!/usr/bin/env python3

import json
import time
import urllib.request

BASE = "http://localhost:3689/api"
HOMEPODS = ("258099971807693", "165209775532052")
API_TIMEOUT = 5
CONNECT_TIMEOUT = 30
DISCONNECT_SETTLE = 3


def api(path, body=None, *, deadline):
    timeout = min(API_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("OwnTone request deadline exceeded")

    request = BASE + path
    if body is not None:
        request = urllib.request.Request(
            request, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="PUT",
        )

    with urllib.request.urlopen(request, timeout=timeout) as response:
        if body is None:
            return json.load(response)
        if response.status != 204:
            raise RuntimeError(f"OwnTone {path}: expected HTTP 204, got {response.status}")


class HomePods:
    def __init__(self):
        self.ready_at = 0

    def outputs(self, deadline):
        return {
            str(output["id"]): output
            for output in api("/outputs", deadline=deadline)["outputs"]
        }

    def disconnect(self, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + API_TIMEOUT
        try:
            api("/outputs/set", {"outputs": []}, deadline=deadline)
        finally:
            # A request can time out after OwnTone received it.
            self.ready_at = time.monotonic() + DISCONNECT_SETTLE

    def select(self, deadline):
        api("/outputs/set", {"outputs": HOMEPODS}, deadline=deadline)

    def connect(self, active):
        deadline = time.monotonic() + CONNECT_TIMEOUT
        volumes = None
        last_error = None

        while active() and time.monotonic() < deadline:
            try:
                delay = self.ready_at - time.monotonic()
                if delay > 0:
                    time.sleep(min(delay, max(0, deadline - time.monotonic())))
                    if not active():
                        break

                outputs = self.outputs(deadline)
                if not all(pod in outputs for pod in HOMEPODS):
                    raise RuntimeError("Waiting for both HomePods")

                if any(output["selected"] for output in outputs.values()):
                    self.disconnect(deadline)
                    continue

                # Keep the original target across a partial selection or
                # restoration failure. Selecting can change output volumes.
                if volumes is None:
                    volumes = self.target_volumes(outputs, deadline)
                if not active():
                    break
                self.select(deadline)
                selected = self.outputs(deadline)
                for pod, volume in volumes.items():
                    if not selected[pod]["selected"]:
                        raise RuntimeError(f"HomePod {pod} failed to select")
                    if selected[pod]["volume"] != volume:
                        api(f"/outputs/{pod}", {"volume": volume}, deadline=deadline)
                return active()
            except Exception as exc:
                last_error = exc
                if active():
                    time.sleep(min(1, max(0, deadline - time.monotonic())))

        if active():
            raise TimeoutError(f"HomePod connection timed out: {last_error}")
        return False

    def target_volumes(self, outputs, deadline):
        volumes = {pod: outputs[pod]["volume"] for pod in HOMEPODS}
        if not any(output["selected"] for output in outputs.values()):
            # OwnTone keeps each disconnected device's absolute volume. A
            # master PUT with no outputs selected changes only the master.
            master = api("/player", deadline=deadline)["volume"]
            idle_default = max(output["volume"] for output in outputs.values())
            if master != idle_default:
                peak = max(volumes.values())
                return {
                    pod: round(volume * master / peak) if peak else master
                    for pod, volume in volumes.items()
                }
        return volumes


def main():
    homepods = HomePods()
    while True:
        try:
            outputs = homepods.outputs(time.monotonic() + API_TIMEOUT)
            if all(pod in outputs for pod in HOMEPODS):
                homepods.select(time.monotonic() + API_TIMEOUT)
                print("Both HomePods selected successfully")
                return
        except Exception as error:
            print(error, flush=True)
        print("Waiting for HomePods...", flush=True)
        time.sleep(5)


if __name__ == "__main__":
    main()
