"""Lint daemonless image repos for common issues.

Auto-detects scope: if CWD is an image repo, lints just CWD.
Otherwise lints all subdirectories (e.g. run from the workspace root).
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

from dbuild import choices as choices_mod
from dbuild.config import (
    LEGACY_CATEGORIES,
    VALID_CATEGORIES,
    VALID_IMAGE_CLASSES,
    VALID_TYPES,
    is_cli_name,
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_CF_CATEGORY_LABEL_RE = re.compile(r'io\.daemonless\.category="([^"{}$]+)"')
_SCREENSHOT_MAX_BYTES = int(1.5 * 1024 * 1024)

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]

# sed substitution deleting an underscore-led suffix, e.g. s/_[0-9]*$//
# — the port-revision strip. Legit version-line seds (s/^v...//, pkg info
# parsing) don't start their pattern with '_'.
_VERSION_STRIP_RE = re.compile(r"s/_[^/]*//")

_STANDALONE_CLEANUP_RE = re.compile(
    r"^\s*(?:rm\s+-[a-zA-Z]*r[a-zA-Z]*f\s+/(?:var/cache|var/db/pkg|tmp|usr/local/include)|pkg\s+clean)",
    re.IGNORECASE,
)

_ARG_GH_API_RE = re.compile(
    r'^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["\']?[^"\'\s]*api\.github\.com'
)
_RUN_SEG_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\n]|\$\()")
_DAEMONLESS_FETCH_RE = re.compile(r"\bdaemonless\s+fetch\b")
_PLAIN_FETCH_RE = re.compile(r"(?:^|[\s(=])(?:/usr/bin/)?fetch\b")
_GITHUB_TOKEN_MOUNT_RE = re.compile(r"--mount=type=secret,id=github_token\b")


def _lint_containerfile_github_fetch(cf_path: Path, lines: list[str]) -> list[str]:
    """Warn when a RUN step fetches api.github.com without daemonless fetch + github_token."""
    gh_api_vars: set[str] = set()
    for line in lines:
        m = _ARG_GH_API_RE.match(line)
        if m:
            gh_api_vars.add(m.group(1))

    var_pattern = (
        re.compile(
            r"(?:api\.github\.com|"
            + "|".join(rf"\$\{{?{re.escape(v)}\}}?" for v in sorted(gh_api_vars))
            + r")"
        )
        if gh_api_vars
        else re.compile(r"api\.github\.com")
    )

    warnings: list[str] = []
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if stripped.startswith("RUN ") or stripped == "RUN":
            start_line = i + 1
            cmd_parts = [stripped[4:].strip() if stripped.startswith("RUN ") else ""]
            curr = lines[i]
            while curr.rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                curr = lines[i]
                cmd_parts.append(curr.strip().rstrip("\\"))
            full_cmd = " ".join(cmd_parts)
            has_mount = _GITHUB_TOKEN_MOUNT_RE.search(full_cmd) is not None

            for seg in _RUN_SEG_SPLIT_RE.split(full_cmd):
                if not var_pattern.search(seg):
                    continue
                if _DAEMONLESS_FETCH_RE.search(seg):
                    if not has_mount:
                        warnings.append(
                            f"{cf_path.name}:{start_line}: RUN uses 'daemonless fetch'"
                            " for api.github.com without '--mount=type=secret,id=github_token'"
                            " — mount the secret so CI uses the 5,000/hr GitHub token"
                        )
                        break
                elif _PLAIN_FETCH_RE.search(seg):
                    warnings.append(
                        f"{cf_path.name}:{start_line}: RUN fetches api.github.com with"
                        " plain 'fetch' (libfetch ignores HTTP_AUTH/.netrc without a 401)"
                        " — use 'RUN --mount=type=secret,id=github_token' with 'daemonless fetch'"
                    )
                    break
        i += 1
    return warnings


def _lint_containerfile_bloat(cf_path: Path, lines: list[str]) -> list[str]:
    """Flag uncleaned pkg caches and standalone cleanup layers in Containerfiles."""
    warnings: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("RUN ") or stripped == "RUN":
            start_line = i + 1
            cmd_parts = [stripped[4:].strip() if stripped.startswith("RUN ") else ""]
            curr = lines[i]
            while curr.rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                curr = lines[i]
                cmd_parts.append(curr.strip().rstrip("\\"))
            full_cmd = " ".join(cmd_parts)

            # Standalone cleanup checks
            if (
                _STANDALONE_CLEANUP_RE.search(full_cmd)
                and "pkg install" not in full_cmd
                and "make" not in full_cmd
                and "fetch" not in full_cmd
                and "curl" not in full_cmd
            ):
                warnings.append(
                    f"{cf_path.name}:{start_line}: Standalone cleanup 'RUN' does not"
                    " recover disk space from earlier layers due to copy-on-write"
                    " semantics — combine file deletion into the command that created"
                    " them using '&&'"
                )

            # Uncleaned pkg install checks
            if "pkg install" in full_cmd or "pkg upgrade" in full_cmd:
                has_clean = "pkg clean" in full_cmd
                has_rm_cache = "/var/cache/pkg" in full_cmd
                if not (has_clean and has_rm_cache):
                    warnings.append(
                        f"{cf_path.name}:{start_line}: RUN contains 'pkg install'"
                        " without cleaning package caches in the same layer — add"
                        " 'pkg clean -ay && rm -rf /var/cache/pkg/* /var/db/pkg/repos/*'"
                        " to avoid bloating the layer"
                    )
        i += 1
    return warnings

REQUIRED_X_DAEMONLESS_FIELDS = [
    "title",
    "icon",
    "category",
    "description",
    "upstream_url",
    "user",
]


def _is_image_repo(path: Path) -> bool:
    return (path / "compose.yaml").exists() or (path / ".daemonless" / "config.yaml").exists()


def lint_repo(repo_path: Path, verbose: bool = False) -> tuple[list[str], list[str]]:
    """Lint a single repo. Returns (errors, warnings)."""
    if yaml is None:
        return ["PyYAML is not installed"], []

    errors: list[str] = []
    warnings: list[str] = []
    meta: dict[str, Any] = {}

    compose_path = repo_path / "compose.yaml"
    config_path = repo_path / ".daemonless" / "config.yaml"

    if not compose_path.exists() and not config_path.exists():
        return errors, warnings

    if compose_path.exists():
        if verbose:
            print("  checking compose.yaml")
        try:
            with open(compose_path) as f:
                data: dict[str, Any] = yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            errors.append(f"Invalid YAML in compose.yaml: {e}")
            return errors, warnings

        if not data:
            errors.append("Empty compose.yaml")
            return errors, warnings

        meta = data.get("x-daemonless", {})

        if not meta:
            errors.append("Missing x-daemonless metadata block in compose.yaml")
        else:
            is_deprecated = "deprecated" in meta

            if verbose:
                print("  checking x-daemonless fields")
            # Fields that become optional (warnings only) for deprecated images
            OPTIONAL_WHEN_DEPRECATED = {"upstream_url", "description"}

            # A stack (type: stack) builds no image of its own: it runs other
            # images, so it has no user to name and no Containerfile.
            is_stack = meta.get("type") == "stack"
            for field in REQUIRED_X_DAEMONLESS_FIELDS:
                if is_stack and field == "user":
                    continue
                if field not in meta or not meta[field]:
                    if is_deprecated and field in OPTIONAL_WHEN_DEPRECATED:
                        warnings.append(
                            f"Missing x-daemonless.{field}"
                            f" (optional for deprecated images)"
                        )
                    else:
                        errors.append(f"Missing required field: x-daemonless.{field}")

            cli = meta.get("cli")
            if cli is not None:
                if not isinstance(cli, list) or not cli:
                    errors.append("x-daemonless.cli must be a list of CLI names, e.g. [thelounge]")
                else:
                    for c in cli:
                        if not is_cli_name(c):
                            errors.append(
                                f"x-daemonless.cli: {c!r} is not a CLI name"
                                " (a command on PATH, no path or arguments)"
                            )
                    # Base puts the wrapper dir first on PATH; an image that
                    # sets its own (a venv first) would run the real binary.
                    sources = sorted(repo_path.glob("Containerfile*.j2")) or sorted(repo_path.glob("Containerfile*"))
                    for cf_path in sources:
                        for line in cf_path.read_text().splitlines():
                            m = re.match(r'\s*(?:ENV\s+)?PATH[=\s]\s*"?([^"\s]*)', line)
                            if m and not m.group(1).startswith("/usr/local/daemonless/bin:"):
                                errors.append(
                                    f"{cf_path.name} sets PATH without /usr/local/daemonless/bin first,"
                                    " so x-daemonless.cli wrappers would be skipped:"
                                    ' use PATH="/usr/local/daemonless/bin:..."'
                                )

            description = meta.get("description", "")
            if "deprecated" in description.lower():
                warnings.append(
                    "x-daemonless.description contains the word 'deprecated'."
                    " Use the structured x-daemonless.deprecated block instead."
                )

            if verbose:
                print("  checking category & class")
            category = meta.get("category", "")
            image_class = meta.get("class", "")
            if image_class and image_class not in VALID_IMAGE_CLASSES:
                errors.append(
                    f"Invalid class '{image_class}'."
                    f" Valid: {', '.join(VALID_IMAGE_CLASSES)}"
                )
            if category and category in LEGACY_CATEGORIES:
                warnings.append(
                    f"Deprecated category '{category}' (will be an error in 1.15.0)."
                    f" Valid: {', '.join(VALID_CATEGORIES)}"
                )
            elif category and category not in VALID_CATEGORIES:
                errors.append(
                    f"Invalid category '{category}'."
                    f" Valid: {', '.join(VALID_CATEGORIES)}"
                )
            elif category == "Base" and image_class != "base":
                errors.append(
                    "Category 'Base' is reserved for x-daemonless.class: base images"
                )
            elif image_class == "base" and category and category != "Base":
                errors.append(
                    f"x-daemonless.class: base must use category 'Base' (got '{category}')"
                )

            if "part_of" in meta:
                part_of = meta.get("part_of")
                if not isinstance(part_of, str) or not _SLUG_RE.match(part_of):
                    errors.append(
                        f"x-daemonless.part_of must be a lowercase repo slug (got {part_of!r})"
                    )

            if "tags" in meta:
                tags = meta.get("tags")
                if not isinstance(tags, list) or not all(
                    isinstance(t, str) and _SLUG_RE.match(t) for t in tags
                ):
                    errors.append(
                        "x-daemonless.tags must be a list of lowercase slug strings (e.g. [dns, adblock])"
                    )

            if verbose:
                print("  checking choices")
            errors.extend(
                choices_mod.validate(
                    choices_mod.parse(meta, data, repo_dir=repo_path),
                    data,
                    repo_dir=repo_path,
                )
            )

            if verbose:
                print("  checking type")
            image_type = meta.get("type", "")
            if image_type and image_type not in VALID_TYPES:
                errors.append(
                    f"Invalid type '{image_type}'."
                    f" Valid: {', '.join(VALID_TYPES)}"
                )

            if verbose:
                print("  checking icon")
            icon = meta.get("icon", "")
            if icon and not (icon.startswith(":") and icon.endswith(":")):
                errors.append(f"Invalid icon format '{icon}'. Should be :icon-name:")

            if verbose:
                print("  checking logo")
            from dbuild import upstream_assets
            logo_file = next(
                (repo_path / ".daemonless" / f"logo{ext}"
                 for ext in (".svg", ".png")
                 if (repo_path / ".daemonless" / f"logo{ext}").is_file()),
                None,
            )
            if logo_file is None:
                if not meta.get("logo") and not is_deprecated:
                    warnings.append(
                        "No logo file found (.daemonless/logo.svg or logo.png)."
                        " Find one at https://dashboardicons.com/ and add it"
                        " with 'dbuild logo <url>'."
                    )
            else:
                for msg in upstream_assets.logo_warnings(
                    str(logo_file), logo_file.suffix
                ):
                    warnings.append(f".daemonless/{logo_file.name}: {msg}")

            if verbose:
                print("  checking screenshots")
            screenshots_dir = repo_path / ".daemonless" / "screenshots"
            if screenshots_dir.is_dir():
                for screenshot_file in sorted(screenshots_dir.iterdir()):
                    if screenshot_file.is_file():
                        size_bytes = screenshot_file.stat().st_size
                        if size_bytes > _SCREENSHOT_MAX_BYTES:
                            size_mb = size_bytes / (1024 * 1024)
                            warnings.append(
                                f".daemonless/screenshots/{screenshot_file.name}: "
                                f"{size_mb:.1f} MB exceeds 1.5 MB — convert to WebP or compress"
                            )
                        for msg in upstream_assets.screenshot_warnings(
                            str(screenshot_file), screenshot_file.suffix
                        ):
                            warnings.append(
                                f".daemonless/screenshots/{screenshot_file.name}: {msg}"
                            )

            if verbose:
                print("  checking upstream url")
            upstream_url = meta.get("upstream_url", "")
            if "daemonless/" in upstream_url:
                warnings.append(
                    f"x-daemonless.upstream_url points to the daemonless org"
                    f" ({upstream_url}) — the Source link should point to the"
                    f" real upstream project, not our mirror."
                )

            if verbose:
                print("  checking env docs")
            docs = meta.get("docs", {})
            services = data.get("services", {})
            if isinstance(docs, dict) and services:
                service = next(iter(services.values()))
                env_vars = service.get("environment", [])
                if isinstance(env_vars, list):
                    env_keys = [e.split("=")[0] for e in env_vars if "=" in e]
                else:
                    env_keys = list(env_vars.keys())

                skip_vars = {"PUID", "PGID", "TZ"}
                doc_env = docs.get("env", {})
                for key in env_keys:
                    if key not in skip_vars and key not in doc_env:
                        warnings.append(
                            f"Undocumented env var: {key}"
                            f" (add to x-daemonless.docs.env)"
                        )

    variant_containerfiles: set[str] = set()
    if config_path.exists():
        if verbose:
            print("  checking .daemonless/config.yaml")
        try:
            with open(config_path) as f:
                config: dict[str, Any] = yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            errors.append(f"Invalid YAML in .daemonless/config.yaml: {e}")
            return errors, warnings

        if not config:
            errors.append("Empty .daemonless/config.yaml")
            return errors, warnings

        if not compose_path.exists():
            cfg_meta = config.get("x-daemonless")
            if isinstance(cfg_meta, dict):
                cfg_cat = cfg_meta.get("category", "")
                if not cfg_cat:
                    warnings.append(
                        "Missing required field: x-daemonless.category"
                        " (will be an error in 1.15.0)"
                    )
                elif cfg_cat in LEGACY_CATEGORIES:
                    warnings.append(
                        f"Deprecated category '{cfg_cat}' (will be an error in 1.15.0)."
                        f" Valid: {', '.join(VALID_CATEGORIES)}"
                    )
                elif cfg_cat not in VALID_CATEGORIES:
                    errors.append(
                        f"Invalid category '{cfg_cat}'."
                        f" Valid: {', '.join(VALID_CATEGORIES)}"
                    )
            else:
                warnings.append(
                    "Missing compose.yaml (add compose.yaml with x-daemonless metadata)"
                )

        effective_type = config.get("type") or meta.get("type", "")
        build_cfg = config.get("build") or {}
        has_pkg_name = bool(build_cfg.get("pkg_name")) or any(
            isinstance(v, dict) and v.get("pkg_name")
            for v in (build_cfg.get("variants") or [])
        )
        if meta.get("class") == "base" and effective_type != "base" and not has_pkg_name:
            warnings.append(
                "x-daemonless.class: base requires type: base"
                " (in compose.yaml or .daemonless/config.yaml; will be an error in 1.15.0)"
            )

        archs = config.get("build", {}).get("architectures", [])
        if archs and not isinstance(archs, list):
            errors.append("build.architectures should be a list")
        else:
            valid_archs = {"amd64", "aarch64", "riscv64"}
            for arch in archs:
                if arch not in valid_archs:
                    errors.append(
                        f"Invalid architecture '{arch}'."
                        f" Valid: {', '.join(sorted(valid_archs))}"
                    )

        for v in config.get("build", {}).get("variants", []):
            tag = v.get("tag", "<unknown>")
            pkg_name = v.get("pkg_name")
            arg_pkg_name = v.get("args", {}).get("PKG_NAME")
            if pkg_name and arg_pkg_name:
                if pkg_name != arg_pkg_name:
                    warnings.append(
                        f"Variant '{tag}': pkg_name={pkg_name!r} differs from"
                        f" args.PKG_NAME={arg_pkg_name!r} —"
                        " remove args.PKG_NAME, it is now injected automatically"
                    )
                else:
                    warnings.append(
                        f"Variant '{tag}': args.PKG_NAME={arg_pkg_name!r} is redundant"
                        " — pkg_name is now injected automatically as PKG_NAME"
                    )
            cf = v.get("containerfile", "")
            if cf:
                variant_containerfiles.add(cf)
                variant_containerfiles.add(cf + ".j2")

    if compose_path.exists() and data:
        services = data.get("services", {})
        for svc_name, svc in services.items():
            image = svc.get("image", "")
            if image.startswith("localhost/"):
                warnings.append(
                    f"Service '{svc_name}' image references localhost: {image!r}"
                    " — run dbuild generate on a host with a git remote set"
                )

    if compose_path.exists():
        lines = compose_path.read_text().splitlines()
        for i, line in enumerate(lines, 1):
            if line != line.rstrip():
                warnings.append(f"compose.yaml:{i}: trailing whitespace")
        blank_runs = 0
        for i, line in enumerate(lines, 1):
            if line.strip() == "":
                blank_runs += 1
                if blank_runs > 1:
                    warnings.append(f"compose.yaml:{i}: consecutive blank lines")
                    blank_runs = 0  # report once per run
            else:
                blank_runs = 0

    readme_path = repo_path / "README.md"
    if readme_path.exists():
        readme_text = readme_path.read_text()
        if "localhost/" in readme_text:
            warnings.append(
                "README.md contains localhost/ image references"
                " — run dbuild generate on a host with a git remote set"
            )

    if verbose:
        print("  checking CI image_name")
    for wf_name in ("build.yaml", "build.yml"):
        wf_path = repo_path / ".github" / "workflows" / wf_name
        if not wf_path.exists():
            continue
        try:
            with open(wf_path) as f:
                wf: dict[str, Any] = yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            warnings.append(f".github/workflows/{wf_name}: invalid YAML ({e})")
            break
        for job in (wf.get("jobs") or {}).values():
            if not isinstance(job, dict):
                continue
            image_name = (job.get("with") or {}).get("image_name")
            if image_name and image_name != repo_path.name:
                warnings.append(
                    f".github/workflows/{wf_name}: image_name={image_name!r} does"
                    f" not match the directory name {repo_path.name!r} — the CI"
                    " version-extract step and image tags derive from the"
                    " directory name, so the version will silently disappear"
                )
        break

    if verbose:
        print("  checking s6 ready signals")
    for run_path in sorted(repo_path.glob("root/etc/services.d/*/run")):
        try:
            run_text = run_path.read_text()
        except OSError:
            continue
        uses_ready = any(
            "s6-ready-when" in line and not line.lstrip().startswith("#")
            for line in run_text.splitlines()
        )
        if not uses_ready:
            continue
        service_dir = run_path.parent.relative_to(repo_path)
        fd_file = run_path.parent / "notification-fd"
        if not fd_file.is_file():
            errors.append(
                f"{service_dir}: run uses s6-ready-when but notification-fd is"
                " missing — s6-ready-when signals readiness on FD 3, which s6"
                " only opens when a notification-fd file containing '3' exists;"
                " without it readiness is silently never signalled"
            )
        elif fd_file.read_text().strip() != "3":
            errors.append(
                f"{service_dir}/notification-fd: must contain '3'"
                " (s6-ready-when signals readiness on FD 3)"
            )

    if verbose:
        print("  checking version-strip sed")
    for cf_path in sorted(repo_path.glob("Containerfile*")):
        try:
            cf_lines = cf_path.read_text().splitlines()
        except OSError:
            continue
        for i, line in enumerate(cf_lines, 1):
            if "/app/version" not in line or line.lstrip().startswith("#"):
                continue
            if "sed" in line and _VERSION_STRIP_RE.search(line):
                errors.append(
                    f"{cf_path.name}:{i}: version line strips the trailing"
                    " _N port revision — the revision is part of the real"
                    " package version, and stripping it makes the image"
                    " version permanently disagree with the repo, causing"
                    " false 'outdated image' alerts. Write the bare"
                    " pkg query '%v' output to /app/version"
                )

    if verbose:
        print("  checking Containerfile")
    is_stack_repo = meta.get("type") == "stack"
    has_containerfile = any(
        (repo_path / name).exists()
        for name in (
            "Containerfile", "Containerfile.j2", "Containerfile.pkg", "Containerfile.pkg.j2",
            *variant_containerfiles,
        )
    )
    if not has_containerfile and not is_stack_repo:
        errors.append("Missing Containerfile")

    if (
        compose_path.exists()
        and not config_path.exists()
        and meta.get("class") == "base"
        and meta.get("type") != "base"
    ):
        warnings.append(
            "x-daemonless.class: base requires type: base"
            " (in compose.yaml or .daemonless/config.yaml; will be an error in 1.15.0)"
        )

    if verbose:
        print("  checking for stale base images")
    expected_category = meta.get("category", "")
    for cf_path in sorted(repo_path.glob("Containerfile*")):
        try:
            cf_text = cf_path.read_text()
        except OSError:
            continue
        if "BASE_VERSION=15.0" in cf_text or "base:15.0" in cf_text:
            warnings.append(f"{cf_path.name} uses stale FreeBSD 15.0 baseline — update to 15.1")
        if expected_category:
            for m in _CF_CATEGORY_LABEL_RE.finditer(cf_text):
                cf_cat = m.group(1).strip()
                if cf_cat != expected_category:
                    warnings.append(
                        f"{cf_path.name}: io.daemonless.category={cf_cat!r} does not match"
                        f" x-daemonless.category={expected_category!r}"
                        " (will be an error in 1.15.0)"
                    )
        cf_lines = cf_text.splitlines()
        warnings.extend(_lint_containerfile_bloat(cf_path, cf_lines))
        warnings.extend(_lint_containerfile_github_fetch(cf_path, cf_lines))

    if verbose:
        print("  checking for stale generated files (drift check)")
    from dbuild.docs import check_repo
    stale_files, _ = check_repo(repo_path)
    for stale_msg in stale_files:
        warnings.append(f"Stale generated file: {stale_msg}")

    if verbose:
        print("  checking for stale baseline images")
    if config_path.exists():
        valid_tags: set[str] = set()
        for v in config.get("build", {}).get("variants", []):
            valid_tags.add(str(v.get("tag", "")))
            valid_tags.update(str(a) for a in (v.get("aliases", []) or []))
        for baseline_dir in (
            repo_path / ".daemonless",
            repo_path / ".daemonless" / "baselines",
        ):
            if not baseline_dir.is_dir():
                continue
            for baseline_file in sorted(baseline_dir.glob("baseline-*.png")):
                tag = baseline_file.stem[len("baseline-"):]
                if tag not in valid_tags:
                    rel = baseline_file.relative_to(repo_path)
                    warnings.append(
                        f"{rel}: baseline image for tag '{tag}' has no"
                        " matching build variant (or alias) — likely stale"
                        " from a removed/renamed variant, safe to remove"
                    )

    return errors, warnings


def run(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    verbose = getattr(args, "verbose", False)

    if _is_image_repo(cwd):
        repos = [cwd]
    else:
        repos = sorted(p for p in cwd.iterdir() if p.is_dir())

    all_errors: dict[str, list[str]] = {}
    all_warnings: dict[str, list[str]] = {}

    for repo in repos:
        if verbose:
            print(f"\n{repo.name}:")
        errors, warnings = lint_repo(repo, verbose=verbose)
        if errors:
            all_errors[repo.name] = errors
        if warnings:
            all_warnings[repo.name] = warnings

    if all_warnings:
        print("\nWARNINGS:")
        print("=" * 60)
        for name, warns in sorted(all_warnings.items()):
            print(f"\n{name}:")
            for w in warns:
                print(f"  - {w}")

    if all_errors:
        print("\nERRORS:")
        print("=" * 60)
        for name, errs in sorted(all_errors.items()):
            print(f"\n{name}:")
            for e in errs:
                print(f"  - {e}")
        n = len(all_errors)
        print(f"\n{n} repo{'s' if n != 1 else ''} with errors")
        return 1

    print("\nAll repos passed lint checks")
    return 0
