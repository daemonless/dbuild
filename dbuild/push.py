"""Push orchestration for built container images.

For each variant (optionally filtered by ``--variant``):

1. Detects the CI environment and checks if this is a PR build (skips push).
2. Logs in to the primary registry.
3. Tags the ``build-{tag}`` image with the final tag and any aliases.
4. Pushes all tags.
5. Mirrors to a secondary Docker Hub registry when ``DOCKERHUB_USERNAME``
   is set in the environment.

This module does NOT build or test.  It uses :mod:`dbuild.registry` backends
and :mod:`dbuild.ci` for environment detection.
"""

from __future__ import annotations

import argparse
import os
import re

from dbuild import ci as ci_mod
from dbuild import log, podman
from dbuild import registry as registry_mod
from dbuild.config import Config, Variant, arch_tag_suffix, default_arch, variant_filter_matches

VERSION_PLACEHOLDER = "{version}"


def _sanitize_version(version: str) -> str:
    # OCI tags allow only [A-Za-z0-9_.-]; FreeBSD epoch versions ("8.1.2_1,1")
    # carry a comma. Faithful version stays in the image.version label.
    return re.sub(r"[^A-Za-z0-9_.-]", "_", version.lstrip("v"))


def _version_tag(version: str, variant_tag: str) -> str:
    """Build a version tag like ``32.0.5`` or ``32.0.5-pkg``."""
    v = _sanitize_version(version)
    if variant_tag == "latest":
        return v
    return f"{v}-{variant_tag}"


def expand_alias(alias: str, version: str | None) -> str | None:
    """Resolve ``{version}`` in *alias*; None when it can't be resolved yet."""
    if VERSION_PLACEHOLDER not in alias:
        return alias
    if not version:
        return None
    return alias.replace(VERSION_PLACEHOLDER, _sanitize_version(version))


def _collect_tags(
    variant: Variant,
    arch: str,
    version: str | None = None,
    architectures: list[str] | None = None,
    *,
    include_version_tag: bool = True,
) -> list[str]:
    """Return all tags that should be pushed for *variant* and *arch*.

    The primary tag is always first, followed by any aliases,
    then the versioned tag (e.g. ``32.0.5-pkg``) unless disabled (e.g.
    ``type: base`` images whose variant tag is already the OS release).
    Non-amd64 architectures get an arch suffix (e.g. ``15-aarch64``);
    for genuinely multi-arch images amd64 gets one too (see
    ``config.arch_tag_suffix``).
    """
    suffix = arch_tag_suffix(arch, architectures)
    tags = [f"{variant.tag}{suffix}"]
    for alias in variant.aliases:
        expanded = expand_alias(alias, version)
        if expanded is None:
            continue
        suffixed = f"{expanded}{suffix}"
        if suffixed not in tags:
            tags.append(suffixed)
    if version and include_version_tag:
        vtag = f"{_version_tag(version, variant.tag)}{suffix}"
        if vtag not in tags:
            tags.append(vtag)
    return tags


def _local_tag_variant(cfg: Config, variant: Variant, arch: str) -> list[str]:
    """Tag ``build-{tag}`` with its final tag, aliases, and version tag.

    Does not touch the registry. Returns the list of tags applied.
    Raises ``RuntimeError`` if no ``build-{tag}`` image exists locally.
    """
    build_ref = f"{cfg.full_image}:build-{variant.tag}"
    if not podman.image_exists(build_ref):
        raise RuntimeError(
            f"No build-{variant.tag} image found -- run `dbuild build` first"
        )

    # Read version from OCI label applied during build.
    labels = podman.inspect_labels(build_ref)
    version = labels.get("org.opencontainers.image.version")

    tags = _collect_tags(
        variant,
        arch,
        version,
        cfg.architectures,
        include_version_tag=(cfg.type != "base"),
    )

    for tag in tags:
        final_ref = f"{cfg.full_image}:{tag}"
        log.info(f"Tagging {build_ref} -> {final_ref}")
        podman.tag(build_ref, final_ref)

    return tags


def _push_variant(
    cfg: Config,
    variant: Variant,
    arch: str,
    *,
    reg: registry_mod.RegistryBase,
    mirror_reg: registry_mod.RegistryBase | None = None,
) -> None:
    """Tag and push a single variant to the primary (and optional mirror) registry."""
    tags = _local_tag_variant(cfg, variant, arch)

    log.step(f"Pushing :{variant.tag}")

    # Push each tag to the primary registry.
    for tag in tags:
        reg.push(cfg.full_image, tag)

    # Mirror to secondary registry (e.g. Docker Hub).
    if mirror_reg is not None:
        log.step(f"Mirroring :{variant.tag} to secondary registry")
        for tag in tags:
            src_ref = f"{cfg.full_image}:{tag}"
            # Derive the mirror image name by replacing the primary registry
            # prefix with the mirror registry URL.
            mirror_image = src_ref.replace(cfg.registry, mirror_reg.url, 1)
            mirror_reg.copy(src_ref, mirror_image)


def run(cfg: Config, args: argparse.Namespace) -> None:
    """Push all (or filtered) variants.

    Parameters
    ----------
    cfg:
        Parsed build configuration.
    args:
        CLI arguments.  Recognised attributes:

        * ``variant`` -- push only this tag (optional).
    """
    # ---- CI detection ----
    ci = ci_mod.detect()

    if ci.should_skip("push"):
        log.info("Skipping push ([skip push] in commit message)")
        return

    if ci.is_pr():
        log.warn("Pull-request build detected -- skipping push")
        return

    # ---- primary registry login ----
    token = ci.get_token()
    actor = ci.get_actor()
    primary_reg = registry_mod.for_url(cfg.registry, token)

    if token and actor:
        primary_reg.login(token, actor)
    else:
        log.warn(
            "No token/actor available -- assuming already logged in "
            "(set GITHUB_TOKEN / GITHUB_ACTOR for automatic login)"
        )

    # ---- optional Docker Hub mirror ----
    mirror_reg: registry_mod.RegistryBase | None = None
    dh_username = os.environ.get("DOCKERHUB_USERNAME")
    dh_token = os.environ.get("DOCKERHUB_TOKEN")
    if ci.should_skip("push:dockerhub"):
        log.info("Skipping Docker Hub mirror ([skip push:dockerhub] in commit message)")
    elif dh_username and dh_token:
        log.info("Docker Hub mirroring enabled")
        # Extract org from primary registry (e.g. ghcr.io/daemonless -> daemonless)
        parts = cfg.registry.split("/", 1)
        dh_org = dh_username if len(parts) < 2 else parts[1]
        mirror_reg = registry_mod.for_url(f"docker.io/{dh_org}", dh_token)
        mirror_reg.login(dh_token, dh_username)

    # ---- push each variant ----
    variant_filter: str | None = getattr(args, "variant", None)
    arch: str = getattr(args, "arch", None) or default_arch(cfg.architectures)
    pushed: list[str] = []

    for variant in cfg.variants:
        if not variant_filter_matches(variant.tag, variant_filter):
            continue
        _push_variant(
            cfg,
            variant,
            arch,
            reg=primary_reg,
            mirror_reg=mirror_reg,
        )
        pushed.append(variant.tag)

    if not pushed:
        log.warn("No variants matched the filter")
        return

    log.step("Push summary")
    for tag in pushed:
        log.success(f"  :{tag}")
