from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any


# Channel limits (characters). Longer messages are cut with an ellipsis.
FEISHU_MAX_CHARS = 8000
SLACK_MAX_CHARS = 3000
TELEGRAM_MAX_CHARS = 4096
DISCORD_EMBED_MAX_CHARS = 4096
DISCORD_COLORS = {"red": 0xE74C3C, "orange": 0xE67E22, "blue": 0x3498DB, "green": 0x2ECC71}


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------------------
# External text. Alert labels and annotations come from outside (Sentry issue titles, GitHub
# workflow names, email subjects). The relay wraps every such value with untrusted(); each
# channel escapes those segments in its own render (Channel.escape), so external text can never
# become a mention (<at id=all>, <!channel>, @everyone) or a link in a card.
# ---------------------------------------------------------------------------
_U_OPEN, _U_CLOSE = "\ue000", "\ue001"
_HOLD_OPEN, _HOLD_CLOSE = "\ue002", "\ue003"
_UNTRUSTED_RE = re.compile("\ue000(.*?)\ue001", re.S)
_MARKERS_RE = re.compile("[\ue000-\ue003]")
_SAFE_URL_RE = re.compile(r"^https://[^\s<>\"'`()\[\]{}|\\^]+$")


def untrusted(value: Any) -> str:
    """Mark external text: channels escape it, so it renders literally."""
    return _U_OPEN + _MARKERS_RE.sub("", str(value)) + _U_CLOSE


def plain(text: str) -> str:
    """Text without the untrusted markers (for channels that take raw text)."""
    return _MARKERS_RE.sub("", str(text))


def safe_url(url: Any) -> bool:
    """Links and buttons only point at https URLs without characters that could break markup."""
    return bool(_SAFE_URL_RE.match(str(url or "").strip()))


