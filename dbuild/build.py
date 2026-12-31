"""Build orchestration for container images.

For each variant (optionally filtered by ``--variant`` / ``--arch``),
this module:

1. Maps the target architecture to the FreeBSD convention.
2. Assembles build arguments (including ``FREEBSD_ARCH`` and ``BASE_VERSION``).
3. Calls :func:`podman.build` with secrets for ``GITHUB_TOKEN``.
4. Tags the result as ``{full_image}:build-{tag}`` (or the final tag(s)
   directly with ``--promote-local``, skipping staging).
5. Extracts the application/base version via :mod:`version`.
6. Applies OCI labels via :mod:`labels`.

This module does NOT push, test, or know about CI systems.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

from dbuild import labels, log, podman, version
from dbuild.config import Config, Variant, arch_tag_suffix, default_arch, variant_filter_matches

# ── Architecture mapping ─────────────────────────────────────────────

_ARCH_MAP: dict[str, str] = {
    "amd64": "amd64",
    "x86_64": "amd64",
    "x64": "amd64",
    "arm64": "aarch64",
    "aarch64": "aarch64",
    "riscv64": "riscv64",
    "riscv": "riscv64",
}


def _map_arch(arch: str) -> str:
    """Map a user-supplied architecture name to the FreeBSD convention.

    Raises ``ValueError`` for unrecognised values.
    """
    mapped = _ARCH_MAP.get(arch)
    if mapped is None:
        supported = ", ".join(sorted(set(_ARCH_MAP.values())))
        raise ValueError(
            f"Unknown architecture: {arch}  (supported: {supported})"
        )
    return mapped


# Matches a daemonless-parent FROM: group1 = "FROM ", group2 = "ghcr.io/daemonless/<name>:",
# group3 = tag token (literal or ${VAR}), group4 = trailing " AS <stage>" or "".
_DAEMONLESS_FROM = re.compile(r"^(FROM\s+)(ghcr\.io/daemonless/\S+?:)(\S+)(.*)$")
_ARG_DEFAULT = re.compile(r'^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)=["\']?([^"\'\s#]+)["\']?')
_VALID_PORTS_BRANCHES: frozenset[str] = frozenset({"quarterly", "latest"})


def _resolve_parent_refs(containerfile: str, build_args: dict[str, str]) -> list[str]:
    """Return unique expanded ``ghcr.io/daemonless/<name>:<tag>`` FROM refs."""
    if not os.path.exists(containerfile):
        return []
    resolved_args: dict[str, str] = {}
    refs: list[str] = []
    with open(containerfile) as fh:
        for line in fh:
            am = _ARG_DEFAULT.match(line)
            if am:
                resolved_args.setdefault(am.group(1), am.group(2))
                continue
            fm = _DAEMONLESS_FROM.match(line)
            if not fm:
                continue
            merged = {**resolved_args, **build_args}

            def _sub(m: re.Match[str]) -> str:
                name = m.group(1) or m.group(2)
                return merged.get(name, m.group(0))

            expanded_tag = re.sub(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                _sub,
                fm.group(3),
            )
            ref = f"{fm.group(2)}{expanded_tag}"
            if ref not in refs:
                refs.append(ref)
    return refs


def _inspect_parent_pkg_branch(image_ref: str) -> str | None:
    """Read ``io.daemonless.pkg-branch`` from a local or remote parent image."""
    if "$" in image_ref:
        return None
    labels = podman.inspect_labels(image_ref)
    if not labels:
        try:
            proc = subprocess.run(
                ["skopeo", "inspect", f"docker://{image_ref}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                raw = data.get("Labels") if isinstance(data, dict) else None
                if isinstance(raw, dict):
                    labels = raw
        except (OSError, json.JSONDecodeError):
            return None
    branch = labels.get("io.daemonless.pkg-branch")
    return branch if branch in _VALID_PORTS_BRANCHES else None


def _pkg_cache_mount(
    containerfile: str,
    build_args: dict[str, str],
    cache_url: str,
) -> tuple[str | None, str]:
    """Create a temp pkg repo override file pointing FreeBSD repos at cache_url.

    Mounted read-only into ``/usr/local/etc/pkg/repos/99-pkg-cache.conf`` during
    ``podman build`` so every image uses the host pkg cache without modifying
    Containerfiles or baking cache config into the final image.

    Only overrides ``FreeBSD-Ports`` when every daemonless ``FROM`` parent
    declares the same ``io.daemonless.pkg-branch`` label; otherwise caches
    ``FreeBSD-base`` only so a ``latest`` parent is never downgraded to
    ``quarterly``.
    """
    parent_refs = _resolve_parent_refs(containerfile, build_args)
    if not parent_refs:
        return None, ""
    branches = {_inspect_parent_pkg_branch(ref) for ref in parent_refs}
    host = re.sub(r"^https?://", "", cache_url.strip()).rstrip("/")
    lines = [
        f'FreeBSD-base: {{ url: "http://{host}/${{ABI}}/base_release_${{VERSION_MINOR}}", mirror_type: "none" }}\n',
    ]
    desc = "FreeBSD-base"
    if len(branches) == 1:
        branch = next(iter(branches))
        if branch in _VALID_PORTS_BRANCHES:
            lines.append(
                f'FreeBSD-Ports: {{ url: "http://{host}/${{ABI}}/{branch}", mirror_type: "none" }}\n'
            )
            desc = f"FreeBSD-base, FreeBSD-Ports:{branch}"
    fd, path = tempfile.mkstemp(prefix="dbuild-pkg-cache-", suffix=".conf")
    with os.fdopen(fd, "w") as fh:
        fh.writelines(lines)
    os.chmod(path, 0o644)
    return path, desc


def _arch_pin_containerfile(containerfile: str, freebsd_arch: str) -> str:
    """Pin daemonless-parent ``FROM`` refs to the arch-specific tag for non-amd64.

    Cross-CI multi-arch (amd64 on GitHub, aarch64 on a native host) can't rely on
    a shared multi-arch parent tag: in the window between the two CIs publishing,
    that tag is single-arch. So each arch build pulls its parent by an explicit
    arch-suffixed tag instead (``base-core:15.1-pkg`` -> ``...-pkg-aarch64``).

    amd64 is deliberately NOT pinned, even for images where amd64's own
    published tag now gets suffixed too (see ``config.arch_tag_suffix``): amd64
    is always built synchronously on GitHub, in the same pipeline as its
    dependents, so it never has the cross-CI race this exists to avoid.
    Pinning it would mean every multi-arch image's amd64 build hard-depends on
    its parent already publishing a ``-amd64`` tag, which most parents (still
    on the old convention) don't have. Returns the path to build with (the
    original when nothing changed, else a sibling temp file).
    """
    suffix = arch_tag_suffix(freebsd_arch)
    if not suffix or not os.path.exists(containerfile):
        return containerfile
    lines: list[str] = []
    changed = False
    with open(containerfile) as fh:
        for line in fh:
            m = _DAEMONLESS_FROM.match(line)
            if m and not m.group(3).endswith(suffix):
                line = f"{m.group(1)}{m.group(2)}{m.group(3)}{suffix}{m.group(4)}\n"
                changed = True
            lines.append(line)
    if not changed:
        return containerfile
    # System temp dir, not the repo -- COPY is context-relative so the
    # Containerfile's location doesn't matter, and this keeps the tree clean.
    fd, pinned = tempfile.mkstemp(prefix="dbuild-Containerfile.arch-")
    with os.fdopen(fd, "w") as fh:
        fh.writelines(lines)
    return pinned


# ── Build a single variant ───────────────────────────────────────────

def _build_variant(
    cfg: Config,
    variant: Variant,
    arch: str,
    *,
    prefix: str | None = None,
    no_cache: bool = False,
    promote_local: bool = False,
    cache_dirs: list[str] | None = None
) -> str:
    """Build one variant for one architecture.  Returns the build tag."""
    cache_dirs = cache_dirs or []
    extra_args = []
    freebsd_arch = _map_arch(arch)
    build_tag = (
        f"{variant.tag}{arch_tag_suffix(freebsd_arch, cfg.architectures)}"
        if promote_local
        else f"build-{variant.tag}"
    )
    full_build_ref = f"{cfg.full_image}:{build_tag}"

    log.step(f"Building :{variant.tag}  (arch={freebsd_arch})")
    log.info(f"Containerfile: {variant.containerfile}")
    log.info(f"Image: {full_build_ref}")

    # ---- assemble build args ----
    build_args: dict[str, str] = {
        "FREEBSD_ARCH": freebsd_arch,
    }
    # Per-arch overrides first: setdefault means first writer wins, so these
    # beat the shared args below (e.g. arm on a pkg branch amd64 doesn't need).
    for arch_key, overrides in variant.arch_args.items():
        try:
            if _map_arch(arch_key) != freebsd_arch:
                continue
        except ValueError:
            log.warn(f"arch_args: unknown architecture '{arch_key}' (ignored)")
            continue
        for key, val in overrides.items():
            build_args.setdefault(key, val)
    # Merge variant-specific build args (incl. BASE_VERSION).
    for key, val in variant.args.items():
        build_args.setdefault(key, val)
    # Auto-inject pkg_name as PKG_NAME if set and not already provided.
    if variant.pkg_name:
        build_args.setdefault("PKG_NAME", variant.pkg_name)
    # ---- secrets ----
    secrets: dict[str, str] = {}
    if os.environ.get("GITHUB_TOKEN"):
        secrets["github_token"] = "GITHUB_TOKEN"

    # ---- cache directories ----
    if not no_cache:
        cache_prefix = variant.cache_prefix
        for cache_dir in variant.cache_dirs + cache_dirs:
            cache_dir = os.path.join(cache_prefix, cache_dir)
            extra_args.extend(["--volume", cache_dir])

    # ---- run the build ----
    # Pin daemonless-parent FROM refs to the arch-specific tag first so both
    # podman build and pkg-cache label inspection see the exact parent ref.
    from dbuild.config import _load_global_config
    _cache_url = _load_global_config().get("pkg_cache_url")
    containerfile = variant.containerfile
    pkg_cache_conf: str | None = None
    log.timer_start(f"build:{variant.tag}")
    try:
        containerfile = _arch_pin_containerfile(variant.containerfile, freebsd_arch)
        if _cache_url:
            build_args.setdefault("PKG_CACHE_URL", str(_cache_url))
            pkg_cache_conf, cache_desc = _pkg_cache_mount(
                containerfile, build_args, str(_cache_url),
            )
            if pkg_cache_conf:
                extra_args.extend([
                    "--volume",
                    f"{pkg_cache_conf}:/usr/local/etc/pkg/repos/99-pkg-cache.conf:ro",
                ])
                log.info(f"pkg-cache: http://{re.sub(r'^https?://', '', str(_cache_url)).rstrip('/')} ({cache_desc})")
        podman.build(
            containerfile=containerfile,
            tag=full_build_ref,
            build_args=build_args,
            secrets=secrets,
            prefix=prefix,
            no_cache=no_cache,
            extra_args=extra_args,
        )
    finally:
        if containerfile != variant.containerfile:
            with contextlib.suppress(OSError):
                os.unlink(containerfile)
        if pkg_cache_conf:
            with contextlib.suppress(OSError):
                os.unlink(pkg_cache_conf)
    log.timer_stop(f"build:{variant.tag}")

    # ---- extract version ----
    log.step(f"Extracting version for :{variant.tag}")
    app_version = version.extract_version(full_build_ref, cfg.type)
    if app_version:
        log.success(f"Version: {app_version}")
    else:
        log.warn("No version detected")

    # ---- apply OCI labels + manifest annotations ----
    log.step(f"Applying labels for :{variant.tag}")
    oci_labels = labels.build_labels(
        version=app_version,
        variant_tag=variant.tag,
    )
    # GHCR shows the per-tag description only from manifest annotations.
    annotations: dict[str, str] = {}
    if cfg.metadata.description:
        annotations["org.opencontainers.image.description"] = cfg.metadata.description
    labels.apply(full_build_ref, oci_labels, annotations=annotations)

    if promote_local:
        from dbuild.push import _collect_tags
        for tag in _collect_tags(variant, freebsd_arch, app_version):
            if tag == build_tag:
                continue
            alias_ref = f"{cfg.full_image}:{tag}"
            log.info(f"Tagging {full_build_ref} -> {alias_ref}")
            podman.tag(full_build_ref, alias_ref)

    return full_build_ref


# ── Public API ────────────────────────────────────────────────────────

def run(cfg: Config, args: argparse.Namespace) -> None:
    """Build all (or filtered) variants.

    Parameters
    ----------
    cfg:
        Parsed build configuration.
    args:
        CLI arguments.  Recognised attributes:

        * ``variant``  -- build only this tag (optional).
        * ``arch``     -- target architecture override (optional).
        * ``parallel`` -- max concurrent builds; None means sequential.
    """
    if cfg.type == "stack":
        log.info("type: stack — nothing to build")
        return

    variant_filter: str | None = getattr(args, "variant", None)
    arch: str = getattr(args, "arch", None) or default_arch(cfg.architectures)
    parallel: int | None = getattr(args, "parallel", None)
    no_cache: bool = getattr(args, "no_cache", False)
    promote_local: bool = getattr(args, "promote_local", False)
    cache_dirs: list[str] = getattr(args, "cache_dirs", [])

    variants = [
        v for v in cfg.variants
        if variant_filter_matches(v.tag, variant_filter)
    ]

    if not variants:
        log.warn("No variants matched the filter")
        return

    built: list[str] = []

    if parallel is not None and len(variants) > 1:
        workers = parallel if parallel > 0 else len(variants)
        # Pad tag labels to the same width for aligned output
        max_tag_len = max(len(v.tag) for v in variants)
        log.step(f"Building {len(variants)} variants in parallel (workers={workers})")

        futures = {}
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for idx, variant in enumerate(variants):
                colored = log.color_tag(f"{variant.tag:<{max_tag_len}}", idx)
                prefix = f"[{colored}] "
                future = executor.submit(_build_variant, cfg, variant, arch,
                    prefix=prefix,
                    no_cache=no_cache,
                    promote_local=promote_local,
                    cache_dirs=cache_dirs
                )
                futures[future] = variant.tag

            for future in as_completed(futures):
                tag = futures[future]
                try:
                    ref = future.result()
                    built.append(ref)
                except Exception as exc:
                    log.error(f":{tag} failed: {exc}")
                    raise
    else:
        for variant in variants:
            ref = _build_variant(cfg, variant, arch,
                no_cache=no_cache,
                promote_local=promote_local,
                cache_dirs=cache_dirs
            )
            built.append(ref)

    log.step("Build summary")
    for ref in built:
        log.success(f"  {ref}")
