import json
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from .config_file import ConfigFileSource

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GraylogServer:
    """One Graylog backend the gateway can query. `token` never leaves the
    gateway; only `id`/`label` are exposed via /api/logs/servers."""

    id: str
    label: str
    url: str
    token: str


@dataclass(frozen=True)
class DockerHost:
    """One Docker Engine the gateway can manage, reached via a docker-socket-
    proxy (HTTP), TCP+mTLS, or an SSH tunnel (docker-py's ssh:// transport,
    no ssh binary required in the image). `tls_*`/`ssh_key` are paths to
    read-only mounted files, never inline secrets. Compose ops
    (`docker_compose.py`) only run on `compose=True` hosts, which requires
    an ssh:// URL — Compose needs a shell on the host, the other transports
    don't have one."""

    id: str
    label: str
    url: str
    tls_ca: str = ""
    tls_cert: str = ""
    tls_key: str = ""
    ssh_key: str = ""
    readonly: bool = False
    zabbix_host: str = ""
    compose: bool = False


@dataclass(frozen=True)
class DockerRegistry:
    """Credentials for an image registry the update checker (docker_updates.py)
    authenticates against. Anonymous (Docker Hub) registries omit username/token."""

    registry: str
    username: str = ""
    token: str = ""


class Settings(BaseSettings):
    """Gateway configuration. Influx and Graylog are each feature-gated:
    without URL + token the corresponding endpoints report enabled=false."""

    # populate_by_name: the config-file source (config_file.py) sets fields
    # by their plain Python name even when a field also declares a
    # validation_alias for its env var (serve_frontend, log_dedup_enabled) —
    # without this, pydantic only accepts the alias key from ANY source.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    # Optional TOML/YAML file that can set any field below (see config_file.py
    # for search paths, schema and the env > .env > file > default precedence).
    config_file: str = Field(
        default="", validation_alias=AliasChoices("AUZUI_CONFIG_FILE", "config_file")
    )

    zabbix_api_url: str = "https://zabbix-api.example.com/api_jsonrpc.php"
    # Base URL of the Zabbix web frontend for the HTTP-auth SSO exchange
    # (index_http.php). Empty = derive from zabbix_api_url.
    zabbix_web_url: str = ""
    # User-facing Zabbix UI base URL ("open in old UI" links in the SPA).
    # May differ from zabbix_web_url when the SSO exchange goes through a
    # separate, IP-restricted vhost. Empty = derive from zabbix_api_url.
    zabbix_ui_url: str = ""

    # JSON-RPC filtering proxy for POST /api_jsonrpc.php (zabbix_proxy.py).
    # The SPA calls that path same-origin; serving it from the gateway lets
    # Zabbix itself be internal-only instead of publishing the whole API.
    # Disable only if the reverse proxy still forwards /api_jsonrpc.php to
    # Zabbix directly (the old, unfiltered setup).
    zabbix_proxy_enabled: bool = True
    # CSV of extra JSON-RPC methods allowed on top of the built-in set the
    # SPA uses (zabbix_proxy.DEFAULT_ALLOWED_METHODS). Exact, case-sensitive.
    zabbix_proxy_extra_methods: str = ""
    # Request body cap for the proxy (bytes); enforced while streaming the
    # body, so a lying or absent Content-Length cannot get around it.
    zabbix_proxy_max_body_bytes: int = 1_048_576
    # user.login throttling (in-memory, per client IP and per username): after
    # this many Zabbix-reported failures the key is locked for the lockout
    # period. Zabbix's own account blocking is the second line of defence.
    zabbix_login_max_failures: int = 5
    zabbix_login_lockout_seconds: float = 300.0

    # Build provenance, injected as Docker build args (see Dockerfile/CI).
    auzui_version: str = ""
    auzui_git_sha: str = ""

    # Kerberos SSO (SPNEGO): validate Negotiate tokens against the keytab,
    # then exchange the principal for a Zabbix session via index_http.php.
    spnego_enabled: bool = False
    krb5_ktname: str = ""

    influx_url: str = ""
    influx_token: str = ""
    influx_org: str = ""
    influx_bucket: str = "zabbix"
    # Minimum aggregateWindow size (seconds). Downsampling never uses a window
    # finer than this so every item in a multi-series query shares one window
    # grid (whole-minute boundaries by default). A finer window scatters items
    # sampled a few seconds apart onto non-coinciding timestamps, which the
    # frontend renders as a blank chart for short ranges (see choose_every).
    # Match to the smallest item poll interval you actually chart; 60s is the
    # Zabbix default item interval.
    influx_min_window_seconds: int = 60

    # ClickHouse (Zabbix 8.0 history provider) — alternative time-series
    # backend reading Zabbix's own history/history_uint tables (clickhouse.py).
    # Use a read-only user with a limited settings profile.
    clickhouse_url: str = ""
    clickhouse_user: str = ""
    clickhouse_password: str = ""
    clickhouse_database: str = "zabbix"
    # Same meaning as influx_min_window_seconds (see choose_every).
    clickhouse_min_window_seconds: int = 60
    # Max in-flight ClickHouse queries per gateway process; the rest wait.
    # Keep below the ClickHouse user's max_concurrent_queries_for_user.
    clickhouse_max_concurrent: int = 16
    # Optional hourly rollups for long ranges: tables or views in
    # clickhouse_database with one row per (itemid, hour) and the columns
    # itemid, clock (DateTime, start of the hour), value_min, value_avg,
    # value_max (Zabbix's trends naming). Zabbix 8.0 keeps no trends with the
    # ClickHouse provider and its raw history expires with the table TTL, so
    # without rollups long ranges end at the raw retention. Names are site
    # specific (e.g. "cyg_trends_v"/"cyg_trends_uint_v"); set both or neither.
    clickhouse_trends_table: str = ""
    clickhouse_trends_uint_table: str = ""
    # Use the rollups once a chart window is at least this wide (seconds);
    # the window is then rounded up to whole hours.
    clickhouse_trends_min_window_seconds: int = 3600

    # Which backend serves /api/ts/query: "auto" prefers ClickHouse when it
    # is configured and falls back to Influx; "influx"/"clickhouse" force one.
    ts_backend: str = "auto"

    graylog_url: str = ""
    graylog_token: str = ""
    # Multiple Graylog servers as a JSON list, e.g.
    # [{"id":"gl-a","label":"graylog-a","url":"https://a...","token":"..."}].
    # Takes precedence over graylog_url/token; the latter stay as a
    # single-server fallback so existing deployments keep working unchanged.
    graylog_servers: str = ""
    graylog_verify_tls: bool = True
    graylog_default_streams: str = ""  # CSV of stream ids; empty = all
    graylog_source_field: str = "source"
    # Graylog API tokens authenticate as Basic token:token; some setups sit
    # behind a proxy that wants Bearer instead.
    graylog_bearer_auth: bool = False
    # Cross-server log deduplication feature flag. Off by default; only when
    # enabled does the gateway collapse duplicates AND does the frontend show
    # the "merge duplicates" toggle (exposed via GET /api/logs/servers →
    # dedup_enabled). Env: LOG_DEDUP_ENABLED.
    log_dedup_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("LOG_DEDUP_ENABLED", "log_dedup_enabled"),
    )
    # When dedup is enabled: a host logging to several Graylog servers at once
    # produces the same line once per server with a few milliseconds of
    # arrival-time spread. Messages with identical content from DIFFERENT
    # servers within this window (seconds) collapse into one row. Keep it small
    # so genuine periodic repeats (e.g. a cron line every 60 s) survive.
    log_dedup_window_seconds: float = 2.0

    # Persistence for team-wide saved filter sets (JSON file on disk). The
    # container runs read_only, so this MUST point at a writable mount (a
    # Docker volume or tmpfs at /data). If the directory is not writable the
    # store degrades to read-only/empty with a warning instead of crashing.
    filter_sets_path: str = "/data/log-filter-sets.json"

    # Upstream timeouts (seconds)
    zabbix_timeout: float = 15.0
    influx_timeout: float = 10.0
    clickhouse_timeout: float = 10.0
    graylog_timeout: float = 15.0

    # Permission / mapping cache TTLs (seconds)
    permission_cache_ttl: float = 300.0
    host_mapping_cache_ttl: float = 600.0

    serve_frontend: bool = Field(
        default=False,
        validation_alias=AliasChoices("AUZUI_SERVE_FRONTEND", "SERVE_FRONTEND", "serve_frontend"),
    )
    frontend_dir: str = "/app/static"

    cors_origins: str = ""  # CSV; empty = CORS middleware disabled

    # Docker hosts/registries as JSON lists, e.g.
    # [{"id":"prod-a","url":"http://sockproxy-a:2375","readonly":true}].
    # See DockerHost/DockerRegistry above for the full schema; docker_enabled
    # (below) gates the whole feature the same way influx_enabled does.
    docker_hosts: str = ""
    docker_registries: str = ""
    docker_timeout: float = 10.0
    docker_cache_ttl: float = 10.0
    docker_stats_cache_ttl: float = 5.0
    docker_update_check_ttl: float = 3600.0
    # Path to a known_hosts file (read-only mount) used for ssh:// hosts;
    # paramiko verifies against it with RejectPolicy — never AutoAddPolicy.
    docker_ssh_known_hosts: str = ""
    # Overall wall-clock budget for one exec_ssh() call (docker_hosts.py),
    # i.e. `docker compose pull`/`up`/`restart` run over SSH from
    # docker_compose.py. Deliberately separate from (and much larger than)
    # docker_timeout: that setting bounds individual docker-py/paramiko
    # socket calls (connect, recv), while a `compose pull` on a multi-image
    # stack can legitimately run for minutes. 5 minutes is a generous
    # default for that; tune per-deployment if stacks are bigger.
    docker_ssh_exec_timeout: float = 300.0

    @field_validator("clickhouse_database")
    @classmethod
    def _valid_clickhouse_database(cls, v: str) -> str:
        # Interpolated into SQL (clickhouse.build_sql), so restrict to a plain identifier.
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v):
            raise ValueError("clickhouse_database must match ^[A-Za-z_][A-Za-z0-9_]*$")
        return v

    @field_validator("clickhouse_trends_table", "clickhouse_trends_uint_table")
    @classmethod
    def _valid_clickhouse_trends_table(cls, v: str) -> str:
        # Interpolated into SQL like clickhouse_database; empty disables rollups.
        if v and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v):
            raise ValueError("clickhouse trends tables must match ^[A-Za-z_][A-Za-z0-9_]*$")
        return v

    @field_validator("clickhouse_trends_min_window_seconds")
    @classmethod
    def _valid_clickhouse_trends_min_window(cls, v: int) -> int:
        if v < 3600:
            raise ValueError("clickhouse_trends_min_window_seconds must be >= 3600 (hourly rows)")
        return v

    @model_validator(mode="after")
    def _clickhouse_trends_pair(self) -> "Settings":
        if bool(self.clickhouse_trends_table) != bool(self.clickhouse_trends_uint_table):
            raise ValueError(
                "set both clickhouse_trends_table and clickhouse_trends_uint_table, or neither"
            )
        return self

    @field_validator("clickhouse_max_concurrent")
    @classmethod
    def _valid_clickhouse_max_concurrent(cls, v: int) -> int:
        if v < 1:
            raise ValueError("clickhouse_max_concurrent must be >= 1")
        return v

    @property
    def effective_zabbix_web_url(self) -> str:
        if self.zabbix_web_url:
            return self.zabbix_web_url.rstrip("/")
        return self.zabbix_api_url.rsplit("/", 1)[0].rstrip("/")

    @property
    def effective_zabbix_ui_url(self) -> str:
        if self.zabbix_ui_url:
            return self.zabbix_ui_url.rstrip("/")
        return self.zabbix_api_url.rsplit("/", 1)[0].rstrip("/")

    @property
    def zabbix_proxy_extra_method_set(self) -> frozenset[str]:
        return frozenset(m.strip() for m in self.zabbix_proxy_extra_methods.split(",") if m.strip())

    @property
    def influx_enabled(self) -> bool:
        return bool(self.influx_url and self.influx_token and self.influx_org)

    @property
    def clickhouse_enabled(self) -> bool:
        return bool(self.clickhouse_url)

    @property
    def ts_backend_active(self) -> str | None:
        """The backend /api/ts/query uses, or None when none is usable."""
        choice = self.ts_backend.strip().lower()
        if choice == "clickhouse":
            return "clickhouse" if self.clickhouse_enabled else None
        if choice == "influx":
            return "influx" if self.influx_enabled else None
        if self.clickhouse_enabled:
            return "clickhouse"
        return "influx" if self.influx_enabled else None

    @property
    def ts_enabled(self) -> bool:
        return self.ts_backend_active is not None

    @property
    def graylog_server_list(self) -> list[GraylogServer]:
        """Parsed multi-server config, or a single-element list derived from
        the legacy graylog_url/token, or empty when Graylog is unconfigured."""
        if self.graylog_servers.strip():
            try:
                raw = json.loads(self.graylog_servers)
            except (ValueError, TypeError):
                logger.warning("GRAYLOG_SERVERS is not valid JSON; ignoring it")
                raw = []
            servers: list[GraylogServer] = []
            for i, entry in enumerate(raw if isinstance(raw, list) else []):
                if not isinstance(entry, dict):
                    continue
                url = str(entry.get("url", "")).strip()
                token = str(entry.get("token", "")).strip()
                if not url or not token:
                    logger.warning("GRAYLOG_SERVERS entry %d missing url/token; skipped", i)
                    continue
                sid = str(entry.get("id") or f"gl-{i}")
                label = str(entry.get("label") or _derive_label(url))
                servers.append(GraylogServer(id=sid, label=label, url=url, token=token))
            return servers
        if self.graylog_url and self.graylog_token:
            return [
                GraylogServer(
                    id="default",
                    label=_derive_label(self.graylog_url),
                    url=self.graylog_url,
                    token=self.graylog_token,
                )
            ]
        return []

    @property
    def graylog_enabled(self) -> bool:
        return bool(self.graylog_server_list)

    @property
    def default_stream_ids(self) -> list[str]:
        return [s.strip() for s in self.graylog_default_streams.split(",") if s.strip()]

    @property
    def docker_host_list(self) -> list[DockerHost]:
        """Parsed DOCKER_HOSTS, exactly following graylog_server_list's
        skip-and-warn shape: invalid entries (no url) or a repeated id are
        dropped with a logger.warning, never raised — one bad entry must not
        take down every other host."""
        if not self.docker_hosts.strip():
            return []
        try:
            raw = json.loads(self.docker_hosts)
        except (ValueError, TypeError):
            logger.warning("DOCKER_HOSTS is not valid JSON; ignoring it")
            return []
        hosts: list[DockerHost] = []
        seen_ids: set[str] = set()
        for i, entry in enumerate(raw if isinstance(raw, list) else []):
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url", "")).strip()
            if not url:
                logger.warning("DOCKER_HOSTS entry %d missing url; skipped", i)
                continue
            hid = str(entry.get("id") or f"dh-{i}")
            if hid in seen_ids:
                logger.warning("DOCKER_HOSTS entry %d has duplicate id %r; skipped", i, hid)
                continue
            seen_ids.add(hid)
            compose_default = url.startswith("ssh://")
            hosts.append(
                DockerHost(
                    id=hid,
                    label=str(entry.get("label") or hid),
                    url=url,
                    tls_ca=str(entry.get("tls_ca", "")),
                    tls_cert=str(entry.get("tls_cert", "")),
                    tls_key=str(entry.get("tls_key", "")),
                    ssh_key=str(entry.get("ssh_key", "")),
                    readonly=bool(entry.get("readonly", False)),
                    zabbix_host=str(entry.get("zabbix_host", "")),
                    compose=bool(entry.get("compose", compose_default)),
                )
            )
        return hosts

    @property
    def docker_registry_list(self) -> list[DockerRegistry]:
        """Parsed DOCKER_REGISTRIES; invalid entries (no registry) are
        skipped with a warning, same shape as docker_host_list."""
        if not self.docker_registries.strip():
            return []
        try:
            raw = json.loads(self.docker_registries)
        except (ValueError, TypeError):
            logger.warning("DOCKER_REGISTRIES is not valid JSON; ignoring it")
            return []
        registries: list[DockerRegistry] = []
        for i, entry in enumerate(raw if isinstance(raw, list) else []):
            if not isinstance(entry, dict):
                continue
            registry = str(entry.get("registry", "")).strip()
            if not registry:
                logger.warning("DOCKER_REGISTRIES entry %d missing registry; skipped", i)
                continue
            registries.append(
                DockerRegistry(
                    registry=registry,
                    username=str(entry.get("username", "")),
                    token=str(entry.get("token", "")),
                )
            )
        return registries

    @property
    def docker_enabled(self) -> bool:
        return bool(self.docker_host_list)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # ENV > .env > config file > field default (see config_file.py's
        # module docstring for the reasoning): the config file is the lowest-
        # precedence override above the hardcoded defaults, so ENV/`.env`
        # (Compose, Kubernetes) keep working unchanged and a mounted config
        # file can still be overridden per-environment.
        # A `Settings(config_file=...)` keyword has to be handed to the source
        # by hand: it decides which file to read before the model (and thus the
        # resolved `config_file` field) exists. pydantic-settings normalises
        # init kwargs onto the field's *alias*, so look under both names —
        # keying only on "config_file" silently ignores the argument.
        init_kwargs = getattr(init_settings, "init_kwargs", {}) or {}
        init_config_file = str(
            init_kwargs.get("config_file") or init_kwargs.get("AUZUI_CONFIG_FILE") or ""
        )
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            ConfigFileSource(settings_cls, init_config_file),
            file_secret_settings,
        )


def _derive_label(url: str) -> str:
    """Human-readable server label from a URL host (fallback when unset)."""
    host = urlparse(url).hostname or url
    return host


@lru_cache
def get_settings() -> Settings:
    return Settings()
