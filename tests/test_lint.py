"""Unit tests for dbuild.lint."""

from __future__ import annotations

import unittest
from pathlib import Path

from dbuild.lint import lint_repo


def _make_repo(tmp_path: Path, config_yaml: str) -> Path:
    (tmp_path / "Containerfile").write_text("FROM scratch\n")
    daemonless = tmp_path / ".daemonless"
    daemonless.mkdir()
    (daemonless / "config.yaml").write_text(config_yaml)
    return tmp_path


class TestPkgNameRedundancy(unittest.TestCase):
    """Lint warns when pkg_name and args.PKG_NAME are both set."""

    def test_redundant_same_value_warns(self, tmp_path=None):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), (
                "build:\n"
                "  variants:\n"
                "    - tag: lts\n"
                "      pkg_name: forgejo-lts\n"
                "      args:\n"
                "        PKG_NAME: forgejo-lts\n"
            ))
            _, warnings = lint_repo(repo)
        self.assertTrue(
            any("redundant" in w for w in warnings),
            f"Expected redundancy warning, got: {warnings}",
        )

    def test_conflicting_values_warns(self, tmp_path=None):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), (
                "build:\n"
                "  variants:\n"
                "    - tag: lts\n"
                "      pkg_name: forgejo-lts\n"
                "      args:\n"
                "        PKG_NAME: wrong-package\n"
            ))
            _, warnings = lint_repo(repo)
        self.assertTrue(
            any("differs" in w for w in warnings),
            f"Expected conflict warning, got: {warnings}",
        )

    def test_only_pkg_name_no_warn(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), (
                "build:\n"
                "  variants:\n"
                "    - tag: lts\n"
                "      pkg_name: forgejo-lts\n"
            ))
            _, warnings = lint_repo(repo)
        pkg_warns = [w for w in warnings if "PKG_NAME" in w or "pkg_name" in w]
        self.assertEqual(pkg_warns, [])

    def test_only_arg_no_warn(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d), (
                "build:\n"
                "  variants:\n"
                "    - tag: latest\n"
                "      args:\n"
                "        PKG_NAME: forgejo\n"
            ))
            _, warnings = lint_repo(repo)
        pkg_warns = [w for w in warnings if "redundant" in w or "differs" in w]
        self.assertEqual(pkg_warns, [])


