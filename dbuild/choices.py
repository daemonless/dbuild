"""Stack choices: what a compose offers under ``x-daemonless.choices``.

Two kinds of choice. The common one is a **database**: the app says which
engines it can run on and what it calls the connection in its own env, and
dbuild supplies the services (preferring a sibling ``../<engine>/compose.yaml``
from the catalog being built, with offline built-in fallbacks)::

    x-daemonless:
      choices:
        database:
          kind: database
          offers: [sqlite, postgres, mariadb, external]
          default: sqlite
          env:
            type: VIKUNJA_DATABASE_TYPE       # the app's own names
            host: VIKUNJA_DATABASE_HOST
            user: VIKUNJA_DATABASE_USER
            password: VIKUNJA_DATABASE_PASSWORD
            name: VIKUNJA_DATABASE_DATABASE
          types: { mariadb: mysql }           # the app's word for an engine, when it differs

An app whose entrypoint branches on engine-specific variables (for example
Nextcloud reading ``POSTGRES_*`` vs ``MYSQL_*``) may instead map variables per
engine under ``engines.<id>.env``; selecting one clears the others' exclusive
host/type triggers.

The other kind is a **part** (or sibling catalog **app**): an option can switch
a compose profile on, drop services, set env, ask for external values, or pull
another catalog app into the stack via ``app: <catalog-app-id>`` (stripping its
host ports for private networking unless ``port:`` / ``ports:`` is declared)::

    choices:
      redis:
        label: Redis cache
        default: builtin
        options:
          builtin: { label: Built-in Redis, app: redis, env: { REDIS_HOST: redis } }
          external:
            label: Your own Redis
            ask:
              - { name: REDIS_HOST, label: Host }
          "off": { label: Off }
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Lazy: the wheel build imports the package without yaml installed.
try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

# The backing engines dbuild knows how to run offline when sibling repos are
# not checked out on disk (single-repo CI). When ../<engine>/compose.yaml is
# present from another catalog/org, its image, volume target, annotations, and
# AppJail template override these defaults.
RUNTIMES = ("podman", "appjail")

_SYSVIPC_JAIL_TEMPLATE = (
    "# The jail PostgreSQL runs in: SysV shared memory, which a jail does not\n"
    "# get by default. ip4/ip6 are set here because the director's ip4_inherit\n"
    "# option is a no-op in AppJail 5.5.0.\n\n"
    "exec.start: \"/bin/sh /etc/rc\"\nexec.stop: \"/bin/sh /etc/rc.shutdown jail\"\n"
    "sysvmsg: new\nsysvsem: new\nsysvshm: new\nmount.devfs\npersist\nip4: inherit\nip6: inherit\n"
)

_MLOCK_JAIL_TEMPLATE = (
    "exec.start: \"/bin/sh /etc/rc\"\nexec.stop: \"/bin/sh /etc/rc.shutdown jail\"\n"
    "allow.mlock\nmount.devfs\npersist\nip4: inherit\nip6: inherit\n"
)

ENGINES: dict[str, dict[str, Any]] = {
    "sqlite": {"label": "SQLite", "type": "sqlite",
               "doc": "A file in the app's config folder. Right for one person, nothing extra to run."},
    "postgres": {
        "label": "PostgreSQL", "type": "postgres", "service": "postgres", "port": 5432,
        "image": "ghcr.io/daemonless/postgres:17", "data": "/var/lib/postgresql/data",
        "env": {"user": "POSTGRES_USER", "password": "POSTGRES_PASSWORD", "name": "POSTGRES_DB"},
        "annotations": {"org.freebsd.jail.allow.sysvipc": "true"},
        "jail_template": _SYSVIPC_JAIL_TEMPLATE,
        "doc": "One more container, its data in its own folder. For a household, or an app that wants it.",
    },
    "mariadb": {
        "label": "MariaDB", "type": "mysql", "service": "mariadb", "port": 3306,
        "image": "ghcr.io/daemonless/mariadb:11.4", "data": "/config",
        "env": {"user": "MYSQL_USER", "password": "MYSQL_PASSWORD", "name": "MYSQL_DATABASE"},
        "extra_env": {"MYSQL_ROOT_PASSWORD": "${{{password}}}"},
        "doc": "One more container, its data in its own folder. If you already know MariaDB, or the app prefers it.",
    },
    "redis": {
        "label": "Redis", "type": "redis", "service": "redis", "port": 6379,
        "image": "ghcr.io/daemonless/redis:latest", "data": "/config",
        "env": {},
        "doc": "An in-memory cache container of its own, on the stack's private network.",
    },
    "valkey": {
        "label": "Valkey", "type": "redis", "service": "valkey", "port": 6379,
        "image": "ghcr.io/daemonless/valkey:latest", "data": "/config",
        "env": {},
        "doc": "An in-memory cache container of its own, on the stack's private network.",
    },
    "memcached": {
        "label": "Memcached", "type": "memcached", "service": "memcached", "port": 11211,
        "image": "ghcr.io/daemonless/memcached:latest", "data": "",
        "env": {},
        "doc": "An in-memory object cache container of its own, on the stack's private network.",
    },
    "external": {"label": "Your own", "type": "",
                 "doc": "A database you already run, here or on another machine. Nothing extra runs; you give the address and the account."},
}


@dataclass
class Ask:
    name: str
    label: str = ""
    default: str = ""
    type: str = "string"            # string | secret
    values: dict[str, str] = field(default_factory=dict)  # a fixed set to pick from


@dataclass
class Option:
    id: str
    label: str
    doc: str = ""
    profile: str = ""
    env: dict[str, str] = field(default_factory=dict)
    ask: list[Ask] = field(default_factory=list)
    # Services this option leaves out (a part the default runs and this
    # option does without: immich without machine learning).
    drop: list[str] = field(default_factory=list)
    # A service dbuild adds for this option (database kind or app: ref), as
    # compose YAML text under services:, and the .env lines it needs.
    service_yaml: str = ""
    env_lines: list[str] = field(default_factory=list)
    # The same service for appjail-director: a depends_on entry the director
    # template renders, the env that differs there (the host is the jail's
    # name), and a jail template file when the engine needs one.
    director_dep: dict[str, Any] = field(default_factory=dict)
    env_appjail: dict[str, str] = field(default_factory=dict)
    hostnames: dict[str, str] = field(default_factory=dict)
    jail_template_file: str = ""
    jail_template: str = ""
    app_ref: str = ""
    published_ports: list[str] = field(default_factory=list)
    missing_sibling: str = ""


@dataclass
class Choice:
    id: str
    label: str
    kind: str = "part"               # part | database
    doc: str = ""
    default: str = ""
    service: str = ""                # the app service the choice wires (database); "" = first
    env_map: dict[str, str] = field(default_factory=dict)   # database: role -> the app's variable
    engine_env_maps: dict[str, dict[str, str]] = field(default_factory=dict)
    options: list[Option] = field(default_factory=list)
    runtimes: list[str] = field(default_factory=list)

    @property
    def default_option(self) -> Option | None:
        return next((o for o in self.options if o.id == self.default), None)

    def applies(self, runtime: str) -> bool:
        return not self.runtimes or runtime in self.runtimes


def _split_short(entry: str) -> list[str]:
    """Split a short-form compose volume or port on ``:``, ignoring ``${...}``."""
    parts, cur, depth = [], "", 0
    i = 0
    while i < len(entry):
        if entry.startswith("${", i):
            depth += 1
            cur += "${"
            i += 2
            continue
        ch = entry[i]
        if ch == "}" and depth:
            depth -= 1
        if ch == ":" and not depth:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    parts.append(cur)
    return parts


def _service_name(service_yaml: str) -> str:
    if not service_yaml:
        return ""
    m = _SERVICE_RE.match(service_yaml.splitlines()[0])
    return m.group(1) if m else ""


def _has_sibling_repos(repo_dir: Path | None) -> bool:
    """True when *repo_dir* sits inside a multi-repo checkout (workspace or catalog wrkdir)."""
    if repo_dir is None:
        return False
    parent = Path(repo_dir).resolve().parent
    try:
        count = 0
        for child in parent.iterdir():
            if child.is_dir() and (child / "compose.yaml").is_file():
                count += 1
                if count >= 2:
                    return True
    except OSError:
        return False
    return False


def _load_sibling_spec(app_id: str, repo_dir: Path | None) -> dict[str, Any] | None:
    """Load service metadata from ``../<app_id>/compose.yaml`` when present."""
    if yaml is None or repo_dir is None or not app_id:
        return None
    base = Path(repo_dir).resolve()
    if base.name == app_id:
        return None
    sib_dir = base.parent / app_id
    compose_path = sib_dir / "compose.yaml"
    if not compose_path.is_file():
        return None
    try:
        sib_data = yaml.safe_load(compose_path.read_text()) or {}
    except Exception:
        return None
    services = sib_data.get("services")
    if not isinstance(services, dict) or not services:
        return None
    svc_name, svc = next(iter(services.items()))
    if not isinstance(svc, dict):
        return None
    xd = sib_data.get("x-daemonless") or {}
    if not isinstance(xd, dict):
        xd = {}

    image = str(svc.get("image") or "").strip()
    if not image:
        return None

    # Normalize annotations (dict or ["k=v"]).
    annotations: dict[str, str] = {}
    raw_ann = svc.get("annotations")
    if isinstance(raw_ann, dict):
        for k, v in raw_ann.items():
            annotations[str(k).strip()] = str(v).strip()
    elif isinstance(raw_ann, list):
        for item in raw_ann:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                annotations[k.strip()] = v.strip()
    if xd.get("mlock") and "org.freebsd.jail.allow.mlock" not in annotations:
        annotations["org.freebsd.jail.allow.mlock"] = "true"

    # Writable container volume mount targets.
    volumes: list[str] = []
    for v in svc.get("volumes") or []:
        tgt, ro = "", False
        if isinstance(v, str):
            bits = _split_short(v)
            if len(bits) >= 2:
                src, tgt = bits[0].strip(), bits[1].strip()
                ro = len(bits) > 2 and "ro" in bits[2].split(",")
                if src.startswith(("/etc/", "/dev/", "/var/run/", "/usr/")):
                    continue
        elif isinstance(v, dict):
            src = str(v.get("source") or "").strip()
            tgt = str(v.get("target") or "").strip()
            ro = bool(v.get("read_only"))
            if src.startswith(("/etc/", "/dev/", "/var/run/", "/usr/")):
                continue
        if tgt and not ro and tgt not in volumes:
            volumes.append(tgt)

    # First container port.
    port: int | None = None
    for p in svc.get("ports") or []:
        raw_t = ""
        if isinstance(p, (str, int)):
            bits = _split_short(str(p).strip().strip('"').strip("'"))
            raw_t = bits[-1]
        elif isinstance(p, dict):
            raw_t = str(p.get("target") or "")
        raw_t = raw_t.split("/")[0].strip()
        if raw_t.isdigit():
            port = int(raw_t)
            break

    raw_env = svc.get("environment") or []
    if isinstance(raw_env, dict):
        env_keys = {str(k) for k in raw_env}
    elif isinstance(raw_env, list):
        env_keys = {str(e).split("=", 1)[0].strip() for e in raw_env}
    else:
        env_keys = set()

    jail_template = ""
    tpl_override = sib_dir / ".daemonless" / "appjail" / "template.conf"
    if tpl_override.is_file():
        jail_template = tpl_override.read_text()
    elif annotations.get("org.freebsd.jail.allow.sysvipc", "").lower() == "true":
        jail_template = _SYSVIPC_JAIL_TEMPLATE
    elif annotations.get("org.freebsd.jail.allow.mlock", "").lower() == "true":
        jail_template = _MLOCK_JAIL_TEMPLATE

    return {
        "label": str(xd.get("title") or app_id),
        "service": str(svc_name),
        "image": image,
        "port": port,
        "volumes": volumes,
        "data": volumes[0] if volumes else "",
        "annotations": annotations,
        "env_keys": env_keys,
        "jail_template": jail_template,
    }


def _resolve_engine(eid: str, repo_dir: Path | None) -> dict[str, Any] | None:
    """Resolve a backing engine by merging any sibling ``../<eid>/compose.yaml`` over ENGINES."""
    base = copy.deepcopy(ENGINES[eid]) if eid in ENGINES else None
    sib = _load_sibling_spec(eid, repo_dir)
    if sib is None:
        return base
    if base is None:
        return sib
    if "service" not in base:
        return base
    sib_repo = sib["image"].split(":")[0]
    base_repo = base["image"].split(":")[0]
    # Keep ENGINES's major-pinned tag when building inside the same org as
    # ENGINES (e.g. daemonless postgres:17 / mariadb:11.4), while adopting
    # another catalog's image tag and volume layout automatically.
    if sib_repo != base_repo:
        base["image"] = sib["image"]
    if sib["volumes"]:
        base["data"] = sib["volumes"][0]
    elif "volumes" in sib and not base.get("data"):
        base["data"] = ""
    if sib["port"]:
        base["port"] = sib["port"]
    if sib["annotations"]:
        merged_ann = dict(base.get("annotations") or {})
        merged_ann.update(sib["annotations"])
        base["annotations"] = merged_ann
    if sib["jail_template"]:
        base["jail_template"] = sib["jail_template"]
    return base


def _parse_asks(raw_asks: Any) -> list[Ask]:
    asks: list[Ask] = []
    for a in raw_asks or []:
        if isinstance(a, dict) and a.get("name"):
            asks.append(Ask(
                name=str(a["name"]), label=str(a.get("label", "")),
                default=str(a.get("default", "")), type=str(a.get("type", "string")),
                values={str(k): str(v) for k, v in (a.get("values") or {}).items()},
            ))
    return asks


def _normalize_option_ports(o: dict[str, Any], default_target: int | None) -> tuple[list[str], list[str]]:
    """Return ``(compose_ports, director_expose)`` when an option declares ``port`` or ``ports``."""
    raw_list: list[Any] = []
    if o.get("ports"):
        p = o["ports"]
        raw_list = list(p) if isinstance(p, list) else [p]
    elif o.get("port") is not None and str(o.get("port")).strip() != "":
        raw_list = [o["port"]]

    compose_ports: list[str] = []
    director_expose: list[str] = []
    for item in raw_list:
        s = str(item).strip().strip('"').strip("'")
        if not s:
            continue
        if ":" in s:
            host_p, rest = s.split(":", 1)
            tgt_p, _, proto = rest.partition("/")
            proto = (proto or "tcp").lower()
            spec = f"{host_p}:{tgt_p}" if proto == "tcp" else f"{host_p}:{tgt_p}/{proto}"
            compose_ports.append(spec)
            director_expose.append(f"{host_p}:{tgt_p} proto:{proto}")
        else:
            tgt = str(default_target or s)
            compose_ports.append(f"{s}:{tgt}")
            director_expose.append(f"{s}:{tgt} proto:tcp")
    return compose_ports, director_expose


def _database_options(
    cid: str,
    c: dict[str, Any],
    services: dict[str, Any],
    default_id: str,
    repo_dir: Path | None = None,
) -> tuple[list[Option], dict[str, str], dict[str, dict[str, str]]]:
    top_env = {str(k): str(v) for k, v in (c.get("env") or {}).items()}
    raw_engines = c.get("engines") if isinstance(c.get("engines"), dict) else {}
    engine_env_maps: dict[str, dict[str, str]] = {}
    for ek, ev in raw_engines.items():
        if isinstance(ev, dict) and isinstance(ev.get("env"), dict):
            engine_env_maps[str(ek)] = {**top_env, **{str(k): str(v) for k, v in ev["env"].items()}}

    types = {str(k): str(v) for k, v in (c.get("types") or {}).items()}
    offers = [str(x) for x in (c.get("offers") or [])]
    app = str(c.get("service", "")) or (next(iter(services)) if services else "app")

    def map_for(eid: str) -> dict[str, str]:
        if eid in engine_env_maps:
            return engine_env_maps[eid]
        if top_env:
            return top_env
        if default_id in engine_env_maps:
            return engine_env_maps[default_id]
        return next(iter(engine_env_maps.values()), {})

    # Collect exclusive host/type variable names per engine so picking one
    # clears the others (e.g. Nextcloud POSTGRES_HOST vs MYSQL_HOST).
    other_triggers: dict[str, dict[str, str]] = {}
    if len(engine_env_maps) > 1:
        for eid, em in engine_env_maps.items():
            clears: dict[str, str] = {}
            my_vars = set(em.values())
            for other_id, other_em in engine_env_maps.items():
                if other_id == eid:
                    continue
                for role in ("type", "host"):
                    ov = other_em.get(role, "")
                    if ov and ov not in my_vars:
                        clears[ov] = ""
            other_triggers[eid] = clears

    v_data = f"{cid.upper()}_LOCATION"
    opts: list[Option] = []
    for eid in offers:
        e = _resolve_engine(eid, repo_dir)
        if e is None:
            continue
        em = map_for(eid)
        var = lambda role, fallback, _em=em: _em.get(role, fallback)  # noqa: E731
        v_type, v_host, v_port = var("type", ""), var("host", ""), var("port", "")
        v_user = var("user", f"{cid.upper()}_USER")
        v_pass = var("password", f"{cid.upper()}_PASSWORD")
        v_name = var("name", f"{cid.upper()}_NAME")

        word = types.get(eid, e.get("type", ""))
        if eid == "external":
            ext_cfg = raw_engines.get("external") if isinstance(raw_engines.get("external"), dict) else {}
            if ext_cfg.get("ask"):
                ask = _parse_asks(ext_cfg["ask"])
            else:
                kinds = {
                    types.get(k, ENGINES[k]["type"]): ENGINES[k]["label"]
                    for k in offers
                    if k in ENGINES and ENGINES[k].get("service") and ENGINES[k].get("type")
                }
                ask = []
                if v_type:
                    ask.append(Ask(name=v_type, label="Kind", values=kinds))
                ask += [Ask(name=v_host, label="Host")] if v_host else []
                ask += [Ask(name=v_port, label="Port")] if v_port else []
                uses_auth = any(
                    bool((ENGINES.get(k) or {}).get("env")) for k in offers if k != "external"
                ) or any(r in em for r in ("user", "password", "name"))
                if uses_auth:
                    ask += [
                        Ask(name=v_user, label="User"),
                        Ask(name=v_pass, label="Password", type="secret"),
                        Ask(name=v_name, label="Database"),
                    ]
            ext_env = {str(k): str(v) for k, v in (ext_cfg.get("env") or {}).items()}
            opts.append(Option(id=eid, label=e["label"], doc=e["doc"], env=ext_env, ask=ask))
            continue

        env = dict(other_triggers.get(eid, {}))
        if v_type:
            env[v_type] = word
        if "service" not in e:            # sqlite: nothing to run
            opts.append(Option(id=eid, label=e["label"], doc=e["doc"], env=env))
            continue

        svc_name = e["service"]
        if v_host:
            env[v_host] = svc_name
        if v_port and e.get("port"):
            env[v_port] = str(e["port"])

        ann = "".join(f"      {k}: \"{v}\"\n" for k, v in (e.get("annotations") or {}).items())
        env_map_engine = e.get("env") or {}
        extra = "".join(f"      - {k}={v.format(password=v_pass)}\n" for k, v in (e.get("extra_env") or {}).items())
        env_block = ""
        env_lines: list[str] = []
        dep_env: dict[str, str] = {}
        if env_map_engine:
            env_block = (
                "    environment:\n"
                f"      - {env_map_engine['user']}=${{{v_user}}}\n"
                f"      - {env_map_engine['password']}=${{{v_pass}}}\n"
                f"      - {env_map_engine['name']}=${{{v_name}}}\n"
                f"{extra}"
            )
            env_lines.extend([f"{v_user}={app}", f"{v_pass}=  # set one", f"{v_name}={app}"])
            dep_env = {
                env_map_engine["user"]: f"!ENV '${{{v_user}}}'",
                env_map_engine["password"]: f"!ENV '${{{v_pass}}}'",
                env_map_engine["name"]: f"!ENV '${{{v_name}}}'",
            }
            for k, v in (e.get("extra_env") or {}).items():
                dep_env[k] = "!ENV '" + v.format(password=v_pass) + "'"

        vol_block = ""
        dep_vols: dict[str, str] = {}
        if e.get("data"):
            vol_block = (
                "    volumes:\n"
                f"      - \"${{{v_data}}}:{e['data']}\"\n"
            )
            env_lines.append(f"{v_data}=/containers/{app}/{svc_name}")
            dep_vols = {cid: e["data"]}

        service_yaml = (
            f"  {svc_name}:\n"
            f"    image: {e['image']}\n"
            f"    restart: always\n"
            + (f"    annotations:\n{ann}" if ann else "")
            + env_block
            + vol_block
        )
        jail = f"{app}-{svc_name}"
        tpl_file = f"{svc_name}-template.conf" if e.get("jail_template") else ""
        director_dep: dict[str, Any] = {
            "name": svc_name,
            "jail": jail,
            "image": e["image"],
            "template": tpl_file,
            "priority": 10,
            "env": dep_env,
            "volumes": dep_vols,
        }
        env_appjail = {v_host: jail.replace("-", "_")} if v_host else {}
        opts.append(Option(
            id=eid, label=e["label"], doc=e.get("doc", ""), env=env,
            service_yaml=service_yaml, env_lines=env_lines,
            director_dep=director_dep, env_appjail=env_appjail,
            hostnames={svc_name: v_host} if v_host else {},
            jail_template_file=tpl_file, jail_template=e.get("jail_template", ""),
            app_ref=eid,
        ))
    return opts, top_env, engine_env_maps


def _app_option(
    cid: str,
    oid: str,
    o: dict[str, Any],
    parent_name: str,
    is_stack: bool,
    repo_dir: Path | None,
) -> Option:
    """Build an Option that pulls a sibling catalog app via ``app: <app_id>``."""
    app_id = str(o.get("app") or "").strip()
    label = str(o.get("label", oid))
    doc = str(o.get("doc", ""))
    opt_env = {str(k): str(v) for k, v in (o.get("env") or {}).items()}
    asks = _parse_asks(o.get("ask"))
    drops = [str(x) for x in (o.get("drop") or [])]

    spec = _load_sibling_spec(app_id, repo_dir) or _resolve_engine(app_id, repo_dir)
    if spec is None or "image" not in spec:
        return Option(
            id=oid, label=label, doc=doc, env=opt_env, ask=asks, drop=drops,
            app_ref=app_id, missing_sibling=app_id,
        )

    svc_name = str(o.get("service") or spec.get("service") or app_id)
    compose_ports, director_expose = _normalize_option_ports(o, spec.get("port"))
    ann = "".join(f"      {k}: \"{v}\"\n" for k, v in (spec.get("annotations") or {}).items())

    svc_env_items: list[tuple[str, str]] = []
    env_keys = set(spec.get("env_keys") or ())
    for std_k, std_def in (("PUID", "1000"), ("PGID", "1000"), ("TZ", "UTC")):
        if std_k in env_keys:
            svc_env_items.append((std_k, f"${{{std_k}:-{std_def}}}"))
    raw_svc_env = o.get("service_env")
    if isinstance(raw_svc_env, dict):
        for k, v in raw_svc_env.items():
            sk, sv = str(k), str(v)
            svc_env_items = [(ek, ev) for ek, ev in svc_env_items if ek != sk]
            svc_env_items.append((sk, sv))

    env_block = ""
    dep_env: dict[str, str] = {}
    if svc_env_items:
        env_block = "    environment:\n" + "".join(f"      - {k}={v}\n" for k, v in svc_env_items)
        for k, v in svc_env_items:
            if "${" in v:
                var_m = re.match(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)", v)
                dep_env[k] = f"!ENV '${{{var_m.group(1)}}}'" if var_m else f"!ENV '{v}'"
            else:
                dep_env[k] = v

    volumes = list(spec.get("volumes") or ([] if not spec.get("data") else [spec["data"]]))
    vol_block = ""
    env_lines: list[str] = []
    dep_vols: dict[str, str] = {}
    if volumes:
        vol_lines = []
        for idx, tgt in enumerate(volumes):
            stem = svc_name.upper().replace("-", "_").replace(".", "_")
            if len(volumes) == 1:
                vol_id = svc_name.replace("-", "_").replace(".", "_")
                v_loc = f"{stem}_LOCATION"
                sub = svc_name
            else:
                leaf = tgt.rstrip("/").split("/")[-1] or f"vol{idx + 1}"
                clean_leaf = leaf.replace("-", "_").replace(".", "_")
                vol_id = f"{svc_name.replace('-', '_')}_{clean_leaf}"
                v_loc = f"{stem}_{clean_leaf.upper()}_LOCATION"
                sub = f"{svc_name}/{leaf}"
            vol_lines.append(f"      - \"${{{v_loc}}}:{tgt}\"\n")
            env_lines.append(f"{v_loc}=/containers/{parent_name}/{sub}")
            dep_vols[vol_id] = tgt
        vol_block = "    volumes:\n" + "".join(vol_lines)

    ports_block = ""
    if compose_ports:
        ports_block = "    ports:\n" + "".join(f"      - \"{p}\"\n" for p in compose_ports)

    restart = "unless-stopped" if compose_ports else "always"
    service_yaml = (
        f"  {svc_name}:\n"
        f"    image: {spec['image']}\n"
        f"    restart: {restart}\n"
        + (f"    annotations:\n{ann}" if ann else "")
        + env_block
        + vol_block
        + ports_block
    )

    jail = svc_name if (is_stack and compose_ports) else f"{parent_name}-{svc_name}"
    tpl_text = str(spec.get("jail_template") or "")
    tpl_file = f"{svc_name}-template.conf" if tpl_text else ""
    director_dep: dict[str, Any] = {
        "name": svc_name,
        "jail": jail,
        "image": spec["image"],
        "template": tpl_file,
        "priority": 99 if compose_ports else 10,
        "env": dep_env,
        "volumes": dep_vols,
    }
    if director_expose:
        director_dep["expose"] = director_expose

    hostnames: dict[str, str] = {}
    env_appjail: dict[str, str] = {}
    for k, v in opt_env.items():
        if v == svc_name:
            hostnames[svc_name] = k
            env_appjail[k] = jail.replace("-", "_")

    return Option(
        id=oid, label=label, doc=doc, env=opt_env, ask=asks, drop=drops,
        service_yaml=service_yaml, env_lines=env_lines,
        director_dep=director_dep, env_appjail=env_appjail,
        hostnames=hostnames,
        jail_template_file=tpl_file, jail_template=tpl_text,
        app_ref=app_id, published_ports=compose_ports,
    )


def parse(
    meta: dict[str, Any],
    compose_data: dict[str, Any] | None = None,
    repo_dir: Path | None = None,
) -> list[Choice]:
    """Read ``x-daemonless.choices`` into Choice objects. Shape errors are
    left to lint; here anything unreadable is skipped."""
    raw = meta.get("choices")
    if not isinstance(raw, dict):
        return []
    cd = compose_data or {}
    services = cd.get("services") or {}
    is_stack = str(meta.get("type") or "") == "stack"
    parent_name = str(cd.get("name") or (next(iter(services)) if services else "") or (Path(repo_dir).name if repo_dir else "app"))
    out: list[Choice] = []
    for cid, c in raw.items():
        if not isinstance(c, dict):
            continue
        kind = str(c.get("kind", "part"))
        raw_default = str(c.get("default", ""))
        env_map: dict[str, str] = {}
        engine_env_maps: dict[str, dict[str, str]] = {}
        if kind == "database":
            opts, env_map, engine_env_maps = _database_options(
                str(cid), c, services, raw_default, repo_dir=repo_dir,
            )
            label = str(c.get("label", "Database"))
            doc = str(c.get("doc", "")) or "Where the app keeps its data. The default needs nothing else running."
        else:
            label, doc = str(c.get("label", str(cid))), str(c.get("doc", ""))
            opts = []
            for oid, o in (c.get("options") or {}).items():
                o = o if isinstance(o, dict) else {}
                if o.get("app"):
                    opts.append(_app_option(str(cid), str(oid), o, parent_name, is_stack, repo_dir))
                else:
                    opts.append(Option(
                        id=str(oid), label=str(o.get("label", str(oid))), doc=str(o.get("doc", "")),
                        profile=str(o.get("profile", "")),
                        env={str(k): str(v) for k, v in (o.get("env") or {}).items()},
                        ask=_parse_asks(o.get("ask")),
                        drop=[str(x) for x in (o.get("drop") or [])],
                    ))
        default = raw_default or (opts[0].id if opts else "")
        # When the choice's default option adds a service that dbuild generate
        # has already stamped into services:, every alternative option that does
        # not run that service must drop it when picked.
        def_opt = next((o for o in opts if o.id == default), None)
        def_svc = _service_name(def_opt.service_yaml) if def_opt else ""
        if def_svc and def_svc in services:
            for o in opts:
                if o is not def_opt and _service_name(o.service_yaml) != def_svc and def_svc not in o.drop:
                    o.drop.append(def_svc)
        runtimes = c.get("runtimes") or []
        out.append(Choice(
            id=str(cid), label=label, kind=kind, doc=doc, default=default,
            service=str(c.get("service", "")), env_map=env_map,
            engine_env_maps=engine_env_maps, options=opts,
            runtimes=[str(r) for r in runtimes] if isinstance(runtimes, list) else [str(runtimes)],
        ))
    return out


def validate(
    choices: list[Choice],
    compose_data: dict[str, Any],
    repo_dir: Path | None = None,
) -> list[str]:
    """What lint reports about a declaration."""
    errors: list[str] = []
    services = compose_data.get("services") or {}
    profiled: dict[str, list[str]] = {}
    for name, svc in services.items():
        for p in (svc or {}).get("profiles") or []:
            profiled.setdefault(str(p), []).append(name)
    raw = (compose_data.get("x-daemonless") or {}).get("choices") or {}
    check_siblings = _has_sibling_repos(repo_dir)
    for c in choices:
        where = f"x-daemonless.choices.{c.id}"
        if not c.options:
            errors.append(f"{where}: no options")
            continue
        for r in c.runtimes:
            if r not in RUNTIMES:
                errors.append(f"{where}.runtimes: '{r}' is not a runtime (one of {', '.join(RUNTIMES)})")
        if c.default_option is None:
            errors.append(f"{where}: default '{c.default}' is not one of its options")
        elif c.default_option.profile:
            errors.append(f"{where}: the default option '{c.default}' switches a service on; "
                          "the default is the compose as it stands")
        if c.kind == "database":
            for eid in (raw.get(c.id) or {}).get("offers") or []:
                seid = str(eid)
                if seid not in ENGINES and _load_sibling_spec(seid, repo_dir) is None:
                    errors.append(f"{where}: offers '{seid}', which dbuild does not know (one of {', '.join(ENGINES)})")
            app = c.service or (next(iter(services)) if services else "")
            svc = services.get(app) or {}
            raw_env = svc.get("environment") or []
            names = set(raw_env.keys()) if isinstance(raw_env, dict) else {str(e).split("=", 1)[0] for e in raw_env}
            for role, var in c.env_map.items():
                if var not in names:
                    errors.append(f"{where}.env.{role}: {var} is not in {app}'s environment, so the choice would set a variable the app never reads")
            for eid, em in c.engine_env_maps.items():
                for role, var in em.items():
                    if var not in names:
                        errors.append(f"{where}.engines.{eid}.env.{role}: {var} is not in {app}'s environment, so the choice would set a variable the app never reads")
            for o in c.options:
                svc_name = _service_name(o.service_yaml)
                if svc_name and svc_name in services and c.default_option is not o:
                    errors.append(f"{where}: the compose already has a '{svc_name}' service; dbuild supplies it for the {o.label} option")
        for o in c.options:
            if o.missing_sibling and check_siblings:
                errors.append(f"{where}.options.{o.id}: sibling app '{o.missing_sibling}' not found")
            if o.profile and o.profile not in profiled:
                errors.append(f"{where}.options.{o.id}: no service carries profiles: [{o.profile}]")
            for d in o.drop:
                if d not in services:
                    errors.append(f"{where}.options.{o.id}: drops '{d}', which is not a service")
            if c.default_option is o and o.drop:
                errors.append(f"{where}: the default option '{o.id}' drops a service; the default is the compose as it stands")
            for a in o.ask:
                if a.type not in ("string", "secret"):
                    errors.append(f"{where}.options.{o.id}: ask {a.name}: type must be string or secret")
    return errors


# --- flattening ---------------------------------------------------------

_SERVICE_RE = re.compile(r"^  ([A-Za-z0-9_.-]+):\s*(#.*)?$")


def _as_list(option) -> list[Option]:
    if option is None:
        return []
    return list(option) if isinstance(option, (list, tuple)) else [option]


def flatten_compose(text: str, compose_data: dict[str, Any], option) -> str:
    """The compose for one option, or one option per choice taken together:
    their profiles' services in, every other profiled service out, dropped
    services gone, ``profiles:`` keys gone, and any services dbuild supplies
    appended (or updated in place) under ``services:``.

    Line-based so the comments survive. Checked afterwards by parsing: the
    result has to hold exactly the services the options get.
    """
    options = _as_list(option)
    profiles = {o.profile for o in options if o.profile}
    drop = {d for o in options for d in o.drop}
    added_opts = [o for o in options if o.service_yaml]
    added_by_name = {_service_name(o.service_yaml): o for o in added_opts if _service_name(o.service_yaml)}
    services = compose_data.get("services") or {}
    # Replace in-place any existing service block that an active option owns,
    # and drop services explicitly dropped unless re-added by another option.
    keep = {
        n for n, s in services.items()
        if (n not in drop or n in added_by_name)
        and n not in added_by_name
        and (not (s or {}).get("profiles") or profiles & {str(p) for p in (s or {}).get("profiles")})
    }
    gone = (set(services) - keep) - set(added_by_name)
    is_stack = str((compose_data.get("x-daemonless") or {}).get("type") or "") == "stack"
    app = "" if is_stack else next((n for n in services if n not in added_by_name and n not in drop), "")
    existing_app_deps: set[str] = set()
    if app:
        raw_deps = (services.get(app) or {}).get("depends_on") or []
        if isinstance(raw_deps, (list, dict)):
            existing_app_deps = {str(x) for x in raw_deps}
    backing_deps = [
        name for name, o in added_by_name.items()
        if not o.published_ports and name != app and name not in existing_app_deps
    ]

    out: list[str] = []
    in_services = False
    dropping = False
    skipping_profiles = False
    in_depends = False
    inserted = False

    def emit_added() -> None:
        nonlocal inserted
        if inserted or not added_opts:
            return
        for o in added_opts:
            out.append(o.service_yaml.rstrip("\n"))
        inserted = True

    for line in text.splitlines():
        top = bool(line) and not line[0].isspace() and not line.startswith("#")
        if top:
            if in_services:
                emit_added()
            if re.match(r"^services:\s*\{\s*\}\s*(#.*)?$", line):
                in_services = True
                dropping = False
                skipping_profiles = False
                out.append("services:" if added_opts else "services: {}")
                if added_opts:
                    emit_added()
                    in_services = False
                continue
            in_services = line.startswith("services:")
            dropping = False
            skipping_profiles = False
            out.append(line)
            continue
        if in_services:
            m = _SERVICE_RE.match(line)
            if m:
                in_depends = False
                dropping = m.group(1) not in keep
                skipping_profiles = False
                if not dropping and backing_deps and m.group(1) == app:
                    out.append(line)
                    out.append(f"    depends_on: [{', '.join(backing_deps)}]")
                    continue
            if dropping:
                continue
            stripped = line.strip()
            if re.match(r"^profiles:\s*(\[.*\])?\s*$", stripped):
                skipping_profiles = stripped.endswith("profiles:")
                continue
            if skipping_profiles:
                if stripped.startswith("- "):
                    continue
                skipping_profiles = False
            if gone:
                fm = re.match(r"^(\s*depends_on:\s*)\[(.*)\]\s*$", line)
                if fm:
                    left = [x.strip() for x in fm.group(2).split(",") if x.strip() and x.strip() not in gone]
                    if not left:
                        continue
                    out.append(f"{fm.group(1)}[{', '.join(left)}]")
                    continue
                if re.match(r"^\s*depends_on:\s*$", line):
                    in_depends = True
                    depends_header = line
                    depends_kept = 0
                    continue
                if in_depends:
                    dm = re.match(r"^\s*-\s*([A-Za-z0-9_.-]+)\s*$", line)
                    if dm:
                        if dm.group(1) in gone:
                            continue
                        if depends_kept == 0:
                            out.append(depends_header)
                        depends_kept += 1
                    else:
                        in_depends = False
        out.append(line)
    if in_services:
        emit_added()
    result = "\n".join(out).rstrip("\n") + "\n"
    result = re.sub(r"\n{3,}", "\n\n", result)
    want = set(keep) | set(added_by_name)
    parsed_services = ((yaml.safe_load(result) or {}).get("services") or {}) if yaml is not None else {}
    got = set(parsed_services.keys()) if isinstance(parsed_services, dict) else set()
    if yaml is not None and got != want:
        label = ", ".join(o.id for o in options) or "default"
        raise ValueError(f"flattening for '{label}' kept {sorted(got)}, "
                         f"wanted {sorted(want)}; the compose's services need two-space indents")
    return result


def env_with_options(example_env: str, pairs: list[tuple[Choice, Option]]) -> str:
    """example.env with every (choice, option) pair applied in turn."""
    out = example_env
    for c, o in pairs:
        out = env_with_option(out, c, o)
    return out


def variant_suffix(pairs: list[tuple[Choice, Option]]) -> str:
    """``<choice>-<option>`` per non-default pair, joined by dots; "" when
    every pair is its choice's default."""
    return ".".join(f"{c.id}-{o.id}" for c, o in pairs if o.id != c.default)


