""".daemonless/config.yaml parsing and auto-detection.

This module has ZERO side effects.  It reads YAML (or the filesystem for
auto-detection) and returns frozen dataclasses.  It does not run podman,
know about CI, or touch the network.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dbuild import choices as choices_mod

DEFAULT_COMMUNITY = "Discord:https://discord.gg/Kb9tkhecZT"

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]


# Suffixes to ignore when auto-detecting variants from Containerfile.*
# (.linux is the build-linux job's, never a FreeBSD variant).
_IGNORE_SUFFIXES: set[str] = {".j2", ".bak", ".orig", ".swp", ".tmp", ".linux"}

# Global config path override for tests and embedding. Runtime default comes from PREFIX.
_GLOBAL_CONFIG_PATH: Path | None = None



def _split_compose(entry: str) -> list[str]:
    """Split a short-form compose volume or port on ``:``, but not inside
    ``${...}``: ``${DIR:-/srv/x}:/x:ro`` is source ``${DIR:-/srv/x}``,
    target ``/x``, options ``ro``."""
    parts, cur, depth = [], "", 0
    i = 0
    while i < len(entry):
        if entry.startswith("${", i):
            depth += 1
            cur += "${"
            i += 2
            continue
        c = entry[i]
        if c == "}" and depth:
            depth -= 1
        if c == ":" and not depth:
            parts.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    parts.append(cur)
    return parts

def _confident_prefix() -> Path | None:
    """Return the install prefix only when it can be determined reliably.

    Checks PREFIX (the FreeBSD install convention), then the installed
    dbuild entry point. Returns None rather than guessing when neither is
    available -- callers decide what "unknown" should mean for them.
    """
    prefix = os.environ.get("PREFIX")
    if prefix:
        return Path(prefix)
    return _prefix_from_executable()


def _global_config_path() -> Path:
    """Return the host-local global config path for runtime use.

    Falls back to sys.prefix when the prefix can't be determined
    confidently -- appropriate here since this is called by an actually
    running interpreter, where sys.prefix reflects a real location.
    """
    if _GLOBAL_CONFIG_PATH is not None:
        return _GLOBAL_CONFIG_PATH
    prefix_path = _confident_prefix() or Path(sys.prefix)
    return prefix_path / "etc" / "daemonless.yaml"


def _prefix_from_executable() -> Path | None:
    """Return the install prefix when running from a dbuild entry point."""
    argv0 = sys.argv[0] if sys.argv else ""
    if not argv0:
        return None

    executable = Path(argv0)
    if not executable.is_absolute() and executable.parent == Path("."):
        found = shutil.which(argv0)
        if found is None:
            return None
        executable = Path(found)
    elif not executable.is_absolute():
        executable = executable.resolve()

    if executable.name != "dbuild" or executable.parent.name != "bin":
        return None
    return executable.parent.parent

# Valid x-daemonless categories — single source of truth across dbuild.
VALID_IMAGE_CLASSES: list[str] = ["service", "cli", "base", "part"]

# Valid x-daemonless.type values. "app" (default): normal buildable image.
# "base": FROM-only base image (version.py uses base-style version extraction).
# "stack": compose-only bundle, no buildable variants (build/detect skip it).
# "appliance": zero-config, pre-configured drop-in utility (e.g. pkg-cache) —
# classification only for now, same build/version behavior as "app".
VALID_TYPES: list[str] = ["app", "base", "stack", "appliance"]

VALID_CATEGORIES: list[str] = [
    "Automation & Comms",
    "Base",
    "Databases",
    "DevOps",
    "Media & Photos",
    "Media Automation",
    "Monitoring",
    "Networking",
    "Productivity & Docs",
    "Security",
    "Storage & Backup",
]

# Accepted with a deprecation warning in 1.14.x; become hard errors in 1.15.0.
LEGACY_CATEGORIES: list[str] = [
    "Development",
    "Downloaders",
    "Infrastructure",
    "Media Management",
    "Media Servers",
    "Network",
    "Photos & Media",
    "Productivity",
    "Utilities",
]


# ── Architecture tag suffixes ────────────────────────────────────────
# Single source of truth, shared by push, manifest, and the CI matrix
# (detect) so the tags `push` creates are exactly the ones `manifest`
# looks for.

def arch_tag_suffix(arch: str, architectures: list[str] | None = None) -> str:
    """Return the image-tag suffix for *arch*.

    Single-arch images (or callers that don't pass *architectures*) keep
    the original convention: amd64 is bare, every other architecture is
    suffixed with ``-<arch>``.

    Genuinely multi-arch images (``len(architectures) > 1``) suffix
    *every* arch, amd64 included, so the bare tag is never ambiguous
    between "the amd64 image" and "the manifest list" -- that ambiguity
    let a stale local amd64 image get clobbered by a manifest assembly
    on a persistent runner (2026-08-07 incident).
    """
    if architectures is not None and len(architectures) > 1:
        return f"-{arch}"
    return "" if arch == "amd64" else f"-{arch}"


_HOST_ARCH_MAP = {
    "amd64": "amd64",    # FreeBSD
    "x86_64": "amd64",   # Linux
    "arm64": "aarch64",  # FreeBSD
    "aarch64": "aarch64",  # Linux
}


def host_arch() -> str:
    """FreeBSD arch label of the machine dbuild is running on (amd64/aarch64)."""
    return _HOST_ARCH_MAP.get(platform.machine(), "amd64")


def default_arch(architectures: list[str]) -> str:
    """Target arch when ``--arch`` isn't given: the host's arch if this image
    builds for it, else the first declared architecture. ``--arch`` overrides.

    Native builds are the norm, so building on aarch64 should default to
    aarch64 -- not amd64 just because it's listed first.
    """
    h = host_arch()
    if h in architectures:
        return h
    return architectures[0] if architectures else "amd64"


# ── Variant filtering ────────────────────────────────────────────────
# Single source of truth for `--variant`, shared by every subcommand that
# filters variants by tag (build, test, push, promote, sbom, manifest,
# detect, prune). Accepts a comma-separated list, not just a single tag.

def variant_filter_matches(tag: str, filter_value: str | None) -> bool:
    """Return True if *tag* is selected by a `--variant` filter value.

    No filter (None/empty) selects everything. Otherwise the filter is a
    comma-separated list of tags, e.g. ``--variant pkg,pkg-latest``.
    """
    if not filter_value:
        return True
    return tag in {v.strip() for v in filter_value.split(",")}


# ── Dataclasses ──────────────────────────────────────────────────────

@dataclass
class ReadmeBlocks:
    """Structured Markdown blocks to inject into the generated README."""
    introduction: str = ""
    version_tags: str = ""
    prerequisites: str = ""
    appjail_director: str = ""
    setup: str = ""
    troubleshooting: str = ""


@dataclass
class DeprecationInfo:
    """Structured deprecation metadata for an image."""

    reason: str = field(default="", metadata={
        "desc": "Human-readable explanation of why the image is deprecated",
    })
    replacement: str = field(default="", metadata={
        "desc": "Name of the image that replaces this one (e.g. `seerr`). Used to generate a prominent migration callout.",
    })
    sunset_date: str = field(default="", metadata={
        "desc": "Date after which the image will no longer be available (e.g. `2026-06-01`)",
    })
    migration_guide: str = field(default="", metadata={
        "desc": "Free-form Markdown with migration steps shown alongside the deprecation notice",
    })
    successor: str = field(default="", metadata={
        "desc": "Full URL of the successor image (e.g. `https://daemonless.io/images/grimmory`). Used to generate a migration callout.",
    })


@dataclass
class AppTestConfig:
    """CIT test configuration."""

    mode: str = field(default="", metadata={
        "desc": "Test mode: `shell`, `port`, `health`, `screenshot`, or `command`"
                "Auto-detected if omitted.",
        "display_default": "(auto)",
    })
    port: int | None = field(default=None, metadata={
        "desc": "TCP port the service listens on",
    })
    health: str | None = field(default=None, metadata={
        "desc": "HTTP path for the health check endpoint (e.g. `/ping`, `/api/health`)",
    })
    wait: int = field(default=120, metadata={
        "desc": "Max seconds to wait for the container to be ready",
    })
    ready: str | None = field(default=None, metadata={
        "desc": "String to watch for in container logs before starting tests — avoids fixed sleep delays",
    })
    screenshot_wait: int | None = field(default=None, metadata={
        "desc": "Extra seconds to wait after health passes before capturing the screenshot",
    })
    soak: int = field(default=15, metadata={
        "desc": "Seconds to keep the container running after port/health/screenshot passes "
                "to catch immediate crash loops (0 disables; skipped for shell/command modes)",
    })
    screenshot_path: str | None = None
    ssim_threshold: float | None = field(default=None, metadata={
        "desc": "Override the SSIM similarity threshold for screenshot comparison (0.0-1.0)",
    })
    edge_threshold: float | None = field(default=None, metadata={
        "desc": "Override the edge-ratio threshold for the UI-element check (default 0.005; lower for sparse/dark UIs)",
    })
    https: bool = field(default=False, metadata={
        "desc": "Use HTTPS for health and screenshot checks",
    })
    secure_context: bool = field(default=False, metadata={
        "desc": "Open the screenshot page as a secure context over plain http. "
                "For apps that need SharedArrayBuffer or other secure-only browser "
                "APIs (sqlite in the browser, e.g. Actual); the container's "
                "`http://<ip>:<port>` is not one otherwise.",
    })
    compose: bool = field(default=False, metadata={
        "desc": "Start the service via `compose.yaml` instead of `podman run`",
    })
    puid: bool = field(default=True, metadata={
        "desc": "Run the PUID/PGID re-chown check (two deploys on a persistent "
                "volume) during `dbuild test`. Set `false` to opt out for images "
                "that don't follow the bsd-owned `/config` convention.",
    })
    puid_ignore: list[str] = field(default_factory=list, metadata={
        "desc": "Paths under /config (find -path globs) allowed to stay "
                "non-PUID-owned, e.g. root-owned sshd host keys. The PUID "
                "ownership check prunes these.",
    })
    command: list[str] = field(default_factory=list, metadata={
        "desc": "For `command` mode: args appended to the image entrypoint "
                "(empty = the image's default CMD).",
        "display_default": "[]",
    })
    expect_exit: int = field(default=0, metadata={
        "desc": "For `command` mode: the exit code that counts as success.",
    })
    expect_output: str | None = field(default=None, metadata={
        "desc": "For `command` mode: a regex that must match the container's "
                "combined stdout/stderr (e.g. a version string).",
    })
    annotations: list[str] = field(default_factory=list)


@dataclass
class Variant:
    """A single build variant (e.g. :latest, :pkg, :15-quarterly)."""

    tag: str = field(metadata={
        "desc": "Image tag to push (e.g. `latest`, `18`, `pkg`)",
        "display_default": "(required)",
    })
    containerfile: str = field(default="Containerfile", metadata={
        "desc": "Containerfile to build",
    })
    args: dict[str, str] = field(default_factory=dict, metadata={
        "desc": "Build arguments passed as `--build-arg` to the Containerfile",
        "display_default": "{}",
    })
    arch_args: dict[str, dict[str, str]] = field(default_factory=dict, metadata={
        "desc": "Per-arch `--build-arg` overrides keyed by architecture "
                '(e.g. `{aarch64: {BASE_VERSION: "15.1-latest"}}`). Wins over `args`; '
                "use when one arch needs a different base (a pkg branch missing a dep).",
        "display_default": "{}",
    })
    aliases: list[str] = field(default_factory=list, metadata={
        "desc": 'Additional tags to push alongside this variant (e.g. `["18-pkg", "pkg", "latest"]`). '
                '`{version}` expands to the built image version (e.g. `"{version}-lua"`).',
        "display_default": "[]",
    })
    default: bool = field(default=False, metadata={
        "desc": "Mark as the default variant for `dbuild test` when no `--variant` is given",
    })
    pkg_name: str | None = field(default=None, metadata={
        "desc": "FreeBSD package name override for this variant (auto-injected as --build-arg PKG_NAME)",
    })
    tag_desc: str | None = field(default=None, metadata={
        "desc": "Override the auto-generated tag description in the README version table",
    })
    puid: bool | None = field(default=None, metadata={
        "desc": "Override the per-image `cit: puid:` re-chown check for this variant "
                "(e.g. `false` for a root image with no PUID/PGID remapping)",
    })
    cache_prefix: str = field(default="/var/cache/dbuild", metadata={
        "desc" : "Root prefix of cache directories when they are specified as relative path names."
    })
    cache_dirs: list[str] = field(default_factory=list, metadata={
        "desc" : "Mount a host directory into containers when executing RUN instructions during the build "
                 "(passed as --volume)",
        "display_default" : "[]",
    })


@dataclass
class Metadata:
    """Rich metadata for documentation and discovery (from x-daemonless)."""

    title: str = field(default="", metadata={
        "desc": "Human-readable application title",
        "display_default": "(dir name)",
    })
    description: str = field(default="", metadata={
        "desc": "Short description of the application",
    })
    category: str = field(default="", metadata={
        "desc": (
            "Application category. Valid values: "
            + ", ".join(VALID_CATEGORIES)
        ),
    })
    part_of: str = field(default="", metadata={
        "desc": "Parent stack or suite repository ID (e.g. `immich`, `crafting-apps`) for catalog folding.",
    })
    tags: list[str] = field(default_factory=list, metadata={
        "desc": "Lowercase discovery tags (e.g. `[dns, adblock, doh]`).",
        "display_default": "[]",
    })
    license: str = field(default="", metadata={
        "desc": "SPDX license identifier (e.g. `MIT`, `BSD-2-Clause`).",
    })
    web_port: int | str | bool | None = field(default=None, metadata={
        "desc": "Container port serving the web UI, or `false` when the app has no web UI.",
    })
    upstream_url: str = field(default="", metadata={
        "desc": "URL to the upstream source repository",
    })
    web_url: str = field(default="", metadata={
        "desc": "URL to the official project website",
    })
    freshports_url: str = field(default="", metadata={
        "desc": "URL to the FreeBSD port on freshports.org (pkg-based images)",
    })
    user: str = field(default="bsd", metadata={
        "desc": "Internal container user (docs only)",
    })
    upstream_binary: bool = field(default=True, metadata={
        "desc": (
            "`true` if `:latest` is built from an upstream release binary; "
            "`false` if built from FreeBSD ports/packages. "
            "Controls the tag description in generated READMEs."
        ),
    })
    icon: str = field(default=":material-docker:", metadata={
        "desc": "Material or SimpleIcon identifier (e.g. `:simple-postgresql:`)",
    })
    logo: str = field(default="", metadata={
        "desc": "Custom logo filename (SVG or PNG) vendored under docs/images/logos/",
    })
    logo_dark: str = field(default="", metadata={
        "desc": "Custom dark mode logo filename (SVG or PNG) vendored under docs/images/logos/",
    })
    notes: str = field(default="", metadata={
        "desc": (
            "Free-form Markdown shown in the generated README as a Notes section. "
            "Useful for documenting jail requirements like `allow.sysvipc`."
        ),
    })
    community: str = field(default="", metadata={
        "desc": "Help link in `Name:URL` format (e.g. `Discord:https://...`)",
    })
    appjail: dict[str, Any] | None = field(default=None, metadata={
        "desc": "Enable AppJail documentation. Bare key or `true` uses defaults; pass a dict for custom config.",
    })
    bastille: dict[str, Any] | None = field(default=None, metadata={
        "desc": "Bastille OCI documentation. Enabled by default; set `bastille: false` to disable. Pass a dict for custom config.",
    })
    healthcheck: dict[str, Any] | None = field(default=None, metadata={
        "desc": "Docker-style healthcheck definition, used as the CIT health URL if `cit.health` is not set.",
    })
    docs: dict[str, Any] | str = field(default_factory=list, metadata={
        "desc": "Structured env/volumes/ports documentation. Used to generate README reference tables (see docs: sub-keys below).",
        "display_default": "{}",
    })
    image_class: str = field(default="service", metadata={
        "desc": (
            "Image class controlling README layout. Valid values: "
            + ", ".join(f"`{c}`" for c in VALID_IMAGE_CLASSES)
            + ". `service` (default): persistent daemon with compose, AppJail Director and Bastille docs. "
            "`cli`: run-and-exit tool, deployment section replaced with usage example. "
            "`base`: base image for FROM, no deployment docs. "
            "`part`: one piece of a stack, installed by the stack (immich-server); "
            "no deployment docs, and app catalogs leave it out."
        ),
    })
    deprecated: DeprecationInfo | None = field(default=None, metadata={
        "desc": "Mark this image as deprecated. Bare key disables builds; pass a dict with `reason`, `replacement`, `sunset_date`, and/or `migration_guide` for structured messaging.",
    })
    choices: list[Any] = field(default_factory=list, metadata={
        "doc": "Stack choices (x-daemonless.choices): what the compose offers "
               "under profiles -- a database to pick, a part to leave out. See dbuild.choices.",
    })
    cli: list[str] = field(default_factory=list, metadata={
        "desc": (
            "CLIs that run as the app user under `podman exec` (e.g. `[thelounge]`), "
            "so they can't leave root-owned files in /config. Each gets a wrapper "
            "from the base's `daemonless-cli` in `/usr/local/daemonless/bin`, which base puts "
            "first on PATH; the real binary's full path still runs as root."
        ),
        "display_default": "[]",
    })
    readme: ReadmeBlocks | None = field(default=None, metadata={
        "desc": "Custom Markdown blocks to inject into specific sections of the README.",
    })


@dataclass
class Config:
    """Top-level build configuration for an image."""

    image: str
    registry: str
    type: str = "app"
    variants: list[Variant] = field(default_factory=list)
    test: AppTestConfig | None = None
    architectures: list[str] = field(default_factory=lambda: ["amd64"])
    metadata: Metadata = field(default_factory=Metadata)

    # Merged service data (from compose.yaml or config.yaml)
    env: list[dict[str, Any]] = field(default_factory=list)
    volumes: list[dict[str, Any]] = field(default_factory=list)
    ports: list[dict[str, Any]] = field(default_factory=list)

    # A compose with more than one service (an app and its database) is shown
    # in the docs as the file itself, with example.env as the .env to save: the
    # generated one-service snippet dropped the sidecar (librenms' MariaDB,
    # paperless-ngx's redis) and listed .env-only variables as the app's
    # environment. Empty for a single service, where the snippet is right.
    compose_text: str = ""
    example_env: str = ""
    compose_data: dict[str, Any] = field(default_factory=dict)
    fjord_exclude: bool = False

    @property
    def full_image(self) -> str:
        """Return the fully-qualified image reference (registry/image)."""
        return f"{self.registry}/{self.image}"


# ── Loading ──────────────────────────────────────────────────────────

_LEGACY_CONFIG_PATHS = [
    ".dbuild.yaml",
    ".daemonless/config.yaml",
]


def _detect_registry() -> str:
    """Detect registry from DBUILD_REGISTRY env or derive from git remote.

    Falls back to ``ghcr.io/<org>`` where ``<org>`` is extracted from
    the git remote URL (e.g. ``github.com/daemonless/radarr`` → ``ghcr.io/daemonless``).
    If the remote cannot be parsed, falls back to ``ghcr.io/daemonless``.
    Override with the ``DBUILD_REGISTRY`` environment variable.
    """
    env = os.environ.get("DBUILD_REGISTRY")
    if env:
        return env
    org = _git_remote_org()
    if org:
        org = org.lower()
        return f"ghcr.io/{org}"
    return "ghcr.io/daemonless"


def _git_remote_org() -> str | None:
    """Extract the org/owner from the git remote origin URL.

    Supports HTTPS (``https://github.com/org/repo``) and SSH
    (``git@github.com:org/repo.git``) formats.
    """
    import re
    import subprocess
    try:
        result = subprocess.run(
            ["git", "-c", "safe.directory=*", "remote", "get-url", "origin"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            return None
        url = result.stdout.strip()
        # SSH: git@github.com:org/repo.git
        m = re.match(r"git@[^:]+:([^/]+)/", url)
        if m:
            return m.group(1)
        # HTTPS: https://github.com/org/repo
        m = re.match(r"https?://[^/]+/([^/]+)/", url)
        if m:
            return m.group(1)
    except FileNotFoundError:
        pass
    return None


def _detect_image_name(base: Path) -> str:
    """Derive image name from directory name."""
    return base.name.lower()


def _auto_detect_variants(
    base: Path,
    pkg_name: str | None = None,
    ignore: list[str] | None = None,
) -> list[Variant]:
    """Auto-detect variants from Containerfiles present in *base*.

    Scans for ``Containerfile`` (tag: latest) and ``Containerfile.*``
    (tag: suffix).  No hardcoded args or version assumptions.

    Parameters
    ----------
    base:
        Project directory.
    pkg_name:
        Default pkg_name from ``build.pkg_name`` in config.
    ignore:
        Additional filenames to skip (merged with ``_IGNORE_SUFFIXES``).
    """
    ignore_names: set[str] = set(ignore) if ignore else set()
    variants: list[Variant] = []

    if (base / "Containerfile").is_file():
        variants.append(Variant(
            tag="latest",
            containerfile="Containerfile",
            default=True,
            pkg_name=pkg_name,
        ))

    for cf in sorted(base.glob("Containerfile.*")):
        # Skip files whose suffix matches the built-in ignore set
        ext = cf.suffix  # e.g. ".j2", ".pkg"
        if ext in _IGNORE_SUFFIXES:
            continue
        # Skip files explicitly listed in build.ignore
        if cf.name in ignore_names:
            continue
        suffix = cf.name.split(".", 1)[1]
        variants.append(Variant(
            tag=suffix,
            containerfile=cf.name,
            pkg_name=pkg_name,
        ))

    return variants


def _load_global_config(path: Path | None = None) -> dict[str, Any]:
    """Load the global daemonless config if it exists.

    Returns an empty dict when the file is missing or PyYAML is unavailable.
    """
    if path is None:
        path = _global_config_path()
    if yaml is None or not path.is_file():
        return {}
    with open(path) as fh:
        return yaml.safe_load(fh) or {}


def _global_extra_variants(base: Path, global_data: dict[str, Any]) -> list[Variant]:
    """Return extra variants from the global config, filtered by existing Containerfiles.

    These are appended to auto-detected variants to add variants that
    auto-detection cannot discover (e.g. ``pkg-latest`` with custom args).
    """
    raw_variants = global_data.get("build", {}).get("variants", [])
    if not raw_variants:
        return []

    variants: list[Variant] = []
    for v in raw_variants:
        cf = v.get("containerfile", "Containerfile")
        if not (base / cf).is_file():
            continue
        variants.append(
            Variant(
                tag=str(v["tag"]),
                containerfile=cf,
                args=v.get("args", {}),
                arch_args=v.get("arch_args", {}),
                aliases=v.get("aliases", []),
                default=v.get("default", False),
                pkg_name=v.get("pkg_name"),
                puid=v.get("puid"),
                cache_prefix=v.get("cache_prefix", "/var/cache/dbuild"),
                cache_dirs=v.get("cache_dirs", []),
            )
        )

    return variants


def _parse_service_data(
    data: dict[str, Any], compose_data: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract env, volumes, and ports from compose.yaml or legacy config."""
    env = []
    volumes = []
    ports = []

    # 1. Try compose.yaml (Truth)
    services = compose_data.get("services", {})
    if services:
        service = next(iter(services.values()))

        # Env
        raw_env = service.get("environment", [])
        if isinstance(raw_env, dict):
            for k, v in raw_env.items():
                env.append({"name": str(k), "default": str(v)})
        else:
            for e in raw_env:
                if "=" in e:
                    k, v = e.split("=", 1)
                    env.append({"name": k.strip(), "default": v.strip()})
                else:
                    env.append({"name": e.strip(), "default": ""})

        # Volumes
        for v in service.get("volumes", []):
            if isinstance(v, str):
                parts = _split_compose(v)
                src = parts[0]
                tgt = parts[1] if len(parts) > 1 else parts[0]
                opts = parts[2] if len(parts) > 2 else ""
            else:
                src = v.get("source", "")
                tgt = v.get("target", "")
                opts = "ro" if v.get("read_only") else ""
            volumes.append({"source": src, "target": tgt, "options": opts})

        # Ports
        for p in service.get("ports", []):
            if isinstance(p, str):
                parts = _split_compose(p)
                pub = parts[0]
                tgt = parts[1] if len(parts) > 1 else parts[0]
                proto = "tcp"
                if "/" in tgt:
                    tgt, proto = tgt.split("/", 1)
                # The single-field short form is one string for BOTH ports, so
                # `53/udp` leaves the protocol stuck on the published port too and
                # the snippet renders `53/udp:53/udp`. Strip it here rather than in
                # the template: `published` is documented as a port number, and
                # every consumer of cfg.ports would otherwise need the same guard.
                if "/" in pub:
                    pub = pub.split("/", 1)[0]
            else:
                pub = str(p.get("published", ""))
                tgt = str(p.get("target", ""))
                proto = p.get("protocol", "tcp")
            # Compose accepts `TCP`/`53:53/UDP`; every consumer compares or emits
            # lowercase (README suffix, appjail `proto:`), so normalise once here.
            ports.append({"published": pub, "target": tgt, "protocol": str(proto or "tcp").lower()})

    # 2. Fallback to legacy config.yaml (if compose missing or lists empty)
    if not env:
        for e in data.get("env", []):
            env.append({"name": e.get("name", ""), "default": str(e.get("default", ""))})

    if not volumes:
        for v in data.get("volumes", []):
            volumes.append({"source": v.get("source", ""), "target": v.get("path", "")})

    if not ports:
        for p in data.get("ports", []):
            ports.append({
                "published": str(p.get("port", "")),
                "target": str(p.get("port", "")),
                "protocol": str(p.get("protocol") or "tcp").lower()
            })

    return env, volumes, ports


_APPJAIL_ABSENT = object()
_BASTILLE_ABSENT = object()
_DEPRECATED_ABSENT = object()


def _parse_appjail(meta: dict[str, Any]) -> dict[str, Any] | None:
    """Parse appjail from x-daemonless metadata.

    - Key absent → {} (enabled by default, template defaults)
    - ``appjail:`` (bare/null) or ``appjail: true`` → {} (enabled, template defaults)
    - ``appjail: false`` → None (explicitly disabled)
    - ``appjail: {director: ...}`` → that dict (enabled, custom config)
    """
    raw = meta.get("appjail", _APPJAIL_ABSENT)
    if raw is False:
        return None
    if raw is _APPJAIL_ABSENT or raw is None or raw is True or raw == {}:
        return {}
    return raw


def _parse_bastille(meta: dict[str, Any]) -> dict[str, Any] | None:
    """Parse bastille from x-daemonless metadata.

    - Key absent → {} (enabled by default, template defaults)
    - ``bastille:`` (bare/null) or ``bastille: true`` → {} (enabled, template defaults)
    - ``bastille: false`` → None (explicitly disabled)
    - ``bastille: {cli: {...}}`` → that dict (enabled, custom config)
    """
    raw = meta.get("bastille", _BASTILLE_ABSENT)
    if raw is False:
        return None
    if raw is _BASTILLE_ABSENT or raw is None or raw is True or raw == {}:
        return {}
    return raw


def _parse_deprecated(meta: dict[str, Any]) -> DeprecationInfo | None:
    """Parse the ``deprecated:`` key from x-daemonless metadata.

    - Key absent → None (not deprecated)
    - ``deprecated:`` (bare/null) or ``deprecated: true`` → DeprecationInfo() (no details)
    - ``deprecated: {reason: ..., replacement: ...}`` → DeprecationInfo with details
    """
    raw = meta.get("deprecated", _DEPRECATED_ABSENT)
    if raw is _DEPRECATED_ABSENT:
        return None
    if raw is None or raw is True or raw == {}:
        return DeprecationInfo()
    if isinstance(raw, dict):
        return DeprecationInfo(
            reason=raw.get("reason", ""),
            replacement=raw.get("replacement", ""),
            sunset_date=str(raw.get("sunset_date", "")),
            migration_guide=raw.get("migration_guide", ""),
            successor=raw.get("successor", ""),
        )
    return DeprecationInfo()


_RESERVED_CLI_NAMES = frozenset({"daemonless", "daemonless-cli", "cli-exec"})


def is_cli_name(name: Any) -> bool:
    """A command on PATH: no path, no arguments ('php occ' would wrap php)."""
    return (isinstance(name, str) and name not in _RESERVED_CLI_NAMES
            and re.fullmatch(r"[A-Za-z0-9._+-]+", name) is not None)


def _parse_cli(meta: dict[str, Any]) -> list[str]:
    """Parse ``cli:``. Shape errors are left to lint; bad names are skipped."""
    raw = meta.get("cli")
    return [c for c in raw if is_cli_name(c)] if isinstance(raw, list) else []


def _parse_metadata(data: dict[str, Any], app_name: str, base: Path | None = None) -> Metadata:
    """Parse the ``x-daemonless:`` section of the config file."""
    meta = data.get("x-daemonless", {})
    logo = meta.get("logo", "")
    if not logo and base:
        for ext in [".svg", ".png"]:
            if (base / ".daemonless" / f"logo{ext}").is_file():
                logo = f"{app_name}{ext}"
                break

    logo_dark = meta.get("logo_dark", "")
    if not logo_dark and base:
        for ext in [".svg", ".png"]:
            if (base / ".daemonless" / f"logo-dark{ext}").is_file():
                logo_dark = f"{app_name}-dark{ext}"
                break

    raw_tags = meta.get("tags")
    tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []

    return Metadata(
        title=meta.get("title", app_name.title()),
        description=meta.get("description", ""),
        category=meta.get("category", ""),
        part_of=str(meta.get("part_of", "") or ""),
        tags=tags,
        license=str(meta.get("license", "") or ""),
        web_port=meta.get("web_port"),
        upstream_url=meta.get("upstream_url", ""),
        web_url=meta.get("web_url", ""),
        freshports_url=meta.get("freshports_url", ""),
        user=meta.get("user", "bsd"),
        upstream_binary=meta.get("upstream_binary", True),
        icon=meta.get("icon", ":material-docker:"),
        logo=logo,
        logo_dark=logo_dark,
        notes=meta.get("notes", ""),
        community=meta.get("community", ""),
        appjail=_parse_appjail(meta),
        bastille=_parse_bastille(meta),
        healthcheck=meta.get("healthcheck"),
        docs=meta.get("docs", {}),
        image_class=meta.get("class", "service"),
        choices=choices_mod.parse(meta, data, repo_dir=base),
        deprecated=_parse_deprecated(meta),
        cli=_parse_cli(meta),
        readme=ReadmeBlocks(**meta.get("readme", {})),
    )


def _parse_test_config(data: dict[str, Any], compose_data: dict[str, Any] | None = None) -> AppTestConfig | None:
    """Parse the ``cit:`` section and merge with compose.yaml metadata."""
    # 1. Start with values from cit: section (legacy/override)
    cit = data.get("cit", {})

    mode = cit.get("mode", "")
    port = cit.get("port")
    health_path = cit.get("health")
    wait = cit.get("wait", 120)
    ready = cit.get("ready")
    screenshot_wait = cit.get("screenshot_wait")
    raw_soak = cit.get("soak", 15)
    soak = 15 if raw_soak is None else max(0, int(raw_soak))
    screenshot_path = cit.get("screenshot")
    ssim_threshold = cit.get("ssim_threshold")
    edge_threshold = cit.get("edge_threshold")
    https = cit.get("https", False)
    secure_context = cit.get("secure_context", False)
    compose = cit.get("compose", False)
    puid = cit.get("puid", True)
    puid_ignore = cit.get("puid_ignore") or []
    command = cit.get("command") or []
    expect_exit = cit.get("expect_exit", 0)
    expect_output = cit.get("expect_output")
    annotations = []

    # 2. Merge annotations from cit: section
    def normalize_anno(a: str) -> str:
        if "=" in a:
            k, v = a.split("=", 1)
            return f"{k.strip()}={v.strip()}"
        return a.strip()

    cit_annotations = cit.get("annotations", [])
    if isinstance(cit_annotations, list):
        for a in cit_annotations:
            norm = normalize_anno(a)
            if norm not in annotations:
                annotations.append(norm)

    # 3. Pull from x-daemonless: healthcheck if not set in cit:
    if compose_data:
        meta = compose_data.get("x-daemonless", {})
        health = meta.get("healthcheck")
        if health:
            if not port:
                port = health.get("port")
            if not health_path:
                health_path = health.get("path", "/")
            if not ready:
                ready = health.get("ready")
            # Mode is left empty so test.py's _resolve_mode auto-detects
            # (health/port/screenshot) from the merged values.

        # 4. Extract annotations from the first service in compose.yaml
        services = compose_data.get("services", {})
        if services:
            first_service = next(iter(services.values()))
            raw_annotations = first_service.get("annotations", [])
            service_annotations = []
            if isinstance(raw_annotations, dict):
                for k, v in raw_annotations.items():
                    service_annotations.append(f"{k.strip()}={v.strip()}")
            elif isinstance(raw_annotations, list):
                service_annotations = [normalize_anno(a) for a in raw_annotations]

            # Merge unique annotations
            for sa in service_annotations:
                if sa not in annotations:
                    annotations.append(sa)

    if not mode and not port and not annotations and not cit:
        return None

    return AppTestConfig(
        mode=mode,
        port=port,
        health=health_path,
        wait=wait,
        ready=ready,
        screenshot_wait=screenshot_wait,
        soak=soak,
        screenshot_path=screenshot_path,
        ssim_threshold=ssim_threshold,
        edge_threshold=edge_threshold,
        https=https,
        secure_context=secure_context,
        compose=compose,
        puid=puid,
        puid_ignore=puid_ignore,
        command=command,
        expect_exit=expect_exit,
        expect_output=expect_output,
        annotations=annotations,
    )


def _parse_variants(data: dict[str, Any]) -> list[Variant]:
    """Parse the ``build.variants:`` section of the config file."""
    build_section = data.get("build", {})
    raw_variants = build_section.get("variants", [])
    variants: list[Variant] = []
    for v in raw_variants:
        variants.append(
            Variant(
                tag=str(v["tag"]),
                containerfile=v.get("containerfile", "Containerfile"),
                args=v.get("args", {}),
                arch_args=v.get("arch_args", {}),
                aliases=v.get("aliases", []),
                default=v.get("default", False),
                pkg_name=v.get("pkg_name"),
                tag_desc=v.get("tag_desc"),
                puid=v.get("puid"),
                cache_prefix=v.get("cache_prefix", "/var/cache/dbuild"),
                cache_dirs=v.get("cache_dirs", []),
            )
        )
    return variants


def load(base: Path | None = None) -> Config:
    """Load configuration from file or auto-detect.

    Configuration is merged from two primary sources:
    1. compose.yaml: Truth for rich metadata and deployment annotations.
    2. .daemonless/config.yaml: Truth for build variants and CIT overrides.

    Parameters
    ----------
    base:
        Project root directory.  Defaults to the current working directory.
    """
    if base is None:
        base = Path.cwd()
    base = Path(base)

    image_name = _detect_image_name(base)
    registry = _detect_registry()

    global_data = _load_global_config()

    # Load compose.yaml (Truth for metadata)
    compose_data: dict[str, Any] = {}
    compose_path = base / "compose.yaml"
    if compose_path.is_file() and yaml is not None:
        with open(compose_path) as fh:
            compose_data = yaml.safe_load(fh) or {}

    # Load legacy config file (Truth for build settings)
    local_data: dict[str, Any] = {}
    config_file = None
    for name in _LEGACY_CONFIG_PATHS:
        candidate = base / name
        if candidate.is_file():
            config_file = candidate
            break

    if config_file is not None:
        if yaml is None:
            from dbuild import log
            log.warn(f"Config file {config_file} found but PyYAML is not installed.")
        else:
            with open(config_file) as fh:
                local_data = yaml.safe_load(fh) or {}

    # Parse build sections
    local_build = local_data.get("build", {})
    global_build = global_data.get("build", {})

    build_pkg_name = local_build.get("pkg_name")
    build_ignore: list[str] = local_build.get("ignore", [])

    # Resolve variants: local explicit > auto-detect + global extras
    variants = _parse_variants(local_data)
    if not variants:
        variants = _auto_detect_variants(
            base, build_pkg_name, ignore=build_ignore,
        )
        if global_data:
            existing_tags = {v.tag for v in variants}
            for gv in _global_extra_variants(base, global_data):
                if gv.tag not in existing_tags:
                    variants.append(gv)

    # Merge other fields: local overrides global
    architectures = local_build.get(
        "architectures",
        global_build.get("architectures", ["amd64"]),
    )
    image_type = local_data.get("type",
        compose_data.get("x-daemonless", {}).get("type",
        global_data.get("type", "app")))

    # CIT config (Merge legacy + compose)
    test = _parse_test_config(local_data, compose_data)

    # Metadata (Prioritize x-daemonless in compose.yaml)
    metadata = _parse_metadata(compose_data or local_data, image_name, base)

    # Service data (Env, Volumes, Ports)
    env, volumes, ports = _parse_service_data(local_data, compose_data)

    compose_text = ""
    example_env = ""
    services = compose_data.get("services")
    # The compose itself is what people copy when it is more than one
    # service -- or offers choices, since the flattened files start from it.
    offers_choices = bool((compose_data.get("x-daemonless") or {}).get("choices"))
    if isinstance(services, dict) and (len(services) > 1 or offers_choices):
        compose_text = _without_top_level_key(compose_path.read_text(), "x-daemonless")
        example_env_path = base / "example.env"
        if example_env_path.is_file():
            example_env = example_env_path.read_text()

    fjord_cfg = local_data.get("fjord")
    fjord_exclude = bool(fjord_cfg.get("exclude")) if isinstance(fjord_cfg, dict) else False

    return Config(
        image=image_name,
        registry=registry,
        type=image_type,
        variants=variants,
        test=test,
        architectures=architectures,
        metadata=metadata,
        env=env,
        volumes=volumes,
        ports=ports,
        compose_text=compose_text,
        example_env=example_env,
        compose_data=compose_data if isinstance(compose_data, dict) else {},
        fjord_exclude=fjord_exclude,
    )


def _without_top_level_key(text: str, key: str) -> str:
    """Return compose text without one top-level key and its block.

    Line-based, so the rest keeps its comments and layout -- a YAML round trip
    would drop them, and they are the explanation a reader needs. The block
    ends at the next line that starts in column 0 and is not a comment.
    """
    out: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line.startswith(f"{key}:"):
            skipping = True
            continue
        if skipping and line and not line[0].isspace() and not line.startswith("#"):
            skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out).strip() + "\n"

