"""Entry point: python -m sonarr [--once]"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable

import requests

from . import announce, health, list_bot, quiet
from .bus import Approvals, BusTool, Runtime, serve_mcp
from .config import Config, SonarrInstance
from .escalate import Tool, _build_tools, escalate
from .findings import Finding
from .importlists import HEALTH_SOURCE, check_import_lists
from .list_review import ListReviewManager
from .notice import AGENT_NAME, AVATAR, Message, Outbox
from .notify import Notifier
from .queue import check_queue
from .sonarr import Sonarr, SonarrError
from .state import State

log = logging.getLogger("sonarr")

CYCLE_GRACE = 15 * 60  # longest a cycle (checks plus an LLM diagnosis) should take

# Health sources whose problems the checks above already own.
HANDLED_SOURCES = {HEALTH_SOURCE}


def health_findings(health: list[dict], cfg: Config) -> list[Finding]:
    out = []
    for h in health:
        source = h.get("source", "")
        if h.get("type") not in ("warning", "error") or source in HANDLED_SOURCES or source in cfg.health_ignore:
            continue
        out.append(Finding(
            key=f"health:{source}:{h.get('message', '')[:80]}",
            summary=f"Health {h['type']}: {h.get('message')}",
            severity=h["type"],
            escalate=True,
            details={"source": source, "wiki": h.get("wikiUrl")},
        ))
    return out


ACTION_TOOLS = {"remove_queue_item", "import_files", "run_command"}


class _TaggedWebhook:
    """Wrap an announce webhook to put '[tag] ' before embed author names and, in titles, after the status
    ("Imported: [tag] Name")."""

    def __init__(self, webhook: Any, tag: str):
        self.webhook = webhook
        self.tag = tag.strip()

    @property
    def url(self) -> str:
        return self.webhook.url

    @property
    def problem(self) -> str:
        return self.webhook.problem

    def _tag_payload(self, payload: dict) -> dict:
        out = dict(payload)
        embeds = out.get("embeds")
        if not isinstance(embeds, list) or not self.tag:
            return out
        prefix = f"[{self.tag}] "
        tagged_embeds = []
        for embed in embeds:
            e = dict(embed)
            author = e.get("author")
            if isinstance(author, dict):
                name = author.get("name")
                if isinstance(name, str) and name and not name.startswith(prefix):
                    e["author"] = {**author, "name": f"{prefix}{name}"}
            status, sep, rest = str(e.get("title") or "").partition(": ")
            if sep and not rest.startswith(prefix):
                e["title"] = announce.cut(f"{status}{sep}{prefix}{rest}", announce.TITLE_LIMIT)
            tagged_embeds.append(e)
        out["embeds"] = tagged_embeds
        return out

    def post(self, payload: dict) -> str:
        return self.webhook.post(self._tag_payload(payload))

    def edit(self, message_id: str, payload: dict) -> None:
        return self.webhook.edit(message_id, self._tag_payload(payload))

    def delete(self, message_id: str) -> None:
        return self.webhook.delete(message_id)


class _MultiAnnouncer:
    """Run multiple Announcer instances under one #announce schedule with per-instance isolation."""

    def __init__(self, announcers: list[announce.Announcer]):
        self.announcers = list(announcers)
        self._beat: Callable[[], None] = lambda: None

    @property
    def name(self) -> str:
        return self.announcers[0].name if self.announcers else announce.BOT_NAME

    @property
    def beat(self) -> Callable[[], None]:
        return self._beat

    @beat.setter
    def beat(self, fn: Callable[[], None]) -> None:
        self._beat = fn
        for announcer in self.announcers:
            announcer.beat = fn

    def _run_each(self, method: str, now: float | None) -> int:
        total = 0
        for idx, announcer in enumerate(self.announcers):
            try:
                total += int(getattr(announcer, method)(now) or 0)
            except Exception as exc:
                log.warning("announce[%d] %s failed (%s)", idx, method, type(exc).__name__)
        return total

    def poll(self, now: float | None = None) -> int:
        return self._run_each("poll", now)

    def check_library(self, now: float | None = None) -> int:
        return self._run_each("check_library", now)


