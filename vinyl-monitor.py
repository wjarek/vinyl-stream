
#!/usr/bin/env python3

import argparse
import os
import math
import time
import struct
import select
import errno
import stat
import importlib
import threading
import subprocess
from collections import deque
from concurrent.futures import Future

from vinyl_config import DEFAULT_CONFIG, load_config

# Keep the existing installed helper filename and standalone entry point.
own_tone = importlib.import_module("select-homepods")
HomePods = own_tone.HomePods

# Audio configuration
RATE = 44100
CHANNELS = 2
BLOCK_SECONDS = 0.1
BLOCK_SIZE = int(RATE * BLOCK_SECONDS) * CHANNELS * 2

# Detection thresholds
START_SECONDS = 0.5
STOP_SECONDS = 60
PREBUFFER_SECONDS = 2
MAX_BUFFER_SECONDS = 10
CAPTURE_TIMEOUT = 5
HEALTH_INTERVAL = 300
PLAYBACK_GRACE = 15
PLAYBACK_CHECK_INTERVAL = 5
PLAYBACK_FAILURE_LIMIT = 3
RECOVERY_COOLDOWN = 120
RECOVERY_MARKER = "/run/vinyl-stream/last-recovery"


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



def playback_healthy(homepods):
    try:
        player = homepods.request("/player", deadline=time.monotonic() + 1)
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


def open_audio_fifo(path):
    deadline = time.monotonic() + FIFO_TIMEOUT

    while time.monotonic() < deadline:
        try:
            fd = os.open(
                path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW
            )
            if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                os.close(fd)
                raise RuntimeError(f"Not a named pipe: {path}")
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


class AudioSessions:
    """Pass PCM to a single output worker without waiting for I/O."""

    def __init__(self):
        self.condition = threading.Condition()
        self.blocks = deque(maxlen=int(MAX_BUFFER_SECONDS / BLOCK_SECONDS))
        self.generation = 0
        self.recording = False
        self.closed = False
        self.dropped = 0
        self.mode = "monitoring"
        self.playback_state = "idle"

    def start(self, prebuffer):
        with self.condition:
            self.generation += 1
            self.recording = True
            self.blocks.extend(prebuffer)
            self.condition.notify()

    def append(self, data, level):
        with self.condition:
            if len(self.blocks) == self.blocks.maxlen:
                self.dropped += 1
            self.blocks.append((data, level))
            self.condition.notify()

    def stop(self):
        with self.condition:
            self.recording = False
            self.blocks.clear()
            self.dropped = 0
            self.condition.notify()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()

    def active(self, generation):
        with self.condition:
            return self.recording and not self.closed and self.generation == generation

    def next_session(self):
        with self.condition:
            self.condition.wait_for(lambda: self.recording or self.closed)
            return None if self.closed else self.generation

    def next_block(self, generation):
        with self.condition:
            self.condition.wait_for(lambda: self.blocks or not self.active(generation))
            if not self.active(generation):
                return None
            block = self.blocks.popleft()
            dropped = self.dropped
            self.dropped = 0

        if dropped:
            log(f"Audio buffer overflow: dropped {dropped} oldest blocks")
        return block


def stream_session(sessions, generation, output, homepods, stop_db):
    sessions.mode = "streaming"
    sessions.playback_state = "starting"
    next_check = time.monotonic() + PLAYBACK_GRACE
    playback_failures = 0
    log("Streaming to AirPlay outputs")

    while (block := sessions.next_block(generation)) is not None:
        data, level = block
        write_audio_block(output, data)

        now = time.monotonic()
        if now >= next_check:
            next_check = now + PLAYBACK_CHECK_INTERVAL
            healthy, state = playback_healthy(homepods)
            sessions.playback_state = state

            if healthy or level < stop_db:
                playback_failures = 0
            else:
                playback_failures += 1
                log(f"Playback health failure {playback_failures}: {state}")
                if playback_failures >= PLAYBACK_FAILURE_LIMIT:
                    request_recovery()


def run_output(sessions, homepods, config):
    while (generation := sessions.next_session()) is not None:
        sessions.mode = "connecting"
        if homepods.connect(lambda: sessions.active(generation)):
            if sessions.active(generation):
                with open_audio_fifo(config.fifo_path) as output:
                    stream_session(sessions, generation, output, homepods, config.stop_db)

        # Only this worker touches output selection and the FIFO. Even if the
        # next record has started, finish this disconnect before its connect.
        sessions.mode = "disconnecting"
        sessions.playback_state = "idle"
        try:
            homepods.disconnect()
            log("AirPlay outputs disconnected")
        except Exception as exc:
            log(f"AirPlay output disconnect failed: {exc}")
        sessions.mode = "monitoring"


def output_worker(sessions, result, config):
    try:
        run_output(sessions, HomePods(config), config)
    except BaseException as exc:
        # Propagate SystemExit(42) on the main thread for systemd recovery.
        result.set_exception(exc)
    else:
        result.set_result(None)


def monitor(config):
    capture = subprocess.Popen([
        "/usr/bin/arecord",
        "-D", config.capture_device,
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

    sessions = AudioSessions()
    output_result = Future()
    threading.Thread(target=output_worker, args=(sessions, output_result, config), daemon=True).start()

    started_at = time.monotonic()
    next_health = started_at + HEALTH_INTERVAL
    processed_blocks = 0
    interval_peak = -200.0
    loud_blocks = 0
    silent_blocks = 0
    recording = False

    log("Monitoring turntable audio")

    try:
        while True:
            if output_result.done():
                output_result.result()

            data = read_audio_block(converter.stdout)
            if len(data) != BLOCK_SIZE:
                raise RuntimeError("Audio capture interrupted")

            level = rms_db(data)
            processed_blocks += 1
            interval_peak = max(interval_peak, level)
            now = time.monotonic()

            if now >= next_health:
                uptime = (now - started_at) / 3600
                log(
                    f"Health: mode={sessions.mode}, "
                    f"level={level:.1f} dBFS, "
                    f"max_rms={interval_peak:.1f} dBFS, "
                    f"playback={sessions.playback_state}, "
                    f"blocks={processed_blocks}, "
                    f"uptime={uptime:.2f}h"
                )
                interval_peak = -200.0
                next_health = now + HEALTH_INTERVAL

            if recording:
                silent_blocks = silent_blocks + 1 if level < config.stop_db else 0
                if silent_blocks >= STOP_SECONDS / BLOCK_SECONDS:
                    sessions.stop()
                    recording = False
                    loud_blocks = 0
                    log("Silence detected - stopping stream")
                else:
                    sessions.append(data, level)
            else:
                prebuffer.append((data, level))
                loud_blocks = loud_blocks + 1 if level >= config.start_db else 0
                if loud_blocks >= START_SECONDS / BLOCK_SECONDS:
                    log(f"Record detected: {level:.1f} dBFS")
                    sessions.start(prebuffer)
                    prebuffer.clear()
                    silent_blocks = 0
                    recording = True

    finally:
        sessions.close()
        stop_process(converter)
        stop_process(capture)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stream turntable audio through OwnTone")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    monitor(load_config(parser.parse_args().config))
