"""Unit tests for dbuild.test (CIT) functions."""

from __future__ import annotations

import http.server
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from dbuild import test as cit
from dbuild.config import AppTestConfig


class TestReadLabels(unittest.TestCase):
    """Tests for _read_labels()."""

    @patch("dbuild.test.podman.inspect_labels")
    def test_extracts_port_and_health(self, mock_labels):
        mock_labels.return_value = {
            "io.daemonless.port": "7878",
            "io.daemonless.healthcheck-url": "http://localhost:7878/ping",
        }
        result = cit._read_labels("myimage:latest")
        self.assertEqual(result["port"], 7878)
        self.assertEqual(result["health"], "/ping")
        self.assertEqual(result["jail_annotations"], {})

    @patch("dbuild.test.podman.inspect_labels")
    def test_health_url_path_only(self, mock_labels):
        mock_labels.return_value = {
            "io.daemonless.healthcheck-url": "/api/health",
        }
        result = cit._read_labels("myimage:latest")
        self.assertEqual(result["health"], "/api/health")

    @patch("dbuild.test.podman.inspect_labels")
    def test_health_url_root(self, mock_labels):
        mock_labels.return_value = {
            "io.daemonless.healthcheck-url": "http://localhost:8080",
        }
        result = cit._read_labels("myimage:latest")
        self.assertEqual(result["health"], "/")

    @patch("dbuild.test.podman.inspect_labels")
    def test_no_value_ignored(self, mock_labels):
        mock_labels.return_value = {
            "io.daemonless.port": "<no value>",
            "io.daemonless.healthcheck-url": "<no value>",
        }
        result = cit._read_labels("myimage:latest")
        self.assertIsNone(result["port"])
        self.assertIsNone(result["health"])

    @patch("dbuild.test.podman.inspect_labels")
    def test_invalid_port_ignored(self, mock_labels):
        mock_labels.return_value = {"io.daemonless.port": "notanumber"}
        result = cit._read_labels("myimage:latest")
        self.assertIsNone(result["port"])

    @patch("dbuild.test.podman.inspect_labels")
    def test_jail_annotations_extracted(self, mock_labels):
        mock_labels.return_value = {
            "org.freebsd.jail.allow.mlock": "required",
            "org.freebsd.jail.allow.sysvipc": "true",
            "org.freebsd.jail.allow.raw_sockets": "false",
            "io.daemonless.port": "5432",
        }
        result = cit._read_labels("myimage:latest")
        self.assertEqual(result["jail_annotations"], {
            "org.freebsd.jail.allow.mlock": "true",
            "org.freebsd.jail.allow.sysvipc": "true",
        })
        # "false" value should NOT be included
        self.assertNotIn("org.freebsd.jail.allow.raw_sockets", result["jail_annotations"])

    @patch("dbuild.test.podman.inspect_labels")
    def test_empty_labels(self, mock_labels):
        mock_labels.return_value = {}
        result = cit._read_labels("myimage:latest")
        self.assertIsNone(result["port"])
        self.assertIsNone(result["health"])
        self.assertEqual(result["jail_annotations"], {})


