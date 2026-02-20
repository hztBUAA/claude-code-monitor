"""File system watcher for Claude Code session directories.

Monitors ~/.claude/projects/ for new and modified JSONL session files.
Uses a polling strategy (no inotify dependency) for maximum portability.
Emits callbacks on new sessions, updated sessions, and new messages.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from claude_code_monitor.parser import MessageRecord, SessionData, SessionParser

logger = logging.getLogger(__name__)


@dataclass
class _FileState:
    """Internal tracking state for a single JSONL file."""

    path: str
    last_size: int = 0
    last_mtime: float = 0.0
    byte_offset: int = 0
    session_data: Optional[SessionData] = None


# Callback type aliases
OnSessionUpdate = Callable[[SessionData, List[MessageRecord]], None]
OnNewSession = Callable[[SessionData], None]


class SessionWatcher:
    """Watches Claude Code session directories for changes.

    Uses polling to detect file modifications. When a JSONL file is modified,
    only the new bytes are parsed (incremental parsing) and callbacks are fired.

    Args:
        watch_dirs: List of directories to watch. Defaults to [~/.claude/projects/].
        poll_interval: Seconds between polls. Default 2.0.
        parser: An optional SessionParser instance to reuse.
    """

    def __init__(
        self,
        watch_dirs: Optional[List[str]] = None,
        poll_interval: float = 2.0,
        parser: Optional[SessionParser] = None,
    ) -> None:
        if watch_dirs is None:
            default_dir = os.path.expanduser("~/.claude/projects")
            watch_dirs = [default_dir]

        self._watch_dirs: List[Path] = [Path(d) for d in watch_dirs]
        self._poll_interval = poll_interval
        self._parser = parser or SessionParser()

        self._file_states: Dict[str, _FileState] = {}
        self._sessions: Dict[str, SessionData] = {}

        self._on_session_update: List[OnSessionUpdate] = []
        self._on_new_session: List[OnNewSession] = []

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    # -- Public API ---

    def on_session_update(self, callback: OnSessionUpdate) -> None:
        """Register a callback for session updates.

        Called with (session_data, new_messages) whenever new data is parsed.
        """
        self._on_session_update.append(callback)

    def on_new_session(self, callback: OnNewSession) -> None:
        """Register a callback for newly discovered sessions."""
        self._on_new_session.append(callback)

    @property
    def sessions(self) -> Dict[str, SessionData]:
        """Return current snapshot of all tracked sessions (session_id -> SessionData)."""
        with self._lock:
            return dict(self._sessions)

    def get_session(self, session_id: str) -> Optional[SessionData]:
        """Return a specific session by ID, or None."""
        with self._lock:
            return self._sessions.get(session_id)

    def start(self) -> None:
        """Start the watcher in a background thread."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="session-watcher")
        self._thread.start()
        logger.info("Session watcher started, monitoring: %s", [str(d) for d in self._watch_dirs])

    def stop(self) -> None:
        """Stop the watcher thread."""
        self._running = False
        if self._thread:
            self._thread.join(timeout=self._poll_interval + 1)
            self._thread = None
        logger.info("Session watcher stopped.")

    def scan_once(self) -> List[SessionData]:
        """Perform a single scan pass. Returns list of updated sessions."""
        updated: List[SessionData] = []

        for watch_dir in self._watch_dirs:
            if not watch_dir.exists():
                continue
            for jsonl_path in watch_dir.rglob("*.jsonl"):
                if not jsonl_path.is_file():
                    continue
                result = self._process_file(str(jsonl_path))
                if result is not None:
                    updated.append(result)

        return updated

    def initial_load(self) -> List[SessionData]:
        """Full parse of all existing session files. Call before start() for initial state."""
        sessions: List[SessionData] = []
        for watch_dir in self._watch_dirs:
            parsed = self._parser.parse_directory(watch_dir, include_messages=False)
            for s in parsed:
                with self._lock:
                    self._sessions[s.session_id] = s
                # Track file state so future polls only read new data
                fstate = _FileState(
                    path=s.file_path,
                    last_size=os.path.getsize(s.file_path) if os.path.exists(s.file_path) else 0,
                    last_mtime=os.path.getmtime(s.file_path) if os.path.exists(s.file_path) else 0,
                    byte_offset=os.path.getsize(s.file_path) if os.path.exists(s.file_path) else 0,
                    session_data=s,
                )
                self._file_states[s.file_path] = fstate
                sessions.append(s)
        logger.info("Initial load: %d sessions", len(sessions))
        return sessions

    # -- Internal ---

    def _poll_loop(self) -> None:
        """Background polling loop."""
        while self._running:
            try:
                self.scan_once()
            except Exception:
                logger.exception("Error during scan")
            time.sleep(self._poll_interval)

    def _process_file(self, filepath: str) -> Optional[SessionData]:
        """Check a single file for changes and parse incrementally."""
        try:
            stat = os.stat(filepath)
        except OSError:
            return None

        current_size = stat.st_size
        current_mtime = stat.st_mtime

        fstate = self._file_states.get(filepath)

        if fstate is None:
            # New file discovered
            fstate = _FileState(path=filepath, last_size=0, last_mtime=0, byte_offset=0)
            self._file_states[filepath] = fstate

        # No changes
        if current_size == fstate.last_size and current_mtime == fstate.last_mtime:
            return None

        # File was truncated (rewritten) -- reparse from scratch
        if current_size < fstate.last_size:
            fstate.byte_offset = 0

        # Incremental parse
        new_messages: List[MessageRecord] = []
        new_offset = fstate.byte_offset

        for offset, record in self._parser.iter_lines(filepath, start_offset=fstate.byte_offset):
            new_messages.append(record)
            new_offset = offset

        fstate.last_size = current_size
        fstate.last_mtime = current_mtime
        fstate.byte_offset = new_offset

        if not new_messages:
            return None

        session_id = Path(filepath).stem
        is_new = session_id not in self._sessions

        # Update or create session
        with self._lock:
            if session_id in self._sessions:
                session = self._sessions[session_id]
            else:
                session = SessionData(
                    session_id=session_id,
                    project_dir=Path(filepath).parent.name,
                    file_path=filepath,
                )
                self._sessions[session_id] = session

            self._apply_messages(session, new_messages)
            fstate.session_data = session

        # Fire callbacks
        if is_new:
            for cb in self._on_new_session:
                try:
                    cb(session)
                except Exception:
                    logger.exception("Error in on_new_session callback")

        for cb in self._on_session_update:
            try:
                cb(session, new_messages)
            except Exception:
                logger.exception("Error in on_session_update callback")

        return session

    def _apply_messages(self, session: SessionData, messages: List[MessageRecord]) -> None:
        """Apply a batch of new messages to an existing SessionData."""
        for record in messages:
            # Timestamps
            if record.timestamp:
                if session.first_timestamp is None or record.timestamp < session.first_timestamp:
                    session.first_timestamp = record.timestamp
                if session.last_timestamp is None or record.timestamp > session.last_timestamp:
                    session.last_timestamp = record.timestamp

            # Metadata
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

                if record.usage:
                    session.total_usage.input_tokens += record.usage.input_tokens
                    session.total_usage.output_tokens += record.usage.output_tokens
                    session.total_usage.cache_creation_input_tokens += record.usage.cache_creation_input_tokens
                    session.total_usage.cache_read_input_tokens += record.usage.cache_read_input_tokens

                for tc in record.tool_calls:
                    session.total_tool_calls += 1
                    session.tool_call_counts[tc.name] = session.tool_call_counts.get(tc.name, 0) + 1

            elif record.msg_type == "user":
                if not record.tool_results:
                    session.user_messages += 1
                for tr in record.tool_results:
                    if tr.get("is_error", False):
                        session.tool_errors += 1

        # Re-estimate cost
        parser = self._parser
        session.estimated_cost_usd = parser._estimate_cost(session.total_usage, session.model)