def _wrap_multi_tool(
    template: Tool,
    tools_by_slug: dict[str, dict[str, Tool]],
    slugs: list[str],
    default_slug: str,
) -> BusTool:
    sch = copy.deepcopy(template.parameters)
    props = dict(sch.get("properties") or {})
    props["instance"] = {
        "type": "string",
        "enum": list(slugs),
        "description": f"Sonarr instance to query (default: {default_slug}).",
    }
    sch["properties"] = props
    tool_name = template.name
    valid_list = ", ".join(slugs)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        inst = kwargs.pop("instance", None)
        target_slug = default_slug if inst is None else inst
        if not isinstance(target_slug, str) or target_slug not in tools_by_slug:
            return f"Error: unknown instance {target_slug!r} (valid: {valid_list})"
        return tools_by_slug[target_slug][tool_name].fn(*args, **kwargs)

    return BusTool(tool_name, template.description, sch, wrapped, read_only=tool_name not in ACTION_TOOLS)


def bus_tools(cfg: Config, runtime: Runtime, clients: dict[str, Any] | None = None) -> list[BusTool]:
    """Everything the Discord bot may call. Actions are always offered here because the bot asks the
    operator to approve each one; LLM_ACTIONS only governs the agent's own unattended diagnosis."""
    client_map = clients or {}

    def client_for(inst: SonarrInstance) -> Any:
        return client_map[inst.slug] if inst.slug in client_map else Sonarr(inst.url, inst.api_key)

    if len(cfg.instances) <= 1:
        client = client_for(cfg.instances[0]) if cfg.instances else Sonarr(cfg.sonarr_url, cfg.sonarr_api_key)
        domain = _build_tools(client, dataclasses.replace(cfg, llm_actions=True))
        return runtime.common_tools(check_is_destructive=not cfg.dry_run) + [
            BusTool(t.name, t.description, t.parameters, t.fn, read_only=t.name not in ACTION_TOOLS) for t in domain
        ]

    slugs = [inst.slug for inst in cfg.instances]
    default_slug = slugs[0]
    tools_by_slug: dict[str, dict[str, Tool]] = {}
    template_tools: list[Tool] = []
    for idx, inst in enumerate(cfg.instances):
        inst_cfg = dataclasses.replace(
            cfg,
            sonarr_url=inst.url,
            sonarr_api_key=inst.api_key,
            sonarr_public_url=inst.public_url,
            llm_actions=True,
        )
        built = _build_tools(client_for(inst), inst_cfg)
        if idx == 0:
            template_tools = built
        tools_by_slug[inst.slug] = {t.name: t for t in built}

    return runtime.common_tools(check_is_destructive=not cfg.dry_run) + [
        _wrap_multi_tool(t, tools_by_slug, slugs, default_slug) for t in template_tools
    ]


