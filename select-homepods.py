#!/usr/bin/env python3

import argparse
import json
import time
import urllib.request

from vinyl_config import DEFAULT_CONFIG, load_config

API_TIMEOUT = 5
CONNECT_TIMEOUT = 30
DISCONNECT_SETTLE = 3


def api(base, path, body=None, *, deadline):
    timeout = min(API_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("OwnTone request deadline exceeded")

    request = base + path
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
    def __init__(self, config):
        self.base = config.owntone_api
        self.output_ids = config.output_ids
        self.ready_at = 0

    def request(self, path, body=None, *, deadline):
        return api(self.base, path, body, deadline=deadline)

    def outputs(self, deadline):
        return {
            str(output["id"]): output
            for output in self.request("/outputs", deadline=deadline)["outputs"]
        }

    def disconnect(self, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + API_TIMEOUT
        try:
            self.request("/outputs/set", {"outputs": []}, deadline=deadline)
        finally:
            # A request can time out after OwnTone received it.
            self.ready_at = time.monotonic() + DISCONNECT_SETTLE

    def select(self, deadline):
        self.request("/outputs/set", {"outputs": self.output_ids}, deadline=deadline)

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
                if not all(pod in outputs for pod in self.output_ids):
                    raise RuntimeError("Waiting for configured outputs")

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
                        raise RuntimeError(f"Output {pod} failed to select")
                    if selected[pod]["volume"] != volume:
                        self.request(f"/outputs/{pod}", {"volume": volume}, deadline=deadline)
                return active()
            except Exception as exc:
                last_error = exc
                if active():
                    time.sleep(min(1, max(0, deadline - time.monotonic())))

        if active():
            raise TimeoutError(f"AirPlay output connection timed out: {last_error}")
        return False

    def target_volumes(self, outputs, deadline):
        volumes = {pod: outputs[pod]["volume"] for pod in self.output_ids}
        if not any(output["selected"] for output in outputs.values()):
            # OwnTone keeps each disconnected device's absolute volume. A
            # master PUT with no outputs selected changes only the master.
            master = self.request("/player", deadline=deadline)["volume"]
            idle_default = max(output["volume"] for output in outputs.values())
            if master != idle_default:
                peak = max(volumes.values())
                return {
                    pod: round(volume * master / peak) if peak else master
                    for pod, volume in volumes.items()
                }
        return volumes


def main():
    parser = argparse.ArgumentParser(description="Select the configured OwnTone outputs")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    config = load_config(parser.parse_args().config)
    homepods = HomePods(config)
    while True:
        try:
            outputs = homepods.outputs(time.monotonic() + API_TIMEOUT)
            if all(pod in outputs for pod in config.output_ids):
                homepods.select(time.monotonic() + API_TIMEOUT)
                print("Configured AirPlay outputs selected")
                return
        except Exception as error:
            print(error, flush=True)
        print("Waiting for configured AirPlay outputs...", flush=True)
        time.sleep(5)


if __name__ == "__main__":
    main()
