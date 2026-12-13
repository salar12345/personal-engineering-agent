"""Turn Graylog findings into a developer-facing report.

Presentation only: nothing here changes what is detected, its severity, or the incident
lifecycle. Every value comes from the log line or the stored counts. A field that the log
does not contain is left out rather than guessed.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from engineering_agent.domain.observability import log_pattern_key

if TYPE_CHECKING:
    from engineering_agent.domain.monitoring import ObservedFinding

_SYSLOG = re.compile(r"^(?P<stamp>[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s+(?P<host>\S+)\s+")
_PROGRAM = re.compile(r"^(?P<program>[\w.-]+)(\[\d+\])?:?\s+(?=\S)")
_STAMP = re.compile(r"^(?P<stamp>\d{4}[/-]\d{2}[/-]\d{2}[ T][\d:.,]+(Z|[+-]\d{2}:?\d{2})?)\s+")
_LEVEL = re.compile(
    r"^\[?(?P<level>emerg|emergency|alert|crit|critical|error|err|warning|warn|notice|info|debug|fatal)\]?:?\s+",
    re.IGNORECASE,
)
_NGINX = re.compile(r"^(?P<pid>\d+#\d+):\s+(?P<conn>\*\d+\s+)?")
_TRAILING_ID = re.compile(r"\s*\[(?P<ids>-?[0-9a-f]{6,}[^\]]*)\]\s*$", re.IGNORECASE)
_TAG = re.compile(r"^\[(?P<tag>[^\]\s]{1,60})\]\s*")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_HTTP = re.compile(
    r"(?:response code|status code|status|http(?:/\d(?:\.\d)?)?)[\s:=\"]*(?P<code>[1-5]\d{2})\b",
    re.IGNORECASE,
)
_LABELLED_ID = re.compile(
    r"\b(?P<label>[A-Za-z][A-Za-z_-]{1,30}(?: id)?)\s*[:=#]\s*(?P<value>\d{3,})\b"
)
_TABLE = re.compile(r"\b(?:table|relation)\s+[`\"']?(?P<table>[A-Za-z_][\w.]*)", re.IGNORECASE)
_MONOLOG_LEVELS = {
    100: "DEBUG",
    200: "INFO",
    250: "NOTICE",
    300: "WARNING",
    400: "ERROR",
    500: "CRITICAL",
    550: "ALERT",
    600: "EMERGENCY",
}
_LEVEL_NAMES = {
    "err": "ERROR",
    "error": "ERROR",
    "crit": "CRITICAL",
    "critical": "CRITICAL",
    "fatal": "CRITICAL",
    "emerg": "EMERGENCY",
    "emergency": "EMERGENCY",
    "alert": "ALERT",
    "warn": "WARNING",
    "warning": "WARNING",
    "notice": "NOTICE",
    "info": "INFO",
    "debug": "DEBUG",
}
_LEVEL_RANK = {"EMERGENCY": 0, "ALERT": 1, "CRITICAL": 2, "ERROR": 3, "WARNING": 4}
NOT_ERRORS = {"NOTICE", "INFO", "DEBUG"}
_CUTS = (", context:", " context: {", ' {"')
_TITLE_CUTS = (", reason", "; ", ", context", ' {"', " {")


def shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return (cut or text[:limit]).rstrip(" ,.;:") + "…"


@dataclass
class ParsedLog:
    raw: str
    message: str = ""
    timestamp: str = ""
    host: str = ""
    program: str = ""
    level: str = ""
    tags: list[str] = field(default_factory=list)
    correlation: str = ""
    related_values: list[str] = field(default_factory=list)
    fields: dict[str, str] = field(default_factory=dict)
    connection: str = ""


def _scalar_fields(value: object, prefix: str = "") -> dict[str, str]:
    found: dict[str, str] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            found.update(_scalar_fields(item, name))
    elif isinstance(value, list):
        if value and all(not isinstance(item, (dict, list)) for item in value):
            found[prefix] = ", ".join(str(item) for item in value)[:160]
    elif value is not None and value != "":
        found[prefix] = shorten(str(value), 160)
    return found


def _json_message(text: str, parsed: ParsedLog) -> str:
    try:
        loaded: Any = json.loads(text)
    except ValueError:
        loaded = None
    if isinstance(loaded, dict):
        level = loaded.get("level_name") or loaded.get("severity")
        if not level and isinstance(loaded.get("level"), int):
            level = _MONOLOG_LEVELS.get(int(loaded["level"]), "")
        elif not level and isinstance(loaded.get("level"), str):
            level = loaded["level"]
        parsed.level = _LEVEL_NAMES.get(str(level or "").casefold(), str(level or "").upper())
        parsed.program = str(loaded.get("channel") or "")
        parsed.timestamp = str(loaded.get("datetime") or loaded.get("timestamp") or "")
        for key in ("context", "extra"):
            parsed.fields.update(_scalar_fields(loaded.get(key)))
        return str(loaded.get("message") or text)
    found = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)', text)
    level = re.search(r'"level_name"\s*:\s*"(\w+)"', text) or re.search(
        r'"level"\s*:\s*(\d{3})', text
    )
    if level:
        value = level.group(1)
        parsed.level = _MONOLOG_LEVELS.get(int(value), "") if value.isdigit() else value.upper()
    if not found:
        return text
    try:
        decoded = json.loads('"' + found.group(1) + '"')
        return str(decoded)
    except ValueError:
        return found.group(1)


def parse_log(raw: str) -> ParsedLog:
    parsed = ParsedLog(raw=raw)
    text = raw.strip()
    if text.startswith("{"):
        text = _json_message(text, parsed)
    elif text.startswith("message:"):
        text = text[len("message:") :].strip().strip("'\",")
    head = _SYSLOG.match(text)
    if head:
        parsed.timestamp, parsed.host = head.group("stamp"), head.group("host")
        text = text[head.end() :]
        if not _LEVEL.match(text):
            program = _PROGRAM.match(text)
            if program:
                parsed.program = program.group("program")
                text = text[program.end() :]
    stamp = _STAMP.match(text)
    if stamp:
        parsed.timestamp = parsed.timestamp or stamp.group("stamp")
        text = text[stamp.end() :]
    level = _LEVEL.match(text)
    if level:
        parsed.level = parsed.level or _LEVEL_NAMES[level.group("level").casefold()]
        text = text[level.end() :]
    nginx = _NGINX.match(text)
    if nginx:
        parsed.connection = (nginx.group("conn") or "").strip()
        text = text[nginx.end() :]
    trailing = _TRAILING_ID.search(text)
    if trailing:
        parts = [part.strip() for part in trailing.group("ids").split(",") if part.strip()]
        parsed.correlation = parts[0] if parts else ""
        parsed.related_values = parts[1:]
        text = text[: trailing.start()]
    while True:
        tag = _TAG.match(text)
        if not tag:
            break
        parsed.tags.append(tag.group("tag"))
        text = text[tag.end() :]
    for marker in _CUTS:
        at = text.find(marker)
        if at > 8:
            tail = text[at:].lstrip(" ,").removeprefix("context:").strip()
            try:
                parsed.fields.update(_scalar_fields(json.loads(tail)))
            except ValueError:
                pass
            else:
                text = text[:at]
            break
    parsed.message = " ".join(text.split()).rstrip(" ,;")
    return parsed


def log_headline(message: str, limit: int = 140) -> str:
    """Tags plus message, without the syslog prefix, level, request id, or JSON context."""
    parsed = parse_log(message)
    tags = "".join(f"[{tag}]" for tag in parsed.tags)
    text = f"{tags} {parsed.message}".strip()
    return shorten(text, limit) or shorten(message, limit)


def short_title(parsed: ParsedLog) -> str:
    text = parsed.message
    for marker in _TITLE_CUTS:
        at = text.find(marker)
        if at > 8:
            text = text[:at]
    text = shorten(text.rstrip(" :,;"), 90) or "Unparsed log line"
    if parsed.tags:
        return f"{' / '.join(parsed.tags[-2:])}: {text}"
    return text


def component(parsed: ParsedLog, service: str) -> str:
    base = parsed.program or service
    if parsed.tags:
        chain = " / ".join(parsed.tags)
        return f"{base} → {chain}" if base else chain
    return base


def context_items(parsed: ParsedLog) -> list[str]:
    items: list[str] = []
    if parsed.host:
        items.append(f"Host `{parsed.host}`")
    if parsed.timestamp:
        items.append(f"Sample time `{parsed.timestamp}`")
    if parsed.correlation:
        items.append(f"Correlation ID `{parsed.correlation}`")
    for value in parsed.related_values[:6]:
        label = "UUID" if _UUID.match(value) else "Related value"
        items.append(f"{label} `{value}`")
    if parsed.connection:
        items.append(f"Connection `{parsed.connection}`")
    codes = sorted({match.group("code") for match in _HTTP.finditer(parsed.raw)})
    if codes:
        items.append("HTTP status " + ", ".join(f"`{code}`" for code in codes))
    seen: set[str] = set()
    for match in _LABELLED_ID.finditer(parsed.message):
        label = match.group("label")
        if label.casefold() in {"code", "status", "response code"} or label in seen:
            continue
        seen.add(label)
        items.append(f"{label} `{match.group('value')}`")
    for key, value in list(parsed.fields.items())[:12]:
        items.append(f"{key} `{value}`")
    table = _TABLE.search(parsed.raw)
    if table:
        items.append(f"Database table `{table.group('table')}`")
    return items


@dataclass
class Pattern:
    key: str
    service: str
    sample: ParsedLog
    current: int
    previous: int
    seen_before: str = ""

    @property
    def title(self) -> str:
        return short_title(self.sample)

    @property
    def level(self) -> str:
        return self.sample.level

    @property
    def is_error(self) -> bool:
        return self.level not in NOT_ERRORS

    @property
    def is_new(self) -> bool:
        return self.previous <= 0 and not self.seen_before

    @property
    def status(self) -> str:
        if self.previous <= 0 and self.seen_before:
            return f"Recurring (last seen in an earlier check at {self.seen_before}, not in the previous one)"
        if self.previous <= 0:
            return "Newly detected"
        if self.current > self.previous:
            return f"Increased (from {self.previous} to {self.current})"
        if self.current < self.previous:
            return f"Decreased (from {self.previous} to {self.current})"
        return f"Recurring ({self.current} in the previous check as well)"


def _key(service: str, raw: str) -> str:
    """Same masking as detection, so lines that differ only by ids are one pattern."""
    return f"{service.casefold()}|{log_pattern_key(log_headline(raw, 300))}"


def collect_patterns(findings: list[ObservedFinding]) -> list[Pattern]:
    patterns: dict[str, Pattern] = {}
    for item in findings:
        if item.source != "graylog":
            continue
        raw = item.detail or item.summary
        key = _key(item.service, raw)
        known = patterns.get(key)
        if known is None:
            patterns[key] = Pattern(
                key=key,
                service=item.service,
                sample=parse_log(raw),
                current=item.current_count,
                previous=item.previous_count,
            )
        else:
            known.current += item.current_count
            known.previous += item.previous_count
    return sorted(patterns.values(), key=lambda item: (-item.current, item.title))


def mark_history(patterns: list[Pattern], history_rows: list[dict[str, Any]]) -> None:
    """Note when a pattern missing from the previous check was seen in an earlier one."""
    latest: dict[str, str] = {}
    for row in history_rows:
        if str(row.get("source") or "") != "graylog" or not row.get("detail"):
            continue
        key = _key(str(row.get("service") or ""), str(row["detail"]))
        when = str(row.get("created_at") or "")[:16].replace("T", " ")
        if when > latest.get(key, ""):
            latest[key] = when
    for item in patterns:
        if item.previous <= 0 and item.key in latest:
            item.seen_before = latest[item.key] + " UTC" if latest[item.key] else "an earlier time"


@dataclass
class Resolved:
    title: str
    previous: int


def resolved_patterns(
    current: list[Pattern], previous_rows: list[dict[str, Any]], services: set[str]
) -> list[Resolved]:
    keys = {item.key for item in current}
    gone: dict[str, Resolved] = {}
    for row in previous_rows:
        if str(row.get("source") or "") != "graylog":
            continue
        service = str(row.get("service") or "")
        if service not in services:
            continue
        raw = str(row.get("detail") or "")
        if not raw:
            continue
        key = _key(service, raw)
        if key in keys:
            continue
        count = int(row.get("current_count") or 0)
        if key in gone:
            gone[key].previous += count
        else:
            gone[key] = Resolved(title=short_title(parse_log(raw)), previous=count)
    return sorted(gone.values(), key=lambda item: (-item.previous, item.title))


def summary_sentence(patterns: list[Pattern], resolved: list[Resolved], service: str = "") -> str:
    errors = [item for item in patterns if item.is_error]
    where = f" for `{service}`" if service else ""
    if not errors:
        text = f"No new Graylog error patterns were detected{where} in this check."
    else:
        total = sum(item.current for item in errors)
        new = sum(1 for item in errors if item.is_new)
        up = sum(1 for item in errors if 0 < item.previous < item.current)
        down = sum(1 for item in errors if item.current < item.previous)
        back = sum(1 for item in errors if item.previous <= 0 and item.seen_before)
        same = len(errors) - new - up - down - back
        noun = "pattern" if len(errors) == 1 else "patterns"
        parts = [f"{new} newly detected"] if new else []
        if up:
            parts.append(f"{up} increased")
        if down:
            parts.append(f"{down} decreased")
        if same:
            parts.append(f"{same} recurring at the same rate")
        if back:
            parts.append(f"{back} seen in an earlier check but not in the previous one")
        text = (
            f"Graylog reported {len(errors)} distinct error {noun}{where} with {total} "
            f"occurrences in this check. Compared with the previous check: {', '.join(parts)}."
        )
    if resolved:
        noun = "pattern" if len(resolved) == 1 else "patterns"
        verb = "was" if len(resolved) == 1 else "were"
        text += (
            f" {len(resolved)} {noun} from the previous check {verb} not reported in this one"
            " (absent or below the alert threshold)."
        )
    return text


def _related(index: int, patterns: list[Pattern]) -> tuple[list[str], list[str]]:
    mine = patterns[index]
    confirmed: list[str] = []
    possible: list[str] = []
    for other_index, other in enumerate(patterns):
        if other_index == index:
            continue
        label = f"#{other_index + 1} {other.title}"
        if mine.sample.correlation and mine.sample.correlation == other.sample.correlation:
            confirmed.append(f"shares correlation ID `{mine.sample.correlation}` with {label}")
        elif mine.sample.tags and other.sample.tags and mine.sample.tags[0] == other.sample.tags[0]:
            possible.append(f"same component `{mine.sample.tags[0]}` as {label}")
        elif (
            mine.sample.program
            and mine.sample.program == other.sample.program
            and (mine.sample.host and mine.sample.host == other.sample.host)
        ):
            possible.append(f"logged by `{mine.sample.program}` on the same host as {label}")
    return confirmed, possible[:3]


def _where_to_look(item: Pattern) -> str:
    places: list[str] = []
    name = component(item.sample, item.service)
    if name:
        places.append(f"`{name}`")
    codes = sorted({match.group("code") for match in _HTTP.finditer(item.sample.raw)})
    if codes:
        places.append("the outgoing or incoming HTTP call that returned " + ", ".join(codes))
    table = _TABLE.search(item.sample.raw)
    if table:
        places.append(f"database table `{table.group('table')}`")
    elif "SQLSTATE" in item.sample.raw:
        places.append("the database query named in the sample log")
    if item.sample.correlation:
        places.append(f"other log lines with correlation ID `{item.sample.correlation}`")
    return "; ".join(places) or "the sample log line below its pattern"


def render(
    patterns: list[Pattern],
    resolved: list[Resolved],
    *,
    service: str = "",
    level: int = 2,
) -> str:
    """Markdown in the agreed format. level is the heading depth of the top sections."""
    top = "#" * level
    sub = "#" * (level + 1)
    errors = [item for item in patterns if item.is_error]
    quiet = [item for item in patterns if not item.is_error]
    lines = [
        f"{sub} Newly Detected Graylog Errors",
        "",
        summary_sentence(patterns, resolved, service),
    ]
    for number, item in enumerate(errors, start=1):
        lines += ["", f"{sub} {number}. {item.title}", ""]
        if item.level:
            lines.append(f"- **Severity:** {item.level}")
        lines.append(f"- **Occurrences:** {item.current}")
        name = component(item.sample, item.service)
        if name:
            lines.append(f"- **Component:** `{name}`")
        if item.sample.message:
            lines.append(f"- **Message:** {item.sample.message}")
        context = context_items(item.sample)
        if context:
            lines.append(f"- **Additional Context:** {'; '.join(context)}")
        lines.append(f"- **Status:** {item.status}")
        lines += ["", "**Sample log:**", "```text", item.sample.raw, "```"]
    if quiet:
        lines += ["", f"{sub} Matched lines that are not errors", ""]
        for item in quiet:
            lines.append(
                f"- {item.title} — {item.level}, {item.current} occurrences. Not counted as an error."
            )
    if resolved:
        lines += ["", f"{sub} Resolved since the previous check", ""]
        for gone in resolved:
            lines.append(
                f"- {gone.title} — {gone.previous} occurrences in the previous check; "
                "not reported in this check (absent or below the alert threshold)."
            )
    new = sum(1 for item in errors if item.is_new)
    lines += [
        "",
        f"{top} Monitoring Summary",
        "",
        "| Metric | Result |",
        "|---|---:|",
        f"| Error patterns detected | {len(errors)} |",
        f"| Total occurrences | {sum(item.current for item in errors)} |",
        f"| Newly detected patterns | {new} |",
        f"| Recurring patterns | {len(errors) - new} |",
        f"| Resolved patterns | {len(resolved)} |",
        "| Monitoring source | Graylog |",
    ]
    if errors:
        lines += ["", f"{top} Recommended Investigation Priorities", ""]
        priority = {"I": 0, "N": 1, "R": 2, "D": 3}
        order = sorted(
            range(len(errors)),
            key=lambda index: (
                _LEVEL_RANK.get(errors[index].level, 5),
                priority.get(errors[index].status[0], 4),
                -errors[index].current,
            ),
        )
        for rank, index in enumerate(order[:5], start=1):
            item = errors[index]
            why = f"{item.current} occurrences in this check; {item.status.lower()}"
            if item.level:
                why += f"; logged as {item.level}"
            confirmed, possible = _related(index, errors)
            lines.append(f"{rank}. **#{index + 1} {item.title}**")
            lines.append(f"   - **Why it deserves attention (confirmed):** {why}.")
            for note in confirmed:
                lines.append(f"   - **Related (confirmed by the logs):** {note}.")
            for note in possible:
                lines.append(
                    f"   - **Possibly related (not confirmed):** {note}. "
                    "The logs do not show a common cause."
                )
            lines.append(f"   - **Where to look:** {_where_to_look(item)}.")
        lines += [
            "",
            "Root causes are not stated: the log lines confirm what failed and how often, not why.",
        ]
    return "\n".join(lines)


def graylog_report(
    findings: list[ObservedFinding],
    previous_rows: list[dict[str, Any]] | None = None,
    *,
    service: str = "",
    level: int = 2,
    history_rows: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """(one-sentence summary, markdown report) for the Graylog findings in this list."""
    patterns = collect_patterns(findings)
    services = {item.service for item in findings if item.source == "graylog"}
    services.add(service)
    resolved = resolved_patterns(patterns, previous_rows or [], services)
    mark_history(patterns, history_rows or [])
    return (
        summary_sentence(patterns, resolved, service),
        render(patterns, resolved, service=service, level=level),
    )