class TestReadySignal(unittest.TestCase):
    """Lint errors when s6-ready-when is used without a notification-fd."""

    def _repo_with_service(self, root: Path, run_text: str, fd_content=None) -> Path:
        repo = _make_repo(root, "cit:\n  port: 8080\n")
        svc = repo / "root" / "etc" / "services.d" / "myapp"
        svc.mkdir(parents=True)
        (svc / "run").write_text(run_text)
        if fd_content is not None:
            (svc / "notification-fd").write_text(fd_content)
        return repo

    def test_missing_notification_fd_errors(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_service(
                Path(d), "#!/bin/sh\ns6-ready-when 'nc -z 127.0.0.1 8080'\nexec myapp\n"
            )
            errors, _ = lint_repo(repo)
        self.assertTrue(
            any("notification-fd is missing" in e for e in errors),
            f"Expected notification-fd error, got: {errors}",
        )

    def test_correct_notification_fd_ok(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_service(
                Path(d), "#!/bin/sh\ns6-ready-when 'nc -z 127.0.0.1 8080'\nexec myapp\n",
                fd_content="3\n",
            )
            errors, _ = lint_repo(repo)
        ready_errors = [e for e in errors if "notification-fd" in e]
        self.assertEqual(ready_errors, [])

    def test_wrong_content_errors(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_service(
                Path(d), "#!/bin/sh\ns6-ready-when 'true'\nexec myapp\n",
                fd_content="1\n",
            )
            errors, _ = lint_repo(repo)
        self.assertTrue(
            any("must contain '3'" in e for e in errors),
            f"Expected wrong-content error, got: {errors}",
        )

    def test_no_ready_when_no_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_service(Path(d), "#!/bin/sh\nexec myapp\n")
            errors, _ = lint_repo(repo)
        ready_errors = [e for e in errors if "notification-fd" in e]
        self.assertEqual(ready_errors, [])

    def test_commented_ready_when_no_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_service(
                Path(d), "#!/bin/sh\n# s6-ready-when 'true'\nexec myapp\n"
            )
            errors, _ = lint_repo(repo)
        ready_errors = [e for e in errors if "notification-fd" in e]
        self.assertEqual(ready_errors, [])


class TestVersionStripSed(unittest.TestCase):
    """Lint errors when a Containerfile version line seds away the _N
    port revision (causes permanent false 'outdated image' alerts)."""

    def _repo_with_containerfile(self, root: Path, text: str, name="Containerfile") -> Path:
        repo = _make_repo(root, "cit:\n  port: 8080\n")
        (repo / name).write_text(text)
        return repo

    def _version_errors(self, text: str, name="Containerfile") -> list[str]:
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_containerfile(Path(d), text, name)
            errors, _ = lint_repo(repo)
        return [e for e in errors if "port revision" in e]

    def test_revision_strip_errors(self):
        errs = self._version_errors(
            "FROM scratch\n"
            "RUN pkg query '%v' playwright-core | sed 's/_[0-9]*$//' > /app/version\n"
        )
        self.assertTrue(errs, "Expected version-strip error")
        self.assertIn("Containerfile:2", errs[0])

    def test_extended_regex_strip_errors(self):
        errs = self._version_errors(
            "RUN pkg query '%v' foo | sed -E 's/_[0-9]+$//' > /app/version\n"
        )
        self.assertTrue(errs, "Expected version-strip error")

    def test_j2_template_also_checked(self):
        errs = self._version_errors(
            "RUN pkg query '%v' foo | sed 's/_[0-9]*$//' > /app/version\n",
            name="Containerfile.pkg.j2",
        )
        self.assertTrue(errs, "Expected version-strip error in .j2 template")

    def test_bare_pkg_query_ok(self):
        errs = self._version_errors(
            "RUN pkg query '%v' headscale > /app/version\n"
        )
        self.assertEqual(errs, [])

    def test_legit_version_seds_ok(self):
        # Real fleet patterns that must NOT be flagged
        errs = self._version_errors(
            "RUN echo \"${VERSION}\" | sed -n 's/^v\\(.*\\)$/\\1/p' > /app/version\n"
            "RUN pkg info authelia | sed -n 's/.*Version.*: *//p' > /app/version\n"
            "RUN plex --version | tr -d 'v' > /app/version\n"
            "RUN pkg info gohugo | sed -n 's/.*Version.*: *//p' | tr ',' '_' > /app/version\n"
        )
        self.assertEqual(errs, [])

    def test_strip_sed_elsewhere_ok(self):
        # Config-rewriting seds not touching /app/version are fine
        errs = self._version_errors(
            "RUN sed -i '' 's/_[0-9]*$//' /app/config.ini\n"
            "RUN echo 1.2.3 > /app/version\n"
        )
        self.assertEqual(errs, [])

    def test_commented_line_ok(self):
        errs = self._version_errors(
            "# RUN pkg query '%v' foo | sed 's/_[0-9]*$//' > /app/version\n"
        )
        self.assertEqual(errs, [])


class TestStaleBaseline(unittest.TestCase):
    """Lint warns when a baseline-<tag>.png has no matching build variant."""

    def _repo_with_baselines(self, root: Path, config_yaml: str, filenames: list[str],
                              in_subdir: bool = False) -> Path:
        repo = _make_repo(root, config_yaml)
        target = repo / ".daemonless"
        if in_subdir:
            target = target / "baselines"
            target.mkdir()
        for name in filenames:
            (target / name).write_bytes(b"")
        return repo

    def test_stale_baseline_warns(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_baselines(
                Path(d),
                "build:\n  variants:\n    - tag: 15\n",
                ["baseline-14-pkg-latest.png"],
            )
            _, warnings = lint_repo(repo)
        self.assertTrue(
            any("baseline-14-pkg-latest.png" in w and "stale" in w for w in warnings),
            f"Expected stale baseline warning, got: {warnings}",
        )

    def test_current_tag_baseline_no_warn(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_baselines(
                Path(d),
                "build:\n  variants:\n    - tag: 15\n",
                ["baseline-15.png"],
            )
            _, warnings = lint_repo(repo)
        baseline_warns = [w for w in warnings if "baseline-15.png" in w]
        self.assertEqual(baseline_warns, [])

    def test_alias_tag_baseline_no_warn(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_baselines(
                Path(d),
                "build:\n  variants:\n    - tag: 15\n      aliases: [\"lts\"]\n",
                ["baseline-lts.png"],
            )
            _, warnings = lint_repo(repo)
        baseline_warns = [w for w in warnings if "baseline-lts.png" in w]
        self.assertEqual(baseline_warns, [])

    def test_baselines_subdir_checked(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = self._repo_with_baselines(
                Path(d),
                "build:\n  variants:\n    - tag: 15\n",
                ["baseline-14.png"],
                in_subdir=True,
            )
            _, warnings = lint_repo(repo)
        self.assertTrue(
            any("baselines/baseline-14.png" in w for w in warnings),
            f"Expected stale baseline warning for subdir, got: {warnings}",
        )

    def test_no_config_no_crash(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / "Containerfile").write_text("FROM scratch\n")
            daemonless = repo / ".daemonless"
            daemonless.mkdir()
            (daemonless / "baseline-anything.png").write_bytes(b"")
            # no config.yaml and no compose.yaml -> lint_repo returns early
            errors, warnings = lint_repo(repo)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()


class TestStackRepoLint(unittest.TestCase):
    """A stack (type: stack) builds no image: no Containerfile, no user."""

    def test_stack_needs_no_containerfile_or_user(self):
        import tempfile
        from pathlib import Path

        from dbuild.lint import lint_repo
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "compose.yaml").write_text(
                "name: photos\nx-daemonless:\n  title: Photos\n  icon: ':x:'\n  category: Media & Photos\n"
                "  description: d\n  upstream_url: https://example.com\n  type: stack\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n")
            errors, _ = lint_repo(p)
        self.assertNotIn("Missing Containerfile", errors)
        self.assertFalse([e for e in errors if "x-daemonless.user" in e], errors)


class TestContainerfileBloatLint(unittest.TestCase):
    """Tests for Containerfile bloat and cache cleanup lint rules."""

    def test_uncleaned_pkg_install_warns(self):
        import tempfile
        from pathlib import Path

        from dbuild.lint import lint_repo

        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Productivity & Docs\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            (p / "Containerfile").write_text(
                "FROM base:15.1\n"
                "RUN pkg update && \\\n"
                "    pkg install -y vim\n"
            )
            _, warnings = lint_repo(p)
        self.assertTrue(
            any("without cleaning package caches" in w for w in warnings),
            f"Expected uncleaned pkg install warning, got {warnings}",
        )

    def test_cleaned_pkg_install_no_warn(self):
        import tempfile
        from pathlib import Path

        from dbuild.lint import lint_repo

        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Productivity & Docs\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            (p / "Containerfile").write_text(
                "FROM base:15.1\n"
                "RUN pkg update && \\\n"
                "    pkg install -y vim && \\\n"
                "    pkg clean -ay && \\\n"
                "    rm -rf /var/cache/pkg/* /var/db/pkg/repos/*\n"
            )
            _, warnings = lint_repo(p)
        self.assertFalse(
            any("without cleaning package caches" in w for w in warnings),
            f"Expected no uncleaned pkg install warning, got {warnings}",
        )

    def test_standalone_cleanup_run_warns(self):
        import tempfile
        from pathlib import Path

        from dbuild.lint import lint_repo

        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Productivity & Docs\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            (p / "Containerfile").write_text(
                "FROM base:15.1\n"
                "RUN rm -rf /var/cache/pkg/*\n"
            )
            _, warnings = lint_repo(p)
        self.assertTrue(
            any("Standalone cleanup 'RUN'" in w for w in warnings),
            f"Expected standalone cleanup warning, got {warnings}",
        )


class TestCliLint(unittest.TestCase):
    """x-daemonless.cli names commands on PATH, nothing else."""

    def _errors(self, cli_yaml: str) -> list[str]:
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text("FROM scratch\n")
            (p / "compose.yaml").write_text(
                "name: chat\nx-daemonless:\n  title: Chat\n  icon: ':x:'\n  category: Productivity & Docs\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                + cli_yaml + "services:\n  chat:\n    image: ghcr.io/daemonless/chat:latest\n")
            errors, _ = lint_repo(p)
        return [e for e in errors if "x-daemonless.cli" in e]

    def test_plain_names_pass(self):
        self.assertEqual(self._errors("  cli: [thelounge, occ]\n"), [])

    def test_paths_and_arguments_fail(self):
        errs = self._errors("  cli: [/usr/local/bin/thelounge, 'php occ']\n")
        self.assertEqual(len(errs), 2, errs)

    def test_not_a_list_fails(self):
        self.assertEqual(len(self._errors("  cli: thelounge\n")), 1)

    def test_own_path_must_keep_the_wrappers_first(self):
        import tempfile
        cf = 'FROM scratch\nENV NODE_PATH="/x" \\\n    PATH="/opt/venv/bin:$PATH"\nENV LD_LIBRARY_PATH=/y\n'
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile.j2").write_text(cf)
            (p / "compose.yaml").write_text(
                "name: chat\nx-daemonless:\n  title: Chat\n  icon: ':x:'\n  category: Productivity & Docs\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n  cli: [chat]\n"
                "services:\n  chat:\n    image: ghcr.io/daemonless/chat:latest\n")
            errors, _ = lint_repo(p)
            self.assertEqual(len([e for e in errors if "sets PATH" in e]), 1, errors)
            (p / "Containerfile.j2").write_text(cf.replace("/opt/venv/bin:", "/usr/local/daemonless/bin:/opt/venv/bin:"))
            errors, _ = lint_repo(p)
            self.assertFalse([e for e in errors if "sets PATH" in e], errors)


class TestTaxonomyAndMetadataLint(unittest.TestCase):
    """Tests for canonical 10-category taxonomy, Base/class parity, Containerfile label parity, and screenshot bloat."""

    def test_legacy_category_warns_without_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text("FROM scratch\n")
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Utilities\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            errors, warnings = lint_repo(p)
        self.assertEqual(errors, [])
        self.assertTrue(any("Deprecated category 'Utilities'" in w for w in warnings), warnings)

    def test_unknown_category_is_rejected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text("FROM scratch\n")
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Bogus\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            errors, _ = lint_repo(p)
        self.assertTrue(any("Invalid category 'Bogus'" in e for e in errors), errors)

    def test_base_category_and_class_parity(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text("FROM scratch\n")
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Base\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            errors, _ = lint_repo(p)
        self.assertTrue(any("Category 'Base' is reserved" in e for e in errors), errors)

    def test_base_class_without_base_type_warns_without_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text("FROM scratch\n")
            (p / "compose.yaml").write_text(
                "name: node\nx-daemonless:\n  title: Node\n  icon: ':x:'\n  category: Base\n"
                "  class: base\n  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  node:\n    image: ghcr.io/daemonless/node:latest\n"
            )
            errors, warnings = lint_repo(p)
        self.assertEqual(errors, [])
        self.assertTrue(any("x-daemonless.class: base requires type: base" in w for w in warnings), warnings)

    def test_runtime_base_with_pkg_name_allows_class_base_without_type_base(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text("FROM ghcr.io/daemonless/base-core:15-pkg-latest\n")
            (p / "compose.yaml").write_text(
                "name: node\nx-daemonless:\n  title: Node\n  icon: ':x:'\n  category: Base\n"
                "  class: base\n  description: d\n  upstream_url: https://example.com\n  user: root\n"
                "services: {}\n"
            )
            (p / ".daemonless").mkdir()
            (p / ".daemonless" / "config.yaml").write_text(
                "build:\n"
                "  architectures: [amd64, aarch64]\n"
                "  variants:\n"
                "    - tag: 24-pkg-latest\n"
                "      pkg_name: node24\n"
                "      containerfile: Containerfile\n"
            )
            errors, warnings = lint_repo(p)
        self.assertEqual(errors, [])
        self.assertFalse(any("requires type: base" in w for w in warnings), warnings)

    def test_containerfile_category_mismatch_warns_without_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text(
                'FROM scratch\nLABEL io.daemonless.category="Utilities"\n'
            )
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Networking\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            errors, warnings = lint_repo(p)
        self.assertEqual(errors, [])
        self.assertTrue(any("io.daemonless.category" in w for w in warnings), warnings)

    def test_invalid_part_of_and_oversized_screenshot(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "Containerfile").write_text("FROM scratch\n")
            (p / ".daemonless" / "screenshots").mkdir(parents=True)
            (p / ".daemonless" / "screenshots" / "huge.png").write_bytes(b"0" * (1600 * 1024))
            (p / "compose.yaml").write_text(
                "name: app\nx-daemonless:\n  title: App\n  icon: ':x:'\n  category: Networking\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "  part_of: Bad_Slug\n"
                "services:\n  app:\n    image: ghcr.io/daemonless/app:latest\n"
            )
            errors, warnings = lint_repo(p)
        self.assertTrue(any("part_of" in e for e in errors), errors)
        self.assertTrue(any("huge.png" in w for w in warnings), warnings)

    def test_reserved_cli_names_rejected(self):
        from dbuild.config import is_cli_name
        for bad in ("daemonless", "daemonless-cli", "cli-exec"):
            self.assertFalse(is_cli_name(bad), bad)
        for good in ("thelounge", "occ", "cli"):
            self.assertTrue(is_cli_name(good), good)

    def test_github_fetch_lint_rules(self):
        from dbuild.lint import _lint_containerfile_github_fetch
        cf = Path("Containerfile.j2")

        # 1. Plain fetch on api.github.com ARG -> warns
        w = _lint_containerfile_github_fetch(cf, [
            'ARG UPSTREAM_URL="https://api.github.com/repos/foo/bar/releases/latest"',
            'RUN VER=$(fetch -qo - "${UPSTREAM_URL}" | jq -r .tag_name)',
        ])
        self.assertEqual(len(w), 1)
        self.assertIn("daemonless fetch", w[0])

        # 2. daemonless fetch without secret mount -> warns
        w = _lint_containerfile_github_fetch(cf, [
            'ARG UPSTREAM_URL="https://api.github.com/repos/foo/bar/releases/latest"',
            'RUN VER=$(daemonless fetch --jq .tag_name "${UPSTREAM_URL}")',
        ])
        self.assertEqual(len(w), 1)
        self.assertIn("--mount=type=secret,id=github_token", w[0])

        # 3. daemonless fetch with secret mount + plain fetch for tarball in same RUN -> clean
        w = _lint_containerfile_github_fetch(cf, [
            'ARG UPSTREAM_URL="https://api.github.com/repos/foo/bar/releases/latest"',
            'RUN --mount=type=secret,id=github_token \\',
            '    VER=$(daemonless fetch --jq .tag_name "${UPSTREAM_URL}") && \\',
            '    fetch -qo /tmp/app.tar.gz "https://github.com/foo/bar/releases/download/${VER}/app.tar.gz"',
        ])
        self.assertEqual(w, [])

        # 4. Label-only ARG UPSTREAM_URL -> clean
        w = _lint_containerfile_github_fetch(cf, [
            'ARG UPSTREAM_URL="https://api.github.com/repos/foo/bar/releases/latest"',
            'LABEL io.daemonless.upstream-url="${UPSTREAM_URL}"',
            'RUN pkg install -y bar',
        ])
        self.assertEqual(w, [])

        # 5. Non-GitHub UPSTREAM_URL with plain fetch -> clean
        w = _lint_containerfile_github_fetch(cf, [
            'ARG UPSTREAM_URL="https://registry.npmjs.org/playwright-core/latest"',
            'RUN VER=$(fetch -qo - "${UPSTREAM_URL}" | jq -r .version)',
        ])
        self.assertEqual(w, [])