def _md_to_telegram_html(text: str) -> str:
    """The small Markdown subset cards use (**bold**, `code`, [text](url)) -> Telegram HTML."""
    out = _html_escape(text)
    out = re.sub(r"\[([^\]]+)\]\((https://[^)\s]+)\)", lambda m: f'<a href="{m.group(2).replace(chr(34), "%22")}">{m.group(1)}</a>', out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    return out


def _md_to_slack(text: str) -> str:
    out = re.sub(r"\[([^\]]+)\]\((https://[^)\s]+)\)", r"<\2|\1>", text)
    return re.sub(r"\*\*(.+?)\*\*", r"*\1*", out)


def _slack_mention(m: str) -> str:
    if m.startswith("<"):
        return m
    if m.startswith("S"):
        return f"<!subteam^{m}>"
    return f"<@{m}>"


def _discord_mention(m: str) -> str:
    if m.startswith("&"):
        return f"<@&{m[1:]}>"
    return f"<@{m}>" if m.isdigit() else m


def sign_feishu(payload: dict[str, Any], sign_secret: str, timestamp: int | None = None) -> dict[str, Any]:
    out = dict(payload)
    secret = (sign_secret or "").strip()
    if not secret:
        return out
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    sig_key = f"{ts}\n{secret}".encode("utf-8")
    sig = base64.b64encode(hmac.new(sig_key, b"", digestmod=hashlib.sha256).digest()).decode("utf-8")
    out["timestamp"] = ts
    out["sign"] = sig
    return out


def severity_color(severity: str, status: str = "firing") -> str:
    if status.lower() == "resolved":
        return "green"
    sev = severity.strip().upper()
    if sev in ("P0", "CRITICAL"):
        return "red"
    if sev in ("P1", "WARNING", "HIGH"):
        return "orange"
    return "blue"


# ---------------------------------------------------------------------------
# Channel interface. Every notification channel implements the same four methods,
# and is looked up by name in CHANNELS (the only place channel names appear):
#
#   config_errors(entry, env) -> [problems]   is this route entry usable? (validate)
#   target(entry, env)        -> Target       where to POST (+ chat id / signing secret)
#   render(card, target)      -> payload      JSON body for one alert group
#   receipt(status, body)     -> (ok, retryable, detail)
#
# render() must escape external text: Card.message marks it with untrusted(), and
# Channel.text(card.message, convert) applies the channel's escape() to those segments only
# (convert turns the relay's own Markdown subset into the channel's markup). `unsafe_output`
# lists what an injected mention or link would look like in this channel; the shared
# conformance test feeds hostile text through render() and asserts none of it survives.
#
# `send_reliable` owns HTTP, retries and fallback for all of them. Adding a channel =
# one subclass + register_channel(); tests/test_channels.py runs every registered
# channel through the shared conformance cases.
# ---------------------------------------------------------------------------


@dataclass
class Card:
    """One rendered alert group, channel-neutral."""

    title: str
    message: str
    severity: str = "P1"
    status: str = "firing"
    event: str = "alert"
    color: str = "orange"
    links: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    mentions: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        # Buttons and quick links only point at https URLs (annotations come from outside).
        self.links = {k: str(v).strip() for k, v in (self.links or {}).items() if safe_url(v)}

    def body_with_links(self) -> str:
        parts = [f"[{LINK_LABELS[k]}]({self.links[k]})" for k in LINK_ORDER if self.links.get(k)]
        return f"{self.message}\n\n**快速排查**: {' | '.join(parts)}" if parts else self.message


@dataclass
class Target:
    url: str = ""
    chat_id: str = ""
    sign_secret: str = ""
    routing_key: str = ""


LINK_ORDER = ("issue", "url", "grafana", "loki", "tempo", "runbook")
LINK_LABELS = {
    "grafana": "Grafana 5m现场",
    "loki": "Loki 日志",
    "tempo": "Tempo 链路",
    "issue": "Sentry Issue",
    "url": "查看详情",
    "runbook": "Runbook",
}


def _env_get(env: dict[str, str], name: Any) -> str:
    return str(env.get(str(name), "") or "").strip() if name else ""


def _http_receipt(status: int, body: str) -> tuple[bool, bool, str] | None:
    """Shared HTTP status handling; None means 2xx (channel decides)."""
    if status == 429 or status >= 500:
        return False, True, f"HTTP {status}: {body[:200]}"
    if status < 200 or status >= 300:
        return False, False, f"HTTP {status}: {body[:200]}"
    return None


class Channel:
    name = "webhook"
    max_chars = 8000
    #: route-entry keys holding environment variable names that must be set
    required_env: tuple[str, ...] = ("webhook_env",)
    #: (status, body) a working endpoint answers with; used by the shared channel tests
    sample_ok: tuple[int, str] = (200, "")
    #: required_env keys whose values the channel API expects inside the JSON body
    in_body_env: tuple[str, ...] = ()
    #: strings that would mention people or create links if external text reached the channel unescaped
    unsafe_output: tuple[str, ...] = ()
    #: webhook URLs of this channel (notify entries without `channel` are detected from the URL)
    url_pattern: str = ""
    #: a URL the pattern accepts (used by the shared conformance test)
    sample_url: str = ""

    def escape(self, text: str) -> str:
        """Escape external text for this channel's markup. Raw JSON channels keep it as is."""
        return text

    def text(self, message: str, convert: Any = None) -> str:
        """message with untrusted segments escaped and the relay's Markdown converted by `convert`."""
        held: list[str] = []

        def hold(m: Any) -> str:
            held.append(self.escape(m.group(1)))
            return f"{_HOLD_OPEN}{len(held) - 1}{_HOLD_CLOSE}"

        out = _UNTRUSTED_RE.sub(hold, str(message)).replace(_U_OPEN, "").replace(_U_CLOSE, "")
        if convert:
            out = convert(out)
        out = re.sub("\ue002(\\d+)\ue003", lambda m: held[int(m.group(1))], out)
        return _MARKERS_RE.sub("", out)

    def config_errors(self, entry: dict[str, Any], env: dict[str, str]) -> list[str]:
        errs = []
        for key in self.required_env:
            var = entry.get(key)
            if not var:
                errs.append(f"{self.name}: route entry needs `{key}`")
            elif not _env_get(env, var):
                errs.append(f"{self.name}: environment variable {var} is not set")
        return errs

    def target(self, entry: dict[str, Any], env: dict[str, str]) -> Target:
        return Target(url=_env_get(env, entry.get("webhook_env")))

    def render(self, card: Card, target: Target) -> dict[str, Any]:
        return {
            "event": card.event,
            "severity": card.severity,
            "status": card.status,
            "title": plain(card.title),
            "message": _truncate(self.text(card.message), self.max_chars),
            "links": card.links,
            "meta": card.meta,
            "mentions": card.mentions,
            "timestamp": _now_iso(),
        }

    def receipt(self, status: int, body: str) -> tuple[bool, bool, str]:
        return _http_receipt(status, body) or (True, False, f"HTTP {status}")


class FeishuChannel(Channel):
    name = "feishu"
    url_pattern = r"^https://open\.(feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/"
    sample_url = "https://open.feishu.cn/open-apis/bot/v2/hook/0000"
    sample_ok = (200, '{"code": 0, "msg": "success"}')
    max_chars = FEISHU_MAX_CHARS
    unsafe_output = ("<at id=all>", "<at id=", "[x](https://evil.example)", "<font")
    # Feishu card Markdown decodes HTML entities; these characters start tags, emphasis or links.
    _ESCAPES = {c: f"&#{ord(c)};" for c in "&<>*_~[]()#`\\|"}

    def escape(self, text: str) -> str:
        return "".join(self._ESCAPES.get(c, c) for c in text)

    def target(self, entry: dict[str, Any], env: dict[str, str]) -> Target:
        return Target(url=_env_get(env, entry.get("webhook_env")), sign_secret=_env_get(env, entry.get("sign_secret_env")))

    def render(self, card: Card, target: Target) -> dict[str, Any]:
        content = _truncate(self.text(card.body_with_links()), self.max_chars)
        if card.mentions:
            content += "\n" + " ".join(f"<at id={m}></at>" for m in card.mentions)
        elements: list[dict[str, Any]] = [{"tag": "markdown", "content": content}]
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": BUTTON_LABELS[k]},
                "type": "primary" if k == "grafana" else "default",
                "url": card.links[k],
            }
            for k in ("issue", "url", "grafana", "loki", "tempo", "runbook")
            if card.links.get(k)
        ]
        if actions:
            elements.append({"tag": "action", "actions": actions})
        payload = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {"title": {"tag": "plain_text", "content": plain(card.title)}, "template": card.color},
                "elements": elements,
            },
        }
        return sign_feishu(payload, target.sign_secret)

    def receipt(self, status: int, body: str) -> tuple[bool, bool, str]:
        early = _http_receipt(status, body)
        if early:
            return early
        try:
            parsed = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            return False, True, f"Feishu returned non-JSON on HTTP {status}: {body[:200]}"
        if not isinstance(parsed, dict):
            return False, True, f"Feishu returned unexpected JSON on HTTP {status}: {body[:200]}"
        code = parsed.get("code")
        status_code = parsed.get("StatusCode")
        if code == 0 or status_code == 0:
            return True, False, f"HTTP {status} (feishu ok)"
        err_code = code if code is not None else status_code
        msg = parsed.get("msg") or parsed.get("StatusMessage") or body[:200]
        return False, True, f"Feishu error code={err_code}: {msg}"


