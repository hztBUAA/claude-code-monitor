"""JSONL session parser for Claude Code session files.

Claude Code stores session data as JSONL files under ~/.claude/projects/.
Each line is a JSON object with a ``type`` field that can be:
  - ``assistant`` -- model responses, may contain tool_use blocks and token usage
  - ``user``      -- user messages or tool_result returns
  - ``progress``  -- hook/tool progress events
  - ``system``    -- system events (stop hooks, etc.)
  - ``file-history-snapshot`` -- file backup snapshots
  - ``custom-title`` -- user-assigned session title
  - ``queue-operation`` -- queue management events
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Pricing table (USD per 1M tokens, Anthropic published rates 2025-11)
# ---------------------------------------------------------------------------
# Default fallback prices; callers can override via SessionParser.set_pricing()
_DEFAULT_PRICING: Dict[str, Dict[str, float]] = {
    "default": {
        "input": 15.0,
        "output": 75.0,
        "cache_creation": 18.75,
        "cache_read": 1.50,
    },
}


def _ts_to_dt(ts: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string to a timezone-aware datetime."""
    if ts is None:
        return None
    try:
        # Handle trailing Z
        cleaned = ts.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class ToolCall:
    """A single tool invocation extracted from an assistant message."""

    tool_id: str
    name: str
    input_preview: str  # first 120 chars of stringified input
    timestamp: Optional[datetime] = None
    is_error: bool = False
    error_message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "name": self.name,
            "input_preview": self.input_preview,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "is_error": self.is_error,
            "error_message": self.error_message,
        }


