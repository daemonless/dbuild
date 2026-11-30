"""Image layer and filesystem bloat analysis.

Inspects container image layers for size distribution and zombie layers
(cleanup instructions in separate layers that fail to reclaim space),
probes active pkg-slim configuration, and audits the in-container rootfs
for leftover build toolchains, static libraries, development headers,
Python test suites, documentation, and package caches.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from dbuild import log, podman
from dbuild.config import Config


def human_size(num_bytes: int) -> str:
    """Format bytes as a human-readable string (e.g. 14.2 MB, 1.3 GB)."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    num = float(num_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        num /= 1024.0
        if num < 1024.0 or unit == "TB":
            return f"{num:.1f} {unit}"
    return f"{num:.1f} PB"


# Compiler/toolchain packages whose runtime shared libs (libLLVM.so, libgfortran.so)
# may be legitimately required at runtime while compiler payloads are stripped by pkg-slim.
_SLIMMABLE_TOOLCHAIN_PATTERNS = [
    re.compile(r"^devel/llvm\d*", re.IGNORECASE),
    re.compile(r"^lang/gcc\d*", re.IGNORECASE),
    re.compile(r"^devel/binutils", re.IGNORECASE),
]

# Build-only tools that shouldn't linger in production images (use AS builder).
_STANDALONE_BUILD_TOOL_PATTERNS = [
    re.compile(r"^lang/rust", re.IGNORECASE),
    re.compile(r"^lang/go\d*", re.IGNORECASE),
    re.compile(r"^devel/cmake", re.IGNORECASE),
    re.compile(r"^devel/ninja", re.IGNORECASE),
    re.compile(r"^devel/meson", re.IGNORECASE),
    re.compile(r"^devel/gmake", re.IGNORECASE),
    re.compile(r"^devel/bison", re.IGNORECASE),
    re.compile(r"^devel/flex", re.IGNORECASE),
    re.compile(r"^devel/m4", re.IGNORECASE),
    re.compile(r"^devel/git-tiny", re.IGNORECASE),
    re.compile(r"^devel/git", re.IGNORECASE),
]

# Combined list kept for compatibility.
_BUILD_TOOL_PATTERNS = _SLIMMABLE_TOOLCHAIN_PATTERNS + _STANDALONE_BUILD_TOOL_PATTERNS

_TIER_DROPIN_MAP = {
    "10-docs.conf": "docs",
    "20-dev.conf": "dev",
    "30-toolchain.conf": "toolchain",
}

_STANDALONE_CLEANUP_RE = re.compile(
    r"(?:/bin/sh -c\s+)?(?:rm\s+-[a-zA-Z]*r[a-zA-Z]*f|pkg\s+clean)",
    re.IGNORECASE,
)


@dataclass
class LayerInfo:
    id: str
    size_bytes: int
    size_human: str
    created_by: str
    comment: str = ""
    is_nop: bool = False


@dataclass
class BloatItem:
    category: str
    title: str
    size_bytes: int
    size_human: str
    details: list[str] = field(default_factory=list)
    recommendation: str = ""


@dataclass
class PkgSlimInfo:
    installed: bool = False
    enabled: bool = False
    tiers: list[str] = field(default_factory=list)
    dropins: list[str] = field(default_factory=list)
    custom_dropins: list[str] = field(default_factory=list)
    pattern_count: int = 0


@dataclass
class AnalysisReport:
    image: str
    total_size_bytes: int
    total_size_human: str
    layers: list[LayerInfo] = field(default_factory=list)
    bloat_items: list[BloatItem] = field(default_factory=list)
    zombie_layers: list[dict[str, Any]] = field(default_factory=list)
    potential_savings_bytes: int = 0
    potential_savings_human: str = "0 B"
    rootfs_audit_available: bool = True
    pkg_slim: PkgSlimInfo | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_history_json(raw_history: list[dict[str, Any]]) -> list[LayerInfo]:
    """Parse output of ``podman history --format json`` into LayerInfo models."""
    layers: list[LayerInfo] = []
    for item in raw_history:
        layer_id = str(item.get("id") or item.get("Id") or "<missing>")
        raw_size = item.get("size")
        if raw_size is None:
            raw_size = item.get("Size", 0)
        size_bytes = int(raw_size)
        created_by = str(item.get("CreatedBy") or item.get("created_by") or "")
        comment = str(item.get("comment") or item.get("Comment") or "")
        is_nop = "#(nop)" in created_by or "# (nop)" in created_by

        layers.append(
            LayerInfo(
                id=layer_id,
                size_bytes=size_bytes,
                size_human=human_size(size_bytes),
                created_by=created_by.strip(),
                comment=comment.strip(),
                is_nop=is_nop,
            )
        )
    return layers


