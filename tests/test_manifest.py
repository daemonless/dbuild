"""Unit tests for dbuild.manifest."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from dbuild import manifest
from dbuild.config import Config, Metadata, Variant
from dbuild.manifest import _arch_tag


class TestArchTag(unittest.TestCase):
    """Tests for _arch_tag().

    The suffix must match what `push` produces (config.arch_tag_suffix):
    amd64 is bare, every other arch is ``-<arch>``.
    """

    def test_amd64_no_suffix(self):
        self.assertEqual(_arch_tag("latest", "amd64"), "latest")

    def test_aarch64_suffix(self):
        self.assertEqual(_arch_tag("latest", "aarch64"), "latest-aarch64")

    def test_riscv64_suffix(self):
        self.assertEqual(_arch_tag("latest", "riscv64"), "latest-riscv64")

    def test_pkg_tag(self):
        self.assertEqual(_arch_tag("pkg", "aarch64"), "pkg-aarch64")

    def test_all_known_arches(self):
        for arch in ("amd64", "aarch64", "riscv64"):
            result = _arch_tag("test", arch)
            self.assertTrue(result.startswith("test"))


if __name__ == "__main__":
    unittest.main()


class TestManifestAnnotateIndex(unittest.TestCase):
    """Tests for _manifest_annotate_index()."""

    @patch("dbuild.manifest.subprocess.run")
    @patch("dbuild.manifest.podman._priv_prefix", return_value=[])
    def test_annotation_command(self, _priv, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        manifest._manifest_annotate_index(
            "ghcr.io/daemonless/app:latest",
            {"org.opencontainers.image.description": "My app"},
        )
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[:4], ["podman", "manifest", "annotate", "--index"])
        self.assertIn("org.opencontainers.image.description=My app", cmd)
        self.assertEqual(cmd[-1], "ghcr.io/daemonless/app:latest")

    @patch("dbuild.manifest.subprocess.run")
    @patch("dbuild.manifest.podman._priv_prefix", return_value=[])
    def test_failure_is_nonfatal(self, _priv, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=125, stdout="", stderr="unknown flag: --index"
        )
        # Must not raise
        manifest._manifest_annotate_index("img:latest", {"k": "v"})


class TestImageAvailable(unittest.TestCase):
    """Tests for _image_available().

    Must be remote-only: a local-first check let a persistent host-mode
    runner's stale local images win over the registry, clobbering a
    manifest's amd64 slot with a stale arm64 image (2026-08-07 incident).
    """

    @patch("dbuild.manifest.podman.image_exists")
    @patch("dbuild.manifest.subprocess.run")
    @patch("dbuild.manifest.podman._priv_prefix", return_value=[])
    def test_never_consults_local_store(self, _priv, mock_run, mock_local):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        manifest._image_available("ghcr.io/daemonless/base:15.1")
        mock_local.assert_not_called()

    @patch("dbuild.manifest.subprocess.run")
    @patch("dbuild.manifest.podman._priv_prefix", return_value=[])
    def test_true_when_remote_exists(self, _priv, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        self.assertTrue(manifest._image_available("ghcr.io/daemonless/base:15.1"))

    @patch("dbuild.manifest.subprocess.run")
    @patch("dbuild.manifest.podman._priv_prefix", return_value=[])
    def test_false_when_remote_missing(self, _priv, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="manifest unknown"
        )
        self.assertFalse(manifest._image_available("ghcr.io/daemonless/base:nope"))


class TestCreateManifestForTagMirror(unittest.TestCase):
    """Tests for _create_manifest_for_tag()'s Docker Hub mirror handling."""

    def setUp(self):
        # Never ask a real registry for a version label.
        p = patch("dbuild.manifest._remote_image_version", return_value="1.0")
        p.start()
        self.addCleanup(p.stop)

    def _cfg(self):
        return Config(
            image="testapp", registry="ghcr.io/daemonless",
            architectures=["amd64", "aarch64"],
        )

    @patch("dbuild.manifest._assemble_and_push", return_value=True)
    @patch("dbuild.manifest._image_available", return_value=True)
    def test_mirrors_when_images_present(self, _avail, mock_assemble):
        ok = manifest._create_manifest_for_tag(
            self._cfg(), "latest", mirror_url="docker.io/daemonless"
        )
        self.assertTrue(ok)
        # Primary (GHCR) + mirror (Docker Hub) manifests both assembled.
        prefixes = [call.args[1] for call in mock_assemble.call_args_list]
        self.assertIn("ghcr.io/daemonless/testapp", prefixes)
        self.assertIn("docker.io/daemonless/testapp", prefixes)

    @patch("dbuild.manifest._assemble_and_push", return_value=True)
    def test_skips_mirror_when_no_mirrored_images(self, mock_assemble):
        # GHCR has the arch images, Docker Hub doesn't -- mirror is
        # skipped, not failed; the primary manifest still succeeds.
        def fake_available(ref: str) -> bool:
            return ref.startswith("ghcr.io/")

        with patch("dbuild.manifest._image_available", side_effect=fake_available):
            ok = manifest._create_manifest_for_tag(
                self._cfg(), "latest", mirror_url="docker.io/daemonless"
            )
        self.assertTrue(ok)
        prefixes = [call.args[1] for call in mock_assemble.call_args_list]
        self.assertEqual(prefixes, ["ghcr.io/daemonless/testapp"])

    @patch("dbuild.manifest._assemble_and_push", return_value=True)
    @patch("dbuild.manifest._remote_image_version", return_value="3.4.4")
    @patch("dbuild.manifest._image_available", return_value=True)
    def test_versioned_manifest_expands_placeholder_aliases(self, _avail, _ver, mock_assemble):
        variant = Variant(tag="3.4-pkg-latest", aliases=["3.4", "{version}", "{version}-lua"])
        ok = manifest._create_versioned_manifest(self._cfg(), variant, mirror_url=None)
        self.assertTrue(ok)
        tags = [call.args[2] for call in mock_assemble.call_args_list]
        self.assertEqual(tags, ["3.4.4-3.4-pkg-latest", "3.4.4", "3.4.4-lua"])

    @patch("dbuild.manifest._assemble_and_push", return_value=True)
    @patch("dbuild.manifest._image_available", return_value=True)
    def test_no_mirror_attempt_without_mirror_url(self, _avail, mock_assemble):
        manifest._create_manifest_for_tag(self._cfg(), "latest", mirror_url=None)
        self.assertEqual(mock_assemble.call_count, 1)


