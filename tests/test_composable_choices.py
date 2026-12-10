"""Unit tests for composable sibling app choices in dbuild.choices and dbuild.docs."""

from __future__ import annotations

import argparse
import contextlib
import os
import tempfile
import unittest
from pathlib import Path

from dbuild import appjail_choices, docs
from dbuild import choices as choices_mod
from dbuild import config as dbuild_config
from dbuild.lint import lint_repo


@contextlib.contextmanager
def _chdir(path: Path):
    prev = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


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


class TestComposableChoices(unittest.TestCase):
    """Tests for sibling ../<app>/compose.yaml resolution, default services, engines, and suite ports."""

    def test_one_service_default_postgres_from_sibling_catalog(self):
        """AppJail-makejails 1-service compose.sh shape: miniflux -> sibling postgres."""
        with tempfile.TemporaryDirectory() as d:
            wrk = Path(d)
            pg = wrk / "postgres"
            (pg / ".daemonless" / "appjail").mkdir(parents=True)
            (pg / ".daemonless" / "appjail" / "template.conf").write_text(
                "sysvshm: new\nmount.devfs\npersist\n"
            )
            (pg / "compose.yaml").write_text(
                "name: postgres\n"
                "x-daemonless:\n"
                '  title: "PostgreSQL"\n'
                '  category: "Databases"\n'
                '  icon: ":simple-postgresql:"\n'
                '  description: "PostgreSQL database."\n'
                '  upstream_url: "https://www.postgresql.org/"\n'
                "  appjail: true\n"
                "services:\n"
                "  postgres:\n"
                "    image: ghcr.io/appjail-makejails/postgres:15.1-19\n"
                "    ports:\n"
                '      - "5432:5432/tcp"\n'
                "    volumes:\n"
                "      - /containers/postgres/var_db_postgres:/var/db/postgres\n"
                "    environment:\n"
                '      POSTGRES_DB: ""\n'
                '      POSTGRES_USER: "postgres"\n'
                '      POSTGRES_PASSWORD: ""\n'
            )

            mf = wrk / "miniflux"
            mf.mkdir()
            (mf / "Containerfile").write_text("FROM scratch\n")
            (mf / "compose.yaml").write_text(
                "name: miniflux\n"
                "x-daemonless:\n"
                '  title: "Miniflux"\n'
                '  category: "Productivity & Docs"\n'
                '  icon: ":material-rss:"\n'
                '  description: "Minimalist feed reader."\n'
                '  upstream_url: "https://miniflux.app"\n'
                '  user: "bsd"\n'
                "  appjail: true\n"
                "  choices:\n"
                "    database:\n"
                "      kind: database\n"
                "      offers: [postgres, external]\n"
                "      default: postgres\n"
                "      env:\n"
                "        host: POSTGRES_HOST\n"
                "        user: POSTGRES_USER\n"
                "        password: POSTGRES_PASSWORD\n"
                "        name: POSTGRES_DB\n"
                "services:\n"
                "  miniflux:\n"
                "    image: ghcr.io/appjail-makejails/miniflux:15.1\n"
                "    ports:\n"
                '      - "8080:8080"\n'
                "    environment:\n"
                "      - POSTGRES_HOST=${POSTGRES_HOST:-postgres}\n"
                "      - POSTGRES_USER=${POSTGRES_USER:-miniflux}\n"
                "      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD}\n"
                "      - POSTGRES_DB=${POSTGRES_DB:-miniflux}\n"
                "      - DATABASE_URL=postgres://${POSTGRES_USER:-miniflux}:${POSTGRES_PASSWORD}@${POSTGRES_HOST:-postgres}:5432/${POSTGRES_DB:-miniflux}?sslmode=disable\n"
            )

            errors, _ = lint_repo(mf)
            self.assertEqual(errors, [])

            with _chdir(mf):
                cfg = dbuild_config.load(mf)
                fj = choices_mod.to_fjord(cfg.metadata.choices, cfg.compose_text, cfg.compose_data)
                fj = appjail_choices.merge_into(fj, appjail_choices.option_forms(cfg))

            db_choice = fj["choices"][0]
            self.assertEqual(db_choice["default"], "postgres")
            pg_opt = next(o for o in db_choice["options"] if o["id"] == "postgres")
            self.assertIn("ghcr.io/appjail-makejails/postgres:15.1-19", pg_opt["services"])
            self.assertIn("${DATABASE_LOCATION}:/var/db/postgres", pg_opt["services"])
            self.assertNotIn("5432:5432", pg_opt["services"])
            self.assertEqual(pg_opt["depends_on"], {"miniflux": ["postgres"]})
            self.assertEqual(pg_opt["secrets"], ["POSTGRES_PASSWORD"])
            self.assertEqual(pg_opt["hostnames"], {"postgres": "POSTGRES_HOST"})
            self.assertIn("appjail", pg_opt)
            self.assertIn("sysvshm: new", pg_opt["appjail"]["files"]["postgres-template.conf"])
            self.assertEqual(pg_opt["appjail"]["hostnames"], {"postgres": "POSTGRES_HOST"})

            ext_opt = next(o for o in db_choice["options"] if o["id"] == "external")
            self.assertEqual(ext_opt["services"], "")
            self.assertEqual(ext_opt["drop"], [])

    def test_dbuild_generate_stamps_default_service_and_stays_idempotent(self):
        """daemonless/* shape: dbuild generate stamps default postgres into compose.yaml."""
        with tempfile.TemporaryDirectory() as d, _set_env("DBUILD_REGISTRY", "ghcr.io/daemonless"):
            repo = Path(d) / "kaneo"
            repo.mkdir()
            (repo / "Containerfile.j2").write_text("FROM ghcr.io/daemonless/base:15.1\n")
            (repo / "compose.yaml").write_text(
                "name: kaneo\n"
                "x-daemonless:\n"
                '  title: "Kaneo"\n'
                '  category: "Productivity & Docs"\n'
                '  icon: ":material-view-column-outline:"\n'
                '  description: "Project board."\n'
                '  upstream_url: "https://kaneo.app"\n'
                '  user: "bsd"\n'
                "  appjail: true\n"
                "  choices:\n"
                "    database:\n"
                "      kind: database\n"
                "      offers: [postgres, external]\n"
                "      default: postgres\n"
                "      env:\n"
                "        host: POSTGRES_HOST\n"
                "        user: POSTGRES_USER\n"
                "        password: POSTGRES_PASSWORD\n"
                "        name: POSTGRES_DB\n"
                "services:\n"
                "  kaneo:\n"
                "    image: ghcr.io/daemonless/kaneo:latest\n"
                "    ports:\n"
                '      - "5173:5173"\n'
                "    environment:\n"
                "      - POSTGRES_HOST=${POSTGRES_HOST:-postgres}\n"
                "      - POSTGRES_USER=${POSTGRES_USER:-kaneo}\n"
                "      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD}\n"
                "      - POSTGRES_DB=${POSTGRES_DB:-kaneo}\n"
            )

            with _chdir(repo):
                cfg = dbuild_config.load(repo)
                self.assertEqual(docs.run(cfg, argparse.Namespace(community=None)), 0)

            stamped_compose = (repo / "compose.yaml").read_text()
            self.assertIn("  postgres:\n    image: ghcr.io/daemonless/postgres:17\n", stamped_compose)
            self.assertIn("    depends_on: [postgres]\n", stamped_compose)

            stale, notes = docs.check_repo(repo)
            self.assertEqual(stale, [])
            self.assertEqual(notes, [])
            errors, _ = lint_repo(repo)
            self.assertEqual(errors, [])

            with _chdir(repo):
                cfg2 = dbuild_config.load(repo)
                fj = choices_mod.to_fjord(cfg2.metadata.choices, cfg2.compose_text, cfg2.compose_data)
                fj = appjail_choices.merge_into(fj, appjail_choices.option_forms(cfg2))
                bundle_dir = Path(d) / "bundle"
                docs.generate_appjail_files(cfg2, bundle_dir)

            pg_opt = next(o for o in fj["choices"][0]["options"] if o["id"] == "postgres")
            ext_opt = next(o for o in fj["choices"][0]["options"] if o["id"] == "external")
            # Default service is now in compose.yaml and the base AppJail bundle
            self.assertEqual(pg_opt["services"], "")
            self.assertNotIn("appjail", pg_opt)
            self.assertEqual(ext_opt["drop"], ["postgres"])
            self.assertIn("  postgres:\n", (bundle_dir / "appjail-director.yml").read_text())
            self.assertTrue((bundle_dir / "postgres-template.conf").is_file())

    def test_per_engine_env_maps_and_app_redis_choice(self):
        """Nextcloud shape: POSTGRES_* vs MYSQL_* plus optional app: redis."""
        with tempfile.TemporaryDirectory() as d, _set_env("DBUILD_REGISTRY", "ghcr.io/daemonless"):
            wrk = Path(d)
            redis_dir = wrk / "redis"
            redis_dir.mkdir()
            (redis_dir / "compose.yaml").write_text(
                "name: redis\n"
                "x-daemonless:\n"
                '  title: "Redis"\n'
                "services:\n"
                "  redis:\n"
                "    image: ghcr.io/daemonless/redis:latest\n"
                "    environment:\n"
                "      - PUID=1000\n"
                "      - PGID=1000\n"
                "      - TZ=UTC\n"
                "    volumes:\n"
                "      - /path/to/containers/redis:/config\n"
                "    ports:\n"
                '      - "6379:6379"\n'
            )

            nc = wrk / "nextcloud"
            nc.mkdir()
            (nc / "Containerfile.j2").write_text("FROM ghcr.io/daemonless/base:15.1\n")
            (nc / "compose.yaml").write_text(
                "name: nextcloud\n"
                "x-daemonless:\n"
                '  title: "Nextcloud"\n'
                '  category: "Productivity & Docs"\n'
                '  icon: ":simple-nextcloud:"\n'
                '  description: "Collaboration platform."\n'
                '  upstream_url: "https://github.com/nextcloud/server"\n'
                '  user: "bsd"\n'
                "  appjail: true\n"
                "  choices:\n"
                "    database:\n"
                "      kind: database\n"
                "      offers: [postgres, mariadb, external]\n"
                "      default: postgres\n"
                "      engines:\n"
                "        postgres:\n"
                "          env:\n"
                "            host: POSTGRES_HOST\n"
                "            user: POSTGRES_USER\n"
                "            password: POSTGRES_PASSWORD\n"
                "            name: POSTGRES_DB\n"
                "        mariadb:\n"
                "          env:\n"
                "            host: MYSQL_HOST\n"
                "            user: MYSQL_USER\n"
                "            password: MYSQL_PASSWORD\n"
                "            name: MYSQL_DATABASE\n"
                "    cache:\n"
                "      label: Redis cache\n"
                '      default: "off"\n'
                "      options:\n"
                '        "off":\n'
                "          label: Off\n"
                "        builtin:\n"
                "          label: Built-in Redis\n"
                "          app: redis\n"
                "          env:\n"
                "            REDIS_HOST: redis\n"
                "        external:\n"
                "          label: Your own Redis\n"
                "          ask:\n"
                "            - { name: REDIS_HOST, label: Host }\n"
                "services:\n"
                "  nextcloud:\n"
                "    image: ghcr.io/daemonless/nextcloud:latest\n"
                "    ports:\n"
                '      - "8082:8082"\n'
                "    environment:\n"
                "      - POSTGRES_HOST=${POSTGRES_HOST:-}\n"
                "      - POSTGRES_USER=${POSTGRES_USER:-}\n"
                "      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD:-}\n"
                "      - POSTGRES_DB=${POSTGRES_DB:-}\n"
                "      - MYSQL_HOST=${MYSQL_HOST:-}\n"
                "      - MYSQL_USER=${MYSQL_USER:-}\n"
                "      - MYSQL_PASSWORD=${MYSQL_PASSWORD:-}\n"
                "      - MYSQL_DATABASE=${MYSQL_DATABASE:-}\n"
                "      - REDIS_HOST=${REDIS_HOST:-}\n"
            )

            with _chdir(nc):
                cfg = dbuild_config.load(nc)
                fj = choices_mod.to_fjord(cfg.metadata.choices, cfg.compose_text, cfg.compose_data)
                fj = appjail_choices.merge_into(fj, appjail_choices.option_forms(cfg))
                ctx = docs._enrich_metadata(cfg, repo_dir=nc)
                site = docs._get_jinja_env(nc).get_template("README.mkdocs.j2").render(
                    dict(ctx, render_mode="mkdocs")
                )

            db_opts = {o["id"]: o for o in fj["choices"][0]["options"]}
            self.assertEqual(db_opts["postgres"]["env"]["POSTGRES_HOST"], "postgres")
            self.assertEqual(db_opts["postgres"]["env"]["MYSQL_HOST"], "")
            self.assertEqual(db_opts["mariadb"]["env"]["MYSQL_HOST"], "mariadb")
            self.assertEqual(db_opts["mariadb"]["env"]["POSTGRES_HOST"], "")

            cache_opts = {o["id"]: o for o in fj["choices"][1]["options"]}
            self.assertIn("ghcr.io/daemonless/redis:latest", cache_opts["builtin"]["services"])
            self.assertNotIn("6379:6379", cache_opts["builtin"]["services"])
            self.assertEqual(cache_opts["builtin"]["hostnames"], {"redis": "REDIS_HOST"})
            self.assertIn("appjail", cache_opts["builtin"])
            self.assertIn('data-choice="database"', site)
            self.assertIn('data-choice="cache"', site)

    def test_suite_stack_ports_and_offline_missing_sibling_safety(self):
        """crafting-apps shape: port: 8080 maps sibling port 80, and single-repo CI stays safe."""
        with tempfile.TemporaryDirectory() as d:
            wrk = Path(d)
            for app, title in (("photocraft", "PhotoCraft"), ("vectorcraft", "VectorCraft")):
                ad = wrk / app
                ad.mkdir()
                (ad / "compose.yaml").write_text(
                    f"name: {app}\n"
                    "x-daemonless:\n"
                    f'  title: "{title}"\n'
                    "services:\n"
                    f"  {app}:\n"
                    f"    image: ghcr.io/daemonless/{app}:latest\n"
                    "    ports:\n"
                    '      - "8080:80"\n'
                )

            suite = wrk / "crafting-apps"
            suite.mkdir()
            (suite / "compose.yaml").write_text(
                "name: crafting-apps\n"
                "x-daemonless:\n"
                '  title: "Crafting Apps"\n'
                '  category: "Media & Photos"\n'
                '  icon: ":material-palette:"\n'
                '  description: "Creative apps."\n'
                '  upstream_url: "https://example.com"\n'
                "  type: stack\n"
                "  appjail: true\n"
                "  choices:\n"
                "    photocraft:\n"
                "      label: PhotoCraft\n"
                '      default: "on"\n'
                "      options:\n"
                '        "on": { label: Included, app: photocraft, port: 8080 }\n'
                '        "off": { label: Left out }\n'
                "    vectorcraft:\n"
                "      label: VectorCraft\n"
                '      default: "on"\n'
                "      options:\n"
                '        "on": { label: Included, app: vectorcraft, port: 8081 }\n'
                '        "off": { label: Left out }\n'
                "services: {}\n"
            )

            with _chdir(suite):
                cfg = dbuild_config.load(suite)
                self.assertEqual(docs.run(cfg, argparse.Namespace(community=None)), 0)
                cfg2 = dbuild_config.load(suite)
                bundle = wrk / "suite-bundle"
                docs.generate_appjail_files(cfg2, bundle)

            stamped = (suite / "compose.yaml").read_text()
            self.assertIn('  photocraft:\n', stamped)
            self.assertIn('- "8080:80"\n', stamped)
            self.assertIn('- "8081:80"\n', stamped)
            director = (bundle / "appjail-director.yml").read_text()
            self.assertIn("- expose: '8080:80 proto:tcp'", director)
            self.assertIn("- expose: '8081:80 proto:tcp'", director)
            self.assertNotIn("  crafting-apps:\n", director)
            self.assertNotIn("\nvolumes:\n", director)

            # Inside a multi-repo workspace, referencing a nonexistent sibling errors in lint.
            bad = wrk / "badapp"
            bad.mkdir()
            (bad / "Containerfile").write_text("FROM scratch\n")
            (bad / "compose.yaml").write_text(
                "name: badapp\nx-daemonless:\n  title: Bad\n  icon: ':x:'\n  category: DevOps\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "  choices:\n    extra:\n      default: 'on'\n      options:\n"
                "        'on': { label: On, app: nosuchapp }\n        'off': { label: Off }\n"
                "services:\n  badapp:\n    image: ghcr.io/daemonless/badapp:latest\n"
            )
            errs_ws, _ = lint_repo(bad)
            self.assertTrue(any("sibling app 'nosuchapp' not found" in e for e in errs_ws), errs_ws)

        # Standalone single-repo checkout (no sibling repos on disk) passes lint cleanly.
        with tempfile.TemporaryDirectory() as single_dir:
            solo = Path(single_dir) / "soloapp"
            solo.mkdir()
            (solo / "Containerfile.j2").write_text("FROM scratch\n")
            (solo / "Containerfile").write_text(docs.HEADER_TEMPLATE.format(source="Containerfile.j2") + "FROM scratch")
            (solo / "compose.yaml").write_text(
                "name: soloapp\nx-daemonless:\n  title: Solo\n  icon: ':x:'\n  category: DevOps\n"
                "  description: d\n  upstream_url: https://example.com\n  user: bsd\n"
                "  choices:\n    extra:\n      default: 'on'\n      options:\n"
                "        'on': { label: On, app: custom-sibling }\n        'off': { label: Off }\n"
                "services:\n  soloapp:\n    image: ghcr.io/daemonless/soloapp:latest\n"
            )
            errs_solo, _ = lint_repo(solo)
            self.assertEqual(errs_solo, [])
            stale_solo, notes_solo = docs.check_repo(solo)
            self.assertEqual(stale_solo, [])
            self.assertTrue(any("custom-sibling" in n for n in notes_solo), notes_solo)


if __name__ == "__main__":
    unittest.main()