BUTTON_LABELS = {"grafana": "Grafana 现场", "loki": "Loki 日志", "tempo": "Tempo 链路", "issue": "Sentry Issue", "url": "查看详情", "runbook": "Runbook"}


class SlackChannel(Channel):
    name = "slack"
    url_pattern = r"^https://hooks\.slack\.com/"
    sample_url = "https://hooks.slack.com/services/T0/B0/x"
    sample_ok = (200, "ok")
    max_chars = SLACK_MAX_CHARS
    unsafe_output = ("<!channel>", "<!here>", "<!everyone>", "<https://evil.example|x>", "<@U999>")

    def escape(self, text: str) -> str:
        # Slack mrkdwn: escaping &, < and > disables <!channel>, <@user> and <url|text> links.
        return _html_escape(text)

    def render(self, card: Card, target: Target) -> dict[str, Any]:
        text = self.text(card.body_with_links(), _md_to_slack)
        if card.mentions:
            text += "\n" + " ".join(_slack_mention(m) for m in card.mentions)
        title = plain(card.title)
        return {
            "text": f"{self.escape(title)}\n{_truncate(text, self.max_chars)}",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
                {"type": "section", "text": {"type": "mrkdwn", "text": _truncate(text, self.max_chars)}},
            ],
        }

    def receipt(self, status: int, body: str) -> tuple[bool, bool, str]:
        early = _http_receipt(status, body)
        if early:
            return early
        stripped = body.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    return False, True, f"Slack error: {parsed.get('error', stripped[:200])}"
            except json.JSONDecodeError:
                pass
        return True, False, f"HTTP {status} (slack ok)"


