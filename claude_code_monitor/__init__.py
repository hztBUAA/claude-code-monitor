"""Claude Code Monitor - Real-time monitoring dashboard for Claude Code sessions."""

__version__ = "0.1.0"
__author__ = "hzt"

from claude_code_monitor.parser import SessionParser, SessionData, MessageRecord
from claude_code_monitor.watcher import SessionWatcher
from claude_code_monitor.dashboard import DashboardServer
from claude_code_monitor.monitor import ClaudeCodeMonitor

__all__ = [
    "ClaudeCodeMonitor",
    "SessionParser",
    "SessionData",
    "MessageRecord",
    "SessionWatcher",
    "DashboardServer",
]
