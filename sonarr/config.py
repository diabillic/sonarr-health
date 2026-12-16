"""Environment-driven configuration."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


_PLACEHOLDERS = {"REPLACE_ME", "UNSET"}
_HTTP_SCHEMES = ("http://", "https://")


@dataclass(frozen=True)
class SonarrInstance:
    """Configuration for a single Sonarr instance."""

    name: str
    slug: str
    url: str
    api_key: str
    public_url: str = ""
    announce_tag: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "url", self.url.rstrip("/"))
        object.__setattr__(self, "public_url", self.public_url.rstrip("/"))

    @property
    def link_base(self) -> str:
        return (self.public_url or self.url).rstrip("/")


def slugify(name: str) -> str:
    """Return a URL/filename-safe slug for an instance name."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise SystemExit("Instance name must contain at least one alphanumeric character")
    return slug


def parse_instances(raw: str) -> list[SonarrInstance]:
    """Parse SONARR_INSTANCES entries without leaking API keys in errors."""
    entries = [
        e.strip()
        for e in re.split(r"[\r\n;]+", raw)
        if e.strip() and e.strip() not in _PLACEHOLDERS
    ]
    instances: list[SonarrInstance] = []
    seen_slugs: set[str] = set()
    for idx, entry in enumerate(entries, 1):
        parts = [p.strip() for p in entry.split("|")]
        if not (3 <= len(parts) <= 5):
            raise SystemExit(
                f"SONARR_INSTANCES entry {idx} must have 3 to 5 pipe-delimited fields"
            )
        name, url, api_key = parts[0], parts[1], parts[2]
        public_url = parts[3] if len(parts) >= 4 else ""
        announce_tag = parts[4] if len(parts) >= 5 else ""

        if not name:
            raise SystemExit(f"SONARR_INSTANCES entry {idx} is missing a name")
        if not url.startswith(_HTTP_SCHEMES):
            raise SystemExit(
                f"SONARR_INSTANCES entry {idx} url must start with http:// or https://"
            )
        if not api_key:
            raise SystemExit(f"SONARR_INSTANCES entry {idx} is missing an api_key")
        if public_url and not public_url.startswith(_HTTP_SCHEMES):
            raise SystemExit(
                f"SONARR_INSTANCES entry {idx} public_url must start with http:// or https://"
            )

        try:
            slug = slugify(name)
        except SystemExit:
            raise SystemExit(
                f"SONARR_INSTANCES entry {idx} name must contain at least one alphanumeric character"
            )
        if slug in seen_slugs:
            raise SystemExit(
                f"SONARR_INSTANCES entry {idx} duplicates an earlier instance slug ({slug!r})"
            )
        seen_slugs.add(slug)

        instances.append(
            SonarrInstance(
                name=name,
                slug=slug,
                url=url.rstrip("/"),
                api_key=api_key,
                public_url=public_url.rstrip("/"),
                announce_tag=announce_tag,
            )
        )
    return instances


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw and raw.strip() else default


def _list(name: str, default: str = "") -> list[str]:
    raw = os.environ.get(name, default)
    return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]


def _int_id(name: str) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw or raw in _PLACEHOLDERS:
        return 0
    try:
        val = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a positive integer") from None
    if val <= 0:
        raise SystemExit(f"{name} must be a positive integer")
    return val


def _id_set(name: str) -> frozenset[int]:
    raw = (os.environ.get(name) or "").strip()
    if not raw or raw in _PLACEHOLDERS:
        return frozenset()
    out: set[int] = set()
    for part in re.split(r"[\s,]+", raw):
        if not part:
            continue
        try:
            val = int(part)
        except ValueError:
            raise SystemExit(f"{name} must contain only positive integer IDs") from None
        if val <= 0:
            raise SystemExit(f"{name} must contain only positive integer IDs")
        out.add(val)
    return frozenset(out)