class TelegramChannel(Channel):
    name = "telegram"
    url_pattern = r"^https://api\.telegram\.org/bot[^/]+/sendMessage\?(.*&)?chat_id="
    sample_url = "https://api.telegram.org/bot123:abc/sendMessage?chat_id=-100"
    sample_ok = (200, '{"ok": true, "result": {}}')
    max_chars = TELEGRAM_MAX_CHARS
    required_env = ("bot_token_env", "chat_id_env")
    in_body_env = ("chat_id_env",)
    unsafe_output = ('<a href="https://evil.example"', "<b>owned</b>")

    def config_errors(self, entry: dict[str, Any], env: dict[str, str]) -> list[str]:
        if entry.get("webhook_env"):   # one URL: https://api.telegram.org/bot<token>/sendMessage?chat_id=<id>
            return [] if _env_get(env, entry["webhook_env"]) else [f"{self.name}: environment variable {entry['webhook_env']} is not set"]
        return super().config_errors(entry, env)

    def target(self, entry: dict[str, Any], env: dict[str, str]) -> Target:
        url = _env_get(env, entry.get("webhook_env"))
        if url:
            chat = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("chat_id", [""])[0]
            return Target(url=url, chat_id=chat or _env_get(env, entry.get("chat_id_env")))
        token = _env_get(env, entry.get("bot_token_env"))
        base = (_env_get(env, "TELEGRAM_API_URL") or "https://api.telegram.org").rstrip("/")
        return Target(url=f"{base}/bot{token}/sendMessage" if token else "", chat_id=_env_get(env, entry.get("chat_id_env")))

    def escape(self, text: str) -> str:
        return _html_escape(text)

    def render(self, card: Card, target: Target) -> dict[str, Any]:
        text = f"<b>{_html_escape(plain(card.title))}</b>\n{self.text(card.body_with_links(), _md_to_telegram_html)}"
        if card.mentions:
            text += "\n" + " ".join(_html_escape(m if m.startswith("@") else f"@{m}") for m in card.mentions)
        return {"chat_id": target.chat_id, "text": _truncate(text, self.max_chars), "parse_mode": "HTML", "disable_web_page_preview": True}

    def receipt(self, status: int, body: str) -> tuple[bool, bool, str]:
        early = _http_receipt(status, body)
        if early:
            return early
        try:
            parsed = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            return False, True, f"Telegram returned non-JSON on HTTP {status}: {body[:200]}"
        if isinstance(parsed, dict) and parsed.get("ok") is True:
            return True, False, f"HTTP {status} (telegram ok)"
        return False, False, f"Telegram error: {body[:200]}"


class DiscordChannel(Channel):
    name = "discord"
    url_pattern = r"^https://(discord|discordapp)\.com/api/webhooks/"
    sample_url = "https://discord.com/api/webhooks/1/x"
    sample_ok = (204, "")
    max_chars = DISCORD_EMBED_MAX_CHARS
    unsafe_output = ("@everyone", "@here", "[x](https://evil.example)", "<@U999>")

    def escape(self, text: str) -> str:
        # Backslash-escape Markdown; break @everyone / @here and <@id> mentions with a zero-width space.
        out = re.sub(r"([\\*_~`|>\[\]()#<-])", r"\\\1", text)
        return re.sub(r"@(everyone|here)", "@\u200b\\1", out)

    def render(self, card: Card, target: Target) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "embeds": [
                {
                    "title": plain(card.title)[:256],
                    "description": _truncate(self.text(card.body_with_links()), self.max_chars),
                    "color": DISCORD_COLORS.get(card.color, 0x3498DB),
                    "timestamp": _now_iso(),
                }
            ],
            "allowed_mentions": {"parse": []},
        }
        if card.mentions:
            payload["content"] = _truncate(" ".join(_discord_mention(m) for m in card.mentions), 2000)
            payload["allowed_mentions"] = {
                "users": [m for m in card.mentions if m.isdigit()],
                "roles": [m[1:] for m in card.mentions if m.startswith("&") and m[1:].isdigit()],
            }
        return payload

    def receipt(self, status: int, body: str) -> tuple[bool, bool, str]:
        # Webhook execute answers 204 No Content (200 with ?wait=true).
        return _http_receipt(status, body) or (True, False, f"HTTP {status} (discord ok)")