def detect_zombie_layers(layers: list[LayerInfo]) -> list[dict[str, Any]]:
    """Detect separate cleanup RUN layers that cannot reclaim disk space."""
    zombies: list[dict[str, Any]] = []
    for idx, layer in enumerate(layers):
        cmd = layer.created_by
        # Check for standalone cleanup commands like `RUN rm -rf /var/cache/pkg`
        if _STANDALONE_CLEANUP_RE.search(cmd) and "pkg install" not in cmd and "make" not in cmd and "fetch" not in cmd and "curl" not in cmd:
            zombies.append({
                "layer_index": idx,
                "layer_id": layer.id[:12] if len(layer.id) >= 12 else layer.id,
                "command": cmd,
                "reason": (
                    "Separate cleanup layer does not reclaim disk space from parent "
                    "layers due to OCI copy-on-write semantics. Combine file deletion "
                    "into the same RUN instruction using '&&'."
                ),
            })
    return zombies


# In-container probe script using only standard FreeBSD base utilities (/bin/sh, du, find, pkg).
# Uses FreeBSD's apparent-size flag (-A) when available so ZFS compression does not underreport
# sizes relative to OCI layer bytes.
_PROBE_SCRIPT = (
    "DU='du -skA'; du -skA / >/dev/null 2>&1 || DU='du -sk'; "
    "echo '===PKG_SLIM===' && "
    "(command -v pkg-slim >/dev/null 2>&1 && echo 'installed=1' || echo 'installed=0'); "
    "for f in /usr/local/etc/pkg/daemonless-slim.d/*.conf; do "
    "  [ -e \"$f\" ] && echo \"dropin=$(basename \"$f\")\"; "
    "done; "
    "printf 'patterns=%s\\n' \"$(pkg config FILES_IGNORE_GLOB 2>/dev/null | awk 'NF { c++ } END { print c + 0 }')\"; "
    "echo '===PKGS===' && "
    "pkg query '%o\\t%n\\t%v\\t%sb\\t%a' 2>/dev/null || true; "
    "echo '===TOOLCHAIN_PATHS===' && "
    "$DU /usr/local/llvm*/bin /usr/local/llvm*/include /usr/local/llvm*/lib/clang "
    "/usr/local/llvm*/lib/cmake /usr/local/llvm*/share "
    "/usr/local/llvm*/lib/libclang*.so* /usr/local/llvm*/lib/libMLIR*.so* /usr/local/llvm*/lib/liblldb*.so* "
    "/usr/local/libexec/gcc* /usr/local/lib/gcc*/gcc /usr/local/lib/gcc*/include "
    "/usr/local/lib32/gcc* /usr/local/share/gcc-* /usr/local/*-portbld-freebsd* "
    "/usr/local/bin/gcc* /usr/local/bin/g++* /usr/local/bin/gfortran* "
    "/usr/local/bin/ld /usr/local/bin/ld.bfd /usr/local/bin/ld.gold "
    "/usr/local/bin/as /usr/local/bin/ar /usr/local/bin/nm "
    "/usr/local/bin/objdump /usr/local/bin/objcopy /usr/local/bin/readelf /usr/local/bin/strip "
    "2>/dev/null || true; "
    "echo '===STATIC_LIBS===' && "
    "find /usr/local /usr/lib -name '*.a' -exec $DU {} + 2>/dev/null || true; "
    "echo '===DIRECTORIES===' && "
    "$DU /usr/local/include /usr/local/libdata/pkgconfig "
    "/usr/local/share/doc /usr/local/share/man /usr/local/man /usr/local/lib/perl5/*/man "
    "/usr/local/share/examples /usr/local/share/info "
    "/usr/local/lib/python*/test /usr/local/lib/python*/idlelib /usr/local/lib/python*/turtledemo "
    "/var/cache/pkg /var/db/pkg/repos /tmp /var/tmp 2>/dev/null || true; "
    "echo '===REPO_SQLITE===' && "
    "$DU /var/db/pkg/repo-*.sqlite 2>/dev/null || true; "
    "echo '===END==='"
)