@dataclass
class Config:
    sonarr_url: str = ""
    sonarr_api_key: str = ""
    # URL used in notification links; defaults to sonarr_url (often a container hostname).
    sonarr_public_url: str = ""
    instances: list[SonarrInstance] = field(default_factory=list)

    interval_minutes: int = 10
    dry_run: bool = True
    state_path: str = "/data/state.json"

    notify_urls: list[str] = field(default_factory=list)
    renotify_hours: int = 12
    health_ignore: list[str] = field(default_factory=lambda: ["UpdateCheck"])

    # Queue remediation thresholds
    stall_minutes: int = 60
    failed_pending_minutes: int = 30
    import_pending_minutes: int = 30
    orphan_minutes: int = 60
    max_orphans_per_cycle: int = 3
    no_eligible_files_hours: int = 8
    tba_refresh_minutes: int = 60
    tba_escalate_hours: int = 48
    mass_stall_threshold: int = 3
    remove_rejected: bool = True

    # Import lists
    trakt_retry_hours: int = 6

    # LLM diagnosis via OpenCode Go (OpenAI-compatible Chat Completions)
    opencode_api_key: str = ""
    opencode_model: str = "glm-5.3"
    opencode_base_url: str = "https://opencode.ai/inference/go/openai/v1"
    llm_actions: bool = False
    escalate_cooldown_hours: int = 24

    # Agent bus: MCP endpoint for the Discord bot, and where to hand it alerts
    bus_token: str = ""
    bus_port: int = 8765
    bot_alert_url: str = ""
    # Where one-time approval codes for bus actions go: a channel the MCP client can't read
    approval_urls: list[str] = field(default_factory=list)
    approval_mode: str = "code"  # "code" (agent-enforced) or "client" (assistant asks; audited)

    # #announce posts (announce.py): a Discord webhook; unset = off
    announce_webhook_url: str = ""
    announce_seconds: int = 60
    announce_max_age_hours: int = 24
    announce_name: str = ""  # who posts; empty = by agent ("Sonarr", "Sonarr Anime", ...)

    # Interactive import-list review cards via Release Bot (list_review.py); unset = off
    discord_bot_token: str = field(default="", repr=False)
    list_review_channel_id: int = 0
    discord_allowed_users: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        if not self.instances and self.sonarr_url:
            self.instances = [
                SonarrInstance(
                    name="Sonarr",
                    slug="sonarr",
                    url=self.sonarr_url.rstrip("/"),
                    api_key=self.sonarr_api_key,
                    public_url=self.sonarr_public_url.rstrip("/"),
                )
            ]
        elif self.instances and not self.sonarr_url:
            primary = self.instances[0]
            self.sonarr_url = primary.url
            self.sonarr_api_key = primary.api_key
            self.sonarr_public_url = primary.public_url

    def instance_state_path(self, slug: str, index: int) -> str:
        """Return state file path for instance index (index 0 uses self.state_path)."""
        if index == 0:
            return self.state_path
        return os.path.join(os.path.dirname(self.state_path) or ".", f"state-{slug}.json")

    def instance_announce_path(self, slug: str, index: int) -> str:
        """Return announce cursor path for instance index."""
        filename = "announce.json" if index == 0 else f"announce-{slug}.json"
        return os.path.join(os.path.dirname(self.state_path) or ".", filename)

    @property
    def escalation_enabled(self) -> bool:
        return bool(self.opencode_api_key)

    @property
    def list_review_enabled(self) -> bool:
        return bool(self.discord_bot_token and self.list_review_channel_id > 0)

    @property
    def list_review_path(self) -> str:
        return os.path.join(os.path.dirname(self.state_path) or ".", "list-review.json")

    @property
    def link_base(self) -> str:
        return (self.sonarr_public_url or self.sonarr_url).rstrip("/")

    @classmethod
    def from_env(cls) -> "Config":
        instances = parse_instances(os.environ.get("SONARR_INSTANCES", ""))
        if not instances:
            url = os.environ.get("SONARR_URL", "").strip()
            key = os.environ.get("SONARR_API_KEY", "").strip()
            if not url or not key:
                raise SystemExit("SONARR_INSTANCES (or SONARR_URL and SONARR_API_KEY) is required")
            public_url = os.environ.get("SONARR_PUBLIC_URL", "").strip()
            instances = [
                SonarrInstance(
                    name="Sonarr",
                    slug="sonarr",
                    url=url.rstrip("/"),
                    api_key=key,
                    public_url=public_url.rstrip("/"),
                )
            ]
        primary = instances[0]
        return cls(
            sonarr_url=primary.url,
            sonarr_api_key=primary.api_key,
            sonarr_public_url=primary.public_url,
            instances=instances,
            interval_minutes=_int("INTERVAL_MINUTES", 10),
            dry_run=_bool("DRY_RUN", True),
            state_path=os.environ.get("STATE_PATH", "/data/state.json"),
            notify_urls=_list("NOTIFY_URLS"),
            renotify_hours=_int("RENOTIFY_HOURS", 12),
            health_ignore=_list("HEALTH_IGNORE", "UpdateCheck"),
            stall_minutes=_int("STALL_MINUTES", 60),
            failed_pending_minutes=_int("FAILED_PENDING_MINUTES", 30),
            import_pending_minutes=_int("IMPORT_PENDING_MINUTES", 30),
            orphan_minutes=_int("ORPHAN_MINUTES", 60),
            max_orphans_per_cycle=_int("MAX_ORPHANS_PER_CYCLE", 3),
            no_eligible_files_hours=max(0, _int("NO_ELIGIBLE_FILES_HOURS", 8)),
            tba_refresh_minutes=max(0, _int("TBA_REFRESH_MINUTES", 60)),
            tba_escalate_hours=max(0, _int("TBA_ESCALATE_HOURS", 48)),
            mass_stall_threshold=_int("MASS_STALL_THRESHOLD", 3),
            remove_rejected=_bool("REMOVE_REJECTED", True),
            trakt_retry_hours=_int("TRAKT_RETRY_HOURS", 6),
            opencode_api_key=os.environ.get("OPENCODE_API_KEY", "").strip(),
            opencode_model=os.environ.get("OPENCODE_MODEL", "").strip() or "glm-5.3",
            opencode_base_url=os.environ.get("OPENCODE_BASE_URL", "").strip() or "https://opencode.ai/inference/go/openai/v1",
            llm_actions=_bool("LLM_ACTIONS", False),
            escalate_cooldown_hours=_int("ESCALATE_COOLDOWN_HOURS", 24),
            bus_token=os.environ.get("AGENT_BUS_TOKEN", "").strip(),
            bus_port=_int("AGENT_BUS_PORT", 8765),
            bot_alert_url=os.environ.get("BOT_ALERT_URL", "").strip(),
            approval_urls=_list("APPROVAL_NOTIFY_URLS"),
            approval_mode=os.environ.get("APPROVAL_MODE", "").strip().lower() or "code",
            announce_webhook_url=os.environ.get("ANNOUNCE_WEBHOOK_URL", "").strip(),
            announce_seconds=max(30, _int("ANNOUNCE_SECONDS", 60)),
            announce_max_age_hours=_int("ANNOUNCE_MAX_AGE_HOURS", 24),
            announce_name=os.environ.get("ANNOUNCE_NAME", "").strip(),
            discord_bot_token=(
                "" if os.environ.get("DISCORD_BOT_TOKEN", "").strip() in _PLACEHOLDERS
                else os.environ.get("DISCORD_BOT_TOKEN", "").strip()
            ),
            list_review_channel_id=_int_id("LIST_REVIEW_CHANNEL_ID"),
            discord_allowed_users=_id_set("DISCORD_ALLOWED_USERS"),
        )