def run_cycle(
    cfg: Config,
    sonarr: Sonarr,
    state: State,
    notifier: Notifier,
    runtime: Runtime | None = None,
    instance: SonarrInstance | None = None,
    list_review: ListReviewManager | None = None,
) -> list[Finding]:
    now = datetime.now(timezone.utc)
    url = instance.url if instance else cfg.sonarr_url
    inst_name = instance.name if instance else ""
    inst_slug = instance.slug if instance else None
    record_instance = inst_slug if len(cfg.instances) > 1 else None
    inst_cfg = (
        dataclasses.replace(
            cfg,
            sonarr_url=instance.url,
            sonarr_api_key=instance.api_key,
            sonarr_public_url=instance.public_url,
        )
        if instance
        else cfg
    )
    try:
        sonarr.status()
        health_items = sonarr.health()
    except (requests.RequestException, SonarrError) as exc:
        down = [Finding("sonarr:down", f"{inst_name or 'Sonarr'} is unreachable at {url}: {exc}", "error")]
        notifier.send(down)
        state.save()
        if runtime:
            runtime.record(down, None, instance=record_instance)
        return []

    findings = health_findings(health_items, inst_cfg)
    for name, check in (("import lists", check_import_lists), ("queue", check_queue)):
        try:
            findings += check(sonarr, state, inst_cfg, health_items, now)
        except (requests.RequestException, SonarrError) as exc:
            log.exception("%s check failed", name)
            findings.append(Finding(f"check:{name}", f"The {name} check failed: {exc}", "error"))
    if list_review is not None:
        inst = instance or (cfg.instances[0] if cfg.instances else SonarrInstance(
            name="Sonarr", slug="sonarr", url=cfg.sonarr_url, api_key=cfg.sonarr_api_key, public_url=cfg.sonarr_public_url
        ))
        try:
            list_review.check_instance(inst, sonarr, now)
        except (requests.RequestException, SonarrError) as exc:
            log.exception("list review check failed")
            findings.append(Finding("check:list review", f"The list review check failed: {exc}", "error"))

    try:
        diagnosis = (
            escalate(sonarr, state, inst_cfg, findings, instance_name=inst_name)
            if inst_name
            else escalate(sonarr, state, inst_cfg, findings)
        )
    except Exception:  # escalation is best-effort; never lose the notification over it
        log.exception("Escalation failed")
        diagnosis = None
    notifier.send(findings, diagnosis)
    state.save()
    if runtime:
        runtime.record(findings, diagnosis, instance=record_instance)
    return findings


@dataclasses.dataclass
class InstanceRunner:
    """Per-instance runtime dependencies for check cycles."""

    instance: SonarrInstance
    index: int
    sonarr: Any
    state: State
    notifier: Notifier


def build_runners(cfg: Config, client_factory: Callable[[str, str], Any] | None = None) -> list[InstanceRunner]:
    """Build per-instance Sonarr client, State, and Notifier runners."""
    factory = client_factory or Sonarr
    multi = len(cfg.instances) > 1
    runners: list[InstanceRunner] = []
    for idx, inst in enumerate(cfg.instances):
        sonarr = factory(inst.url, inst.api_key)
        state = State(cfg.instance_state_path(inst.slug, idx))
        if multi:
            author = "Sonarr agent" if inst.name.lower() == "sonarr" else f"Sonarr agent ({inst.name})"
            agent_id = "sonarr" if idx == 0 else f"sonarr-{inst.slug}"
        else:
            author = "Sonarr agent"
            agent_id = "sonarr"
        notifier = Notifier(
            cfg.notify_urls,
            cfg.renotify_hours,
            state,
            cfg.dry_run,
            cfg.bot_alert_url,
            cfg.bus_token,
            author=author,
            agent_id=agent_id,
        )
        runners.append(InstanceRunner(instance=inst, index=idx, sonarr=sonarr, state=state, notifier=notifier))
    return runners


def run_all_cycles(
    cfg: Config,
    runners: list[InstanceRunner],
    runtime: Runtime | None = None,
    list_review: ListReviewManager | None = None,
) -> list[Finding]:
    """Run check cycles sequentially across all configured instances with per-instance isolation."""
    if quiet.active(quiet.windows()):  # e.g. a nightly backup is restarting the containers
        log.info("Quiet window: skipping this cycle")
        return []
    all_findings: list[Finding] = []
    for runner in runners:
        try:
            all_findings.extend(
                run_cycle(cfg, runner.sonarr, runner.state, runner.notifier, runtime, instance=runner.instance, list_review=list_review)
            )
        except Exception:
            log.exception("Cycle crashed for instance %s", runner.instance.slug)
    return all_findings


