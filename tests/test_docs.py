"""Unit tests for dbuild.docs generation and the lint --check-generated drift check.

These exercise the shared render path (docs.render_generated) that both
`dbuild generate` (writes files) and `dbuild lint --check-generated` (compares
files) rely on, plus the registry gating for README drift.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import tempfile
import unittest
from pathlib import Path

from dbuild import config as dbuild_config
from dbuild import docs
from dbuild.docs import check_repo

# A Containerfile template whose output is registry-independent (literal FROM),
# so it can be drift-checked anywhere, including off-saturn with no git remote.
CONTAINERFILE_J2 = (
    "FROM ghcr.io/daemonless/base:${BASE_VERSION}\n"
    'LABEL org.opencontainers.image.title="{{ title }}"\n'
)

COMPOSE_YAML = """\
name: {name}
x-daemonless:
  title: "TestApp"
  description: "A test app."
  category: "Productivity & Docs"
  icon: ":test:"
  upstream_url: "https://example.com"
  user: "bsd"
  docs: manual
services:
  {name}:
    image: ghcr.io/daemonless/{name}:latest
    environment:
      - PUID=1000
"""


@contextlib.contextmanager
def _chdir(path: Path):
    prev = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


def _make_repo(root: Path, name: str = "testapp", *, readme_j2: str | None = None) -> Path:
    """Create a minimal image repo and run generation into it."""
    (root / "compose.yaml").write_text(COMPOSE_YAML.format(name=name))
    (root / "Containerfile.j2").write_text(CONTAINERFILE_J2)
    if readme_j2 is not None:
        (root / "README.j2").write_text(readme_j2)
    args = argparse.Namespace(community=None)
    with _chdir(root):
        cfg = dbuild_config.load(root)
        rc = docs.run(cfg, args)
    assert rc == 0
    return root


class TestCheckGeneratedContainerfile(unittest.TestCase):
    """Containerfile drift is detected regardless of registry resolution."""

    def test_freshly_generated_is_clean(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            stale, notes = check_repo(repo)
        self.assertEqual(stale, [], f"unexpected stale findings: {stale}")
        self.assertEqual(notes, [])

    def test_edited_containerfile_is_stale(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            cf = repo / "Containerfile"
            cf.write_text(cf.read_text() + "# hand-edited drift\n")
            stale, _ = check_repo(repo)
        self.assertTrue(
            any("Containerfile" in s and "out of date" in s for s in stale),
            f"expected stale Containerfile, got: {stale}",
        )

    def test_missing_containerfile_is_stale(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            (repo / "Containerfile").unlink()
            stale, _ = check_repo(repo)
        self.assertTrue(
            any("Containerfile" in s and "missing" in s for s in stale),
            f"expected missing Containerfile, got: {stale}",
        )

    def test_no_templates_is_noop(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / "compose.yaml").write_text(COMPOSE_YAML.format(name="x"))
            # no Containerfile.j2 and no README.j2
            stale, notes = check_repo(repo)
        self.assertEqual(stale, [])
        self.assertEqual(notes, [])

    def test_cwd_restored_after_check(self):
        before = Path.cwd()
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            check_repo(repo)
        self.assertEqual(Path.cwd(), before)


class TestCheckGeneratedReadmeGating(unittest.TestCase):
    """README embeds the registry, so its check is gated on registry confidence."""

    README_J2 = "# {{ title }}\n\nPull: `{{ registry }}/{{ name }}`\n"

    def _make_readme_repo(self, root: Path) -> Path:
        # docs: manual + a local README.j2 -> README.md is still generated.
        compose = COMPOSE_YAML.format(name="testapp")
        (root / "compose.yaml").write_text(compose)
        (root / "Containerfile.j2").write_text(CONTAINERFILE_J2)
        (root / "README.j2").write_text(self.README_J2)
        args = argparse.Namespace(community=None)
        with _chdir(root):
            cfg = dbuild_config.load(root)
            self.assertEqual(docs.run(cfg, args), 0)
        return root

    def test_readme_skipped_without_registry(self):
        with tempfile.TemporaryDirectory() as d, _no_env("DBUILD_REGISTRY"):
            repo = self._make_readme_repo(Path(d))
            self.assertTrue((repo / "README.md").exists())
            stale, notes = check_repo(repo)
        self.assertEqual(stale, [], f"README should be skipped, not stale: {stale}")
        self.assertTrue(
            any("README" in n and "skipped" in n for n in notes),
            f"expected README skip note, got: {notes}",
        )

    def test_readme_checked_with_registry(self):
        with tempfile.TemporaryDirectory() as d, _set_env("DBUILD_REGISTRY", "ghcr.io/daemonless"):
            repo = self._make_readme_repo(Path(d))
            stale, notes = check_repo(repo)
        self.assertEqual(stale, [], f"freshly generated README should be clean: {stale}")
        self.assertFalse(any("README" in n for n in notes), notes)

    def test_readme_drift_detected_with_registry(self):
        with tempfile.TemporaryDirectory() as d, _set_env("DBUILD_REGISTRY", "ghcr.io/daemonless"):
            repo = self._make_readme_repo(Path(d))
            (repo / "README.md").write_text("stale hand-edited readme\n")
            stale, _ = check_repo(repo)
        self.assertTrue(
            any("README.md" in s and "out of date" in s for s in stale),
            f"expected README drift, got: {stale}",
        )


class TestReadmeCliDeployment(unittest.TestCase):
    """CLI images should show their run-and-exit Podman usage."""

    def test_cli_image_renders_podman_cli_usage(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".daemonless").mkdir()
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            (repo / ".daemonless" / "config.yaml").write_text(
                "x-daemonless:\n"
                "  class: cli\n"
                "build:\n"
                "  variants:\n"
                "    - tag: latest\n"
                "      containerfile: Containerfile\n"
            )
            args = argparse.Namespace(community=None)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                self.assertEqual(docs.run(cfg, args), 0)

            readme = (repo / "README.md").read_text()
            # A tool that runs and exits keeps the one-liner; nothing else.
            self.assertIn("### Podman CLI", readme)
            self.assertIn("podman run --rm", readme)
            self.assertIn("ghcr.io/daemonless/", readme)
            for gone in ("### Podman Compose", "### Ansible", "### AppJail", "ansible-playbook"):
                self.assertNotIn(gone, readme)

    def test_service_image_gets_one_way_per_runtime(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            (repo / "compose.yaml").write_text(COMPOSE_YAML.format(name="svc").replace("  docs: manual\n", ""))
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                self.assertEqual(docs.run(cfg, argparse.Namespace(community=None)), 0)
            readme = (repo / "README.md").read_text()
            self.assertIn("### Podman Compose", readme)
            self.assertIn("podman-compose up -d", readme)
            for gone in ("### Podman CLI", "### Ansible", "podman run --rm", "ansible-playbook", "### AppJail\n"):
                self.assertNotIn(gone, readme)


class TestReadmeDefaultTag(unittest.TestCase):
    """The README's image tag is the default variant's when no latest is published."""

    def _readme(self, variants: str) -> str:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".daemonless").mkdir()
            (repo / "compose.yaml").write_text(COMPOSE_YAML.format(name="testapp").replace("  docs: manual\n", ""))
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            (repo / ".daemonless" / "config.yaml").write_text("build:\n  variants:\n" + variants)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                self.assertEqual(docs.run(cfg, argparse.Namespace(community=None)), 0)
            return (repo / "README.md").read_text()

    def test_default_variant_without_latest(self):
        readme = self._readme(
            "    - tag: \"15\"\n"
            "    - tag: 15-latest\n"
            "      default: true\n"
        )
        self.assertIn(':15-latest"', readme)
        self.assertNotIn(':15"', readme)

    def test_latest_alias_on_the_default_wins(self):
        readme = self._readme(
            "    - tag: pkg\n"
            "      default: true\n"
            "      aliases: [\"latest\"]\n"
        )
        self.assertIn(':latest"', readme)

    def test_a_latest_variant_wins_over_the_default(self):
        readme = self._readme(
            "    - tag: latest\n"
            "    - tag: pkg\n"
            "      default: true\n"
        )
        self.assertIn(':latest"', readme)

    def test_no_default_falls_back_to_the_first(self):
        readme = self._readme("    - tag: \"15\"\n    - tag: \"16\"\n")
        self.assertIn(':15"', readme)


class TestReadmeWithSidecar(unittest.TestCase):
    """An app shipped with its database is documented as its real compose.

    The one-service snippet dropped the sidecar (librenms' MariaDB,
    paperless-ngx's redis) and listed .env-only variables as the app's
    environment; the one-container recipes started the app without it.
    """

    COMPOSE = (
        "name: app\n"
        "x-daemonless:\n"
        '  title: "App"\n'
        '  description: "An app and its database."\n'
        '  category: "Monitoring"\n'
        "  docs:\n"
        "    env:\n"
        '      CONFIG_LOCATION: "Host folder for app data"\n'
        "services:\n"
        "  app:\n"
        "    image: ghcr.io/daemonless/app:latest\n"
        "    environment:\n"
        "      # found over localhost on host networking\n"
        "      - DB_HOST=127.0.0.1\n"
        "      - DB_PASSWORD=${DB_PASSWORD}\n"
        "    volumes:\n"
        "      - ${CONFIG_LOCATION}:/config\n"
        "  app-mariadb:\n"
        "    image: ghcr.io/daemonless/mariadb:latest\n"
        "    environment:\n"
        "      - MYSQL_PASSWORD=${DB_PASSWORD}\n"
    )

    def test_real_compose_and_env_shown(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / "compose.yaml").write_text(self.COMPOSE)
            (repo / "example.env").write_text("CONFIG_LOCATION=/containers/app\nDB_PASSWORD=\n")
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                self.assertEqual(docs.run(cfg, argparse.Namespace(community=None)), 0)
            readme = (repo / "README.md").read_text()
            compose = readme.split("### Podman Compose", 1)[1]
            self.assertIn("app-mariadb:", compose)  # the sidecar is there
            self.assertIn("# found over localhost on host networking", compose)  # comments kept
            self.assertIn("DB_PASSWORD=\n", compose)  # example.env as the .env
            self.assertNotIn("x-daemonless", compose)
            self.assertNotIn("CONFIG_LOCATION=  #", compose)  # no .env-only var as app env
            for section in ("### Podman CLI", "### Bastille", "### Ansible", "### AppJail Director"):
                self.assertNotIn(section, readme)

    def test_single_service_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            repo = _make_repo(Path(d))
            self.assertEqual(dbuild_config.load(repo).compose_text, "")


class TestReadmeDroppedSidecar(unittest.TestCase):
    """An option that drops the bundled database drops its jail too: the
    README's director for "your own MariaDB" ran a MariaDB nobody wanted
    (grimmory, 2026-10-11)."""

    COMPOSE = (
        "name: app\n"
        "x-daemonless:\n"
        '  title: "App"\n'
        '  description: "An app and its database."\n'
        '  category: "Productivity"\n'
        '  user: "bsd"\n'
        "  appjail:\n"
        "    depends_on:\n"
        "      - name: mariadb\n"
        "        image: ghcr.io/daemonless/mariadb:latest\n"
        "  choices:\n"
        "    database:\n"
        "      label: Database\n"
        "      default: builtin\n"
        "      options:\n"
        "        builtin:\n"
        "          label: Built-in MariaDB\n"
        "        external:\n"
        "          label: Your own MariaDB\n"
        "          drop: [mariadb]\n"
        "          ask:\n"
        "            - name: DB_HOST\n"
        "              label: Host\n"
        "services:\n"
        "  app:\n"
        "    image: ghcr.io/daemonless/app:latest\n"
        "    environment:\n"
        "      - DB_HOST=${DB_HOST:-127.0.0.1}\n"
        "    depends_on:\n"
        "      - mariadb\n"
        "  mariadb:\n"
        "    image: ghcr.io/daemonless/mariadb:latest\n"
    )

    def test_director_without_the_dropped_jail(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".daemonless").mkdir()
            (repo / "compose.yaml").write_text(self.COMPOSE)
            (repo / "example.env").write_text("DB_HOST=\n")
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)
        self.assertEqual(errors, [])
        aj = outputs["README.md"].split("### AppJail Director", 1)[1]
        builtin = aj[aj.index("#### Built-in MariaDB"):aj.index("#### Your own MariaDB")]
        own = aj[aj.index("#### Your own MariaDB"):]
        self.assertIn("  mariadb:\n", builtin, "the default keeps its database")
        self.assertNotIn("  mariadb:\n", own, "your own MariaDB: no jail for the bundled one")
        self.assertIn("container: 'args:--pull'", own, "the app's own jail is still there")


class TestDirectorMatchesCompose(unittest.TestCase):
    """The jail gets what the compose gives the container. A variable the
    docs describe but the compose leaves commented out is not set in the
    jail: stump got STUMP_TRUST_PROXY_HEADERS="" on AppJail, refused it and
    crash-looped (2026-10-12). Podman never set it."""

    COMPOSE = (
        "name: app\n"
        "x-daemonless:\n"
        '  title: "App"\n'
        '  description: "An app."\n'
        '  category: "Productivity"\n'
        '  user: "bsd"\n'
        "  docs:\n"
        "    env:\n"
        '      TZ: "Timezone"\n'
        '      APP_PROXY: "Uncomment behind a proxy"\n'
        "      APP_MODE:\n"
        '        desc: "Mode"\n'
        '        default: "fast"\n'
        "services:\n"
        "  app:\n"
        "    image: ghcr.io/daemonless/app:latest\n"
        "    environment:\n"
        "      - TZ=UTC\n"
        "      # - APP_PROXY=true\n"
        "    ports:\n"
        "      - 8080:8080\n"
    )

    def test_commented_out_env_stays_out_of_the_jail(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".daemonless").mkdir()
            (repo / "compose.yaml").write_text(self.COMPOSE)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)
        self.assertEqual(errors, [])
        readme = outputs["README.md"]
        self.assertNotIn("APP_PROXY=\n", readme, "set empty somewhere")
        self.assertNotIn("APP_PROXY=  #", readme.replace("# - APP_PROXY=  #", ""), "set empty in the compose")
        self.assertNotIn("-e APP_PROXY=", readme, "set empty in podman run")
        self.assertNotIn("APP_PROXY: !ENV", readme, "set empty in the jail")
        self.assertIn("# - APP_PROXY=  # Uncomment behind a proxy", readme, "the compose still documents it")
        self.assertIn("| `APP_PROXY` |", readme, "the table still lists it")
        self.assertIn("APP_MODE: !ENV", readme, "a documented default still reaches the jail")
        self.assertIn("TZ: !ENV", readme)


    def test_jail_is_named_as_the_compose_service(self):
        # opencloud-radicale's service is "radicale"; fjord matches the two.
        compose = self.COMPOSE.replace("services:\n  app:\n", "services:\n  radicale:\n")
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "opencloud-radicale"
            (repo / ".daemonless").mkdir(parents=True)
            (repo / "compose.yaml").write_text(compose)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                docs.generate_appjail_files(cfg, Path(d) / "out")
            director = (Path(d) / "out" / "appjail-director.yml").read_text()
        self.assertIn("\n  radicale:\n    name: radicale\n", director)

    def test_jail_env_keeps_a_reference_to_another_variable(self):
        # grimmory: DATABASE_PASSWORD=${DB_PASSWORD} went into the jail's .env
        # as example.env's "grimmory" while mariadb got the password fjord
        # generated -- access denied. The README still shows the value.
        compose = (
            self.COMPOSE.replace('      TZ: "Timezone"\n', '      TZ: "Timezone"\n      DB_PASSWORD: "Database password"\n')
            .replace("      - TZ=UTC\n", "      - TZ=${TZ:-UTC}\n      - DATABASE_PASSWORD=${DB_PASSWORD}\n      - DB_PASSWORD=${DB_PASSWORD}\n      - LOST=${NOT_IN_ENV}\n")
            + "  db:\n    image: ghcr.io/daemonless/mariadb:latest\n"
        )  # a stack: a single image's values are never resolved
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "app"
            (repo / ".daemonless").mkdir(parents=True)
            (repo / "compose.yaml").write_text(compose)
            (repo / "example.env").write_text("DB_PASSWORD=app\nNOT_IN_ENV=x\n")
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)
                docs.generate_appjail_files(cfg, Path(d) / "out")
            env = next(p for p in (Path(d) / "out").iterdir() if p.name.endswith("env")).read_text()
        self.assertEqual(errors, [])
        self.assertIn("DATABASE_PASSWORD=${DB_PASSWORD}\n", env)
        self.assertIn("DB_PASSWORD=app\n", env, "the variable it names keeps its value")
        self.assertIn("TZ=UTC\n", env, "a variable never names itself")
        self.assertNotIn("${NOT_IN_ENV}", env, "a name the .env doesn't carry keeps the value")
        self.assertIn("| `DATABASE_PASSWORD` | `app` |", outputs["README.md"], "the README table shows the value")

@contextlib.contextmanager
def _set_env(key: str, value: str):
    prev = os.environ.get(key)
    os.environ[key] = value
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = prev


@contextlib.contextmanager
def _no_env(key: str):
    prev = os.environ.get(key)
    os.environ.pop(key, None)
    try:
        yield
    finally:
        if prev is not None:
            os.environ[key] = prev


class TestNormalizeBaseVersion(unittest.TestCase):
    """_normalize_base_version turns a BASE_VERSION arg (possibly a pkg tag)
    into the FreeBSD release shown as '**Base:** FreeBSD <x>'."""

    def test_strips_pkg_and_latest_suffixes(self):
        cases = {
            "15-pkg": "15",
            "15.1-latest": "15.1",
            "15.1-pkg-latest": "15.1",
            "15.1": "15.1",  # plain release unchanged
            '"15.1"': "15.1",  # quoted arg
        }
        for raw, expected in cases.items():
            self.assertEqual(docs._normalize_base_version(raw), expected, raw)

    def test_bare_latest_and_empty_fall_back(self):
        self.assertEqual(docs._normalize_base_version("latest"), "15.1")
        self.assertEqual(docs._normalize_base_version(""), "15.1")
        self.assertEqual(docs._normalize_base_version("  "), "15.1")


if __name__ == "__main__":
    unittest.main()


class TestSitePlaceholders:
    def test_repo_compose_and_env_keep_clean_static_defaults(self):
        from dbuild.docs import _site_placeholders
        compose = "      - PUID=1000\n      - PGID=1000\n    volumes:\n      - /containers/app/config:/config\n"
        assert _site_placeholders(compose) == compose
        env = "CONFIG_LOCATION=/containers/app\n# TZ=UTC\n"
        assert _site_placeholders(env, env_file=True) == env
        assert _site_placeholders("") == ""

    def test_the_whole_fleet_root_normalizes_to_containers(self):
        # 122 composes write /path/to/containers/<app>: normalize cleanly to /containers/<app>.
        from dbuild.docs import _site_placeholders
        compose = "      - /path/to/containers/uptime-kuma:/config\n"
        assert _site_placeholders(compose) == "      - /containers/uptime-kuma:/config\n"
        long_form = "        source: /path/to/containers/app/db\n"
        assert _site_placeholders(long_form) == "        source: /containers/app/db\n"
        commented = "      - /path/to/containers/x:/data  # required\n"
        assert _site_placeholders(commented) == "      - /containers/x:/data  # required\n"
        env = "DB_LOCATION=/path/to/containers/app/db\n"
        assert _site_placeholders(env, env_file=True) == "DB_LOCATION=/containers/app/db\n"
        assert _site_placeholders("      - /srv/containers/x:/x\n") == "      - /srv/containers/x:/x\n", "only at a path's start"


# ── Stack choices ──────────────────────────────────────────────────────

CHOICES_COMPOSE = """\
name: todo
x-daemonless:
  title: "Todo"
  description: "A to-do app."
  category: "Productivity & Docs"
  icon: ":test:"
  upstream_url: "https://example.com"
  user: "bsd"
  choices:
    database:
      kind: database
      offers: [sqlite, postgres, mariadb, external]
      default: sqlite
      env:
        type: TODO_DB_TYPE
        host: TODO_DB_HOST
        user: TODO_DB_USER
        password: TODO_DB_PASSWORD
        name: TODO_DB_NAME
      types: { mariadb: mysql }
    search:
      label: Search
      default: "off"
      options:
        "off": { label: "Off" }
        "on":  { label: "On", profile: search, env: { TODO_SEARCH: "true" } }
services:
  todo:
    image: ghcr.io/daemonless/todo:latest
    environment:
      - PUID=1000
      - TODO_DB_TYPE=${TODO_DB_TYPE:-sqlite}
      - TODO_DB_HOST=${TODO_DB_HOST:-}
      - TODO_DB_USER=${TODO_DB_USER:-}
      - TODO_DB_PASSWORD=${TODO_DB_PASSWORD:-}
      - TODO_DB_NAME=${TODO_DB_NAME:-}
      - TODO_SEARCH=${TODO_SEARCH:-false}
    ports:
      - "3456:3456"
  meili:
    # search, only when asked for
    image: ghcr.io/daemonless/meilisearch:latest
    profiles: [search]
"""

CHOICES_ENV = "TZ=UTC\nTODO_DB_TYPE=sqlite\n"


def _combo(ctx, **picks):
    """The combination answering the given choices as picked, the rest default."""
    for cb in ctx["combos"]:
        sel = {s["choice"]: s["option"] for s in cb["selections"]}
        if all(sel[k] == v for k, v in picks.items()) and all(s["default"] for s in cb["selections"] if s["choice"] not in picks):
            return cb
    raise AssertionError(f"no combination for {picks}")


class TestStackChoices(unittest.TestCase):
    def _render(self, tmp: Path):
        (tmp / "compose.yaml").write_text(CHOICES_COMPOSE)
        (tmp / "example.env").write_text(CHOICES_ENV)
        (tmp / "Containerfile.j2").write_text(CONTAINERFILE_J2)
        with _chdir(tmp):
            cfg = dbuild_config.load(tmp)
            ctx = docs._enrich_metadata(cfg, None)
            outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), tmp)
        # Nothing but the README is written for choices; the combinations'
        # files live in the context, keyed by name here for the asserts.
        self.assertEqual([k for k in outputs if k.startswith(("compose.", "example."))], [])
        for cb in ctx["combos"]:
            outputs[cb["compose_file"]] = cb["compose_text"]
            outputs[cb["env_file"]] = cb["example_env"]
        return outputs, errors

    def test_database_services_come_from_dbuild(self):
        with tempfile.TemporaryDirectory() as d:
            outputs, errors = self._render(Path(d))
        self.assertEqual(errors, [])
        pg = outputs["compose.database-postgres.yaml"]
        self.assertIn("  postgres:\n    image: ghcr.io/daemonless/postgres:17", pg)
        self.assertIn("POSTGRES_PASSWORD=${TODO_DB_PASSWORD}", pg, "the supplied service reads the app's own variables")
        self.assertIn('"${DATABASE_LOCATION}:/var/lib/postgresql/data"', pg)
        self.assertIn("  todo:\n    depends_on: [postgres]", pg, "the app waits for the database")
        self.assertNotIn("meili", pg, "another choice's profiled service stays out")
        self.assertNotIn("profiles", pg)
        mdb = outputs["compose.database-mariadb.yaml"]
        self.assertIn("MYSQL_ROOT_PASSWORD=${TODO_DB_PASSWORD}", mdb)
        self.assertNotIn("compose.database-sqlite.yaml", outputs, "the default is the compose as it stands")
        ext = outputs["compose.database-external.yaml"]
        self.assertNotIn("postgres:", ext.split("services:")[1])

    def test_env_applied_in_the_apps_words(self):
        with tempfile.TemporaryDirectory() as d:
            outputs, _ = self._render(Path(d))
        pg = outputs["example.database-postgres.env"]
        self.assertIn("TODO_DB_TYPE=postgres", pg)
        self.assertNotIn("TODO_DB_TYPE=sqlite", pg, "a key already there is replaced, not doubled")
        self.assertIn("TODO_DB_HOST=postgres", pg)
        self.assertIn("TODO_DB_PASSWORD=  # set one", pg)
        self.assertIn("DATABASE_LOCATION=/containers/todo/postgres", pg)
        self.assertIn("TODO_DB_TYPE=mysql", outputs["example.database-mariadb.env"], "types: maps the engine to the app's word")
        ext = outputs["example.database-external.env"]
        self.assertIn("TODO_DB_TYPE=  # Kind: postgres | mysql", ext)
        self.assertIn("TODO_DB_PASSWORD=  # Password", ext)

    def test_you_get_names_what_runs_and_where_data_lands(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(CHOICES_COMPOSE)
            (t / "example.env").write_text(CHOICES_ENV)
            (t / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(t):
                ctx = docs._enrich_metadata(dbuild_config.load(t), None)
        pg = _combo(ctx, database="postgres")
        self.assertEqual([(p["name"], p["kind"]) for p in pg["parts"]], [("todo", "app"), ("postgres", "db")])
        self.assertEqual(pg["parts"][1]["image"], "postgres:17")
        self.assertTrue(pg["jails"][1]["name"].endswith("_postgres"), pg["jails"])  # <image>_postgres
        self.assertIn("/containers/todo/postgres", pg["folders"])
        ext = _combo(ctx, database="external")
        self.assertEqual(ext["parts"][-1]["kind"], "none")
        both = _combo(ctx, database="postgres", search="on")
        self.assertIn("  meili:", both["compose_text"], "two choices answered at once, in one file")
        self.assertIn("  postgres:", both["compose_text"])
        self.assertEqual(both["compose_file"], "compose.database-postgres.search-on.yaml")

    def test_a_part_choice_switches_a_profile(self):
        with tempfile.TemporaryDirectory() as d:
            outputs, _ = self._render(Path(d))
        on = outputs["compose.search-on.yaml"]
        self.assertIn("  meili:", on)
        self.assertIn("# search, only when asked for", on, "comments survive flattening")
        self.assertNotIn("profiles", on)
        self.assertIn("TODO_SEARCH=true", outputs["example.search-on.env"])

    def test_readme_has_a_section_per_option_default_first(self):
        with tempfile.TemporaryDirectory() as d:
            outputs, _ = self._render(Path(d))
        readme = outputs["README.md"]
        i_sql, i_pg, i_ext = (readme.index(h) for h in ("#### SQLite, Off (default)", "#### PostgreSQL, Off", "#### Your own, Off"))
        self.assertTrue(i_sql < i_pg < i_ext)
        self.assertIn("fill in Kind, Host, User, Password, Database", readme)

    def test_lint_catches_the_wiring_mistakes(self):
        import yaml as _yaml

        from dbuild import choices as choices_mod
        data = _yaml.safe_load(CHOICES_COMPOSE)
        ch = data["x-daemonless"]["choices"]
        ch["search"]["default"] = "on"
        ch["database"]["offers"].append("oracle")
        ch["database"]["env"]["port"] = "TODO_DB_PORT"      # not in the app's environment
        ch["search"]["options"]["on"]["profile"] = "nothing"
        errs = choices_mod.validate(choices_mod.parse(data["x-daemonless"], data), data)
        self.assertTrue(any("switches a service on" in e for e in errs), errs)
        self.assertTrue(any("offers 'oracle'" in e for e in errs), errs)
        self.assertTrue(any("TODO_DB_PORT is not in todo's environment" in e for e in errs), errs)
        self.assertTrue(any("no service carries profiles: [nothing]" in e for e in errs), errs)

    def test_director_per_option_from_the_same_engine_table(self):
        with tempfile.TemporaryDirectory() as d:
            # appjail on, so the README carries a Director per option
            (Path(d) / ".daemonless").mkdir()
            compose = CHOICES_COMPOSE.replace('  user: "bsd"\n', '  user: "bsd"\n  appjail: {}\n')
            (Path(d) / "compose.yaml").write_text(compose)
            (Path(d) / "example.env").write_text(CHOICES_ENV)
            (Path(d) / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(Path(d)):
                cfg = dbuild_config.load(Path(d))
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), Path(d))
        self.assertEqual(errors, [])
        readme = outputs["README.md"]
        aj = readme[readme.index("### AppJail Director"):]
        pg = aj[aj.index("#### PostgreSQL, Off"):aj.index("#### MariaDB, Off")]
        self.assertIn("  postgres:\n    name: todo_postgres\n    priority: 10", pg, "named as the compose service, the jail app-prefixed, starting first")
        self.assertIn("POSTGRES_PASSWORD: !ENV '${TODO_DB_PASSWORD}'", pg, "reads the app's own variables")
        self.assertIn("TODO_DB_HOST=todo_postgres", pg, "the host is the jail's name")
        self.assertIn("template: !ENV '${PWD}/postgres-template.conf'", pg)
        self.assertIn("sysvshm: new", pg, "the jail template PostgreSQL needs ships with it")
        self.assertIn("device: !ENV '${DATABASE_LOCATION}'", pg)
        self.assertNotIn("- DATABASE_LOCATION: !ENV", pg, "a device variable is not handed to the app's jail")
        sq = aj[aj.index("#### SQLite, Off (default)"):aj.index("#### PostgreSQL, Off")]
        self.assertNotIn("postgres", sq)


# ── A stack with an authored director and part choices (immich-shaped) ──

STACK_COMPOSE = """\
name: photos
x-daemonless:
  title: "Photos"
  description: "A photo stack."
  category: "Photos & Media"
  icon: ":test:"
  upstream_url: "https://example.com"
  user: "bsd"
  type: stack
  choices:
    machine_learning:
      label: Machine learning
      doc: Faces and search. Needs memory.
      default: "on"
      options:
        "on":  { label: "On" }
        "off": { label: "Off", drop: [ml], env: { ML_ENABLED: "false" } }
    public_proxy:
      label: Public sharing
      default: "off"
      options:
        "off": { label: "Off" }
        "on":  { label: "On", profile: proxy }
  docs:
    services:
      server: "Web UI and API"
      ml: "Faces and search"
      proxy: "Public links"
    env:
      DB_PASSWORD: "Database password"
  appjail:
    depends_on:
      - name: db
        template: db-template.conf
    director:
      options:
        - alias:
      services:
        server:
          name: photos_server
          priority: 100
          options:
            - from: ghcr.io/daemonless/photos-server:latest
          oci:
            environment:
              - ML_ENABLED: "!ENV '${ML_ENABLED}'"
          volumes:
            - data: /data
        ml:
          name: photos_ml
          options:
            - from: ghcr.io/daemonless/photos-ml:latest
          volumes:
            - cache: /cache
        proxy:
          name: photos_proxy
          options:
            - from: ghcr.io/daemonless/photos-proxy:latest
        db:
          name: photos_db
          options:
            - from: ghcr.io/daemonless/postgres:17
            - template: "!ENV '${PWD}/db-template.conf'"
      volumes:
        data:
          device: "!ENV '${UPLOAD_LOCATION}'"
        cache:
          device: "!ENV '${CACHE_LOCATION}'"
services:
  server:
    image: ghcr.io/daemonless/photos-server:latest
    network_mode: host
    environment:
      ML_ENABLED: ${ML_ENABLED:-true}
    depends_on:
      - db
      - ml
    volumes:
      - ${UPLOAD_LOCATION}:/data
  ml:
    image: ghcr.io/daemonless/photos-ml:latest
    network_mode: host
    volumes:
      - ${CACHE_LOCATION}:/cache
  proxy:
    image: ghcr.io/daemonless/photos-proxy:latest
    network_mode: host
    profiles: [proxy]
  db:
    image: ghcr.io/daemonless/postgres:17
    network_mode: host
    environment:
      POSTGRES_PASSWORD: ${DB_PASSWORD}
"""

STACK_ENV = "UPLOAD_LOCATION=/containers/photos/library\nCACHE_LOCATION=/containers/photos/cache\nDB_PASSWORD=change-me\n"


class TestStackWithAuthoredDirector(unittest.TestCase):
    def _render(self, tmp: Path):
        (tmp / "compose.yaml").write_text(STACK_COMPOSE)
        (tmp / "example.env").write_text(STACK_ENV)
        (tmp / "db-template.conf").write_text("sysvshm: new\n")
        with _chdir(tmp):
            cfg = dbuild_config.load(tmp)
            ctx = docs._enrich_metadata(cfg, None)
            outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), tmp)
        self.assertEqual([k for k in outputs if k.startswith(("compose.", "example."))], [], "choices write nothing to disk")
        for cb in ctx["combos"]:
            outputs[cb["compose_file"]] = cb["compose_text"]
            outputs[cb["env_file"]] = cb["example_env"]
        return ctx, outputs, errors

    def test_a_part_can_be_dropped_and_depends_on_follows(self):
        with tempfile.TemporaryDirectory() as d:
            _, outputs, errors = self._render(Path(d))
        self.assertEqual(errors, [])
        off = outputs["compose.machine_learning-off.yaml"]
        self.assertNotIn("\n  ml:", off)
        self.assertIn("    depends_on:\n      - db\n", off, "the dropped service left the others' depends_on")
        self.assertNotIn("- ml", off)
        self.assertIn("ML_ENABLED=false", outputs["example.machine_learning-off.env"])
        on = outputs["compose.public_proxy-on.yaml"]
        self.assertIn("\n  proxy:", on)
        self.assertNotIn("profiles", on)

    def test_authored_director_is_sliced_per_option(self):
        with tempfile.TemporaryDirectory() as d:
            ctx, _, _ = self._render(Path(d))
        off = _combo(ctx, machine_learning="off")
        self.assertNotIn("photos_ml", off["director_text"])
        self.assertNotIn("cache:", off["director_text"], "a volume only the dropped jail used is gone too")
        self.assertIn("photos_db", off["director_text"])
        self.assertIn("ML_ENABLED=false", off["director_env_text"])
        on = _combo(ctx, machine_learning="on")
        self.assertIn("photos_ml", on["director_text"])
        both = _combo(ctx, machine_learning="off", public_proxy="on")
        self.assertEqual([j["name"] for j in both["jails"]], ["photos_server", "photos_proxy", "photos_db"])
        self.assertNotIn("photos_proxy", on["director_text"], "a profiled jail is out unless its option is picked")
        self.assertEqual([j["name"] for j in off["jails"]], ["photos_server", "photos_db"])
        self.assertIn("priority: 100", ctx["director_override_text"], "the author's director, verbatim, for the stack")
        self.assertEqual(ctx["sidecar_templates"][0]["file"], "db-template.conf")

    def test_readme_has_parts_and_the_authored_director(self):
        with tempfile.TemporaryDirectory() as d:
            _, outputs, _ = self._render(Path(d))
        readme = outputs["README.md"]
        self.assertIn("## Parts", readme)
        self.assertIn("| **ml** | `ghcr.io/daemonless/photos-ml:latest` | Faces and search |", readme)
        self.assertIn("| **proxy** | `ghcr.io/daemonless/photos-proxy:latest` | Public links (with proxy) |", readme)
        self.assertNotIn("## Version Tags", readme, "a stack has no tags of its own")
        aj = readme[readme.index("### AppJail Director"):]
        self.assertIn("priority: 100", aj)
        self.assertIn("**db-template.conf**", aj)
        self.assertIn("sysvshm: new", aj)

    def test_a_stack_without_a_director_gets_no_appjail_section(self):
        compose = STACK_COMPOSE[:STACK_COMPOSE.index("  appjail:\n")] + "  appjail: true\n" + STACK_COMPOSE[STACK_COMPOSE.index("\nservices:\n") + 1:]
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(compose)
            (t / "example.env").write_text(STACK_ENV)
            with _chdir(t):
                cfg = dbuild_config.load(t)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), t)
                site = docs._get_jinja_env(t).get_template("README.mkdocs.j2").render(dict(docs._enrich_metadata(cfg), render_mode="mkdocs"))
        self.assertEqual(errors, [])
        self.assertNotIn("### AppJail Director", outputs["README.md"], "no single-image director for a stack")
        self.assertNotIn(":appjail-appjail: AppJail", site)

    def test_the_line_resolves_tags_and_skips_the_clock_mount(self):
        compose = STACK_COMPOSE.replace("    image: ghcr.io/daemonless/photos-server:latest\n    network_mode: host\n",
                                        "    image: ghcr.io/daemonless/photos-server:${TAG:-latest}\n    network_mode: host\n", 1)
        compose = compose.replace("      - ${UPLOAD_LOCATION}:/data\n", "      - ${UPLOAD_LOCATION}:/data\n      - /etc/localtime:/etc/localtime:ro\n")
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(compose)
            (t / "example.env").write_text(STACK_ENV)
            (t / "db-template.conf").write_text("sysvshm: new\n")
            with _chdir(t):
                ctx = docs._enrich_metadata(dbuild_config.load(t), None)
        on = ctx["combos"][0]
        self.assertTrue(on["default"])
        self.assertEqual(on["parts"][0]["image"], "photos-server:latest", "the compose fallback resolves")
        self.assertEqual(on["folders"], ["/containers/photos/library", "/containers/photos/cache"])

    def test_bundle_on_disk_is_the_default_answer(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(STACK_COMPOSE)
            (t / "example.env").write_text(STACK_ENV)
            (t / "db-template.conf").write_text("sysvshm: new\n")
            with _chdir(t):
                cfg = dbuild_config.load(t)
                docs.generate_appjail_files(cfg, t / "bundle")
            director = (t / "bundle" / "appjail-director.yml").read_text()
        self.assertIn("photos_ml", director, "a part on by default is in")
        self.assertNotIn("photos_proxy", director, "a part behind a profile is out of the default bundle")
        self.assertIn("photos_db", director)

    def test_choices_for_fjord(self):
        from dbuild import choices as choices_mod
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(STACK_COMPOSE)
            (t / "example.env").write_text(STACK_ENV)
            with _chdir(t):
                cfg = dbuild_config.load(t)
                data = choices_mod.to_fjord(cfg.metadata.choices, cfg.compose_text, cfg.compose_data)
        ml, proxy = data["choices"]
        off = next(o for o in ml["options"] if o["id"] == "off")
        self.assertEqual(off["drop"], ["ml"])
        self.assertEqual(off["env"], {"ML_ENABLED": "false"})
        on = next(o for o in proxy["options"] if o["id"] == "on")
        self.assertTrue(on["services"].startswith("  proxy:\n    image: ghcr.io/daemonless/photos-proxy:latest\n"), on["services"])
        self.assertNotIn("profiles", on["services"], "the profile line is dbuild's business, not the consumer's")

    def test_choices_for_fjord_database_kind(self):
        from dbuild import choices as choices_mod
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(CHOICES_COMPOSE)
            (t / "example.env").write_text(CHOICES_ENV)
            (t / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(t):
                cfg = dbuild_config.load(t)
                data = choices_mod.to_fjord(cfg.metadata.choices, cfg.compose_text, cfg.compose_data)
        db = data["choices"][0]
        pg = next(o for o in db["options"] if o["id"] == "postgres")
        self.assertIn("  postgres:\n    image: ghcr.io/daemonless/postgres:17", pg["services"])
        self.assertEqual(pg["depends_on"], {"todo": ["postgres"]})
        self.assertEqual(pg["secrets"], ["TODO_DB_PASSWORD"])
        self.assertEqual(pg["defaults"]["DATABASE_LOCATION"], "{{base}}/{{stack}}/postgres", "the folder follows the stack, not the app")
        # The host variable names the service on a compose network; fjord
        # needs the map to say 127.0.0.1 when the stack is on host networking.
        self.assertEqual(pg["hostnames"], {"postgres": "TODO_DB_HOST"})
        self.assertEqual(pg["env"]["TODO_DB_HOST"], "postgres")
        ext = next(o for o in db["options"] if o["id"] == "external")
        self.assertEqual([a["name"] for a in ext["ask"]][:2], ["TODO_DB_TYPE", "TODO_DB_HOST"])


class TestDirectorEnvUnquote(unittest.TestCase):
    """An !ENV value written as a string comes out as the tag, wherever its
    ${VAR} sits: immich's ML URL starts with http:// and stayed a quoted
    string, so the jail got the literal text "!ENV 'http://...'"."""

    def test_unquotes_a_variable_inside_a_value(self):
        from dbuild.docs import _render_director_override
        body = _render_director_override({"services": {"server": {"oci": {"environment": [
            {"ML_URL": "!ENV 'http://${ML_HOST:127.0.0.1}:3003'"},
            {"DB_HOST": "!ENV '${DB_HOST:127.0.0.1}'"},
            {"PLAIN": "no variable here"},
        ]}}}})
        self.assertIn("ML_URL: !ENV 'http://${ML_HOST:127.0.0.1}:3003'", body)
        self.assertIn("DB_HOST: !ENV '${DB_HOST:127.0.0.1}'", body)
        self.assertNotIn("'!ENV", body)
        self.assertIn("PLAIN: no variable here", body)


class TestHostNetworkDirectorExpose(unittest.TestCase):
    """A director on the host's stack (alias, ip4_inherit) cannot carry
    expose: appjail refuses it without a virtualnet. woodpecker's README
    director failed `appjail-director up` (2026-10-11). The deploy bundle
    keeps them for fjord, which moves the jails onto networks."""

    COMPOSE = (
        "name: app\n"
        "x-daemonless:\n"
        '  title: "App"\n'
        '  description: "An app on the host network."\n'
        '  category: "Development"\n'
        '  user: "bsd"\n'
        "  appjail:\n"
        "    director:\n"
        "      options:\n"
        "        - alias:\n"
        "        - ip4_inherit:\n"
        "services:\n"
        "  app:\n"
        "    image: ghcr.io/daemonless/app:latest\n"
        "    ports:\n"
        "      - 8000:8000\n"
    )

    def test_readme_has_no_expose_bundle_keeps_it(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".daemonless").mkdir()
            (repo / "compose.yaml").write_text(self.COMPOSE)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)
                docs.generate_appjail_files(cfg, repo / "bundle")
            bundle = (repo / "bundle" / "appjail-director.yml").read_text()
        self.assertEqual(errors, [])
        aj = outputs["README.md"].split("### AppJail Director", 1)[1]
        self.assertIn("ip4_inherit", aj)
        self.assertNotIn("expose:", aj, "no expose next to ip4_inherit")
        self.assertIn("expose:", bundle, "the deploy bundle keeps them for fjord")


class TestCliWrappers(unittest.TestCase):
    """x-daemonless.cli: the CLIs get wrappers in the final stage."""

    def _render(self, cli_yaml: str):
        compose = COMPOSE_YAML.format(name="chat").replace(
            '  user: "bsd"\n', '  user: "bsd"\n' + cli_yaml)
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".daemonless").mkdir()
            (repo / "compose.yaml").write_text(compose)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            (repo / "Containerfile.pkg.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)
        self.assertEqual(errors, [])
        return outputs

    def test_declared_clis_are_wrapped_last(self):
        outputs = self._render("  cli: [thelounge, occ]\n")
        for name in ("Containerfile", "Containerfile.pkg"):
            cf = outputs[name]
            self.assertTrue(cf.endswith("RUN daemonless-cli --install thelounge occ\n"), cf)

    def test_no_cli_leaves_the_containerfile_alone(self):
        outputs = self._render("")
        self.assertNotIn("daemonless-cli", outputs["Containerfile"])

    def test_a_command_line_is_not_wrapped(self):
        outputs = self._render("  cli: [thelounge, 'php occ']\n")
        self.assertIn("RUN daemonless-cli --install thelounge\n", outputs["Containerfile"],
                      "'php occ' would wrap php itself; lint reports it")


def _toggles_compose(n: int) -> str:
    """A stack of n apps, each a choice that keeps it or drops it."""
    choices = "".join(f"""\
    app{i}:
      label: App{i}
      doc: App number {i}.
      default: "on"
      options:
        "on": {{ label: "Included" }}
        "off": {{ label: "Left out", drop: [app{i}] }}
""" for i in range(n))
    services = "".join(f"""\
  app{i}:
    image: ghcr.io/daemonless/app{i}:latest
    ports:
      - "{8080 + i}:80"
""" for i in range(n))
    return f"""\
name: suite
x-daemonless:
  title: "Suite"
  description: "Some apps."
  category: "Utilities"
  icon: ":test:"
  upstream_url: "https://example.com"
  user: "bsd"
  choices:
{choices}services:
{services}"""


class TestChoiceCap(unittest.TestCase):
    """Each combination is a full set of files on the page: past MAX_COMBOS
    the docs show the defaults, not 2^n copies."""

    def _ctx(self, n: int):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "compose.yaml").write_text(_toggles_compose(n))
            (tmp / "example.env").write_text("TZ=UTC\n")
            (tmp / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(tmp):
                cfg = dbuild_config.load(tmp)
                ctx = docs._enrich_metadata(cfg, None)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), tmp)
        return ctx, outputs, errors

    def test_under_the_cap_every_combination_is_listed(self):
        ctx, _, errors = self._ctx(4)
        self.assertEqual(errors, [])
        self.assertEqual(len(ctx["combos"]), 16)
        self.assertEqual(ctx["choices_capped"], {"podman": "", "appjail": ""})

    def test_past_the_cap_the_readme_shows_the_defaults(self):
        ctx, outputs, errors = self._ctx(10)
        self.assertEqual(errors, [])
        self.assertEqual(ctx["choices_mode"], "merged")
        self.assertEqual(len(ctx["combos"]), 1, "the README needs the default alone")
        self.assertEqual(len(ctx["all_combos"]()), 1024, "the site merges them all")
        self.assertIn("app9:", ctx["combos"][0]["compose_text"], "the default runs every app")
        readme = outputs["README.md"]
        self.assertIn("To leave one out, delete its service from `compose.yaml`.", readme)
        self.assertNotIn("Left out", readme.split("### Podman Compose", 1)[1].split("###", 1)[0],
                         "no heading per combination")
        self.assertLess(len(readme), 50_000)

    def test_the_site_merges_them_into_one_block(self):
        import jinja2

        ctx, _, _ = self._ctx(10)
        env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(Path(docs.__file__).parent / "templates")))
        page = env.get_template("README.mkdocs.j2").render(dict(ctx, render_mode="mkdocs"))
        self.assertEqual(page.count('class="deploy-merged"'), 2, "one per runtime")
        self.assertLessEqual(page.count('class="deploy-combo"'), 2, "at most all-off, kept whole")
        self.assertEqual(page.count('class="toggle"'), 20, "ten switches per runtime")
        self.assertLess(len(page), 120_000)

    def test_sixteen_toggle_suite_merges_in_linear_samples(self):
        import jinja2

        ctx, _, errors = self._ctx(16)
        self.assertEqual(errors, [])
        self.assertEqual(ctx["choices_mode"], "merged")
        self.assertLess(len(ctx["all_combos"]()), 40, "O(N) sample instead of 2^16 = 65536")
        env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(Path(docs.__file__).parent / "templates")))
        page = env.get_template("README.mkdocs.j2").render(dict(ctx, render_mode="mkdocs"))
        self.assertEqual(page.count('class="deploy-merged"'), 2, "one per runtime")
        self.assertEqual(page.count('class="toggle"'), 32, "sixteen switches per runtime")

    def test_past_the_merge_limit_defaults_only(self):
        ctx, _, errors = self._ctx(65)
        self.assertEqual(errors, [])
        self.assertEqual(ctx["choices_mode"], "capped")
        self.assertEqual(len(ctx["combos"]), 1)


class TestSiteAlerts(unittest.TestCase):
    def test_github_alert_becomes_an_admonition(self):
        md = "intro\n\n> [!WARNING]\n> **Careful.** It breaks.\n>\n> Keep a backup.\n\nafter\n"
        self.assertEqual(docs._site_alerts(md),
                         "intro\n\n!!! warning\n\n    **Careful.** It breaks.\n\n    Keep a backup.\n\nafter\n")

    def test_a_plain_quote_is_left_alone(self):
        md = "> Just a quote.\n"
        self.assertEqual(docs._site_alerts(md), md)

    def test_important_and_caution_keep_their_word(self):
        self.assertTrue(docs._site_alerts("> [!IMPORTANT]\n> x\n").startswith('!!! info "Important"\n'))
        self.assertTrue(docs._site_alerts("> [!CAUTION]\n> x\n").startswith('!!! danger "Caution"\n'))


class TestNoEnvStep(unittest.TestCase):
    def test_a_combination_without_env_has_no_env_step(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "compose.yaml").write_text(_toggles_compose(2))
            (tmp / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(tmp):
                cfg = dbuild_config.load(tmp)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), tmp)
        self.assertEqual(errors, [])
        podman = outputs["README.md"].split("### Podman Compose", 1)[1].split("### AppJail", 1)[0]
        self.assertNotIn("Save as `.env`", podman, "no .env to fill in")
        self.assertIn("Save as `compose.yaml`:", podman)


class TestAccessLine(unittest.TestCase):
    def test_access_is_from_another_machine_not_localhost(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / ".daemonless").mkdir()
            (repo / ".daemonless" / "config.yaml").write_text("cit:\n  mode: health\n")
            (repo / "compose.yaml").write_text(
                "x-daemonless:\n"
                "  title: \"Web\"\n"
                "  description: \"A web app.\"\n"
                "  category: \"Utilities\"\n"
                "  upstream_url: \"https://example.com\"\n"
                "services:\n"
                "  web:\n"
                "    image: ghcr.io/daemonless/web:latest\n"
                "    ports:\n"
                "      - \"8080:8080\"\n"
            )
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)
        self.assertEqual(errors, [])
        readme = outputs["README.md"]
        self.assertIn("Open `http://<server>:8080` from another machine", readme)
        self.assertNotIn("http://localhost:", readme)


class TestAppjailBundleCfgRootAndZipFilename(unittest.TestCase):
    def test_deploy_bundle_env_and_mkdocs_zip_filename(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "radarr"
            (repo / ".daemonless").mkdir(parents=True)
            compose = (
                COMPOSE_YAML.format(name="radarr").replace("  docs: manual\n", "  appjail: true\n")
                + "    volumes:\n      - /path/to/containers/radarr:/config\n"
            )
            (repo / "compose.yaml").write_text(compose)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                docs.generate_appjail_files(cfg, repo / "bundle")
                env = docs._get_jinja_env(repo)
                ctx = docs._enrich_metadata(cfg)
                mkdocs = env.get_template("README.mkdocs.j2").render(dict(ctx, render_mode="mkdocs"))
            env_text = (repo / "bundle" / ".env").read_text()
        self.assertIn("RADARR_CONFIG_PATH=/containers/radarr", env_text)
        self.assertNotIn("RADARR_CONFIG_PATH=/radarr", env_text)
        self.assertIn('data-zip-filename="appjail-director.yml"', mkdocs)
        self.assertNotIn('data-zip-filename="appjail-director.yaml"', mkdocs)


# ── Choices limited to a runtime ───────────────────────────────────────

# search only on podman: AppJail shows the database row alone.
RUNTIME_COMPOSE = CHOICES_COMPOSE.replace(
    "    search:\n      label: Search\n",
    "    search:\n      label: Search\n      runtimes: [podman]\n", 1)


class TestChoiceRuntimes(unittest.TestCase):
    def _load(self, t: Path):
        (t / "compose.yaml").write_text(RUNTIME_COMPOSE)
        (t / "example.env").write_text(CHOICES_ENV)
        (t / "Containerfile.j2").write_text(CONTAINERFILE_J2)
        return dbuild_config.load(t)

    def test_parsed_and_linted(self):
        import yaml as _yaml

        from dbuild import choices as choices_mod
        data = _yaml.safe_load(RUNTIME_COMPOSE)
        cs = {c.id: c for c in choices_mod.parse(data["x-daemonless"], data)}
        self.assertTrue(cs["search"].applies("podman"))
        self.assertFalse(cs["search"].applies("appjail"))
        self.assertTrue(cs["database"].applies("appjail"), "no runtimes: every runtime")
        self.assertEqual(choices_mod.validate(list(cs.values()), data), [])
        data["x-daemonless"]["choices"]["search"]["runtimes"] = ["docker"]
        errs = choices_mod.validate(choices_mod.parse(data["x-daemonless"], data), data)
        self.assertTrue(any("runtimes: 'docker' is not a runtime" in e for e in errs), errs)

    def test_catalog_carries_runtimes_only_when_set(self):
        from dbuild import choices as choices_mod
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            with _chdir(t):
                cfg = self._load(t)
                out = {c["id"]: c for c in choices_mod.to_fjord(cfg.metadata.choices, cfg.compose_text, cfg.compose_data)["choices"]}
        self.assertEqual(out["search"]["runtimes"], ["podman"])
        self.assertNotIn("runtimes", out["database"])

    def test_appjail_lists_only_combinations_at_the_hidden_default(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            with _chdir(t):
                cfg = self._load(t)
                ctx = docs._enrich_metadata(cfg, None)
                site = docs._get_jinja_env(t).get_template("README.mkdocs.j2").render(dict(ctx, render_mode="mkdocs"))
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), t)
        self.assertEqual(errors, [])
        on = _combo(ctx, search="on")
        self.assertEqual(on["runtimes"], ["podman"])
        self.assertEqual(_combo(ctx, database="postgres")["runtimes"], ["podman", "appjail"])
        self.assertEqual(_combo(ctx, database="postgres")["labels"]["appjail"], "PostgreSQL")
        podman, appjail = site.split(':appjail-appjail: AppJail', 1)
        self.assertIn('data-choice="search"', podman)
        self.assertIn('data-key="database=sqlite;search=on"', podman)
        self.assertNotIn('data-choice="search"', appjail, "no row for a podman-only choice")
        self.assertNotIn("search=", appjail, "keys built from the form's own rows")
        self.assertIn('data-key="database=postgres"', appjail)
        readme_aj = outputs["README.md"].split("### AppJail Director", 1)[1]
        self.assertIn("#### PostgreSQL\n", readme_aj)
        self.assertNotIn(", On", readme_aj)
        self.assertNotIn(", Off", readme_aj)
        self.assertIn("#### SQLite, On\n", outputs["README.md"].split("### AppJail Director", 1)[0])

    def test_a_form_with_no_choices_for_the_runtime_is_just_the_files(self):
        compose = RUNTIME_COMPOSE.replace("      kind: database\n", "      kind: database\n      runtimes: [podman]\n", 1)
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(compose)
            (t / "example.env").write_text(CHOICES_ENV)
            (t / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(t):
                cfg = dbuild_config.load(t)
                site = docs._get_jinja_env(t).get_template("README.mkdocs.j2").render(dict(docs._enrich_metadata(cfg), render_mode="mkdocs"))
        appjail = site.split(':appjail-appjail: AppJail', 1)[1]
        self.assertNotIn('class="deploy-choices"', appjail)
        self.assertNotIn("deploy-combo", appjail)
        self.assertIn("appjail-director.yml", appjail)


    def test_an_appjail_only_choice_leaves_podman_alone(self):
        compose = CHOICES_COMPOSE.replace("    search:\n      label: Search\n",
                                          "    search:\n      label: Search\n      runtimes: [appjail]\n", 1)
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(compose)
            (t / "example.env").write_text(CHOICES_ENV)
            (t / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(t):
                cfg = dbuild_config.load(t)
                site = docs._get_jinja_env(t).get_template("README.mkdocs.j2").render(dict(docs._enrich_metadata(cfg), render_mode="mkdocs"))
                outputs, _ = docs.render_generated(cfg, argparse.Namespace(community=None), t)
        podman, appjail = site.split(':appjail-appjail: AppJail', 1)
        self.assertNotIn('data-choice="search"', podman)
        self.assertNotIn("search=", podman)
        self.assertIn('data-choice="search"', appjail)
        readme_pm = outputs["README.md"].split("### Podman Compose", 1)[1].split("### AppJail Director", 1)[0]
        self.assertNotIn("**Search.**", readme_pm)
        self.assertIn("#### PostgreSQL\n", readme_pm)
        self.assertNotIn("compose.database-sqlite.search-on.yaml", site)

    def test_the_merged_form_leaves_out_the_hidden_choice(self):
        compose = _toggles_compose(6).replace("      label: App0\n", "      label: App0\n      runtimes: [podman]\n", 1)
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            (t / "compose.yaml").write_text(compose)
            (t / "example.env").write_text("TZ=UTC\n")
            (t / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            with _chdir(t):
                cfg = dbuild_config.load(t)
                ctx = docs._enrich_metadata(cfg, None)
                site = docs._get_jinja_env(t).get_template("README.mkdocs.j2").render(dict(ctx, render_mode="mkdocs"))
        self.assertEqual(ctx["choices_mode"], "merged")
        podman, appjail = site.split(':appjail-appjail: AppJail', 1)
        self.assertEqual(podman.count('class="deploy-merged"'), 1)
        self.assertEqual(appjail.count('class="deploy-merged"'), 1)
        self.assertIn('data-choice="app0"', podman)
        self.assertNotIn('data-choice="app0"', appjail)
        self.assertNotIn('app0', appjail.split('class="deploy-merged"', 1)[1].split("data-when=", 1)[1].split('"', 2)[1],
                         "the merge's conditions name only the form's own choices")
        for key in (m.split('"')[0] for m in appjail.split('data-key="')[1:]):
            self.assertNotIn("app0=", key)


class TestOperatorFirstAndFjordTab(unittest.TestCase):
    """Operator-First layout, fjord default tab, repo_dir isolation, and zero @PLACEHOLDER@ tokens."""

    def test_operator_first_order_and_fjord_default_tab(self):
        import re as _re

        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "radarr"
            (repo / ".daemonless" / "screenshots").mkdir(parents=True)
            (repo / ".daemonless" / "screenshots" / "ui.png").write_bytes(b"png")
            (repo / "Containerfile.j2").write_text("ARG BASE_VERSION=15.1-latest\n" + CONTAINERFILE_J2)
            (repo / ".daemonless" / "config.yaml").write_text(
                "build:\n  variants:\n    - tag: latest\n      default: true\n"
            )
            (repo / "compose.yaml").write_text(
                "name: radarr\n"
                "x-daemonless:\n"
                '  title: "Radarr"\n'
                '  description: "Movie manager."\n'
                '  category: "Media Automation"\n'
                '  icon: ":material-movie:"\n'
                '  upstream_url: "https://github.com/Radarr/Radarr"\n'
                '  user: "bsd"\n'
                "  appjail: {}\n"
                "services:\n"
                "  radarr:\n"
                "    image: ghcr.io/daemonless/radarr:latest\n"
                "    environment:\n"
                "      - PUID=1000\n"
                "      - TZ=UTC\n"
                "    volumes:\n"
                "      - /path/to/containers/radarr:/config\n"
                "    ports:\n"
                '      - "7878:7878"\n'
            )
            # Call _enrich_metadata from a DIFFERENT working directory via repo_dir!
            with tempfile.TemporaryDirectory() as outside, _chdir(Path(outside)):
                cfg = dbuild_config.load(repo)
                ctx = docs._enrich_metadata(cfg, repo_dir=repo)
                site = docs._get_jinja_env(repo).get_template("README.mkdocs.j2").render(
                    dict(ctx, render_mode="mkdocs")
                )
            with _chdir(repo):
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)

        self.assertEqual(errors, [])
        self.assertTrue(ctx["fjord_supported"])
        self.assertEqual(ctx["base_version"], "15.1")
        self.assertEqual(ctx["screenshots"], [".daemonless/screenshots/ui.png"])

        # Zero @PLACEHOLDER@ tokens on site output
        self.assertEqual(_re.findall(r"@[A-Z][A-Z0-9_]+@", site), [])
        self.assertIn('class="splide screenshot-carousel"', site)
        self.assertIn('class="deploy-customizer"', site)
        self.assertIn("## Deployment { #deployment data-search-exclude }", site)
        self.assertIn("## Version Tags { #version-tags data-search-exclude }", site)

        # Deployment tab order: Podman | AppJail | fjord | Bastille
        podman_pos = site.index('=== ":podman-podman: Podman"')
        appjail_pos = site.index('=== ":appjail-appjail: AppJail"')
        fjord_pos = site.index('=== ":fjord-fjord: fjord"')
        bastille_pos = site.index('=== ":bastille-bastille: Bastille"')
        self.assertLess(podman_pos, appjail_pos)
        self.assertLess(appjail_pos, fjord_pos)
        self.assertLess(fjord_pos, bastille_pos)
        self.assertIn("fjord install radarr", site)

        # Operator-First section order on both site and GitHub README
        self.assertLess(site.index("## Deployment"), site.index("## Parameters"))
        self.assertLess(site.index("## Parameters"), site.index("## Version Tags"))
        readme = outputs["README.md"]
        self.assertLess(readme.index("## Deployment"), readme.index("## Parameters"))
        self.assertLess(readme.index("## Parameters"), readme.index("## Version Tags"))
        self.assertLess(readme.index("### Podman Compose"), readme.index("### AppJail Director"))
        self.assertLess(readme.index("### AppJail Director"), readme.index("### Fjord"))
        self.assertLess(readme.index("### Fjord"), readme.index("### Bastille"))

    def test_fjord_exclude_suppresses_fjord_tab(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "sylve"
            (repo / ".daemonless").mkdir(parents=True)
            (repo / ".daemonless" / "config.yaml").write_text("fjord:\n  exclude: true\n")
            (repo / "compose.yaml").write_text(
                "name: sylve\n"
                "x-daemonless:\n"
                '  title: "Sylve"\n'
                '  description: "Hypervisor."\n'
                '  category: "Productivity & Docs"\n'
                '  upstream_url: "https://example.com"\n'
                '  user: "root"\n'
                "services:\n"
                "  sylve:\n"
                "    image: ghcr.io/daemonless/sylve:latest\n"
            )
            cfg = dbuild_config.load(repo)
            ctx = docs._enrich_metadata(cfg, repo_dir=repo)
            site = docs._get_jinja_env(repo).get_template("README.mkdocs.j2").render(
                dict(ctx, render_mode="mkdocs")
            )
        self.assertFalse(ctx["fjord_supported"])
        self.assertNotIn(":fjord-fjord:", site)

    def test_github_readme_omits_color_green_and_mkdocs_fence_attrs(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "myapp"
            (repo / ".daemonless").mkdir(parents=True)
            (repo / "example.env").write_text("PUID=1000\n")
            (repo / "compose.yaml").write_text(
                "name: myapp\n"
                "x-daemonless:\n"
                '  title: "MyApp"\n'
                '  description: "Test app."\n'
                '  category: "Utilities"\n'
                '  upstream_url: "https://example.com"\n'
                "  mlock: true\n"
                "services:\n"
                "  myapp:\n"
                "    image: ghcr.io/daemonless/myapp:latest\n"
                "    annotations:\n"
                '      org.freebsd.jail.allow.mlock: "true"\n'
            )
            cfg = dbuild_config.load(repo)
            ctx = docs._enrich_metadata(cfg, repo_dir=repo)
            ctx["compose_text"] = (repo / "compose.yaml").read_text()
            ctx["example_env"] = "PUID=1000\n"
            readme = docs._get_jinja_env(repo).get_template("README.j2").render(
                dict(ctx, render_mode="github")
            )
            site = docs._get_jinja_env(repo).get_template("README.mkdocs.j2").render(
                dict(ctx, render_mode="mkdocs")
            )
        self.assertNotIn("color=green", readme)
        self.assertIn("```env\n", readme)
        self.assertNotIn("data-zip-bundle", readme)
        self.assertIn("data-zip-bundle", site)
        self.assertNotIn("Built on `ghcr.io/daemonless/base`", site)
        self.assertIn("ocijail 0.6.0+", site)
        self.assertIn("/guides/jail-permissions/", site)

    def test_optional_empty_secret_does_not_render_placeholder(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "lldap"
            (repo / ".daemonless").mkdir(parents=True)
            (repo / "Containerfile.j2").write_text(
                'FROM ghcr.io/daemonless/base:15\n'
                'LABEL org.opencontainers.image.licenses="{{ license }}"\n'
            )
            (repo / "compose.yaml").write_text(
                "name: lldap\n"
                "x-daemonless:\n"
                '  title: "LLDAP"\n'
                '  description: "Light LDAP."\n'
                '  category: "Security"\n'
                '  license: "GPL-3.0-only"\n'
                "  appjail: true\n"
                "  docs:\n"
                "    env:\n"
                "      OPTIONAL_PASS:\n"
                '        desc: "Leave empty to auto-generate."\n'
                "        optional: true\n"
                "      REQUIRED_SECRET:\n"
                '        desc: "Required signing secret."\n'
                "services:\n"
                "  lldap:\n"
                "    image: ghcr.io/daemonless/lldap:latest\n"
                "    environment:\n"
                "      - OPTIONAL_PASS=\n"
                "      - REQUIRED_SECRET=\n"
                "    ports:\n"
                "      - 3890:3890\n"
                "      - 17170:17170\n"
            )
            (repo / ".daemonless" / "config.yaml").write_text("cit:\n  port: 17170\n")
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                outputs, errors = docs.render_generated(cfg, argparse.Namespace(community=None), repo)
                docs.generate_appjail_files(cfg, Path(d) / "out")
            env_text = (Path(d) / "out" / ".env").read_text()
            director = (Path(d) / "out" / "appjail-director.yml").read_text()
        self.assertEqual(errors, [])
        self.assertIn('org.opencontainers.image.licenses="GPL-3.0-only"', outputs["Containerfile"])
        self.assertIn("OPTIONAL_PASS=\n", env_text)
        self.assertNotIn("<OPTIONAL_PASS>", env_text)
        self.assertNotIn("<OPTIONAL_PASS>", outputs["README.md"])
        self.assertIn("REQUIRED_SECRET=<REQUIRED_SECRET>\n", env_text)
        self.assertIn("WEB_PORT=17170\n", env_text)
        self.assertIn("expose: '3890:3890 proto:tcp'", director)
        self.assertIn("expose: !ENV '${WEB_PORT}:17170 proto:tcp'", director)

    def test_appjail_web_port_override_and_false(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "api"
            (repo / ".daemonless").mkdir(parents=True)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            (repo / "compose.yaml").write_text(
                "name: api\n"
                "x-daemonless:\n"
                '  title: "API"\n'
                '  description: "API only."\n'
                '  category: "Utilities"\n'
                "  web_port: false\n"
                "  appjail: true\n"
                "services:\n"
                "  api:\n"
                "    image: ghcr.io/daemonless/api:latest\n"
                "    ports:\n"
                "      - 8010:8010\n"
            )
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                docs.generate_appjail_files(cfg, Path(d) / "out")
            env_text = (Path(d) / "out" / ".env").read_text()
            director = (Path(d) / "out" / "appjail-director.yml").read_text()
        self.assertNotIn("WEB_PORT=", env_text)
        self.assertNotIn("${WEB_PORT}", director)
        self.assertIn("expose: '8010:8010 proto:tcp'", director)

    def test_appjail_web_port_explicit_int_beats_first_port_and_cit(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "keycloak"
            (repo / ".daemonless").mkdir(parents=True)
            (repo / "Containerfile.j2").write_text(CONTAINERFILE_J2)
            (repo / "compose.yaml").write_text(
                "name: keycloak\n"
                "x-daemonless:\n"
                '  title: "Keycloak"\n'
                '  description: "Identity provider."\n'
                '  category: "Security"\n'
                "  web_port: 8080\n"
                "  appjail: true\n"
                "services:\n"
                "  keycloak:\n"
                "    image: ghcr.io/daemonless/keycloak:latest\n"
                "    ports:\n"
                "      - 9000:9000\n"
                "      - 8080:8080\n"
            )
            (repo / ".daemonless" / "config.yaml").write_text("cit:\n  port: 9000\n")
            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                docs.generate_appjail_files(cfg, Path(d) / "out")
            env_text = (Path(d) / "out" / ".env").read_text()
            director = (Path(d) / "out" / "appjail-director.yml").read_text()
        self.assertIn("WEB_PORT=8080\n", env_text)
        self.assertIn("expose: '9000:9000 proto:tcp'", director)
        self.assertIn("expose: !ENV '${WEB_PORT}:8080 proto:tcp'", director)