def env_with_option(example_env: str, choice: Choice, option: Option) -> str:
    """example.env with the option's values applied and its asks listed."""
    lines = example_env.rstrip("\n").splitlines() if example_env.strip() else []
    pending: list[tuple[str, str, str]] = []  # (key, value, comment)
    for k, v in option.env.items():
        pending.append((k, v, ""))
    for ln in option.env_lines:
        k, _, rest = ln.partition("=")
        v, _, comment = rest.partition("  # ")
        pending.append((k, v, comment))
    for a in option.ask:
        if any(a.name == k for k, _, _ in pending):
            continue
        comment = a.label or a.name
        if a.values:
            comment += ": " + " | ".join(a.values.keys())
        pending.append((a.name, a.default, comment))
    remaining: list[tuple[str, str, str]] = []
    for k, v, comment in pending:
        done = False
        for i, ln in enumerate(lines):
            if re.match(rf"^#?\s*{re.escape(k)}=", ln):
                lines[i] = f"{k}={v}" + (f"  # {comment}" if comment else "")
                done = True
                break
        if not done:
            remaining.append((k, v, comment))
    if remaining:
        if lines:
            lines.append("")
        lines.append(f"# {choice.label}: {option.label}")
        for k, v, comment in remaining:
            lines.append(f"{k}={v}" + (f"  # {comment}" if comment else ""))
    return "\n".join(lines) + "\n"