class TestLinuxHalves(unittest.TestCase):
    """The build-linux job's <tag>-linux-<arch> images join the tag when
    their version is the FreeBSD images'."""

    def _cfg(self):
        return Config(
            image="testapp", registry="ghcr.io/daemonless",
            architectures=["amd64", "aarch64"],
        )

    def _run(self, available, versions, fn):
        with patch("dbuild.manifest._image_available", side_effect=lambda r: r in available), \
             patch("dbuild.manifest._remote_image_version", side_effect=lambda r: versions.get(r)), \
             patch("dbuild.manifest._assemble_and_push", return_value=True) as mock_assemble:
            ok = fn()
        return ok, mock_assemble

    def test_same_version_joins_the_tag(self):
        g = "ghcr.io/daemonless/testapp"
        refs = [f"{g}:latest-amd64", f"{g}:latest-aarch64", f"{g}:latest-linux-amd64", f"{g}:latest-linux-arm64"]
        ok, mock_assemble = self._run(set(refs), dict.fromkeys(refs, "0.2.1"),
                                      lambda: manifest._create_manifest_for_tag(self._cfg(), "latest"))
        self.assertTrue(ok)
        self.assertEqual(mock_assemble.call_args.args[3], refs)

    def test_other_version_is_left_out(self):
        g = "ghcr.io/daemonless/testapp"
        bsd = [f"{g}:latest-amd64", f"{g}:latest-aarch64"]
        linux = f"{g}:latest-linux-amd64"
        versions = {**dict.fromkeys(bsd, "0.2.1"), linux: "0.2.0"}
        ok, mock_assemble = self._run(set(bsd) | {linux}, versions,
                                      lambda: manifest._create_manifest_for_tag(self._cfg(), "latest"))
        self.assertTrue(ok)
        self.assertEqual(mock_assemble.call_args.args[3], bsd)

    def test_versioned_tag_carries_linux(self):
        g = "ghcr.io/daemonless/testapp"
        refs = [f"{g}:latest-amd64", f"{g}:latest-aarch64", f"{g}:latest-linux-arm64"]
        ok, mock_assemble = self._run(set(refs), dict.fromkeys(refs, "0.2.1"),
                                      lambda: manifest._create_versioned_manifest(self._cfg(), Variant(tag="latest"), mirror_url=None))
        self.assertTrue(ok)
        self.assertEqual(mock_assemble.call_args.args[3], refs)

    def test_no_linux_images_changes_nothing(self):
        g = "ghcr.io/daemonless/testapp"
        bsd = [f"{g}:latest-amd64", f"{g}:latest-aarch64"]
        ok, mock_assemble = self._run(set(bsd), dict.fromkeys(bsd, "0.2.1"),
                                      lambda: manifest._create_manifest_for_tag(self._cfg(), "latest"))
        self.assertTrue(ok)
        self.assertEqual(mock_assemble.call_args.args[3], bsd)


