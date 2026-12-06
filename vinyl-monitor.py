
#!/usr/bin/env python3

import os
import math
import time
import struct
import select
import errno
import json
import urllib.request
import subprocess
from collections import deque

# Audio configuration
RATE = 44100
CHANNELS = 2
BLOCK_SECONDS = 0.1
BLOCK_SIZE = int(RATE * BLOCK_SECONDS) * CHANNELS * 2

# Detection thresholds
START_DB = -65
STOP_DB = -75
START_SECONDS = 0.5
STOP_SECONDS = 60
PREBUFFER_SECONDS = 2
CAPTURE_TIMEOUT = 5
HEALTH_INTERVAL = 300
PLAYBACK_GRACE = 15
PLAYBACK_CHECK_INTERVAL = 5
PLAYBACK_FAILURE_LIMIT = 3
RECOVERY_COOLDOWN = 120
RECOVERY_MARKER = "/tmp/vinyl-last-recovery"


FIFO = "/srv/music/Vinyl"

def log(message):
    print(message, flush=True)

def rms_db(data):
    samples = struct.unpack(
        f"<{len(data) // 2}h", data
    )
    rms = math.sqrt(
        sum(s * s for s in samples) / len(samples)
    )
    return 20 * math.log10(max(rms, 0.000001) / 32768)


def read_audio_block(stream):
    data = bytearray()
    deadline = time.monotonic() + CAPTURE_TIMEOUT

    while len(data) < BLOCK_SIZE:
        remaining = deadline - time.monotonic()

        if remaining <= 0:
            raise TimeoutError("Audio capture timeout")

        ready, _, _ = select.select(
            [stream], [], [], remaining
        )

        if not ready:
            raise TimeoutError("Audio capture timeout")

        chunk = os.read(
            stream.fileno(), BLOCK_SIZE - len(data)
        )

        if not chunk:
            raise RuntimeError("Audio capture interrupted")

        data.extend(chunk)

    return bytes(data)


def stop_process(process):
    if process.poll() is None:
        process.terminate()

        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)



def playback_healthy():
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:3689/api/player",
            timeout=1
        ) as response:
            player = json.load(response)

        state = player.get("state")
        return state == "play", state

    except Exception as exc:
        return False, str(exc)


def request_recovery():
    now = time.monotonic()

    try:
        with open(RECOVERY_MARKER) as f:
            previous = float(f.read())

        if 0 <= now - previous < RECOVERY_COOLDOWN:
            log("Playback recovery cooldown active")
            return False

    except (OSError, ValueError):
        pass

    with open(RECOVERY_MARKER, "w") as f:
        f.write(str(now))

    log("Persistent playback failure - requesting OwnTone recovery")
    raise SystemExit(42)



FIFO_TIMEOUT = 5

def fifo_failure(message):
    log(message)
    request_recovery()
    raise RuntimeError(message)


def open_audio_fifo():
    deadline = time.monotonic() + FIFO_TIMEOUT

    while time.monotonic() < deadline:
        try:
            fd = os.open(
                FIFO, os.O_WRONLY | os.O_NONBLOCK
            )
            return os.fdopen(fd, "wb", buffering=0)

        except OSError as exc:
            if exc.errno != errno.ENXIO:
                raise

            time.sleep(0.1)

    fifo_failure("FIFO open timeout")


def write_audio_block(output, data):
    fd = output.fileno()
    remaining_data = memoryview(data)
    deadline = time.monotonic() + FIFO_TIMEOUT

    while remaining_data:
        remaining_time = deadline - time.monotonic()

        if remaining_time <= 0:
            fifo_failure("FIFO write timeout")

        _, ready, _ = select.select(
            [], [fd], [], remaining_time
        )

        if not ready:
            fifo_failure("FIFO write timeout")

        try:
            written = os.write(fd, remaining_data)

            if written > 0:
                remaining_data = remaining_data[written:]

        except BlockingIOError:
            continue

        except BrokenPipeError:
            fifo_failure("FIFO reader disconnected")