def variant_names(choice: Choice, option: Option) -> tuple[str, str]:
    """(compose file, env file) for a non-default option."""
    suffix = f"{choice.id}-{option.id}"
    return f"compose.{suffix}.yaml", f"example.{suffix}.env"


# --- for fjord ---------------------------------------------------------

def service_block(text: str, name: str) -> str:
    """One service's block as written in the compose (two-space indent under
    ``services:``), its ``profiles:`` lines left out."""
    out: list[str] = []
    in_services = False
    in_block = False
    skipping_profiles = False
    for line in text.splitlines():
        top = bool(line) and not line[0].isspace() and not line.startswith("#")
        if top:
            if in_block:
                break
            in_services = line.startswith("services:")
            continue
        if not in_services:
            continue
        m = _SERVICE_RE.match(line)
        if m:
            if in_block:
                break
            in_block = m.group(1) == name
            if in_block:
                out.append(line)
            continue
        if not in_block:
            continue
        stripped = line.strip()
        if re.match(r"^profiles:\s*(\[.*\])?\s*$", stripped):
            skipping_profiles = stripped.endswith("profiles:")
            continue
        if skipping_profiles:
            if stripped.startswith("- "):
                continue
            skipping_profiles = False
        out.append(line)
    return "\n".join(out).rstrip("\n") + ("\n" if out else "")


