import importlib
import json
import tempfile
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

from vinyl_config import Config

monitor = importlib.import_module("vinyl-monitor")
helper = importlib.import_module("select-homepods")

CONFIG = Config("listener", "audio", "plughw:CARD=example,DEV=0", "/srv/music/Test Vinyl",
                "http://127.0.0.1:8765/api", ("101", "102"))


class OwnTone:
    """Model OwnTone 29.4's selected and idle master-volume behavior."""

    def __init__(self, volumes=(42, 0), selected=()):
        self.volumes = dict(zip(CONFIG.output_ids, volumes))
        self.selected = set(selected)
        self.master_override = None
        self.requests = []
        self.now = 0
        self.selection_cap = None
        self.fail_restore_once = False

    def sleep(self, seconds):
        self.now += seconds

    def api(self, base, path, body=None, *, deadline):
        if base != CONFIG.owntone_api:
            raise AssertionError(f"Unexpected API base: {base}")
        if self.now >= deadline:
            raise TimeoutError
        self.requests.append((self.now, path, body))
        if path == "/outputs":
            return {"outputs": [
                {"id": pod, "selected": pod in self.selected, "volume": volume}
                for pod, volume in self.volumes.items()
            ]}
        if path == "/player":
            master = self.master_override
            if master is None:
                master = max(self.volumes.values())
            return {"volume": master}
        if path == "/outputs/set":
            self.selected = set(body["outputs"])
            self.master_override = None
            if self.selected and self.selection_cap is not None:
                for pod in self.selected:
                    self.volumes[pod] = min(self.volumes[pod], self.selection_cap)
            return
        if self.fail_restore_once:
            self.fail_restore_once = False
            raise OSError("volume PUT timed out")
        self.volumes[path.rsplit("/", 1)[-1]] = body["volume"]


class HomePodTests(unittest.TestCase):
    def exercise(self, server, operation):
        with patch.object(helper, "api", side_effect=server.api), \
             patch.object(helper.time, "monotonic", side_effect=lambda: server.now), \
             patch.object(helper.time, "sleep", side_effect=server.sleep):
            return operation(helper.HomePods(CONFIG))

    def test_fresh_selection_and_restore_absolute_volume_and_mute(self):
        server = OwnTone(selected=CONFIG.output_ids)
        server.selection_cap = 10
        self.assertTrue(self.exercise(server, lambda pods: pods.connect(lambda: True)))
        changes = [(at, body["outputs"]) for at, path, body in server.requests
                   if path == "/outputs/set"]
        self.assertEqual(changes, [(0, []), (3, CONFIG.output_ids)])
        self.assertEqual(tuple(server.volumes.values()), (42, 0))

    def test_idle_master_change_scales_balance_including_mute(self):
        for master, expected in [(20, (20, 10)), (0, (0, 0))]:
            with self.subTest(master=master):
                server = OwnTone((40, 20), selected=CONFIG.output_ids)

                def restart(pods):
                    pods.disconnect()
                    server.master_override = master
                    return pods.connect(lambda: True)

                self.assertTrue(self.exercise(server, restart))
                self.assertEqual(tuple(server.volumes.values()), expected)

    def test_idle_individual_change_takes_effect(self):
        server = OwnTone(selected=CONFIG.output_ids)

        def restart(pods):
            pods.disconnect()
            server.volumes[CONFIG.output_ids[1]] = 18
            return pods.connect(lambda: True)

        self.assertTrue(self.exercise(server, restart))
        self.assertEqual(tuple(server.volumes.values()), (42, 18))

    def test_restore_retries_keep_original_target(self):
        server = OwnTone((42, 21))
        server.selection_cap = 5
        server.fail_restore_once = True
        self.assertTrue(self.exercise(server, lambda pods: pods.connect(lambda: True)))
        self.assertEqual(tuple(server.volumes.values()), (42, 21))

    def test_connect_is_bounded_during_api_outage(self):
        server = OwnTone()
        server.api = Mock(side_effect=OSError("unavailable"))
        with self.assertRaisesRegex(TimeoutError, "unavailable"):
            self.exercise(server, lambda pods: pods.connect(lambda: True))
        self.assertEqual(server.now, helper.CONNECT_TIMEOUT)