class TestAssembleAndPush(unittest.TestCase):
    """_assemble_and_push() avoids local image tag collisions."""

    def _cfg(self):
        return Config(
            image="app",
            registry="ghcr.io/daemonless",
            architectures=["amd64", "aarch64"],
            metadata=Metadata(description="Example app"),
        )

    @patch("dbuild.manifest.subprocess.run")
    @patch("dbuild.manifest.podman._priv_prefix", return_value=[])
    def test_uses_scratch_manifest_name_and_cleans_up(self, _priv, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        refs = [
            "ghcr.io/daemonless/app:latest-amd64",
            "ghcr.io/daemonless/app:latest-aarch64",
        ]
        ok = manifest._assemble_and_push(
            self._cfg(), "ghcr.io/daemonless/app", "latest", refs
        )
        self.assertTrue(ok)

        cmds = [call.args[0] for call in mock_run.call_args_list]
        self.assertEqual(cmds[0][:3], ["podman", "manifest", "create"])
        scratch = cmds[0][3]
        self.assertTrue(scratch.startswith("localhost/dbuild-manifest-"))
        self.assertNotEqual(scratch, "ghcr.io/daemonless/app:latest")

        self.assertEqual(
            cmds[1],
            ["podman", "manifest", "add", scratch, f"docker://{refs[0]}"],
        )
        self.assertEqual(
            cmds[2],
            ["podman", "manifest", "add", scratch, f"docker://{refs[1]}"],
        )
        self.assertEqual(
            cmds[3],
            [
                "podman", "manifest", "annotate", "--index",
                "--annotation", "org.opencontainers.image.description=Example app",
                scratch,
            ],
        )
        self.assertEqual(
            cmds[4],
            [
                "podman", "manifest", "push", "--all",
                scratch, "docker://ghcr.io/daemonless/app:latest",
            ],
        )
        self.assertEqual(cmds[5], ["podman", "manifest", "rm", scratch])

    @patch("dbuild.manifest.subprocess.run")
    @patch("dbuild.manifest.podman._priv_prefix", return_value=[])
    def test_removes_scratch_manifest_when_push_fails(self, _priv, mock_run):
        def fake_run(cmd, **_kwargs):
            if cmd[:3] == ["podman", "manifest", "push"]:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=125, stdout="", stderr="push boom"
                )
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr=""
            )

        mock_run.side_effect = fake_run
        with self.assertRaises(RuntimeError):
            manifest._assemble_and_push(
                self._cfg(),
                "ghcr.io/daemonless/app",
                "latest",
                ["ghcr.io/daemonless/app:latest-amd64"],
            )

        cmds = [call.args[0] for call in mock_run.call_args_list]
        scratch = cmds[0][3]
        self.assertEqual(cmds[-1], ["podman", "manifest", "rm", scratch])