class TestFindBaseline(unittest.TestCase):
    """Tests for _find_baseline()."""

    def test_no_baseline(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(cit._find_baseline(Path(d)))

    def test_default_baseline(self):
        with tempfile.TemporaryDirectory() as d:
            bl = Path(d) / ".daemonless" / "baseline.png"
            bl.parent.mkdir(parents=True)
            bl.touch()
            self.assertEqual(cit._find_baseline(Path(d)), bl)

    def test_baselines_dir(self):
        with tempfile.TemporaryDirectory() as d:
            bl = Path(d) / ".daemonless" / "baselines" / "baseline.png"
            bl.parent.mkdir(parents=True)
            bl.touch()
            self.assertEqual(cit._find_baseline(Path(d)), bl)

    def test_tag_specific_preferred(self):
        with tempfile.TemporaryDirectory() as d:
            default = Path(d) / ".daemonless" / "baseline.png"
            default.parent.mkdir(parents=True)
            default.touch()
            tagged = Path(d) / ".daemonless" / "baseline-pkg.png"
            tagged.touch()
            self.assertEqual(cit._find_baseline(Path(d), "pkg"), tagged)

    def test_tag_specific_in_baselines_dir(self):
        with tempfile.TemporaryDirectory() as d:
            bl = Path(d) / ".daemonless" / "baselines" / "baseline-latest.png"
            bl.parent.mkdir(parents=True)
            bl.touch()
            self.assertEqual(cit._find_baseline(Path(d), "latest"), bl)

    def test_falls_back_to_default_when_tag_missing(self):
        with tempfile.TemporaryDirectory() as d:
            default = Path(d) / ".daemonless" / "baseline.png"
            default.parent.mkdir(parents=True)
            default.touch()
            self.assertEqual(cit._find_baseline(Path(d), "nonexistent"), default)


class TestFindComposeFile(unittest.TestCase):
    """Tests for _find_compose_file()."""

    def test_no_compose(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(cit._find_compose_file(Path(d)))

    def test_compose_yaml(self):
        with tempfile.TemporaryDirectory() as d:
            cf = Path(d) / ".daemonless" / "compose.yaml"
            cf.parent.mkdir(parents=True)
            cf.touch()
            self.assertEqual(cit._find_compose_file(Path(d)), cf)

    def test_compose_yml(self):
        with tempfile.TemporaryDirectory() as d:
            cf = Path(d) / ".daemonless" / "compose.yml"
            cf.parent.mkdir(parents=True)
            cf.touch()
            self.assertEqual(cit._find_compose_file(Path(d)), cf)

    def test_yaml_preferred_over_yml(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".daemonless").mkdir(parents=True)
            (Path(d) / ".daemonless" / "compose.yaml").touch()
            (Path(d) / ".daemonless" / "compose.yml").touch()
            result = cit._find_compose_file(Path(d))
            self.assertTrue(result.name == "compose.yaml")


class TestDowngradeMode(unittest.TestCase):
    """Tests for _downgrade_mode()."""

    def test_screenshot_to_health_with_health(self):
        result = cit._downgrade_mode("screenshot", port=8080, health="/api")
        self.assertEqual(result, "health")

    def test_screenshot_to_port_with_port_only(self):
        result = cit._downgrade_mode("screenshot", port=8080, health=None)
        self.assertEqual(result, "port")

    def test_screenshot_to_shell_with_nothing(self):
        result = cit._downgrade_mode("screenshot", port=None, health=None)
        self.assertEqual(result, "shell")

    def test_health_unchanged(self):
        result = cit._downgrade_mode("health", port=8080, health="/")
        self.assertEqual(result, "health")

    def test_port_unchanged(self):
        result = cit._downgrade_mode("port", port=8080, health=None)
        self.assertEqual(result, "port")

    def test_shell_unchanged(self):
        result = cit._downgrade_mode("shell", port=None, health=None)
        self.assertEqual(result, "shell")


class TestResolveMode(unittest.TestCase):
    """Tests for _resolve_mode()."""

    def test_explicit_port(self):
        result = cit._resolve_mode("port", port=8080, health="/", baseline=None)
        self.assertEqual(result, "port")

    def test_explicit_shell(self):
        result = cit._resolve_mode("shell", port=None, health=None, baseline=None)
        self.assertEqual(result, "shell")

    def test_auto_detect_port(self):
        result = cit._resolve_mode("", port=8080, health=None, baseline=None)
        self.assertEqual(result, "port")

    def test_auto_detect_health(self):
        result = cit._resolve_mode("", port=8080, health="/api", baseline=None)
        self.assertEqual(result, "health")

    def test_auto_detect_shell(self):
        result = cit._resolve_mode("", port=None, health=None, baseline=None)
        self.assertEqual(result, "shell")

    @patch("dbuild.test._check_screenshot_deps", return_value=[])
    def test_auto_detect_screenshot_with_deps(self, _mock):
        with tempfile.NamedTemporaryFile(suffix=".png") as f:
            baseline = Path(f.name)
            result = cit._resolve_mode("", port=8080, health="/", baseline=baseline)
            self.assertEqual(result, "screenshot")

    @patch("dbuild.test._check_screenshot_deps", return_value=["www/py-selenium (python package)"])
    def test_auto_detect_screenshot_downgrades_without_deps(self, _mock):
        with tempfile.NamedTemporaryFile(suffix=".png") as f:
            baseline = Path(f.name)
            result = cit._resolve_mode("", port=8080, health="/", baseline=baseline)
            self.assertEqual(result, "health")

    @patch("dbuild.test._check_screenshot_deps", return_value=["chromium (/usr/local/bin/chrome)"])
    def test_explicit_screenshot_downgrades_without_deps(self, _mock):
        result = cit._resolve_mode("screenshot", port=8080, health="/", baseline=None)
        self.assertEqual(result, "health")

    @patch("dbuild.test._check_screenshot_deps", return_value=["everything missing"])
    def test_screenshot_downgrades_to_shell_without_port(self, _mock):
        result = cit._resolve_mode("screenshot", port=None, health=None, baseline=None)
        self.assertEqual(result, "shell")


class TestCheckScreenshotDeps(unittest.TestCase):
    """Tests for _check_screenshot_deps()."""

    def test_returns_list(self):
        result = cit._check_screenshot_deps()
        self.assertIsInstance(result, list)
        # On this host, at least skimage is missing
        # Just verify it returns strings
        for item in result:
            self.assertIsInstance(item, str)


class TestTestPort(unittest.TestCase):
    """Tests for _test_port() with a real socket."""

    def test_port_listening(self):
        # Start a listener on a random port
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            result = cit._test_port("127.0.0.1", port, timeout=5)
            self.assertTrue(result)
        finally:
            srv.close()

    def test_port_not_listening(self):
        # Use a port that's almost certainly not listening
        result = cit._test_port("127.0.0.1", 19, timeout=0.05, poll_interval=0.01)
        self.assertFalse(result)


class TestTestCommand(unittest.TestCase):
    """Tests for _test_command() (one-shot 'command' mode)."""

    def test_pass_exit_and_output(self):
        test = AppTestConfig(mode="command", expect_output=r"2\.7\.5")
        with patch("dbuild.test.podman.run_oneshot", return_value=(0, "immich 2.7.5\n")):
            self.assertTrue(cit._test_command("img", test, annotations={}))

    def test_fail_on_exit_code(self):
        test = AppTestConfig(mode="command", expect_exit=0)
        with patch("dbuild.test.podman.run_oneshot", return_value=(1, "boom")):
            self.assertFalse(cit._test_command("img", test, annotations={}))

    def test_fail_on_output_regex(self):
        test = AppTestConfig(mode="command", expect_output=r"2\.7\.5")
        with patch("dbuild.test.podman.run_oneshot", return_value=(0, "9.9.9")):
            self.assertFalse(cit._test_command("img", test, annotations={}))

    def test_exit_only_no_regex(self):
        test = AppTestConfig(mode="command", expect_exit=0)
        with patch("dbuild.test.podman.run_oneshot", return_value=(0, "anything")):
            self.assertTrue(cit._test_command("img", test, annotations={}))

    def test_custom_expect_exit(self):
        test = AppTestConfig(mode="command", expect_exit=2)
        with patch("dbuild.test.podman.run_oneshot", return_value=(2, "usage")):
            self.assertTrue(cit._test_command("img", test, annotations={}))


class TestTestHealth(unittest.TestCase):
    """Tests for _test_health() with a real HTTP server."""

    @classmethod
    def setUpClass(cls):
        """Start a simple HTTP server on a random port."""
        cls.handler = http.server.SimpleHTTPRequestHandler
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), cls.handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_health_ok(self):
        result = cit._test_health("127.0.0.1", self.port, "/", timeout=5)
        self.assertTrue(result)

    def test_health_404_still_ok(self):
        # 4xx counts as healthy (auth walls, setup wizards)
        result = cit._test_health("127.0.0.1", self.port, "/nonexistent", timeout=5)
        self.assertTrue(result)

    def test_health_connection_refused(self):
        result = cit._test_health("127.0.0.1", 19, "/", timeout=0.05, poll_interval=0.01)
        self.assertFalse(result)


class _Error500Handler(http.server.BaseHTTPRequestHandler):
    """Handler that returns HTTP 500 on every request."""

    def do_GET(self):
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class TestResolveImageRef(unittest.TestCase):
    """Tests for _resolve_image_ref() (build-{tag} -> {tag} fallback)."""

    def _cfg(self):
        from dbuild.config import Config
        return Config(image="myapp", registry="ghcr.io/daemonless")

    def test_prefers_build_tag(self):
        with patch("dbuild.test.podman.image_exists", return_value=True):
            ref = cit._resolve_image_ref(self._cfg(), "latest")
        self.assertEqual(ref, "ghcr.io/daemonless/myapp:build-latest")

    def test_falls_back_to_final_tag(self):
        # build-latest missing, latest present (dbuild build --promote-local)
        def exists(ref):
            return ref == "ghcr.io/daemonless/myapp:latest"
        with patch("dbuild.test.podman.image_exists", side_effect=exists):
            ref = cit._resolve_image_ref(self._cfg(), "latest")
        self.assertEqual(ref, "ghcr.io/daemonless/myapp:latest")

    def test_none_when_no_image(self):
        with patch("dbuild.test.podman.image_exists", return_value=False):
            ref = cit._resolve_image_ref(self._cfg(), "latest")
        self.assertIsNone(ref)


class _FakeClock:
    """time.monotonic/time.sleep stand-in: sleep advances the clock."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _fake_clock:
    """Patch dbuild.test's time.sleep and time.monotonic with one _FakeClock."""

    def __enter__(self):
        self.clock = _FakeClock()
        self._p1 = patch("dbuild.test.time.sleep", side_effect=self.clock.advance)
        self._p2 = patch("dbuild.test.time.monotonic", side_effect=self.clock.monotonic)
        self._p1.start()
        self._p2.start()
        return self.clock

    def __exit__(self, *exc):
        self._p2.stop()
        self._p1.stop()
        return False


class _FakeReadyBackend:
    """Minimal backend fake for _wait_for_ready()."""

    def __init__(self, running: bool = True, logs: str = ""):
        self._running = running
        self._logs = logs

    def running(self, cname, quiet=False):
        return self._running

    def logs(self, cname, quiet=False):
        return self._logs


class TestWaitForReady(unittest.TestCase):
    """Tests for _wait_for_ready() outcome states."""

    def test_ready_on_pattern_match(self):
        be = _FakeReadyBackend(logs="starting up\nServer started\n")
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "ready")

    def test_timeout_when_no_match(self):
        be = _FakeReadyBackend(logs="still warming up\n")
        with _fake_clock():
            state = cit._wait_for_ready("c", r"Server started", 3, backend=be)
        self.assertEqual(state, "timeout")

    def test_port_open_ends_the_wait(self):
        # No log line ever matches, but the app accepts on its port: that is
        # ready, and the wait must not run to its timeout.
        be = _FakeReadyBackend(logs="[init] Executing as bsd: /daemonless/libexec/app\n")
        with _fake_clock() as clock, patch("dbuild.test._port_open", return_value=True):
            state = cit._wait_for_ready(
                "c", r"Server started", 120, backend=be, ip="10.88.0.2", port=8080,
            )
        self.assertEqual(state, "port")
        self.assertLess(clock.now, 10)

    def test_pattern_wins_over_port(self):
        be = _FakeReadyBackend(logs="Server started\n")
        with _fake_clock(), patch("dbuild.test._port_open", return_value=True):
            state = cit._wait_for_ready(
                "c", r"Server started", 10, backend=be, ip="10.88.0.2", port=8080,
            )
        self.assertEqual(state, "ready")

    def test_without_port_the_wait_is_pattern_only(self):
        # The PUID phase waits for init to finish; an open port proves nothing there.
        be = _FakeReadyBackend(logs="still warming up\n")
        with _fake_clock(), patch("dbuild.test._port_open", return_value=True) as po:
            state = cit._wait_for_ready("c", r"Server started", 3, backend=be)
        self.assertEqual(state, "timeout")
        po.assert_not_called()

    def test_timeout_is_wall_clock_not_a_sum_of_sleeps(self):
        # Each log read costs 4 s of wall clock; with a 3 s poll interval the
        # old sum-of-sleeps loop would poll 10/3 -> 4 times (28 s real time).
        be = _FakeReadyBackend(logs="still warming up\n")
        with _fake_clock() as clock:
            orig = be.logs

            def slow_logs(cname, quiet=False):
                clock.advance(4)
                return orig(cname, quiet=quiet)

            be.logs = slow_logs
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "timeout")
        self.assertLess(clock.now, 10 + 7 + 1)  # one poll (4+3) may overrun the deadline

    def test_timeout_warning_names_the_port_and_s6_only_when_asked(self):
        be = _FakeReadyBackend(logs="still warming up\n")
        with _fake_clock(), patch("dbuild.test._port_open", return_value=False), \
                patch("dbuild.test.log.warn") as warn:
            cit._wait_for_ready("c", r"x", 3, backend=be, ip="10.88.0.2", port=8080)
        msg = warn.call_args[0][0]
        self.assertIn("port 8080 never opened", msg)
        self.assertNotIn("notification-fd", msg)
        with _fake_clock(), patch("dbuild.test.log.warn") as warn:
            cit._wait_for_ready("c", r"x", 3, backend=be, s6_hint=True)
        self.assertIn("notification-fd", warn.call_args[0][0])

    def test_exited_when_container_dies(self):
        be = _FakeReadyBackend(running=False)
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "exited")

    def test_crashed_on_panic_pattern(self):
        be = _FakeReadyBackend(logs="starting up\npanic: runtime error: invalid memory address\n")
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "crashed")

    def test_crashed_on_segfault(self):
        be = _FakeReadyBackend(logs="starting up\nSegmentation fault (core dumped)\n")
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "crashed")

    def test_crashed_on_service_crash_loop(self):
        be = _FakeReadyBackend(logs=(
            "[s6] Service 'radarr' crashed (Exit: 137, Signal: 0)\n"
            "[s6] Service 'radarr' crashed (Exit: 137, Signal: 0)\n"
            "[s6] Service 'radarr' crashed (Exit: 137, Signal: 0)\n"
        ))
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "crashed")

    def test_single_service_crash_recovers(self):
        # A single crash followed by recovery should NOT abort CIT
        be = _FakeReadyBackend(logs=(
            "[s6] Service 'radarr' crashed (Exit: 137, Signal: 0)\n"
            "Server started\n"
        ))
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "ready")

    def test_unhandled_exception_does_not_false_fail(self):
        # .NET non-fatal background task exception does not fail CIT
        be = _FakeReadyBackend(logs=(
            "Unhandled exception. System.InvalidOperationException\n"
            "Server started\n"
        ))
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "ready")

    def test_address_in_use_does_not_false_fail(self):
        # Dual-stack IPv6 bind failure does not fail CIT
        be = _FakeReadyBackend(logs=(
            "bind: Address already in use\n"
            "Server started\n"
        ))
        with patch("dbuild.test.time.sleep"):
            state = cit._wait_for_ready("c", r"Server started", 10, backend=be)
        self.assertEqual(state, "ready")