class PagerDutyChannel(Channel):
    """Escalation exit (Events API v2): PagerDuty, or Better Stack's PagerDuty-compatible endpoint."""

    name = "pagerduty"
    sample_ok = (202, '{"status": "success"}')
    required_env = ("routing_key_env",)
    in_body_env = ("routing_key_env",)

    def target(self, entry: dict[str, Any], env: dict[str, str]) -> Target:
        url = _env_get(env, entry.get("url_env")) or "https://events.pagerduty.com/v2/enqueue"
        return Target(url=url, routing_key=_env_get(env, entry.get("routing_key_env")))

    def render(self, card: Card, target: Target) -> dict[str, Any]:
        sev = card.severity.upper()
        pd_sev = "critical" if sev in ("P0", "CRITICAL") else ("warning" if sev in ("P1", "WARNING") else "info")
        return {
            "routing_key": target.routing_key,
            "event_action": "resolve" if card.meta.get("status") == "resolved" or card.status == "resolved" else "trigger",
            "dedup_key": str(card.meta.get("dedup_key") or f"keel-stack-{card.event}-{plain(card.title)[:64]}"),
            "payload": {
                "summary": plain(card.title)[:1024],
                "source": plain(str(card.meta.get("service") or "keel-stack")),
                "severity": pd_sev,
                "timestamp": _now_iso(),
                "custom_details": {"message": _truncate(self.text(card.message), self.max_chars), "links": card.links, **card.meta},
            },
        }

    def receipt(self, status: int, body: str) -> tuple[bool, bool, str]:
        early = _http_receipt(status, body)
        if early:
            return early
        try:
            parsed = json.loads(body) if body.strip() else {}
            if isinstance(parsed, dict) and parsed.get("status") not in (None, "success"):
                return False, True, f"PagerDuty status={parsed.get('status')}: {body[:200]}"
        except json.JSONDecodeError:
            pass
        return True, False, f"HTTP {status} (pagerduty ok)"


class BetterStackChannel(Channel):
    """Escalation exit: Better Stack Uptime "Incoming webhook" integration.

    Configure the integration in Better Stack so that Alert ID = incident.id and
    "resolve when" incident.status contains "resolved" (docs/notification-hub-quickstart.md).
    """

    name = "betterstack"
    sample_ok = (200, "")

    def render(self, card: Card, target: Target) -> dict[str, Any]:
        resolved = card.status == "resolved" or card.meta.get("status") == "resolved"
        return {
            "incident": {
                "id": str(card.meta.get("dedup_key") or plain(card.title)[:64]),
                "status": "resolved" if resolved else "firing",
                "severity": card.severity,
                "title": plain(card.title)[:255],
                "message": _truncate(self.text(card.message), self.max_chars),
                "links": card.links,
            }
        }


# Provider registry: the only place channel names are spelled out.
CHANNELS: dict[str, Channel] = {}


def register_channel(channel: Channel) -> Channel:
    CHANNELS[channel.name] = channel
    return channel


for _ch in (FeishuChannel(), SlackChannel(), TelegramChannel(), DiscordChannel(), PagerDutyChannel(), BetterStackChannel(), Channel()):
    register_channel(_ch)


def detect_channel(url: str) -> Channel:
    """The channel a webhook URL belongs to (by each channel's url_pattern); generic webhook otherwise."""
    for ch in CHANNELS.values():
        if ch.url_pattern and re.match(ch.url_pattern, str(url or "").strip()):
            return ch
    return CHANNELS["webhook"]


