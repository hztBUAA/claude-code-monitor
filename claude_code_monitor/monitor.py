"""Main monitor orchestrator that ties together watcher, parser, and dashboard.

This is the primary entry point for programmatic usage. For CLI usage,
see ``claude_code_monitor.cli``.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import List, Optional

from claude_code_monitor.dashboard import DashboardServer
from claude_code_monitor.parser import MessageRecord, SessionData, SessionParser
from claude_code_monitor.watcher import SessionWatcher

logger = logging.getLogger(__name__)


class ClaudeCodeMonitor:
    """Orchestrates watching Claude Code sessions and serving a live dashboard.

    Usage::

        monitor = ClaudeCodeMonitor(port=9876)
        monitor.run()  # blocks, serving the dashboard

    Args:
        watch_dirs: Directories to monitor. Defaults to ~/.claude/projects/.
        host: Dashboard bind address. Default "0.0.0.0".
        port: Dashboard port. Default 9876.
        poll_interval: Watcher poll interval in seconds. Default 2.0.
        cost_threshold: Alert threshold for per-session cost (USD). Default 5.0.
        error_rate_threshold: Alert threshold for tool error rate. Default 0.25.
    """

    def __init__(
        self,
        watch_dirs: Optional[List[str]] = None,
        host: str = "0.0.0.0",
        port: int = 9876,
        poll_interval: float = 2.0,
        cost_threshold: float = 5.0,
        error_rate_threshold: float = 0.25,
    ) -> None:
        self._parser = SessionParser()
        self._watcher = SessionWatcher(
            watch_dirs=watch_dirs,
            poll_interval=poll_interval,
            parser=self._parser,
        )
        self._dashboard = DashboardServer(host=host, port=port)
        self._dashboard.alert_manager.configure(
            cost_threshold=cost_threshold,
            error_rate_threshold=error_rate_threshold,
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def dashboard(self) -> DashboardServer:
        """Access the dashboard server instance."""
        return self._dashboard

    @property
    def watcher(self) -> SessionWatcher:
        """Access the session watcher instance."""
        return self._watcher

    @property
    def parser(self) -> SessionParser:
        """Access the session parser instance."""
        return self._parser

    def run(self) -> None:
        """Start the monitor (blocking). Sets up the watcher, loads initial data, and runs the dashboard."""
        # Set up logging
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )

        logger.info("Starting Claude Code Monitor...")

        # Initial load
        sessions = self._watcher.initial_load()
        logger.info("Loaded %d existing sessions", len(sessions))

        # Share session store between watcher and dashboard
        self._dashboard.set_sessions(self._watcher.sessions)

        # Set up async event loop
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        # Register watcher callbacks that push to the async dashboard
        self._watcher.on_session_update(self._on_session_update_sync)
        self._watcher.on_new_session(self._on_new_session_sync)

        # Start watcher thread
        self._watcher.start()

        # Run dashboard (blocks)
        try:
            self._loop.run_until_complete(self._run_async())
        except KeyboardInterrupt:
            logger.info("Shutting down...")
        finally:
            self._watcher.stop()
            self._loop.close()

    async def _run_async(self) -> None:
        """Async main loop: start dashboard and wait for shutdown."""
        runner = await self._dashboard.start_async()

        # Handle signals
        stop_event = asyncio.Event()

        def _signal_handler() -> None:
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._loop.add_signal_handler(sig, _signal_handler)
            except (NotImplementedError, RuntimeError):
                # Windows doesn't support add_signal_handler
                pass

        logger.info("Monitor is ready. Press Ctrl+C to stop.")

        await stop_event.wait()
        await runner.cleanup()

    def _on_session_update_sync(self, session: SessionData, new_messages: List[MessageRecord]) -> None:
        """Synchronous callback from watcher thread; schedules async notification."""
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._dashboard.notify_session_update(session, new_messages),
                self._loop,
            )

    def _on_new_session_sync(self, session: SessionData) -> None:
        """Synchronous callback from watcher thread; schedules async notification."""
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._dashboard.notify_new_session(session),
                self._loop,
            )