def _parse_pkg_slim_section(lines: list[str]) -> PkgSlimInfo:
    """Parse ===PKG_SLIM=== probe output into PkgSlimInfo."""
    installed = False
    dropins: list[str] = []
    tiers: list[str] = []
    custom_dropins: list[str] = []
    pattern_count = 0

    for line in lines:
        if line.startswith("installed="):
            installed = line.split("=", 1)[1].strip() == "1"
        elif line.startswith("dropin="):
            name = line.split("=", 1)[1].strip()
            if not name:
                continue
            dropins.append(name)
            tier = _TIER_DROPIN_MAP.get(name)
            if tier:
                if tier not in tiers:
                    tiers.append(tier)
            elif name not in custom_dropins:
                custom_dropins.append(name)
        elif line.startswith("patterns="):
            try:
                pattern_count = int(line.split("=", 1)[1].strip())
            except ValueError:
                pattern_count = 0

    return PkgSlimInfo(
        installed=installed,
        enabled=bool(dropins) and pattern_count > 0,
        tiers=tiers,
        dropins=dropins,
        custom_dropins=custom_dropins,
        pattern_count=pattern_count,
    )


def _parse_du_lines(lines: list[str]) -> list[tuple[str, int]]:
    """Parse ``du -sk`` / ``du -skA`` tab-separated lines into ``(path, bytes)``."""
    entries: list[tuple[str, int]] = []
    for line in lines:
        parts = line.split("\t", 1)
        if len(parts) == 2:
            try:
                entries.append((parts[1], int(parts[0]) * 1024))
            except ValueError:
                continue
    return entries


def _slim_recommendation(
    pkg_slim: PkgSlimInfo | None,
    tier: str,
    *,
    note: str = "",
) -> str:
    """Build a pkg-slim recommendation aware of whether the tier is already active."""
    if pkg_slim and pkg_slim.enabled and tier in pkg_slim.tiers:
        return (
            f"pkg-slim '{tier}' tier is already enabled, so these files came from an earlier "
            f"layer or manual install; run 'pkg upgrade -f' or enable pkg-slim before 'pkg install'."
        )
    suffix = f", {note}" if note else ""
    return f"Run 'pkg-slim enable' ({tier} tier{suffix}) before 'pkg install' in your Containerfile."