def monitor():
    capture = subprocess.Popen([
        "/usr/bin/arecord",
        "-D", "plughw:0,0",
        "-f", "S24_3LE",
        "-r", "48000",
        "-c", "2",
        "-t", "raw"
    ], stdout=subprocess.PIPE)

    converter = subprocess.Popen([
        "/usr/bin/sox",
        "-t", "raw", "-r", "48000",
        "-e", "signed", "-b", "24", "-c", "2", "-",
        "-t", "raw", "-r", "44100",
        "-e", "signed", "-b", "16", "-c", "2", "-",
        "rate", "-v", "44100",
        "dither"
    ], stdin=capture.stdout, stdout=subprocess.PIPE)



    capture.stdout.close()

    prebuffer = deque(
        maxlen=int(PREBUFFER_SECONDS / BLOCK_SECONDS)
    )

    started_at = time.monotonic()
    next_health = started_at + HEALTH_INTERVAL
    processed_blocks = 0
    playback_state = "idle"
    interval_peak = -200.0
    output = None
    loud_blocks = 0
    silent_blocks = 0

    log("Monitoring turntable audio")

    try:
        while True:
            data = read_audio_block(converter.stdout)

            if len(data) != BLOCK_SIZE:
                raise RuntimeError("Audio capture interrupted")

            level = rms_db(data)
            processed_blocks += 1
            interval_peak = max(interval_peak, level)

            now = time.monotonic()

            if now >= next_health:
                mode = "streaming" if output is not None else "monitoring"
                uptime = (now - started_at) / 3600
                state = playback_state if output is not None else "idle"

                log(
                    f"Health: mode={mode}, "
                    f"level={level:.1f} dBFS, "
                    f"max_rms={interval_peak:.1f} dBFS, "
                    f"playback={state}, "
                    f"blocks={processed_blocks}, "
                    f"uptime={uptime:.2f}h"
                )

                interval_peak = -200.0
                next_health = now + HEALTH_INTERVAL

            if output is None:
                prebuffer.append(data)

                if level >= START_DB:
                    loud_blocks += 1
                else:
                    loud_blocks = 0

                if loud_blocks >= START_SECONDS / BLOCK_SECONDS:
                    log(f"Record detected: {level:.1f} dBFS")

                    subprocess.run([
                        "/usr/bin/python3",
                        "/usr/local/bin/select-homepods.py"
                    ], check=True, timeout=30)

                    output = open_audio_fifo()

                    for block in prebuffer:
                        write_audio_block(output, block)

                    prebuffer.clear()
                    silent_blocks = 0
                    playback_state = "starting"
                    next_check = time.monotonic() + PLAYBACK_GRACE
                    playback_failures = 0
                    log("Streaming to HomePods")

            else:
                write_audio_block(output, data)

                now = time.monotonic()

                if now >= next_check:
                    next_check = now + PLAYBACK_CHECK_INTERVAL
                    healthy, state = playback_healthy()
                    playback_state = state

                    if healthy:
                        playback_failures = 0
                    elif level >= STOP_DB:
                        playback_failures += 1
                        log(f"Playback health failure {playback_failures}: {state}")

                        if playback_failures >= PLAYBACK_FAILURE_LIMIT:
                            request_recovery()
                    else:
                        playback_failures = 0

                if level < STOP_DB:
                    silent_blocks += 1
                else:
                    silent_blocks = 0

                if silent_blocks >= STOP_SECONDS / BLOCK_SECONDS:
                    output.close()
                    output = None
                    loud_blocks = 0
                    silent_blocks = 0
                    log("Silence detected - streaming stopped")
                    log("Monitoring turntable audio")

    finally:
        if output is not None:
            output.close()

        stop_process(converter)
        stop_process(capture)

if __name__ == "__main__":
    monitor()