def get_channel(name: str) -> Channel:
    return CHANNELS.get((name or "").strip().lower()) or CHANNELS["webhook"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Outbound requests never follow redirects: a 3xx answer is a failed delivery."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urlopen(req: urllib.request.Request, timeout: float = 10.0) -> Any:
    """The one outbound HTTP call of the relay (channels, Alertmanager, dead-man switch): no redirects."""
    return _OPENER.open(req, timeout=timeout)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_payload(
    provider: str,
    title: str,
    message: str,
    severity: str = "P0",
    event: str = "alert",
    color: str = "red",
    sign_secret: str = "",
    links: dict[str, str] | None = None,
    meta: dict[str, Any] | None = None,
    routing_key: str = "",
    mentions: list[str] | None = None,
    chat_id: str = "",
) -> dict[str, Any]:
    """Payload for one card on one channel (kept for callers that predate the Channel interface)."""
    meta = dict(meta or {})
    card = Card(
        title=title,
        message=message,
        severity=severity,
        status=str(meta.get("status") or "firing"),
        event=event,
        color=color,
        links=dict(links or {}),
        meta=meta,
        mentions=[str(m).strip() for m in (mentions or []) if str(m).strip()],
    )
    return get_channel(provider).render(card, Target(chat_id=chat_id, sign_secret=sign_secret, routing_key=routing_key))


def validate_receipt(provider: str, status: int, body: str) -> tuple[bool, bool, str]:
    """Return (ok, retryable, detail) for a channel's HTTP answer.

    HTTP 429, 5xx and channel-level errors that look transient are retryable, so
    throttling retries with exponential backoff before failing over.
    """
    return get_channel(provider).receipt(status, body)


def send_reliable(
    provider: str,
    primary_url: str,
    fallback_url: str,
    sign_secret: str,
    title: str,
    message: str,
    severity: str = "P0",
    event: str = "alert",
    color: str = "red",
    links: dict[str, str] | None = None,
    meta: dict[str, Any] | None = None,
    retries: int = 3,
    retry_delay: float = 2.0,
    timeout: float = 10.0,
    routing_key: str = "",
    user_agent: str = "keel-stack-notify/1",
    mentions: list[str] | None = None,
    chat_id: str = "",
) -> dict[str, Any]:
    retries = max(1, int(retries))
    retry_delay = max(0.0, float(retry_delay))
    primary = (primary_url or "").strip()
    fallback = (fallback_url or "").strip()

    if not primary and not fallback:
        return {
            "delivered": False,
            "attempts": 0,
            "used_fallback": False,
            "detail": "no webhook URL configured (primary and fallback are empty)",
        }

    def post_one(url: str, card_title: str, card_message: str) -> tuple[bool, int, str]:
        last_detail = ""
        for attempt in range(1, retries + 1):
            payload = build_payload(
                provider=provider,
                title=card_title,
                message=card_message,
                severity=severity,
                event=event,
                color=color,
                sign_secret=sign_secret,
                links=links,
                meta=meta,
                routing_key=routing_key,
                mentions=mentions,
                chat_id=chat_id,
            )
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": user_agent},
                method="POST",
            )
            try:
                with urlopen(req, timeout=timeout) as resp:
                    status = resp.getcode()
                    body = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                status = exc.code
                body = exc.read().decode("utf-8", errors="replace")
            except Exception as exc:
                last_detail = f"network error: {exc}"
                if attempt < retries and retry_delay > 0:
                    time.sleep(retry_delay * (2 ** (attempt - 1)))
                continue

            ok, retryable, detail = validate_receipt(provider, status, body)
            if ok:
                return True, attempt, detail
            last_detail = detail
            if retryable and attempt < retries:
                if retry_delay > 0:
                    time.sleep(retry_delay * (2 ** (attempt - 1)))
            elif not retryable:
                return False, attempt, last_detail
        return False, retries, last_detail

    total_attempts = 0
    delivered = False
    used_fallback = False
    final_detail = ""

    if primary:
        ok, attempts, detail = post_one(primary, title, message)
        total_attempts += attempts
        if ok:
            delivered = True
            final_detail = detail
        else:
            final_detail = f"primary failed ({detail})"

    if not delivered and fallback:
        used_fallback = True
        fb_title = f"[FALLBACK] {title}" if primary else title
        fb_msg = f"{message}\n\nPrimary channel error: {untrusted(final_detail)}" if primary else message
        ok, attempts, detail = post_one(fallback, fb_title, fb_msg)
        total_attempts += attempts
        if ok:
            delivered = True
            final_detail = f"delivered via fallback ({detail})"
        else:
            final_detail = f"{final_detail}; fallback failed ({detail})" if primary else f"fallback failed ({detail})"

    return {
        "delivered": delivered,
        "attempts": total_attempts,
        "used_fallback": used_fallback,
        "detail": final_detail,
    }