def parse_probe_report(
    output: str,
    threshold_bytes: int = 1024 * 1024,
) -> tuple[list[BloatItem], PkgSlimInfo | None]:
    """Parse raw probe output into categorized BloatItems and optional PkgSlimInfo."""
    bloat: list[BloatItem] = []

    sections: dict[str, list[str]] = {}
    current_sec = "NONE"
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("===") and line.endswith("==="):
            current_sec = line.strip("=")
            sections[current_sec] = []
        elif current_sec != "NONE" and line:
            sections[current_sec].append(line)

    pkg_slim: PkgSlimInfo | None = None
    if "PKG_SLIM" in sections:
        pkg_slim = _parse_pkg_slim_section(sections["PKG_SLIM"])

    # 1. Build Toolchains & Compilers
    pkg_lines = sections.get("PKGS", [])
    standalone_pkgs: list[tuple[str, str, int]] = []
    slimmable_pkgs: list[tuple[str, str, int]] = []

    for pl in pkg_lines:
        parts = pl.split("\t")
        if len(parts) < 4:
            continue
        origin, name, _ver, size_str = parts[0], parts[1], parts[2], parts[3]
        try:
            pkg_size = int(size_str)
        except ValueError:
            continue

        if any(p.search(origin) or p.search(name) for p in _SLIMMABLE_TOOLCHAIN_PATTERNS):
            slimmable_pkgs.append((origin, name, pkg_size))
        elif any(p.search(origin) or p.search(name) for p in _STANDALONE_BUILD_TOOL_PATTERNS):
            standalone_pkgs.append((origin, name, pkg_size))

    has_toolchain_probe = "TOOLCHAIN_PATHS" in sections
    if has_toolchain_probe:
        # Measure actual on-disk strippable compiler payloads so slimmed images
        # preserving libLLVM.so / libgfortran.so do not trigger false positives.
        # Exclude *.a here since static archives are accounted for in STATIC_LIBS.
        tc_entries = [
            (p, sz) for p, sz in _parse_du_lines(sections["TOOLCHAIN_PATHS"]) if not p.endswith(".a")
        ]
        tc_disk_bytes = sum(sz for _, sz in tc_entries)
        standalone_bytes = sum(sz for _, _, sz in standalone_pkgs)
        total_tc_bytes = tc_disk_bytes + standalone_bytes

        if total_tc_bytes >= threshold_bytes:
            details: list[str] = []
            for path, sz in sorted(tc_entries, key=lambda x: x[1], reverse=True)[:8]:
                if sz > 0:
                    details.append(f"{path}: {human_size(sz)}")
            if len(tc_entries) > 8:
                details.append(f"... and {len(tc_entries) - 8} more toolchain paths")
            for orig, name, sz in sorted(standalone_pkgs, key=lambda x: x[2], reverse=True)[:6]:
                details.append(f"{orig} ({name}): {human_size(sz)}")

            if tc_disk_bytes > 0 and standalone_pkgs:
                rec = (
                    _slim_recommendation(pkg_slim, "toolchain")
                    + " Move standalone build tools ("
                    + ", ".join(p[1] for p in standalone_pkgs[:4])
                    + ") to a multi-stage 'AS builder'."
                )
                title = "Build Toolchains & Compilers"
            elif tc_disk_bytes > 0:
                if pkg_slim and pkg_slim.enabled and "toolchain" in pkg_slim.tiers:
                    rec = _slim_recommendation(pkg_slim, "toolchain")
                else:
                    rec = (
                        "Run 'pkg-slim enable' (toolchain tier) before 'pkg install' to strip "
                        "compiler binaries while keeping runtime libs (libLLVM.so, libgfortran.so), "
                        "or use a multi-stage 'AS builder'."
                    )
                title = f"Compiler Toolchain Payloads ({len(tc_entries)} paths)"
            else:
                rec = (
                    "Use a multi-stage build (e.g. 'AS builder') so build-only tools ("
                    f"{', '.join(p[1] for p in standalone_pkgs[:5])}) do not ship in the runtime image."
                )
                title = f"Build-Only Tools ({len(standalone_pkgs)} packages)"

            bloat.append(
                BloatItem(
                    category="toolchain",
                    title=title,
                    size_bytes=total_tc_bytes,
                    size_human=human_size(total_tc_bytes),
                    details=details,
                    recommendation=rec,
                )
            )
    else:
        # Fallback for legacy probe strings without ===TOOLCHAIN_PATHS===.
        build_pkgs = slimmable_pkgs + standalone_pkgs
        build_bytes = sum(sz for _, _, sz in build_pkgs)
        if build_pkgs and build_bytes >= threshold_bytes:
            details = [
                f"{orig} ({name}): {human_size(sz)}"
                for orig, name, sz in sorted(build_pkgs, key=lambda x: x[2], reverse=True)[:10]
            ]
            if slimmable_pkgs:
                rec = (
                    "Run 'pkg-slim enable' before 'pkg install' to strip compiler payloads "
                    "while keeping runtime libs, or use a multi-stage 'AS builder'."
                )
            else:
                rec = (
                    "Use a multi-stage build (e.g. 'AS builder') so build-only tools ("
                    f"{', '.join(p[1] for p in build_pkgs[:5])}) do not ship in the runtime image."
                )
            bloat.append(
                BloatItem(
                    category="toolchain",
                    title=f"Build Toolchains & Compilers ({len(build_pkgs)} packages)",
                    size_bytes=build_bytes,
                    size_human=human_size(build_bytes),
                    details=details,
                    recommendation=rec,
                )
            )

    # 2. Static Libraries (*.a)
    static_files = _parse_du_lines(sections.get("STATIC_LIBS", []))
    static_bytes = sum(sz for _, sz in static_files)

    if static_files and static_bytes >= threshold_bytes:
        details = [
            f"{path}: {human_size(sz)}"
            for path, sz in sorted(static_files, key=lambda x: x[1], reverse=True)[:8]
        ]
        if len(static_files) > 8:
            details.append(f"... and {len(static_files) - 8} more static archives")
        bloat.append(
            BloatItem(
                category="static_libs",
                title=f"Static Libraries ({len(static_files)} files)",
                size_bytes=static_bytes,
                size_human=human_size(static_bytes),
                details=details,
                recommendation=_slim_recommendation(pkg_slim, "dev"),
            )
        )

    # 3. Directories (Headers, Docs, Python tests, Cache)
    dir_entries = _parse_du_lines(sections.get("DIRECTORIES", []))
    dir_sizes = dict(dir_entries)

    # Development Headers & pkg-config metadata
    header_paths = [
        (p, sz)
        for p, sz in dir_entries
        if p in ("/usr/local/include", "/usr/local/libdata/pkgconfig") and sz > 0
    ]
    inc_bytes = sum(sz for _, sz in header_paths)
    if inc_bytes >= threshold_bytes:
        bloat.append(
            BloatItem(
                category="headers",
                title="Development Headers & pkg-config",
                size_bytes=inc_bytes,
                size_human=human_size(inc_bytes),
                details=[f"{p}: {human_size(sz)}" for p, sz in sorted(header_paths, key=lambda x: x[1], reverse=True)],
                recommendation=_slim_recommendation(pkg_slim, "dev"),
            )
        )

    # Python stdlib test suite & GUI demos
    py_dev_paths = [
        (p, sz)
        for p, sz in dir_entries
        if sz > 0 and (
            p.startswith("/usr/local/lib/python")
            and (p.endswith("/test") or p.endswith("/idlelib") or p.endswith("/turtledemo"))
        )
    ]
    py_dev_bytes = sum(sz for _, sz in py_dev_paths)
    if py_dev_bytes >= threshold_bytes:
        bloat.append(
            BloatItem(
                category="python_dev",
                title="Python Test Suite & GUI Demos",
                size_bytes=py_dev_bytes,
                size_human=human_size(py_dev_bytes),
                details=[f"{p}: {human_size(sz)}" for p, sz in sorted(py_dev_paths, key=lambda x: x[1], reverse=True)],
                recommendation=_slim_recommendation(pkg_slim, "dev", note="pkg-slim >= 0.1.2"),
            )
        )

    # Documentation, Man Pages, Examples & Info
    doc_paths = [
        (p, sz)
        for p, sz in dir_entries
        if sz > 0 and (
            p in (
                "/usr/local/share/doc",
                "/usr/local/share/man",
                "/usr/local/man",
                "/usr/local/share/examples",
                "/usr/local/share/info",
            )
            or (p.startswith("/usr/local/lib/perl5/") and p.endswith("/man"))
        )
    ]
    doc_bytes = sum(sz for _, sz in doc_paths)
    if doc_bytes >= threshold_bytes:
        bloat.append(
            BloatItem(
                category="docs",
                title="Manual & Documentation Pages",
                size_bytes=doc_bytes,
                size_human=human_size(doc_bytes),
                details=[f"{p}: {human_size(sz)}" for p, sz in sorted(doc_paths, key=lambda x: x[1], reverse=True)],
                recommendation=_slim_recommendation(pkg_slim, "docs"),
            )
        )

    # Package Caches & Repo Catalogs
    cache_bytes = dir_sizes.get("/var/cache/pkg", 0) + dir_sizes.get("/var/db/pkg/repos", 0)
    for _, sz in _parse_du_lines(sections.get("REPO_SQLITE", [])):
        cache_bytes += sz

    # Flag cache if > 64 KB
    if cache_bytes > 64 * 1024:
        bloat.append(
            BloatItem(
                category="cache",
                title="Package Cache & Catalogs (/var/cache/pkg)",
                size_bytes=cache_bytes,
                size_human=human_size(cache_bytes),
                details=[f"Leftover pkg cache/catalogs: {human_size(cache_bytes)}"],
                recommendation="Ensure your RUN layer ends with 'pkg clean -ay && rm -rf /var/cache/pkg/* /var/db/pkg/repos/* /var/db/pkg/repo-*.sqlite'.",
            )
        )

    return bloat, pkg_slim