def make_announcer(
    cfg: Config, client: Any, instance: SonarrInstance | None = None, index: int = 0
) -> announce.Announcer:
    """The #announce poster: its own state file beside state.json, alerts through NOTIFY_URLS."""
    name = cfg.announce_name or announce.BOT_NAME
    source = announce.default_name(AGENT_NAME)  # alerts say which agent they're from
    outbox = Outbox(cfg.notify_urls)
    webhook: Any = announce.Webhook(cfg.announce_webhook_url)
    if instance is None:
        author = f"{source} #announce"
        path = os.path.join(os.path.dirname(cfg.state_path) or ".", "announce.json")
        public = cfg.sonarr_public_url.rstrip("/")  # links only to what a browser can open
    else:
        author = (
            f"{source} #announce"
            if index == 0 and instance.name.lower() == "sonarr"
            else f"{source} ({instance.name}) #announce"
        )
        path = cfg.instance_announce_path(instance.slug, index)
        public = instance.public_url.rstrip("/")  # links only to what a browser can open
        if instance.announce_tag.strip():
            webhook = _TaggedWebhook(webhook, instance.announce_tag)

    def alert(level: str, text: str) -> None:
        outbox.send(Message(title=text, level=level, author=author))

    return announce.Announcer(
        client, "sonarr", webhook, path, name, AVATAR, public, cfg.announce_max_age_hours, alert, icon=AVATAR
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Sonarr health agent")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    runners = build_runners(cfg)
    runtime = Runtime("sonarr", revision=_revision())
    approvals = Approvals("sonarr", cfg.approval_urls, mode=cfg.approval_mode)
    health.reset()
    if cfg.bus_token and cfg.bus_port and not args.once:
        serve_mcp("0.0.0.0", cfg.bus_port, cfg.bus_token, bus_tools(cfg, runtime), "sonarr", approvals)
        health.endpoint("agent bus", f"http://127.0.0.1:{cfg.bus_port}/health")
    if cfg.announce_webhook_url and not args.once:
        # Each announcer gets its own client: the main loop's sessions aren't shared across threads.
        announcers = [
            make_announcer(cfg, Sonarr(inst.url, inst.api_key), inst, i) for i, inst in enumerate(cfg.instances)
        ]
        announcer: Any = _MultiAnnouncer(announcers) if len(announcers) > 1 else announcers[0]
        library_every = max(1, cfg.interval_minutes * 60 // cfg.announce_seconds)
        threading.Thread(target=announce.run, args=(announcer, cfg.announce_seconds, library_every),
                         name="announce", daemon=True).start()
        log.info("Posting to #announce as %s every %ss", announcer.name, cfg.announce_seconds)
    list_review: ListReviewManager | None = None
    if cfg.list_review_enabled and not args.once:
        reporter = Outbox(cfg.notify_urls).send
        list_review = ListReviewManager(cfg, report=reporter)
        list_bot.start_bot_thread(cfg.discord_bot_token, cfg.list_review_channel_id, list_review)
    inst_summary = ", ".join(f"{inst.slug}={inst.url}" for inst in cfg.instances)
    log.info(
        "Starting: %d instance(s) [%s] dry_run=%s escalation=%s llm_actions=%s bus=%s approvals=%s/%s bot_alerts=%s interval=%smin list_review=%s",
        len(cfg.instances), inst_summary, cfg.dry_run, cfg.escalation_enabled, cfg.llm_actions,
        bool(cfg.bus_token), approvals.enabled, approvals.mode, bool(cfg.bot_alert_url), cfg.interval_minutes,
        bool(list_review),
    )

    while True:
        health.beat("checks", cfg.interval_minutes * 60 + CYCLE_GRACE)
        try:
            findings = run_all_cycles(cfg, runners, runtime, list_review=list_review)
            log.info("Cycle done: %d finding(s)", len(findings))
        except Exception:  # keep the daemon alive; next cycle may succeed
            log.exception("Cycle crashed")
        if args.once:
            return
        if runtime.wake.wait(cfg.interval_minutes * 60):  # the bot asked for a check now
            log.info("Check requested via the agent bus")
        runtime.wake.clear()


def _revision() -> str:
    try:
        with open(os.path.join(os.path.dirname(__file__), "..", "REVISION"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return "dev"


if __name__ == "__main__":
    main()
