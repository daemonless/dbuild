"""Unit tests for dbuild.build."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from dbuild.build import _ARCH_MAP, _build_variant, _map_arch
from dbuild.config import Variant


class TestMapArch(unittest.TestCase):
    """Tests for _map_arch()."""

    def test_amd64(self):
        self.assertEqual(_map_arch("amd64"), "amd64")

    def test_x86_64(self):
        self.assertEqual(_map_arch("x86_64"), "amd64")

    def test_x64(self):
        self.assertEqual(_map_arch("x64"), "amd64")

    def test_arm64(self):
        self.assertEqual(_map_arch("arm64"), "aarch64")

    def test_aarch64(self):
        self.assertEqual(_map_arch("aarch64"), "aarch64")

    def test_riscv64(self):
        self.assertEqual(_map_arch("riscv64"), "riscv64")

    def test_riscv(self):
        self.assertEqual(_map_arch("riscv"), "riscv64")

    def test_unknown_raises(self):
        with self.assertRaises(ValueError) as ctx:
            _map_arch("mips")
        self.assertIn("mips", str(ctx.exception))
        self.assertIn("supported", str(ctx.exception))

    def test_all_map_values(self):
        """Every value in _ARCH_MAP must be one of the canonical architectures."""
        canonical = {"amd64", "aarch64", "riscv64"}
        for val in _ARCH_MAP.values():
            self.assertIn(val, canonical)


class TestPkgNameBuildArg(unittest.TestCase):
    """pkg_name on a variant is auto-injected as PKG_NAME build arg."""

    def _run_build_variant(self, variant: Variant) -> dict:
        """Run build_variant with all side-effects mocked; return captured build_args."""
        captured: dict = {}

        def fake_build(containerfile, tag, *, build_args=None, **kw):
            captured.update(build_args or {})
            return tag

        cfg = MagicMock()
        cfg.full_image = "ghcr.io/daemonless/testapp"

        with patch("dbuild.build.podman.build", side_effect=fake_build), \
             patch("dbuild.build.podman.run_in", return_value=""), \
             patch("dbuild.build.version.extract_version", return_value="1.0"), \
             patch("dbuild.build.labels.build_labels", return_value={}), \
             patch("dbuild.build.podman.bah_from", return_value="ctr"), \
             patch("dbuild.build.podman.bah_config"), \
             patch("dbuild.build.podman.bah_commit", return_value="sha"), \
             patch("dbuild.build.podman.bah_rm"), \
             patch("dbuild.build.log.step"), \
             patch("dbuild.build.log.info"), \
             patch("dbuild.build.log.timer_start"), \
             patch("dbuild.build.log.timer_stop"), \
             patch("dbuild.build.os.environ.get", return_value=None):
            _build_variant(cfg, variant, arch="amd64")
        return captured

    def test_pkg_name_injected(self):
        v = Variant(tag="latest", containerfile="Containerfile", pkg_name="forgejo-lts")
        args = self._run_build_variant(v)
        self.assertEqual(args.get("PKG_NAME"), "forgejo-lts")

    def test_pkg_name_not_overridden_by_explicit_arg(self):
        v = Variant(tag="latest", containerfile="Containerfile",
                    pkg_name="forgejo-lts", args={"PKG_NAME": "custom"})
        args = self._run_build_variant(v)
        self.assertEqual(args.get("PKG_NAME"), "custom")

    def test_pkg_name_absent_when_none(self):
        v = Variant(tag="latest", containerfile="Containerfile", pkg_name=None)
        args = self._run_build_variant(v)
        self.assertNotIn("PKG_NAME", args)


class TestPromoteLocalBuildTagging(unittest.TestCase):
    """Tests for dbuild build --promote-local tag behavior."""

    def test_promote_local_build_uses_arch_suffixed_final_tags(self):
        captured: dict[str, str] = {}

        def fake_build(containerfile, tag, **kw):
            captured["tag"] = tag
            return tag

        cfg = MagicMock()
        cfg.full_image = "ghcr.io/daemonless/testapp"
        cfg.type = "app"
        cfg.metadata.description = ""
        variant = Variant(
            tag="latest",
            containerfile="Containerfile",
            aliases=["stable"],
        )

        with patch("dbuild.config._load_global_config", return_value={}), \
             patch("dbuild.build.podman.build", side_effect=fake_build), \
             patch("dbuild.build.version.extract_version", return_value="1.2.3"), \
             patch("dbuild.build.labels.build_labels", return_value={}), \
             patch("dbuild.build.labels.apply"), \
             patch("dbuild.build.podman.tag") as mock_tag, \
             patch("dbuild.build.log.step"), \
             patch("dbuild.build.log.info"), \
             patch("dbuild.build.log.timer_start"), \
             patch("dbuild.build.log.timer_stop"), \
             patch("dbuild.build.log.success"), \
             patch("dbuild.build.os.environ.get", return_value=None):
            ref = _build_variant(cfg, variant, arch="aarch64", promote_local=True)

        self.assertEqual(ref, "ghcr.io/daemonless/testapp:latest-aarch64")
        self.assertEqual(captured["tag"], ref)
        mock_tag.assert_any_call(
            "ghcr.io/daemonless/testapp:latest-aarch64",
            "ghcr.io/daemonless/testapp:stable-aarch64",
        )
        mock_tag.assert_any_call(
            "ghcr.io/daemonless/testapp:latest-aarch64",
            "ghcr.io/daemonless/testapp:1.2.3-aarch64",
        )
        self.assertEqual(mock_tag.call_count, 2)


class TestPkgCacheMount(unittest.TestCase):
    """Tests for read-only pkg-cache repo override mount during podman build."""

    def test_quarterly_single_stage(self):
        from dbuild.build import _pkg_cache_mount
        with tempfile.TemporaryDirectory() as td:
            cf = os.path.join(td, "Containerfile.pkg")
            with open(cf, "w") as fh:
                fh.write("ARG BASE_VERSION=15\nFROM ghcr.io/daemonless/base-exec:${BASE_VERSION}\n")
            with patch("dbuild.build._inspect_parent_pkg_branch", return_value="quarterly") as mock_insp:
                path, desc = _pkg_cache_mount(cf, {}, "jupiter.lan:80")
            try:
                mock_insp.assert_called_once_with("ghcr.io/daemonless/base-exec:15")
                self.assertIsNotNone(path)
                self.assertIn("FreeBSD-Ports:quarterly", desc)
                with open(path) as rf:
                    content = rf.read()
                self.assertIn("http://jupiter.lan:80/${ABI}/base_release_${VERSION_MINOR}", content)
                self.assertIn("http://jupiter.lan:80/${ABI}/quarterly", content)
                self.assertIn('mirror_type: "none"', content)
            finally:
                if path:
                    os.unlink(path)

    def test_latest_override_via_build_args(self):
        from dbuild.build import _pkg_cache_mount
        with tempfile.TemporaryDirectory() as td:
            cf = os.path.join(td, "Containerfile.pkg")
            with open(cf, "w") as fh:
                fh.write("ARG BASE_VERSION=15\nFROM ghcr.io/daemonless/base-exec:${BASE_VERSION}\n")
            with patch("dbuild.build._inspect_parent_pkg_branch", return_value="latest") as mock_insp:
                path, desc = _pkg_cache_mount(cf, {"BASE_VERSION": "15-latest"}, "http://jupiter.lan:80/")
            try:
                mock_insp.assert_called_once_with("ghcr.io/daemonless/base-exec:15-latest")
                self.assertIsNotNone(path)
                self.assertIn("FreeBSD-Ports:latest", desc)
                with open(path) as rf:
                    content = rf.read()
                self.assertIn("http://jupiter.lan:80/${ABI}/latest", content)
            finally:
                if path:
                    os.unlink(path)

    def test_mixed_stages_only_overrides_base(self):
        from dbuild.build import _pkg_cache_mount
        with tempfile.TemporaryDirectory() as td:
            cf = os.path.join(td, "Containerfile")
            with open(cf, "w") as fh:
                fh.write(
                    "ARG BASE_VERSION=15\n"
                    "ARG BUILD_BASE_VERSION=15-latest\n"
                    "FROM ghcr.io/daemonless/base-exec:${BUILD_BASE_VERSION} AS builder\n"
                    "FROM ghcr.io/daemonless/base-exec:${BASE_VERSION}\n"
                )
            branches = {
                "ghcr.io/daemonless/base-exec:15-latest": "latest",
                "ghcr.io/daemonless/base-exec:15": "quarterly",
            }
            with patch("dbuild.build._inspect_parent_pkg_branch", side_effect=branches.get):
                path, desc = _pkg_cache_mount(cf, {}, "jupiter.lan:80")
            try:
                self.assertIsNotNone(path)
                self.assertEqual(desc, "FreeBSD-base")
                with open(path) as rf:
                    content = rf.read()
                self.assertIn("FreeBSD-base:", content)
                self.assertNotIn("FreeBSD-Ports:", content)
            finally:
                if path:
                    os.unlink(path)

    def test_no_daemonless_from_returns_none(self):
        from dbuild.build import _pkg_cache_mount
        with tempfile.TemporaryDirectory() as td:
            cf = os.path.join(td, "Containerfile")
            with open(cf, "w") as fh:
                fh.write("FROM scratch\n")
            path, desc = _pkg_cache_mount(cf, {}, "jupiter.lan:80")
            self.assertIsNone(path)
            self.assertEqual(desc, "")

    def test_unlabeled_parent_does_not_force_quarterly(self):
        """Parents without io.daemonless.pkg-branch keep their own FreeBSD-Ports repo."""
        from dbuild.build import _pkg_cache_mount
        with tempfile.TemporaryDirectory() as td:
            cf = os.path.join(td, "Containerfile")
            with open(cf, "w") as fh:
                fh.write(
                    "ARG PG_VERSION=19\n"
                    "FROM ghcr.io/daemonless/postgres:${PG_VERSION} AS builder\n"
                    "FROM ghcr.io/daemonless/postgres:${PG_VERSION}\n"
                )
            with patch("dbuild.build._inspect_parent_pkg_branch", return_value=None) as mock_insp:
                path, desc = _pkg_cache_mount(cf, {"PG_VERSION": "19"}, "jupiter.lan:80")
            try:
                mock_insp.assert_called_once_with("ghcr.io/daemonless/postgres:19")
                self.assertIsNotNone(path)
                self.assertEqual(desc, "FreeBSD-base")
                with open(path) as rf:
                    content = rf.read()
                self.assertIn("FreeBSD-base:", content)
                self.assertNotIn("FreeBSD-Ports:", content)
            finally:
                if path:
                    os.unlink(path)

    def test_labeled_non_base_parent_caches_declared_branch(self):
        """Once postgres:19 inherits io.daemonless.pkg-branch=latest, cache latest."""
        from dbuild.build import _pkg_cache_mount
        with tempfile.TemporaryDirectory() as td:
            cf = os.path.join(td, "Containerfile")
            with open(cf, "w") as fh:
                fh.write("FROM ghcr.io/daemonless/postgres:19\n")
            with patch("dbuild.build._inspect_parent_pkg_branch", return_value="latest"):
                path, desc = _pkg_cache_mount(cf, {}, "jupiter.lan:80")
            try:
                self.assertIsNotNone(path)
                self.assertEqual(desc, "FreeBSD-base, FreeBSD-Ports:latest")
                with open(path) as rf:
                    content = rf.read()
                self.assertIn("http://jupiter.lan:80/${ABI}/latest", content)
            finally:
                if path:
                    os.unlink(path)

    def test_inspect_parent_pkg_branch_uses_local_then_skopeo(self):
        from dbuild.build import _inspect_parent_pkg_branch
        with patch("dbuild.build.podman.inspect_labels", return_value={"io.daemonless.pkg-branch": "latest"}):
            self.assertEqual(_inspect_parent_pkg_branch("ghcr.io/daemonless/postgres:19"), "latest")

        fake_proc = MagicMock(returncode=0, stdout='{"Labels": {"io.daemonless.pkg-branch": "quarterly"}}')
        with patch("dbuild.build.podman.inspect_labels", return_value={}), \
             patch("dbuild.build.subprocess.run", return_value=fake_proc) as mock_run:
            self.assertEqual(_inspect_parent_pkg_branch("ghcr.io/daemonless/base-exec:15"), "quarterly")
            mock_run.assert_called_once()

        with patch("dbuild.build.podman.inspect_labels", return_value={"io.daemonless.pkg-branch": "bogus"}):
            self.assertIsNone(_inspect_parent_pkg_branch("ghcr.io/daemonless/base-exec:15"))

        self.assertIsNone(_inspect_parent_pkg_branch("ghcr.io/daemonless/base-exec:${UNKNOWN}"))


if __name__ == "__main__":
    unittest.main()