class TestTestHealth5xx(unittest.TestCase):
    """5xx responses must NOT count as healthy."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), _Error500Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_health_500_fails(self):
        result = cit._test_health("127.0.0.1", self.port, "/", timeout=0.05, poll_interval=0.01)
        self.assertFalse(result)


class TestWriteJsonResult(unittest.TestCase):
    """Tests for _write_json_result()."""

    def test_writes_valid_json(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            path = f.name
        try:
            results = {
                "shell": "pass",
                "port": "pass",
                "health": "skip",
                "screenshot": "skip",
                "verify": "skip",
            }
            cit._write_json_result(path, "myimage:latest", "port", results, True)

            with open(path) as f:
                data = json.load(f)
            self.assertEqual(data["image"], "myimage:latest")
            self.assertEqual(data["mode"], "port")
            self.assertEqual(data["result"], "pass")
            self.assertEqual(data["shell"], "pass")
            self.assertEqual(data["port"], "pass")
            self.assertEqual(data["health"], "skip")
            self.assertIn("timestamp", data)
        finally:
            os.unlink(path)

    def test_fail_result(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            path = f.name
        try:
            results = {"shell": "pass", "port": "fail", "health": "skip",
                        "screenshot": "skip", "verify": "skip"}
            cit._write_json_result(path, "myimage:latest", "port", results, False)
            with open(path) as f:
                data = json.load(f)
            self.assertEqual(data["result"], "fail")
        finally:
            os.unlink(path)


class TestEmergencyCleanup(unittest.TestCase):
    """Tests for the cleanup registry."""

    def test_cleanup_registry_starts_empty(self):
        # Save and restore
        saved = list(cit._cleanup_targets)
        cit._cleanup_targets.clear()
        self.assertEqual(len(cit._cleanup_targets), 0)
        cit._cleanup_targets.extend(saved)

    @patch("dbuild.test.podman.stop")
    @patch("dbuild.test.podman.rm")
    def test_emergency_cleanup_removes_containers(self, mock_rm, mock_stop):
        from dbuild.container_backend import PodmanBackend
        cit._cleanup_targets.clear()
        cit._cleanup_targets.append(
            cit._CleanupTarget(backend=PodmanBackend(), cname="test-container"))
        cit._emergency_cleanup()
        mock_stop.assert_called_once_with("test-container")
        mock_rm.assert_called_once_with("test-container")
        self.assertEqual(len(cit._cleanup_targets), 0)

    @patch("dbuild.test.podman.compose_down")
    def test_emergency_cleanup_removes_compose(self, mock_down):
        cit._cleanup_targets.clear()
        cit._cleanup_targets.append(
            cit._CleanupTarget(compose_file="/path/to/compose.yaml"))
        cit._emergency_cleanup()
        mock_down.assert_called_once_with("/path/to/compose.yaml")
        self.assertEqual(len(cit._cleanup_targets), 0)

    @patch("dbuild.test.podman.stop", side_effect=Exception("boom"))
    @patch("dbuild.test.podman.rm")
    def test_emergency_cleanup_swallows_errors(self, mock_rm, mock_stop):
        from dbuild.container_backend import PodmanBackend
        cit._cleanup_targets.clear()
        cit._cleanup_targets.append(
            cit._CleanupTarget(backend=PodmanBackend(), cname="test-container"))
        # Should not raise
        cit._emergency_cleanup()
        self.assertEqual(len(cit._cleanup_targets), 0)

    @patch("dbuild.test.podman.compose_down")
    @patch("dbuild.test.podman.stop")
    @patch("dbuild.test.podman.rm")
    def test_emergency_cleanup_handles_mixed_writers(self, mock_rm, mock_stop, mock_down):
        """Regression (#2): entries from _test_variant AND run_screenshot must
        both clean up; a malformed entry from one path must not abort the rest."""
        from dbuild.container_backend import PodmanBackend
        cit._cleanup_targets.clear()
        # run_screenshot-style entry first, CIT entry second
        cit._cleanup_targets.append(
            cit._CleanupTarget(backend=PodmanBackend(), cname="screenshot-1-100"))
        cit._cleanup_targets.append(
            cit._CleanupTarget(compose_file="/path/to/compose.yaml"))
        cit._emergency_cleanup()
        mock_stop.assert_called_once_with("screenshot-1-100")
        mock_down.assert_called_once_with("/path/to/compose.yaml")
        self.assertEqual(len(cit._cleanup_targets), 0)


class TestCopyFile(unittest.TestCase):
    """Tests for _copy_file()."""

    def test_copies_content(self):
        with tempfile.NamedTemporaryFile(delete=False) as src:
            src.write(b"hello world")
            src_path = src.name
        with tempfile.NamedTemporaryFile(delete=False) as dst:
            dst_path = dst.name
        try:
            cit._copy_file(src_path, dst_path)
            with open(dst_path, "rb") as f:
                self.assertEqual(f.read(), b"hello world")
        finally:
            os.unlink(src_path)
            os.unlink(dst_path)


class _FakePuidBackend:
    """Stub ContainerBackend that replays canned exec results for --puid."""

    def __init__(self, uid: str, gid: str, find_output: str = ""):
        self._uid = uid
        self._gid = gid
        self._find = find_output

    def exec_in(self, cname, cmd):
        import subprocess as _sp
        if cmd[:2] == ["id", "-u"]:
            out = self._uid + "\n"
        elif cmd[:2] == ["id", "-g"]:
            out = self._gid + "\n"
        elif cmd[0] == "find":
            out = self._find
        else:
            out = ""
        return _sp.CompletedProcess(args=cmd, returncode=0, stdout=out, stderr="")


class TestPuidAssert(unittest.TestCase):
    """Tests for _puid_assert()."""

    def test_pass_when_remapped_and_owned(self):
        be = _FakePuidBackend("1234", "5678", find_output="")
        ok, msg = cit._puid_assert(be, "c", 1234, 5678)
        self.assertTrue(ok, msg)

    def test_fail_on_wrong_uid(self):
        be = _FakePuidBackend("1000", "1000", find_output="")
        ok, msg = cit._puid_assert(be, "c", 1234, 5678)
        self.assertFalse(ok)
        self.assertIn("expected 1234:5678", msg)

    def test_fail_when_paths_not_rechowned(self):
        be = _FakePuidBackend("1234", "5678", find_output="/config/.cit-puid-marker\n")
        ok, msg = cit._puid_assert(be, "c", 1234, 5678)
        self.assertFalse(ok)
        self.assertIn("/config/.cit-puid-marker", msg)


class TestPuidPhase(unittest.TestCase):
    """Tests for _puid_phase() result tracking."""

    def test_ownership_fail_short_circuits(self):
        # Wrong uid on deploy 1 -> ownership fails, no redeploy attempted.
        be = _FakePuidBackend("9999", "9999")
        be.stop = lambda *a, **k: None
        results: dict[str, str] = {}
        with patch.object(cit, "_wait_for_ready", return_value="ready"):
            rc = cit._puid_phase(
                be, "c1", "c2", "img:build-latest",
                volume="vol", annotations={}, wait=5, results=results,
            )
        self.assertEqual(rc, 1)
        self.assertEqual(results["ownership"], "fail")
        self.assertNotIn("re-chown", results)


class TestDiagnosePortFailure(unittest.TestCase):
    """Tests for _diagnose_port_failure()."""

    def test_diagnose_port_listening_localhost(self):
        mock_backend = MagicMock()
        mock_backend.exec_in.return_value.returncode = 0
        mock_backend.exec_in.return_value.stdout = (
            "USER COMMAND PID FD PROTO LOCAL ADDRESS FOREIGN ADDRESS\n"
            "bsd app 1234 4 tcp4 127.0.0.1:8080 *:*\n"
        )
        with patch.object(cit.log, "error") as mock_err:
            cit._diagnose_port_failure(mock_backend, "c1", 8080)
        mock_err.assert_called()
        self.assertTrue(any("listening on localhost" in str(arg) for call in mock_err.call_args_list for arg in call[0]))

    def test_diagnose_port_not_listening(self):
        mock_backend = MagicMock()
        mock_backend.exec_in.return_value.returncode = 0
        mock_backend.exec_in.return_value.stdout = (
            "USER COMMAND PID FD PROTO LOCAL ADDRESS FOREIGN ADDRESS\n"
            "bsd app 1234 4 tcp4 *:9000 *:*\n"
        )
        with patch.object(cit.log, "warn") as mock_warn:
            cit._diagnose_port_failure(mock_backend, "c1", 8080)
        mock_warn.assert_called()
        self.assertTrue(any("No process is listening" in str(arg) for call in mock_warn.call_args_list for arg in call[0]))


if __name__ == "__main__":
    unittest.main()


class TestKubernetesBackendSelection(unittest.TestCase):
    """`--backend k8s` runs k8s alone, never as part of `all`, and refuses to
    run where kubectl has no cluster to talk to."""

    def _run(self, backend_arg, available):
        from dbuild.config import _parse_appjail
        cfg = MagicMock()
        cfg.metadata.appjail = _parse_appjail({})
        cfg.test.puid = False
        cfg.variants = [MagicMock(tag="latest", puid=None)]
        args = MagicMock(variant=None, json_output=None, backend=backend_arg, puid=None)
        seen = []

        def fake_test_variant(cfg, variant, test, **kw):
            seen.append(kw["force_backend"])
            return 0

        with patch("dbuild.ci.detect") as detect, \
                patch.object(cit.AppJailBackend, "available", return_value=True), \
                patch.object(cit.KubernetesBackend, "available", return_value=available), \
                patch.object(cit, "_test_variant", side_effect=fake_test_variant):
            detect.return_value.should_skip.return_value = False
            cit.run(cfg, args)
        return seen

    def test_all_leaves_k8s_out(self):
        self.assertEqual(self._run("all", True), ["podman", "appjail"])

    def test_k8s_alone_when_asked(self):
        self.assertEqual(self._run("k8s", True), ["k8s"])

    def test_variant_refuses_without_a_cluster(self):
        cfg = MagicMock()
        cfg.full_image = "ghcr.io/daemonless/redis"
        variant = MagicMock(tag="latest")
        test = MagicMock(compose=False)
        with patch.object(cit.KubernetesBackend, "available", return_value=False):
            self.assertEqual(cit._test_variant(cfg, variant, test, force_backend="k8s"), 1)

    def test_stack_only_repo_runs_as_one_pod_on_k8s(self):
        from dbuild.config import _parse_appjail
        cfg = MagicMock()
        cfg.metadata.appjail = _parse_appjail({})
        cfg.test.puid = False
        cfg.test.compose = True
        cfg.variants = []
        args = MagicMock(variant=None, json_output=None, backend="k8s", puid=None)
        seen = []

        def fake_test_variant(cfg, variant, test, **kw):
            seen.append((kw["force_backend"], variant.tag))
            return 0

        with patch("dbuild.ci.detect") as detect, \
                patch.object(cit.KubernetesBackend, "available", return_value=True), \
                patch.object(cit, "_test_variant", side_effect=fake_test_variant):
            detect.return_value.should_skip.return_value = False
            self.assertEqual(cit.run(cfg, args), 0)
        self.assertEqual(seen, [("k8s", "stack")])

    def test_stack_only_variant_reads_no_labels_and_maps_no_image(self):
        cfg = MagicMock()
        cfg.full_image = "ghcr.io/daemonless/immich"
        cfg.image = "immich"
        variant = MagicMock(tag="stack")
        test = MagicMock(compose=True, mode="health", port=2283, health="/api/server/ping", https=False,
                         annotations=[], ready=None, wait=10, puid_ignore=[], soak=0)
        with patch.object(cit.KubernetesBackend, "available", return_value=True), \
                patch.object(cit, "_read_labels") as labels, \
                patch.object(cit, "_find_baseline", return_value=None), \
                patch.object(cit, "_find_compose_file", return_value=Path("compose.yaml")), \
                patch.object(cit, "_resolve_mode", return_value="health"), \
                patch.object(cit.KubernetesBackend, "start_stack") as start_stack, \
                patch.object(cit.KubernetesBackend, "stop"), \
                patch.object(cit, "_functional_checks", return_value=0):
            self.assertEqual(cit._test_variant(cfg, variant, test, force_backend="k8s"), 0)
        labels.assert_not_called()
        self.assertEqual(start_stack.call_args.kwargs["image_map"], {})

    def test_k8s_tests_the_registry_image_and_starts_the_stack_as_a_pod(self):
        cfg = MagicMock()
        cfg.full_image = "ghcr.io/daemonless/paperless-ngx"
        cfg.image = "paperless-ngx"
        variant = MagicMock(tag="latest")
        test = MagicMock(compose=True, mode="shell", port=None, health=None, https=False,
                         annotations=[], ready=None, wait=10, puid_ignore=[], soak=0)
        with patch.object(cit.KubernetesBackend, "available", return_value=True), \
                patch.object(cit, "_read_labels") as labels, \
                patch.object(cit, "_find_baseline", return_value=None), \
                patch.object(cit, "_find_compose_file", return_value=Path("compose.yaml")), \
                patch.object(cit, "_resolve_mode", return_value="shell"), \
                patch.object(cit.KubernetesBackend, "start") as start, \
                patch.object(cit.KubernetesBackend, "start_stack") as start_stack, \
                patch.object(cit.KubernetesBackend, "stop"), \
                patch.object(cit, "_functional_checks", return_value=0):
            self.assertEqual(cit._test_variant(cfg, variant, test, force_backend="k8s"), 0)
        labels.assert_not_called()  # a stack's port and health come from its config
        start.assert_not_called()
        start_stack.assert_called_once()
        self.assertEqual(start_stack.call_args.args[2], "compose.yaml")
        self.assertEqual(
            start_stack.call_args.kwargs["image_map"],
            {"ghcr.io/daemonless/paperless-ngx:build": "ghcr.io/daemonless/paperless-ngx:latest"},
        )

    def test_k8s_single_image_reads_its_labels_from_the_registry_image(self):
        cfg = MagicMock()
        cfg.full_image = "ghcr.io/daemonless/redis"
        cfg.image = "redis"
        variant = MagicMock(tag="latest")
        test = MagicMock(compose=False, mode="port", port=6379, health=None, https=False,
                         annotations=[], ready=None, wait=10, puid_ignore=[], soak=0)
        seen = {}

        def fake_labels(ref, backend=None):
            seen["ref"], seen["backend"] = ref, backend
            return {"port": None, "health": None, "jail_annotations": {}}

        with patch.object(cit.KubernetesBackend, "available", return_value=True), \
                patch.object(cit, "_read_labels", side_effect=fake_labels), \
                patch.object(cit, "_find_baseline", return_value=None), \
                patch.object(cit, "_resolve_mode", return_value="port"), \
                patch.object(cit.KubernetesBackend, "start"), \
                patch.object(cit.KubernetesBackend, "stop"), \
                patch.object(cit, "_functional_checks", return_value=0):
            self.assertEqual(cit._test_variant(cfg, variant, test, force_backend="k8s"), 0)
        self.assertEqual(seen["ref"], "ghcr.io/daemonless/redis:latest")
        self.assertIsInstance(seen["backend"], cit.KubernetesBackend)


class TestAppJailBackendSelection(unittest.TestCase):
    """`dbuild test` runs the appjail backend for every image that has AppJail
    on, including the default (no appjail key) and `appjail: true`, which
    parse to {}."""

    def _backends(self, meta, mode="health"):
        from dbuild.config import _parse_appjail
        cfg = MagicMock()
        cfg.metadata.appjail = _parse_appjail(meta)
        cfg.test.puid = False
        cfg.test.mode = mode
        cfg.variants = [MagicMock(tag="latest", puid=None)]
        args = MagicMock(variant=None, json_output=None, backend="all", puid=None)
        seen = []

        def fake_test_variant(cfg, variant, test, **kw):
            seen.append(kw["force_backend"])
            return 0

        with patch("dbuild.ci.detect") as detect, \
                patch.object(cit.AppJailBackend, "available", return_value=True), \
                patch.object(cit, "_test_variant", side_effect=fake_test_variant):
            detect.return_value.should_skip.return_value = False
            self.assertEqual(cit.run(cfg, args), 0)
        return seen

    def test_no_key_is_on(self):
        self.assertEqual(self._backends({}), ["podman", "appjail"])

    def test_true_is_on(self):
        self.assertEqual(self._backends({"appjail": True}), ["podman", "appjail"])

    def test_bare_is_on(self):
        self.assertEqual(self._backends({"appjail": None}), ["podman", "appjail"])

    def test_false_is_off(self):
        self.assertEqual(self._backends({"appjail": False}), ["podman"])

    def test_custom_config_is_on(self):
        meta = {"appjail": {"director": {"options": []}}}
        self.assertEqual(self._backends(meta), ["podman", "appjail"])

    def test_sidecars_skip_appjail(self):
        meta = {"appjail": {"depends_on": ["postgres"]}}
        self.assertEqual(self._backends(meta), ["podman"])

    def test_command_mode_skips_appjail(self):
        self.assertEqual(self._backends({}, mode="command"), ["podman"])

    def test_applicable_for_default(self):
        from dbuild.config import _parse_appjail
        cfg = MagicMock()
        cfg.test.mode = "health"
        cfg.metadata.appjail = _parse_appjail({})
        self.assertTrue(cit._appjail_cit_applicable(cfg))
        cfg.test.mode = "command"
        self.assertFalse(cit._appjail_cit_applicable(cfg))
        cfg.test.mode = "health"
        cfg.metadata.appjail = _parse_appjail({"appjail": False})
        self.assertFalse(cit._appjail_cit_applicable(cfg))


class TestStabilitySoak(unittest.TestCase):
    SAMPLE_RCCTL = """\
SERVICE              STATE             PID  TYPE
-------              -----             ---  ----
nextcloud            running         58658  simple
php-fpm              running         58659  simple
nginx                running         58660  simple
resolv               nojail              -  oneshot
dhclient             nostart             -  legacy-forking
dbus                 disabled            -  legacy-forking
"""

    def test_parse_rcctl_status_filters_ignored_entries(self):
        parsed = cit._parse_rcctl_status(self.SAMPLE_RCCTL)
        self.assertEqual(parsed, {
            "nextcloud": ("running", "58658"),
            "php-fpm": ("running", "58659"),
            "nginx": ("running", "58660"),
        })

    def _make_backend(self, running_seq, logs_seq, rcctl_seq=None):
        backend = MagicMock()
        backend.running.side_effect = list(running_seq)
        backend.logs.side_effect = list(logs_seq)
        if rcctl_seq is None:
            backend.exec_in.return_value = MagicMock(returncode=1, stdout="")
        else:
            backend.exec_in.side_effect = [MagicMock(returncode=0, stdout=s) for s in rcctl_seq]
        return backend

    def test_soak_passes_when_stable(self):
        backend = self._make_backend(
            running_seq=[True, True],
            logs_seq=["startup ok\n", "startup ok\n", "startup ok\n"],
            rcctl_seq=[self.SAMPLE_RCCTL, self.SAMPLE_RCCTL, self.SAMPLE_RCCTL],
        )
        with patch.object(cit.time, "sleep"), \
                patch.object(cit.time, "monotonic", side_effect=[0.0, 0.0, 3.0, 6.0]), \
                patch.object(cit, "_port_open", return_value=True), \
                patch.object(cit, "_test_health", return_value=True):
            ok = cit._test_soak(
                backend=backend, cname="c1", mode="health", ip="10.0.0.2",
                port=8080, health="/ping", https=False, soak_seconds=6,
                compose_mode=False, compose_file=None, poll_interval=3.0,
            )
        self.assertTrue(ok)

    def test_soak_fails_when_container_exits(self):
        backend = self._make_backend(
            running_seq=[False],
            logs_seq=["startup ok\n", "boom\n"],
        )
        with patch.object(cit.time, "sleep"), \
                patch.object(cit.time, "monotonic", side_effect=[0.0, 0.0]):
            ok = cit._test_soak(
                backend=backend, cname="c1", mode="port", ip="10.0.0.2",
                port=8080, health=None, https=False, soak_seconds=6,
                compose_mode=False, compose_file=None, poll_interval=3.0,
            )
        self.assertFalse(ok)

    def test_soak_fails_when_rcd_service_restarts(self):
        restarted = self.SAMPLE_RCCTL.replace("58659", "99999")
        backend = self._make_backend(
            running_seq=[True],
            logs_seq=["ok\n", "ok\n", "ok\n"],
            rcctl_seq=[self.SAMPLE_RCCTL, restarted],
        )
        with patch.object(cit.time, "sleep"), \
                patch.object(cit.time, "monotonic", side_effect=[0.0, 0.0]):
            ok = cit._test_soak(
                backend=backend, cname="c1", mode="health", ip="10.0.0.2",
                port=8080, health="/", https=False, soak_seconds=6,
                compose_mode=False, compose_file=None, poll_interval=3.0,
            )
        self.assertFalse(ok)

    def test_soak_checks_only_new_logs_for_fatal_crash(self):
        # Pre-existing panic in startup logs ignored; new panic fails.
        backend_ok = self._make_backend(
            running_seq=[True],
            logs_seq=["panic: old\n", "panic: old\n"],
        )
        with patch.object(cit.time, "sleep"), \
                patch.object(cit.time, "monotonic", side_effect=[0.0, 0.0, 5.0]), \
                patch.object(cit, "_port_open", return_value=True):
            self.assertTrue(cit._test_soak(
                backend=backend_ok, cname="c1", mode="port", ip="10.0.0.2",
                port=8080, health=None, https=False, soak_seconds=3,
                compose_mode=False, compose_file=None, poll_interval=3.0,
            ))

        backend_bad = self._make_backend(
            running_seq=[True],
            logs_seq=["ok\n", "ok\npanic: new crash\n", "ok\npanic: new crash\n"],
        )
        with patch.object(cit.time, "sleep"), \
                patch.object(cit.time, "monotonic", side_effect=[0.0, 0.0]):
            self.assertFalse(cit._test_soak(
                backend=backend_bad, cname="c1", mode="port", ip="10.0.0.2",
                port=8080, health=None, https=False, soak_seconds=3,
                compose_mode=False, compose_file=None, poll_interval=3.0,
            ))

    def test_soak_fails_when_port_or_health_regresses(self):
        backend = self._make_backend(
            running_seq=[True],
            logs_seq=["ok\n", "ok\n", "ok\n"],
        )
        with patch.object(cit.time, "sleep"), \
                patch.object(cit.time, "monotonic", side_effect=[0.0, 0.0, 5.0]), \
                patch.object(cit, "_port_open", return_value=False):
            self.assertFalse(cit._test_soak(
                backend=backend, cname="c1", mode="port", ip="10.0.0.2",
                port=8080, health=None, https=False, soak_seconds=3,
                compose_mode=False, compose_file=None, poll_interval=3.0,
            ))

        backend2 = self._make_backend(
            running_seq=[True],
            logs_seq=["ok\n", "ok\n", "ok\n"],
        )
        with patch.object(cit.time, "sleep"), \
                patch.object(cit.time, "monotonic", side_effect=[0.0, 0.0, 5.0]), \
                patch.object(cit, "_port_open", return_value=True), \
                patch.object(cit, "_test_health", return_value=False):
            self.assertFalse(cit._test_soak(
                backend=backend2, cname="c1", mode="health", ip="10.0.0.2",
                port=8080, health="/ping", https=False, soak_seconds=3,
                compose_mode=False, compose_file=None, poll_interval=3.0,
            ))

    def test_soak_skipped_in_shell_mode_or_zero(self):
        backend = MagicMock()
        results = {"shell": "skip", "soak": "skip"}
        with patch.object(cit, "_test_shell", return_value=True), \
                patch.object(cit, "_test_soak") as soak_mock:
            rc = cit._functional_checks(
                backend=backend, cname="c1", mode="shell", port=None, health=None,
                https=False, ready_patterns="ready", test=MagicMock(),
                variant=MagicMock(tag="latest"), baseline=None, results=results,
                compose_mode=False, compose_file=None, soak_seconds=15,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(results["soak"], "skip")
        soak_mock.assert_not_called()

        backend.get_ip.return_value = "10.0.0.2"
        results2 = {"shell": "skip", "port": "skip", "soak": "skip"}
        with patch.object(cit, "_test_shell", return_value=True), \
                patch.object(cit, "_test_port", return_value=True), \
                patch.object(cit, "_test_soak") as soak_mock:
            rc = cit._functional_checks(
                backend=backend, cname="c1", mode="port", port=8080, health=None,
                https=False, ready_patterns="ready", test=MagicMock(wait=10),
                variant=MagicMock(tag="latest"), baseline=None, results=results2,
                compose_mode=False, compose_file=None, soak_seconds=0,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(results2["soak"], "skip")
        soak_mock.assert_not_called()