class AudioSessionTests(unittest.TestCase):
    def test_overflow_drops_oldest_and_clears_between_sessions(self):
        sessions = monitor.AudioSessions()
        sessions.start([(b"preroll", -80)])
        capacity = sessions.blocks.maxlen
        for number in range(capacity + 3):
            sessions.append(number, -40)
        self.assertEqual(len(sessions.blocks), capacity)
        self.assertEqual(sessions.dropped, 4)
        with patch.object(monitor, "log"):
            self.assertEqual(sessions.next_block(sessions.generation), (3, -40))
        old = sessions.generation
        sessions.stop()
        sessions.start([(b"new", -50)])
        self.assertIsNone(sessions.next_block(old))
        self.assertEqual(sessions.next_block(sessions.generation), (b"new", -50))

    def test_quick_record_change_waits_for_disconnect_even_on_failure(self):
        for fail in (False, True):
            with self.subTest(disconnect_fails=fail):
                self.check_quick_change(fail)

    def check_quick_change(self, fail):
        sessions = monitor.AudioSessions()
        homepods = Mock()
        first_write = threading.Event()
        disconnect_entered = threading.Event()
        release_disconnect = threading.Event()
        second_write = threading.Event()
        written = []
        errors = Future()

        def write(output, data):
            written.append(data)
            (first_write if data == b"first" else second_write).set()

        def disconnect():
            if not disconnect_entered.is_set():
                disconnect_entered.set()
                if not release_disconnect.wait(2):
                    raise AssertionError("test did not release disconnect")
                if fail:
                    raise OSError("disconnect timed out")

        homepods.disconnect.side_effect = disconnect
        homepods.connect.return_value = True

        with patch.object(monitor, "HomePods", return_value=homepods), \
             patch.object(monitor, "open_audio_fifo"), \
             patch.object(monitor, "write_audio_block", side_effect=write), \
             patch.object(monitor, "log"):
            worker = threading.Thread(target=monitor.output_worker, args=(sessions, errors, CONFIG))
            worker.start()
            try:
                sessions.start([(b"first", -40)])
                self.assertTrue(first_write.wait(2))
                sessions.stop()
                self.assertTrue(disconnect_entered.wait(2))
                sessions.start([(b"second", -40)])
                self.assertEqual(homepods.connect.call_count, 1)
                release_disconnect.set()
                self.assertTrue(second_write.wait(2))
            finally:
                release_disconnect.set()
                sessions.close()
                worker.join(2)
            errors.result(timeout=2)
        self.assertEqual(written, [b"first", b"second"])

    def test_fifo_recovery_exit_reaches_main_thread(self):
        sessions = monitor.AudioSessions()
        sessions.start([])
        result = Future()
        with patch.object(monitor, "HomePods"), \
             patch.object(monitor, "open_audio_fifo", side_effect=SystemExit(42)):
            monitor.output_worker(sessions, result, CONFIG)
        with self.assertRaises(SystemExit) as raised:
            result.result()
        self.assertEqual(raised.exception.code, 42)

    def test_capture_keeps_reading_through_detection_and_sixty_seconds_of_silence(self):
        levels = [-50] * 5 + [-90] * 599 + [-70] + [-90] * 600 + [-50] * 5
        sessions = Mock()
        capture_timeout = TimeoutError("Audio capture timeout")
        samples = [bytes(monitor.BLOCK_SIZE)] * len(levels)
        samples.append(capture_timeout)
        capture = Mock()

        with patch.object(monitor, "AudioSessions", return_value=sessions), \
             patch.object(monitor.threading, "Thread"), \
             patch.object(monitor.subprocess, "Popen", return_value=capture) as popen, \
             patch.object(monitor, "stop_process") as cleanup, \
             patch.object(monitor, "read_audio_block", side_effect=samples), \
             patch.object(monitor, "rms_db", side_effect=levels), \
             patch.object(monitor, "log"):
            with self.assertRaisesRegex(TimeoutError, "Audio capture timeout"):
                monitor.monitor(CONFIG)
        transitions = [call[0] for call in sessions.method_calls if call[0] != "append"]
        self.assertEqual(transitions, ["start", "stop", "start", "close"])
        self.assertEqual(sessions.append.call_count, 1199)
        self.assertEqual(cleanup.call_count, 2)
        capture_args = popen.call_args_list[0].args[0]
        self.assertEqual(capture_args[capture_args.index("-D") + 1], CONFIG.capture_device)

    def test_open_rejects_non_fifo_without_changing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ordinary-file"
            path.write_bytes(b"existing contents")
            with self.assertRaisesRegex(RuntimeError, "Not a named pipe"):
                monitor.open_audio_fifo(path)
            self.assertEqual(path.read_bytes(), b"existing contents")


class ConfigTests(unittest.TestCase):
    def test_config_validates_and_normalizes_all_installation_settings(self):
        for changes in (
            {},
            {"output_ids": []},
            {"output_ids": ["101", "101"]},
            {"output_ids": [101]},
            {"service_user": "root"},
            {"fifo_group": "audio\nUser=root"},
            {"fifo_path": "relative"},
            {"owntone_api": "http://example.com:3689/api"},
            {"start_db": -80},
        ):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                path.write_text(json.dumps({**vars(CONFIG), **changes}))
                if changes:
                    with self.assertRaises(ValueError):
                        Config.load(path)
                else:
                    self.assertEqual(Config.load(path), CONFIG)


if __name__ == "__main__":
    unittest.main()