@dataclass
class TokenUsage:
    """Aggregated token counts for a single assistant turn."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens

    @property
    def total(self) -> int:
        return self.total_input + self.output_tokens

    def to_dict(self) -> Dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "total_input": self.total_input,
            "total": self.total,
        }


@dataclass
class MessageRecord:
    """A parsed message from the session JSONL."""

    uuid: str
    msg_type: str  # assistant | user | system | progress | file-history-snapshot | custom-title
    timestamp: Optional[datetime]
    session_id: str
    model: str = ""
    usage: Optional[TokenUsage] = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    tool_results: List[Dict[str, Any]] = field(default_factory=list)
    text_content: str = ""
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "uuid": self.uuid,
            "msg_type": self.msg_type,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "session_id": self.session_id,
            "model": self.model,
            "usage": self.usage.to_dict() if self.usage else None,
            "tool_calls": [tc.to_dict() for tc in self.tool_calls],
            "tool_results": self.tool_results,
            "text_content": self.text_content[:500],
        }


@dataclass
class SessionData:
    """Aggregated data for a single Claude Code session."""

    session_id: str
    project_dir: str
    file_path: str
    title: str = ""
    model: str = ""
    version: str = ""
    cwd: str = ""
    git_branch: str = ""
    first_timestamp: Optional[datetime] = None
    last_timestamp: Optional[datetime] = None
    messages: List[MessageRecord] = field(default_factory=list)

    # Aggregated counters
    total_usage: TokenUsage = field(default_factory=TokenUsage)
    total_tool_calls: int = 0
    tool_call_counts: Dict[str, int] = field(default_factory=dict)
    tool_errors: int = 0
    user_messages: int = 0
    assistant_messages: int = 0
    estimated_cost_usd: float = 0.0

    @property
    def is_active(self) -> bool:
        """A session is considered active if it had activity in the last 5 minutes."""
        if self.last_timestamp is None:
            return False
        now = datetime.now(timezone.utc)
        delta = (now - self.last_timestamp).total_seconds()
        return delta < 300

    @property
    def duration_seconds(self) -> float:
        """Total session duration from first to last message."""
        if self.first_timestamp and self.last_timestamp:
            return (self.last_timestamp - self.first_timestamp).total_seconds()
        return 0.0

    @property
    def token_burn_rate(self) -> float:
        """Tokens per minute over the session duration."""
        dur = self.duration_seconds
        if dur <= 0:
            return 0.0
        return (self.total_usage.total / dur) * 60.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "project_dir": self.project_dir,
            "file_path": self.file_path,
            "title": self.title,
            "model": self.model,
            "version": self.version,
            "cwd": self.cwd,
            "git_branch": self.git_branch,
            "first_timestamp": self.first_timestamp.isoformat() if self.first_timestamp else None,
            "last_timestamp": self.last_timestamp.isoformat() if self.last_timestamp else None,
            "is_active": self.is_active,
            "duration_seconds": self.duration_seconds,
            "token_burn_rate": round(self.token_burn_rate, 1),
            "total_usage": self.total_usage.to_dict(),
            "total_tool_calls": self.total_tool_calls,
            "tool_call_counts": self.tool_call_counts,
            "tool_errors": self.tool_errors,
            "user_messages": self.user_messages,
            "assistant_messages": self.assistant_messages,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "message_count": len(self.messages),
        }

    def to_summary_dict(self) -> Dict[str, Any]:
        """Lightweight summary without full message list."""
        d = self.to_dict()
        d.pop("message_count", None)
        return d


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

class SessionParser:
    """Parses Claude Code JSONL session files into structured data."""

    def __init__(self, pricing: Optional[Dict[str, Dict[str, float]]] = None) -> None:
        self._pricing = pricing or _DEFAULT_PRICING

    def set_pricing(self, pricing: Dict[str, Dict[str, float]]) -> None:
        """Override the pricing table."""
        self._pricing = pricing

    def _get_price(self, model: str) -> Dict[str, float]:
        """Return pricing dict for a model, falling back to default."""
        return self._pricing.get(model, self._pricing.get("default", _DEFAULT_PRICING["default"]))

    def _estimate_cost(self, usage: TokenUsage, model: str) -> float:
        """Estimate cost in USD for a given token usage and model."""
        price = self._get_price(model)
        cost = 0.0
        cost += (usage.input_tokens / 1_000_000) * price.get("input", 15.0)
        cost += (usage.output_tokens / 1_000_000) * price.get("output", 75.0)
        cost += (usage.cache_creation_input_tokens / 1_000_000) * price.get("cache_creation", 18.75)
        cost += (usage.cache_read_input_tokens / 1_000_000) * price.get("cache_read", 1.50)
        return cost

    def parse_line(self, line: str, fallback_session_id: str = "") -> Optional[MessageRecord]:
        """Parse a single JSONL line into a MessageRecord."""
        line = line.strip()
        if not line:
            return None
        try:
            data: Dict[str, Any] = json.loads(line)
        except json.JSONDecodeError:
            return None

        msg_type = data.get("type", "")
        uuid = data.get("uuid", data.get("messageId", ""))
        session_id = data.get("sessionId", fallback_session_id)
        timestamp = _ts_to_dt(data.get("timestamp"))

        record = MessageRecord(
            uuid=uuid,
            msg_type=msg_type,
            timestamp=timestamp,
            session_id=session_id,
            raw=data,
        )

        if msg_type == "assistant":
            self._parse_assistant(data, record)
        elif msg_type == "user":
            self._parse_user(data, record)
        elif msg_type == "custom-title":
            record.text_content = data.get("customTitle", "")

        return record

    def _parse_assistant(self, data: Dict[str, Any], record: MessageRecord) -> None:
        """Extract model info, token usage, tool calls from an assistant message."""
        msg = data.get("message", {})
        record.model = msg.get("model", "")

        # Token usage
        raw_usage = msg.get("usage", {})
        if raw_usage:
            tu = TokenUsage(
                input_tokens=raw_usage.get("input_tokens", 0) or 0,
                output_tokens=raw_usage.get("output_tokens", 0) or 0,
                cache_creation_input_tokens=raw_usage.get("cache_creation_input_tokens", 0) or 0,
                cache_read_input_tokens=raw_usage.get("cache_read_input_tokens", 0) or 0,
            )
            record.usage = tu

        # Content blocks
        content = msg.get("content", [])
        if isinstance(content, list):
            text_parts: List[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type", "")
                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "tool_use":
                    inp = block.get("input", {})
                    inp_str = json.dumps(inp) if isinstance(inp, dict) else str(inp)
                    tc = ToolCall(
                        tool_id=block.get("id", ""),
                        name=block.get("name", ""),
                        input_preview=inp_str[:120],
                        timestamp=record.timestamp,
                    )
                    record.tool_calls.append(tc)
            record.text_content = "\n".join(text_parts)

    def _parse_user(self, data: Dict[str, Any], record: MessageRecord) -> None:
        """Extract tool results and user text from a user message."""
        msg = data.get("message", {})
        content = msg.get("content", "")

        if isinstance(content, str):
            record.text_content = content
        elif isinstance(content, list):
            text_parts: List[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type", "")
                if btype == "text":
                    text_parts.append(block.get("text", ""))
                elif btype == "tool_result":
                    is_error = block.get("is_error", False)
                    tr: Dict[str, Any] = {
                        "tool_use_id": block.get("tool_use_id", ""),
                        "is_error": is_error,
                        "content_preview": str(block.get("content", ""))[:200],
                    }
                    record.tool_results.append(tr)
            record.text_content = "\n".join(text_parts)

    def parse_file(self, filepath: str | Path, include_messages: bool = True) -> SessionData:
        """Parse an entire JSONL session file into a SessionData object.

        Args:
            filepath: Path to the .jsonl file.
            include_messages: If True, store all MessageRecord objects (can be memory-heavy).

        Returns:
            A fully populated SessionData instance.
        """
        filepath = Path(filepath)
        session_id = filepath.stem
        project_dir = filepath.parent.name

        session = SessionData(
            session_id=session_id,
            project_dir=project_dir,
            file_path=str(filepath),
        )

        model_for_cost = ""

        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    record = self.parse_line(line, fallback_session_id=session_id)
                    if record is None:
                        continue

                    # Update timestamps
                    if record.timestamp:
                        if session.first_timestamp is None or record.timestamp < session.first_timestamp:
                            session.first_timestamp = record.timestamp
                        if session.last_timestamp is None or record.timestamp > session.last_timestamp:
                            session.last_timestamp = record.timestamp

                    # Extract metadata from first message with version/cwd
                    raw = record.raw
                    if not session.version and raw.get("version"):
                        session.version = raw["version"]
                    if not session.cwd and raw.get("cwd"):
                        session.cwd = raw["cwd"]
                    if not session.git_branch and raw.get("gitBranch"):
                        session.git_branch = raw["gitBranch"]

                    if record.msg_type == "custom-title":
                        session.title = record.text_content

                    elif record.msg_type == "assistant":
                        session.assistant_messages += 1
                        if record.model and record.model != "<synthetic>":
                            session.model = record.model
                            model_for_cost = record.model

                        # Accumulate usage
                        if record.usage:
                            session.total_usage.input_tokens += record.usage.input_tokens
                            session.total_usage.output_tokens += record.usage.output_tokens
                            session.total_usage.cache_creation_input_tokens += record.usage.cache_creation_input_tokens
                            session.total_usage.cache_read_input_tokens += record.usage.cache_read_input_tokens

                        # Tool calls
                        for tc in record.tool_calls:
                            session.total_tool_calls += 1
                            session.tool_call_counts[tc.name] = session.tool_call_counts.get(tc.name, 0) + 1

                    elif record.msg_type == "user":
                        # Only count real user messages (not tool results)
                        if not record.tool_results:
                            session.user_messages += 1
                        # Check for tool errors
                        for tr in record.tool_results:
                            if tr.get("is_error", False):
                                session.tool_errors += 1

                    if include_messages:
                        session.messages.append(record)

        except (OSError, IOError):
            pass

        # Estimate cost
        session.estimated_cost_usd = self._estimate_cost(session.total_usage, model_for_cost)

        return session

    def parse_directory(
        self, dirpath: str | Path, include_messages: bool = False
    ) -> List[SessionData]:
        """Parse all JSONL files in a directory tree.

        Args:
            dirpath: Root directory (usually ~/.claude/projects/).
            include_messages: Whether to retain individual messages.

        Returns:
            List of SessionData objects sorted by last_timestamp descending.
        """
        dirpath = Path(dirpath)
        sessions: List[SessionData] = []

        if not dirpath.exists():
            return sessions

        for jsonl_file in dirpath.rglob("*.jsonl"):
            if jsonl_file.is_file():
                session = self.parse_file(jsonl_file, include_messages=include_messages)
                if session.assistant_messages > 0 or session.user_messages > 0:
                    sessions.append(session)

        sessions.sort(
            key=lambda s: s.last_timestamp or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        return sessions

    def iter_lines(self, filepath: str | Path, start_offset: int = 0) -> Iterator[Tuple[int, MessageRecord]]:
        """Iterate over JSONL lines from a given byte offset, yielding (new_offset, record).

        This supports incremental parsing for the file watcher.
        """
        filepath = Path(filepath)
        session_id = filepath.stem

        try:
            with open(filepath, "rb") as f:
                f.seek(start_offset)
                while True:
                    line_bytes = f.readline()
                    if not line_bytes:
                        break
                    new_offset = f.tell()
                    line_str = line_bytes.decode("utf-8", errors="replace")
                    record = self.parse_line(line_str, fallback_session_id=session_id)
                    if record is not None:
                        yield (new_offset, record)
        except (OSError, IOError):
            return