def parse_probe_output(output: str, threshold_bytes: int = 1024 * 1024) -> list[BloatItem]:
    """Parse raw probe output into categorized BloatItems."""
    items, _ = parse_probe_report(output, threshold_bytes=threshold_bytes)
    return items


def analyze_image(
    image: str,
    threshold_mb: float = 5.0,
    *,
    skip_container_audit: bool = False,
    quiet: bool = False,
) -> AnalysisReport:
    """Analyze an image's layer history and in-container filesystem bloat."""
    threshold_bytes = int(threshold_mb * 1024 * 1024)

    # 1. Layer History
    try:
        raw_history = podman.history(image, quiet=quiet)
    except Exception as e:
        return AnalysisReport(
            image=image,
            total_size_bytes=0,
            total_size_human="0 B",
            error_message=f"Failed to inspect image history: {e}",
            rootfs_audit_available=False,
        )

    if not raw_history:
        return AnalysisReport(
            image=image,
            total_size_bytes=0,
            total_size_human="0 B",
            error_message=f"Image {image!r} not found or has empty history",
            rootfs_audit_available=False,
        )

    layers = parse_history_json(raw_history)
    total_size = sum(layer.size_bytes for layer in layers)
    zombies = detect_zombie_layers(layers)

    # 2. In-Container Rootfs Probe
    bloat_items: list[BloatItem] = []
    pkg_slim: PkgSlimInfo | None = None
    audit_available = True

    if not skip_container_audit:
        try:
            probe_out = podman.run_in(image, _PROBE_SCRIPT, quiet=quiet)
            bloat_items, pkg_slim = parse_probe_report(probe_out, threshold_bytes=threshold_bytes)
        except Exception as e:
            if not quiet:
                log.warn(f"Could not execute in-container audit on {image}: {e}")
            audit_available = False

    potential_savings = sum(b.size_bytes for b in bloat_items)

    return AnalysisReport(
        image=image,
        total_size_bytes=total_size,
        total_size_human=human_size(total_size),
        layers=layers,
        bloat_items=bloat_items,
        zombie_layers=zombies,
        potential_savings_bytes=potential_savings,
        potential_savings_human=human_size(potential_savings),
        rootfs_audit_available=audit_available,
        pkg_slim=pkg_slim,
    )