def to_fjord(choices: list[Choice], compose_text: str, compose_data: dict[str, Any]) -> dict[str, Any]:
    """The choices as fjord's catalog carries them (x-fjord.choices): per
    option, the env it sets, the services to add, the services to drop, the
    values to ask for, the defaults the extra services need and the secrets
    to make up."""
    services = compose_data.get("services") or {}
    is_stack = str((compose_data.get("x-daemonless") or {}).get("type") or "") == "stack"
    default_svcs = {
        _service_name(c.default_option.service_yaml)
        for c in choices
        if c.default_option and c.default_option.service_yaml
    }
    app = "" if is_stack else next((n for n in services if n not in default_svcs), next(iter(services), ""))
    parent_name = str(compose_data.get("name") or app or "")
    out = []
    for c in choices:
        opts = []
        for o in c.options:
            svc_name = _service_name(o.service_yaml)
            already_in_compose = bool(svc_name and svc_name in services and c.default_option is o)
            add = "" if already_in_compose else o.service_yaml
            depends: dict[str, list[str]] = {}
            if o.profile:
                for name, svc in services.items():
                    if o.profile in [str(p) for p in ((svc or {}).get("profiles") or [])]:
                        add += service_block(compose_text, name)
            if o.service_yaml and not already_in_compose and app and not o.published_ports and svc_name != app:
                depends[app] = [svc_name]
            defaults, secrets = {}, []
            for ln in o.env_lines:
                k, _, rest = ln.partition("=")
                v = rest.partition("  #")[0].strip()
                if "set one" in rest:
                    secrets.append(k)
                else:
                    if parent_name and v.startswith(f"/containers/{parent_name}/"):
                        v = "{{base}}/{{stack}}/" + v[len(f"/containers/{parent_name}/"):]
                    elif app and v.startswith(f"/containers/{app}/"):
                        v = "{{base}}/{{stack}}/" + v[len(f"/containers/{app}/"):]
                    defaults[k] = v
            opts.append({
                "id": o.id, "label": o.label, "doc": o.doc,
                "env": dict(o.env), "defaults": defaults, "secrets": secrets,
                "services": add, "depends_on": depends, "drop": list(o.drop),
                "hostnames": dict(o.hostnames),
                "ask": [{"name": a.name, "label": a.label, "default": a.default, "type": a.type, "values": dict(a.values)} for a in o.ask],
            })
        entry = {"id": c.id, "kind": c.kind, "label": c.label, "doc": c.doc, "default": c.default, "options": opts}
        if c.runtimes:
            entry["runtimes"] = list(c.runtimes)
        out.append(entry)
    return {"choices": out}