def _format_pkg_slim_status(info: PkgSlimInfo) -> str:
    """Format PkgSlimInfo as a short human-readable summary line."""
    if info.enabled:
        parts: list[str] = []
        if info.tiers:
            parts.append(f"tiers: {', '.join(info.tiers)}")
        if info.custom_dropins:
            parts.append(f"custom: {', '.join(info.custom_dropins)}")
        parts.append(f"{info.pattern_count} patterns")
        return f"enabled ({'; '.join(parts)})"
    if info.dropins and info.pattern_count == 0:
        return f"misconfigured ({', '.join(info.dropins)} present, 0 active patterns; check pkg.conf)"
    if info.installed:
        return "disabled (installed, 0 active patterns)"
    return "not installed"


def print_report(report: AnalysisReport, threshold_mb: float = 5.0) -> None:
    """Print an analysis report to terminal."""
    if report.error_message:
        log.error(report.error_message)
        return

    print()
    log.step(f"Image Analysis: {report.image}")
    log.info(f"Total Image Size: {report.total_size_human} ({report.total_size_bytes:,} bytes)")
    log.info(f"Total Layers:     {len(report.layers)}")
    if report.pkg_slim is not None:
        log.info(f"pkg-slim:         {_format_pkg_slim_status(report.pkg_slim)}")

    # Zombie layers
    if report.zombie_layers:
        print()
        log.warn(f"Detected {len(report.zombie_layers)} Zombie / Dead Cleanup Layer(s):")
        for z in report.zombie_layers:
            log.warn(f"  • Layer [{z['layer_id']}]: {z['command']}")
            log.info(f"    ↳ {z['reason']}")

    # Top largest layers
    sorted_layers = sorted(report.layers, key=lambda layer: layer.size_bytes, reverse=True)
    large_layers = [layer for layer in sorted_layers if layer.size_bytes >= threshold_mb * 1024 * 1024]

    print()
    log.step(f"Largest Layers (>= {threshold_mb} MB)")
    if not large_layers:
        log.info(f"  All layers are under {threshold_mb} MB.")
    else:
        for idx, layer in enumerate(large_layers[:6], 1):
            pct = (layer.size_bytes / report.total_size_bytes * 100) if report.total_size_bytes > 0 else 0
            layer_id = layer.id[:12] if len(layer.id) >= 12 else layer.id
            cmd = layer.created_by
            if len(cmd) > 80:
                cmd = cmd[:77] + "..."
            log.info(f"  {idx}. {layer.size_human:>9} ({pct:4.1f}%) [{layer_id}] {cmd}")

    # Rootfs bloat findings
    print()
    log.step("Rootfs Bloat & Artifact Audit")
    if not report.rootfs_audit_available:
        log.warn("  (In-container audit skipped or unavailable; layer analysis only)")
    elif not report.bloat_items:
        log.success("  No toolchains, static libraries, or uncleaned caches detected!")
    else:
        for b in report.bloat_items:
            pct = (b.size_bytes / report.total_size_bytes * 100) if report.total_size_bytes > 0 else 0
            log.warn(f"  • {b.title} — {b.size_human} ({pct:.1f}% of image)")
            for d in b.details:
                log.info(f"      - {d}")
            if b.recommendation:
                log.success(f"      Recommendation: {b.recommendation}")

        print()
        log.step("Optimization Summary")
        savings_pct = (
            (report.potential_savings_bytes / report.total_size_bytes * 100)
            if report.total_size_bytes > 0
            else 0
        )
        log.success(
            f"Potential Recoverable Space: {report.potential_savings_human} ({savings_pct:.1f}% reduction)"
        )
    print()


def run_analyze(cfg: Config, args: argparse.Namespace) -> int:
    """CLI entrypoint for 'dbuild analyze'."""
    image = getattr(args, "image", None)
    img_name = getattr(cfg, "image", None) or getattr(cfg, "name", None) or "image"

    if not image:
        # Default to the first detected/configured variant
        variants = getattr(cfg, "variants", [])
        variant_filter = getattr(args, "variant", None)
        if variant_filter:
            want = set(variant_filter.split(","))
            variants = [v for v in variants if v.tag in want]

        tag = variants[0].tag if variants else "latest"
        registry = getattr(cfg, "registry", "localhost")
        candidates = [
            f"localhost/{img_name}:{tag}",
            f"localhost/{img_name}:build-{tag}",
            f"{registry}/{img_name}:{tag}",
            f"{registry}/{img_name}:build-{tag}",
            f"ghcr.io/daemonless/{img_name}:{tag}",
            f"ghcr.io/daemonless/{img_name}:build-{tag}",
        ]
        found = next((c for c in candidates if podman.image_exists(c)), None)
        if not found and getattr(args, "pull", False):
            pull_target = f"{registry}/{img_name}:{tag}"
            log.info(f"Pulling {pull_target} from registry...")
            try:
                podman.pull(pull_target)
                found = pull_target
            except Exception as e:
                log.error(f"Failed to pull {pull_target}: {e}")
                return 1

        if found:
            image = found
        else:
            log.error(
                f"No local image found for {img_name} (checked {', '.join(candidates[:3])}).\n"
                f"  ↳ To pull and analyze from the registry: dbuild analyze --pull\n"
                f"  ↳ Or build locally first:                dbuild build"
            )
            return 1
    elif not podman.image_exists(image) and getattr(args, "pull", False):
        log.info(f"Pulling {image} from registry...")
        try:
            podman.pull(image)
        except Exception as e:
            log.error(f"Failed to pull {image}: {e}")
            return 1

    threshold_mb = getattr(args, "threshold_mb", 5.0)
    skip_container = getattr(args, "skip_container", False)
    is_json = bool(getattr(args, "json_output", False))
    report = analyze_image(
        image,
        threshold_mb=threshold_mb,
        skip_container_audit=skip_container,
        quiet=is_json,
    )

    if is_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print_report(report, threshold_mb=threshold_mb)

    return 1 if report.error_message else 0
