"""Web dashboard server with embedded HTML and WebSocket support.

Serves a single-page monitoring dashboard and provides:
  - REST API endpoints for session data, export, alerts
  - WebSocket endpoint for real-time push updates
  - Embedded HTML/CSS/JS dashboard (no build step required)
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

from aiohttp import web, WSMsgType

from claude_code_monitor.parser import MessageRecord, SessionData

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Alert system
# ---------------------------------------------------------------------------

class AlertManager:
    """Simple threshold-based alert system."""

    def __init__(self) -> None:
        self.cost_threshold: float = 5.0  # USD per session
        self.error_rate_threshold: float = 0.25  # 25% error rate
        self.alerts: List[Dict[str, Any]] = []
        self._max_alerts = 500

    def configure(self, cost_threshold: Optional[float] = None, error_rate_threshold: Optional[float] = None) -> None:
        """Update alert thresholds."""
        if cost_threshold is not None:
            self.cost_threshold = cost_threshold
        if error_rate_threshold is not None:
            self.error_rate_threshold = error_rate_threshold

    def check_session(self, session: SessionData) -> List[Dict[str, Any]]:
        """Check a session against alert thresholds. Returns list of new alerts."""
        new_alerts: List[Dict[str, Any]] = []
        now = datetime.now(timezone.utc).isoformat()

        if session.estimated_cost_usd >= self.cost_threshold:
            alert = {
                "type": "cost_threshold",
                "severity": "warning",
                "session_id": session.session_id,
                "message": f"Session cost ${session.estimated_cost_usd:.4f} exceeds threshold ${self.cost_threshold:.2f}",
                "value": session.estimated_cost_usd,
                "threshold": self.cost_threshold,
                "timestamp": now,
            }
            new_alerts.append(alert)

        if session.total_tool_calls > 0:
            error_rate = session.tool_errors / session.total_tool_calls
            if error_rate >= self.error_rate_threshold:
                alert = {
                    "type": "error_rate",
                    "severity": "warning",
                    "session_id": session.session_id,
                    "message": f"Tool error rate {error_rate:.1%} exceeds threshold {self.error_rate_threshold:.1%}",
                    "value": error_rate,
                    "threshold": self.error_rate_threshold,
                    "timestamp": now,
                }
                new_alerts.append(alert)

        for a in new_alerts:
            self.alerts.append(a)

        # Trim old alerts
        if len(self.alerts) > self._max_alerts:
            self.alerts = self.alerts[-self._max_alerts:]

        return new_alerts

    def get_alerts(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Return recent alerts."""
        return self.alerts[-limit:]

    def clear_alerts(self) -> None:
        """Clear all alerts."""
        self.alerts.clear()


# ---------------------------------------------------------------------------
# WebSocket manager
# ---------------------------------------------------------------------------

class WSManager:
    """Manages WebSocket connections and broadcasts."""

    def __init__(self) -> None:
        self._connections: Set[web.WebSocketResponse] = set()

    async def add(self, ws: web.WebSocketResponse) -> None:
        self._connections.add(ws)
        logger.debug("WebSocket connected, total: %d", len(self._connections))

    async def remove(self, ws: web.WebSocketResponse) -> None:
        self._connections.discard(ws)
        logger.debug("WebSocket disconnected, total: %d", len(self._connections))

    async def broadcast(self, data: Dict[str, Any]) -> None:
        """Send a JSON message to all connected clients."""
        if not self._connections:
            return
        payload = json.dumps(data)
        closed: List[web.WebSocketResponse] = []
        for ws in self._connections:
            try:
                await ws.send_str(payload)
            except (ConnectionError, RuntimeError):
                closed.append(ws)
        for ws in closed:
            self._connections.discard(ws)

    @property
    def count(self) -> int:
        return len(self._connections)


# ---------------------------------------------------------------------------
# Dashboard server
# ---------------------------------------------------------------------------

class DashboardServer:
    """HTTP + WebSocket server for the monitoring dashboard.

    Args:
        host: Bind address. Default "0.0.0.0".
        port: Listen port. Default 9876.
    """

    def __init__(self, host: str = "0.0.0.0", port: int = 9876) -> None:
        self.host = host
        self.port = port
        self._app = web.Application()
        self._ws_manager = WSManager()
        self._alert_manager = AlertManager()
        self._sessions: Dict[str, SessionData] = {}
        self._setup_routes()

    @property
    def alert_manager(self) -> AlertManager:
        return self._alert_manager

    def set_sessions(self, sessions: Dict[str, SessionData]) -> None:
        """Replace session store (used by monitor to inject watcher sessions)."""
        self._sessions = sessions

    async def notify_session_update(self, session: SessionData, new_messages: List[MessageRecord]) -> None:
        """Push a session update to all WebSocket clients and check alerts."""
        new_alerts = self._alert_manager.check_session(session)

        await self._ws_manager.broadcast({
            "event": "session_update",
            "session": session.to_summary_dict(),
            "new_message_count": len(new_messages),
        })

        for alert in new_alerts:
            await self._ws_manager.broadcast({
                "event": "alert",
                "alert": alert,
            })

    async def notify_new_session(self, session: SessionData) -> None:
        """Push a new-session event to all WebSocket clients."""
        await self._ws_manager.broadcast({
            "event": "new_session",
            "session": session.to_summary_dict(),
        })

    def _setup_routes(self) -> None:
        self._app.router.add_get("/", self._handle_dashboard)
        self._app.router.add_get("/ws", self._handle_ws)
        self._app.router.add_get("/api/sessions", self._handle_sessions)
        self._app.router.add_get("/api/sessions/{session_id}", self._handle_session_detail)
        self._app.router.add_get("/api/sessions/{session_id}/messages", self._handle_session_messages)
        self._app.router.add_get("/api/summary", self._handle_summary)
        self._app.router.add_get("/api/alerts", self._handle_alerts)
        self._app.router.add_post("/api/alerts/configure", self._handle_alerts_configure)
        self._app.router.add_delete("/api/alerts", self._handle_alerts_clear)
        self._app.router.add_get("/api/export/json", self._handle_export_json)
        self._app.router.add_get("/api/export/csv", self._handle_export_csv)
        self._app.router.add_get("/api/health", self._handle_health)

    # -- Handlers ---

    async def _handle_dashboard(self, request: web.Request) -> web.Response:
        return web.Response(text=DASHBOARD_HTML, content_type="text/html")

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await self._ws_manager.add(ws)

        try:
            # Send initial state
            sessions_list = [s.to_summary_dict() for s in self._sessions.values()]
            await ws.send_str(json.dumps({
                "event": "initial_state",
                "sessions": sessions_list,
                "alerts": self._alert_manager.get_alerts(),
            }))

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    # Client can send ping or commands
                    try:
                        data = json.loads(msg.data)
                        if data.get("type") == "ping":
                            await ws.send_str(json.dumps({"event": "pong"}))
                    except json.JSONDecodeError:
                        pass
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            await self._ws_manager.remove(ws)

        return ws

    async def _handle_sessions(self, request: web.Request) -> web.Response:
        """GET /api/sessions -- list all sessions."""
        active_only = request.query.get("active", "").lower() == "true"
        sessions = list(self._sessions.values())
        if active_only:
            sessions = [s for s in sessions if s.is_active]
        sessions.sort(
            key=lambda s: s.last_timestamp or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        data = [s.to_summary_dict() for s in sessions]
        return web.json_response(data)

    async def _handle_session_detail(self, request: web.Request) -> web.Response:
        """GET /api/sessions/{session_id} -- single session detail."""
        sid = request.match_info["session_id"]
        session = self._sessions.get(sid)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)
        return web.json_response(session.to_dict())

    async def _handle_session_messages(self, request: web.Request) -> web.Response:
        """GET /api/sessions/{session_id}/messages -- messages for a session."""
        sid = request.match_info["session_id"]
        session = self._sessions.get(sid)
        if session is None:
            return web.json_response({"error": "Session not found"}, status=404)

        limit = int(request.query.get("limit", "100"))
        offset = int(request.query.get("offset", "0"))

        messages = session.messages[offset:offset + limit]
        data = [m.to_dict() for m in messages]
        return web.json_response({
            "session_id": sid,
            "total": len(session.messages),
            "offset": offset,
            "limit": limit,
            "messages": data,
        })

    async def _handle_summary(self, request: web.Request) -> web.Response:
        """GET /api/summary -- aggregate dashboard summary."""
        sessions = list(self._sessions.values())
        active = [s for s in sessions if s.is_active]

        total_input = sum(s.total_usage.input_tokens for s in sessions)
        total_output = sum(s.total_usage.output_tokens for s in sessions)
        total_cache_create = sum(s.total_usage.cache_creation_input_tokens for s in sessions)
        total_cache_read = sum(s.total_usage.cache_read_input_tokens for s in sessions)
        total_cost = sum(s.estimated_cost_usd for s in sessions)
        total_tool_calls = sum(s.total_tool_calls for s in sessions)
        total_tool_errors = sum(s.tool_errors for s in sessions)

        # Tool usage breakdown
        tool_counts: Dict[str, int] = {}
        for s in sessions:
            for name, count in s.tool_call_counts.items():
                tool_counts[name] = tool_counts.get(name, 0) + count

        # Top models
        model_counts: Dict[str, int] = {}
        for s in sessions:
            if s.model:
                model_counts[s.model] = model_counts.get(s.model, 0) + 1

        return web.json_response({
            "total_sessions": len(sessions),
            "active_sessions": len(active),
            "total_tokens": {
                "input": total_input,
                "output": total_output,
                "cache_creation": total_cache_create,
                "cache_read": total_cache_read,
                "grand_total": total_input + total_output + total_cache_create + total_cache_read,
            },
            "total_cost_usd": round(total_cost, 6),
            "total_tool_calls": total_tool_calls,
            "total_tool_errors": total_tool_errors,
            "tool_error_rate": round(total_tool_errors / total_tool_calls, 4) if total_tool_calls > 0 else 0,
            "tool_usage_breakdown": dict(sorted(tool_counts.items(), key=lambda x: -x[1])),
            "model_distribution": model_counts,
            "ws_clients": self._ws_manager.count,
        })

    async def _handle_alerts(self, request: web.Request) -> web.Response:
        """GET /api/alerts -- list recent alerts."""
        limit = int(request.query.get("limit", "50"))
        alerts = self._alert_manager.get_alerts(limit)
        return web.json_response({
            "alerts": alerts,
            "config": {
                "cost_threshold": self._alert_manager.cost_threshold,
                "error_rate_threshold": self._alert_manager.error_rate_threshold,
            },
        })

    async def _handle_alerts_configure(self, request: web.Request) -> web.Response:
        """POST /api/alerts/configure -- update alert thresholds."""
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        self._alert_manager.configure(
            cost_threshold=body.get("cost_threshold"),
            error_rate_threshold=body.get("error_rate_threshold"),
        )
        return web.json_response({
            "status": "ok",
            "config": {
                "cost_threshold": self._alert_manager.cost_threshold,
                "error_rate_threshold": self._alert_manager.error_rate_threshold,
            },
        })

    async def _handle_alerts_clear(self, request: web.Request) -> web.Response:
        """DELETE /api/alerts -- clear all alerts."""
        self._alert_manager.clear_alerts()
        return web.json_response({"status": "ok"})

    async def _handle_export_json(self, request: web.Request) -> web.Response:
        """GET /api/export/json -- export all session data as JSON."""
        sessions = list(self._sessions.values())
        data = [s.to_dict() for s in sessions]
        return web.Response(
            body=json.dumps(data, indent=2),
            content_type="application/json",
            headers={"Content-Disposition": "attachment; filename=claude_sessions.json"},
        )

    async def _handle_export_csv(self, request: web.Request) -> web.Response:
        """GET /api/export/csv -- export session summary as CSV."""
        sessions = list(self._sessions.values())
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "session_id", "title", "project_dir", "model", "cwd", "git_branch",
            "first_timestamp", "last_timestamp", "duration_seconds", "is_active",
            "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
            "total_tool_calls", "tool_errors", "user_messages", "assistant_messages",
            "estimated_cost_usd", "token_burn_rate",
        ])
        for s in sessions:
            writer.writerow([
                s.session_id, s.title, s.project_dir, s.model, s.cwd, s.git_branch,
                s.first_timestamp.isoformat() if s.first_timestamp else "",
                s.last_timestamp.isoformat() if s.last_timestamp else "",
                round(s.duration_seconds, 1), s.is_active,
                s.total_usage.input_tokens, s.total_usage.output_tokens,
                s.total_usage.cache_creation_input_tokens, s.total_usage.cache_read_input_tokens,
                s.total_tool_calls, s.tool_errors, s.user_messages, s.assistant_messages,
                round(s.estimated_cost_usd, 6), round(s.token_burn_rate, 1),
            ])

        return web.Response(
            body=output.getvalue(),
            content_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=claude_sessions.csv"},
        )

    async def _handle_health(self, request: web.Request) -> web.Response:
        """GET /api/health -- health check."""
        return web.json_response({
            "status": "ok",
            "sessions_tracked": len(self._sessions),
            "ws_clients": self._ws_manager.count,
            "uptime_info": "running",
        })

    async def start_async(self) -> web.AppRunner:
        """Start the server asynchronously. Returns the runner."""
        runner = web.AppRunner(self._app)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        logger.info("Dashboard running at http://%s:%d", self.host, self.port)
        return runner

    def run(self) -> None:
        """Run the server in the current event loop (blocking)."""
        web.run_app(self._app, host=self.host, port=self.port, print=lambda *a: None)


# ---------------------------------------------------------------------------
# Embedded HTML dashboard
# ---------------------------------------------------------------------------

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Claude Code Monitor</title>
<style>
:root {
  --bg: #0d1117;
  --bg-card: #161b22;
  --bg-card-hover: #1c2333;
  --border: #30363d;
  --text: #e6edf3;
  --text-dim: #8b949e;
  --accent: #58a6ff;
  --accent-green: #3fb950;
  --accent-orange: #d29922;
  --accent-red: #f85149;
  --accent-purple: #bc8cff;
  --font-mono: 'SF Mono', 'Fira Code', 'Cascadia Code', monospace;
}

* { margin: 0; padding: 0; box-sizing: border-box; }

body {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
  min-height: 100vh;
}

.header {
  background: var(--bg-card);
  border-bottom: 1px solid var(--border);
  padding: 16px 24px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  position: sticky;
  top: 0;
  z-index: 100;
}

.header h1 {
  font-size: 20px;
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 10px;
}

.header h1 .logo {
  width: 28px;
  height: 28px;
  background: linear-gradient(135deg, var(--accent), var(--accent-purple));
  border-radius: 6px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 16px;
  font-weight: 700;
}

.status-bar {
  display: flex;
  align-items: center;
  gap: 16px;
  font-size: 13px;
  color: var(--text-dim);
}

.ws-status {
  display: flex;
  align-items: center;
  gap: 6px;
}

.ws-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--accent-red);
  transition: background 0.3s;
}

.ws-dot.connected { background: var(--accent-green); }

.export-btns { display: flex; gap: 8px; }

.btn {
  background: var(--bg-card);
  border: 1px solid var(--border);
  color: var(--text);
  padding: 6px 12px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 12px;
  transition: background 0.2s;
}

.btn:hover { background: var(--bg-card-hover); }

.container {
  max-width: 1400px;
  margin: 0 auto;
  padding: 24px;
}

/* Summary cards */
.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 16px;
  margin-bottom: 24px;
}

.summary-card {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 20px;
  transition: border-color 0.2s;
}

.summary-card:hover { border-color: var(--accent); }

.summary-card .label {
  font-size: 12px;
  color: var(--text-dim);
  text-transform: uppercase;
  letter-spacing: 0.5px;
  margin-bottom: 8px;
}

.summary-card .value {
  font-size: 28px;
  font-weight: 700;
  font-family: var(--font-mono);
}

.summary-card .sub {
  font-size: 12px;
  color: var(--text-dim);
  margin-top: 4px;
}

.value.green { color: var(--accent-green); }
.value.blue { color: var(--accent); }
.value.orange { color: var(--accent-orange); }
.value.red { color: var(--accent-red); }
.value.purple { color: var(--accent-purple); }

/* Sections */
.section {
  margin-bottom: 24px;
}

.section-title {
  font-size: 16px;
  font-weight: 600;
  margin-bottom: 12px;
  display: flex;
  align-items: center;
  gap: 8px;
}

/* Tool chart */
.tool-chart {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 20px;
}

.tool-bar-row {
  display: flex;
  align-items: center;
  margin-bottom: 8px;
  gap: 12px;
}

.tool-bar-name {
  width: 140px;
  font-size: 13px;
  font-family: var(--font-mono);
  text-align: right;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--text-dim);
}

.tool-bar-track {
  flex: 1;
  height: 24px;
  background: rgba(88, 166, 255, 0.08);
  border-radius: 4px;
  overflow: hidden;
  position: relative;
}

.tool-bar-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--accent), var(--accent-purple));
  border-radius: 4px;
  transition: width 0.5s ease;
  min-width: 2px;
}

.tool-bar-count {
  width: 60px;
  font-size: 13px;
  font-family: var(--font-mono);
  color: var(--text-dim);
}

/* Session table */
.session-table-wrap {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
}

.session-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.session-table th {
  text-align: left;
  padding: 12px 16px;
  background: rgba(0,0,0,0.2);
  color: var(--text-dim);
  font-weight: 600;
  text-transform: uppercase;
  font-size: 11px;
  letter-spacing: 0.5px;
  border-bottom: 1px solid var(--border);
}

.session-table td {
  padding: 10px 16px;
  border-bottom: 1px solid var(--border);
  vertical-align: middle;
}

.session-table tr:last-child td { border-bottom: none; }

.session-table tr:hover td { background: var(--bg-card-hover); }

.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 12px;
  font-size: 11px;
  font-weight: 600;
}

.badge-active {
  background: rgba(63, 185, 80, 0.15);
  color: var(--accent-green);
  border: 1px solid rgba(63, 185, 80, 0.3);
}

.badge-idle {
  background: rgba(139, 148, 158, 0.1);
  color: var(--text-dim);
  border: 1px solid rgba(139, 148, 158, 0.2);
}

.mono { font-family: var(--font-mono); }

.cost { color: var(--accent-orange); }

/* Alerts panel */
.alerts-panel {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  max-height: 300px;
  overflow-y: auto;
}

.alert-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 0;
  border-bottom: 1px solid var(--border);
  font-size: 13px;
}

.alert-item:last-child { border-bottom: none; }

.alert-icon {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  flex-shrink: 0;
  margin-top: 2px;
}

.alert-icon.warning { background: rgba(210, 153, 34, 0.2); color: var(--accent-orange); }
.alert-icon.error { background: rgba(248, 81, 73, 0.2); color: var(--accent-red); }

.alert-time { color: var(--text-dim); font-size: 11px; font-family: var(--font-mono); }

.empty-state {
  text-align: center;
  padding: 40px;
  color: var(--text-dim);
  font-size: 14px;
}

/* Two column layout */
.two-col {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 24px;
}

@media (max-width: 900px) {
  .two-col { grid-template-columns: 1fr; }
  .summary-grid { grid-template-columns: repeat(2, 1fr); }
}

/* Timeline */
.timeline {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 20px;
  min-height: 120px;
}

.timeline-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
  font-size: 12px;
}

.timeline-label {
  width: 70px;
  color: var(--text-dim);
  text-align: right;
  font-family: var(--font-mono);
  font-size: 11px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.timeline-track {
  flex: 1;
  height: 18px;
  background: rgba(88, 166, 255, 0.05);
  border-radius: 3px;
  position: relative;
  overflow: hidden;
}

.timeline-bar {
  position: absolute;
  height: 100%;
  background: var(--accent);
  opacity: 0.6;
  border-radius: 3px;
  min-width: 3px;
}

.timeline-bar.active {
  opacity: 1;
  background: var(--accent-green);
  animation: pulse 2s ease-in-out infinite;
}

@keyframes pulse {
  0%, 100% { opacity: 0.8; }
  50% { opacity: 1; }
}

/* Scrollbar */
::-webkit-scrollbar { width: 8px; }
::-webkit-scrollbar-track { background: var(--bg); }
::-webkit-scrollbar-thumb { background: var(--border); border-radius: 4px; }
::-webkit-scrollbar-thumb:hover { background: var(--text-dim); }

/* Toast */
.toast-container {
  position: fixed;
  bottom: 24px;
  right: 24px;
  z-index: 200;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.toast {
  background: var(--bg-card);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 16px;
  font-size: 13px;
  box-shadow: 0 8px 24px rgba(0,0,0,0.4);
  animation: slideIn 0.3s ease;
  max-width: 360px;
}

.toast.alert-toast { border-left: 3px solid var(--accent-orange); }

@keyframes slideIn {
  from { transform: translateX(100px); opacity: 0; }
  to { transform: translateX(0); opacity: 1; }
}
</style>
</head>
<body>
<div class="header">
  <h1>
    <div class="logo">C</div>
    Claude Code Monitor
  </h1>
  <div class="status-bar">
    <div class="ws-status">
      <div class="ws-dot" id="wsDot"></div>
      <span id="wsStatus">Connecting...</span>
    </div>
    <div class="export-btns">
      <button class="btn" onclick="exportJSON()">Export JSON</button>
      <button class="btn" onclick="exportCSV()">Export CSV</button>
    </div>
  </div>
</div>

<div class="container">
  <!-- Summary cards -->
  <div class="summary-grid" id="summaryGrid">
    <div class="summary-card">
      <div class="label">Active Sessions</div>
      <div class="value green" id="activeSessions">--</div>
      <div class="sub" id="totalSessions">-- total</div>
    </div>
    <div class="summary-card">
      <div class="label">Total Tokens</div>
      <div class="value blue" id="totalTokens">--</div>
      <div class="sub" id="tokenBreakdown">--</div>
    </div>
    <div class="summary-card">
      <div class="label">Estimated Cost</div>
      <div class="value orange" id="totalCost">--</div>
      <div class="sub" id="costRate">--</div>
    </div>
    <div class="summary-card">
      <div class="label">Tool Calls</div>
      <div class="value purple" id="totalTools">--</div>
      <div class="sub" id="toolErrors">-- errors</div>
    </div>
    <div class="summary-card">
      <div class="label">Error Rate</div>
      <div class="value" id="errorRate">--</div>
      <div class="sub">tool failures</div>
    </div>
    <div class="summary-card">
      <div class="label">WS Clients</div>
      <div class="value blue" id="wsClients">--</div>
      <div class="sub">connected</div>
    </div>
  </div>

  <!-- Timeline + Tool chart -->
  <div class="two-col">
    <div class="section">
      <div class="section-title">Session Timeline</div>
      <div class="timeline" id="timeline">
        <div class="empty-state">Waiting for session data...</div>
      </div>
    </div>
    <div class="section">
      <div class="section-title">Tool Usage</div>
      <div class="tool-chart" id="toolChart">
        <div class="empty-state">No tool data yet</div>
      </div>
    </div>
  </div>

  <!-- Alerts -->
  <div class="section">
    <div class="section-title">Alerts</div>
    <div class="alerts-panel" id="alertsPanel">
      <div class="empty-state">No alerts</div>
    </div>
  </div>

  <!-- Sessions table -->
  <div class="section">
    <div class="section-title">Sessions</div>
    <div class="session-table-wrap">
      <table class="session-table" id="sessionTable">
        <thead>
          <tr>
            <th>Status</th>
            <th>Title / ID</th>
            <th>Project</th>
            <th>Model</th>
            <th>Tokens</th>
            <th>Cost</th>
            <th>Tools</th>
            <th>Errors</th>
            <th>Duration</th>
            <th>Last Active</th>
          </tr>
        </thead>
        <tbody id="sessionTableBody">
          <tr><td colspan="10" class="empty-state">Loading sessions...</td></tr>
        </tbody>
      </table>
    </div>
  </div>
</div>

<div class="toast-container" id="toastContainer"></div>

<script>
(function() {
  'use strict';

  // State
  let sessions = {};
  let alerts = [];
  let ws = null;
  let reconnectTimer = null;
  const WS_RECONNECT_DELAY = 3000;

  // --- Utilities ---
  function formatNumber(n) {
    if (n == null) return '--';
    if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
    return n.toString();
  }

  function formatCost(usd) {
    if (usd == null) return '--';
    if (usd < 0.01) return '$' + usd.toFixed(4);
    return '$' + usd.toFixed(2);
  }

  function formatDuration(secs) {
    if (!secs || secs <= 0) return '--';
    if (secs < 60) return Math.round(secs) + 's';
    if (secs < 3600) return Math.round(secs / 60) + 'm';
    return (secs / 3600).toFixed(1) + 'h';
  }

  function timeAgo(isoStr) {
    if (!isoStr) return '--';
    const d = new Date(isoStr);
    const secs = (Date.now() - d.getTime()) / 1000;
    if (secs < 60) return Math.round(secs) + 's ago';
    if (secs < 3600) return Math.round(secs / 60) + 'm ago';
    if (secs < 86400) return Math.round(secs / 3600) + 'h ago';
    return Math.round(secs / 86400) + 'd ago';
  }

  function truncate(s, len) {
    if (!s) return '';
    return s.length > len ? s.substring(0, len) + '...' : s;
  }

  // --- Rendering ---
  function renderSummary() {
    const list = Object.values(sessions);
    const active = list.filter(s => s.is_active);

    let totalIn = 0, totalOut = 0, totalCacheC = 0, totalCacheR = 0, totalCost = 0, totalTools = 0, totalErrs = 0;
    list.forEach(s => {
      const u = s.total_usage || {};
      totalIn += u.input_tokens || 0;
      totalOut += u.output_tokens || 0;
      totalCacheC += u.cache_creation_input_tokens || 0;
      totalCacheR += u.cache_read_input_tokens || 0;
      totalCost += s.estimated_cost_usd || 0;
      totalTools += s.total_tool_calls || 0;
      totalErrs += s.tool_errors || 0;
    });

    const grandTotal = totalIn + totalOut + totalCacheC + totalCacheR;
    const errorRate = totalTools > 0 ? (totalErrs / totalTools * 100) : 0;

    document.getElementById('activeSessions').textContent = active.length;
    document.getElementById('totalSessions').textContent = list.length + ' total';
    document.getElementById('totalTokens').textContent = formatNumber(grandTotal);
    document.getElementById('tokenBreakdown').textContent =
      formatNumber(totalIn) + ' in / ' + formatNumber(totalOut) + ' out';
    document.getElementById('totalCost').textContent = formatCost(totalCost);
    document.getElementById('costRate').textContent = 'across ' + list.length + ' sessions';
    document.getElementById('totalTools').textContent = formatNumber(totalTools);
    document.getElementById('toolErrors').textContent = totalErrs + ' errors';

    const errEl = document.getElementById('errorRate');
    errEl.textContent = errorRate.toFixed(1) + '%';
    errEl.className = 'value ' + (errorRate > 25 ? 'red' : errorRate > 10 ? 'orange' : 'green');
  }

  function renderToolChart() {
    const toolCounts = {};
    Object.values(sessions).forEach(s => {
      const tc = s.tool_call_counts || {};
      Object.keys(tc).forEach(name => {
        toolCounts[name] = (toolCounts[name] || 0) + tc[name];
      });
    });

    const sorted = Object.entries(toolCounts).sort((a, b) => b[1] - a[1]).slice(0, 12);
    if (sorted.length === 0) {
      document.getElementById('toolChart').innerHTML = '<div class="empty-state">No tool data yet</div>';
      return;
    }

    const maxCount = sorted[0][1];
    let html = '';
    sorted.forEach(([name, count]) => {
      const pct = Math.max(1, (count / maxCount) * 100);
      html += '<div class="tool-bar-row">' +
        '<div class="tool-bar-name" title="' + name + '">' + truncate(name, 18) + '</div>' +
        '<div class="tool-bar-track"><div class="tool-bar-fill" style="width:' + pct + '%"></div></div>' +
        '<div class="tool-bar-count">' + formatNumber(count) + '</div>' +
        '</div>';
    });
    document.getElementById('toolChart').innerHTML = html;
  }

  function renderTimeline() {
    const list = Object.values(sessions).filter(s => s.first_timestamp && s.last_timestamp);
    if (list.length === 0) {
      document.getElementById('timeline').innerHTML = '<div class="empty-state">Waiting for session data...</div>';
      return;
    }

    // Find global time range
    let globalStart = Infinity, globalEnd = -Infinity;
    list.forEach(s => {
      const st = new Date(s.first_timestamp).getTime();
      const en = new Date(s.last_timestamp).getTime();
      if (st < globalStart) globalStart = st;
      if (en > globalEnd) globalEnd = en;
    });

    // Extend end to now if there are active sessions
    const now = Date.now();
    if (now > globalEnd) globalEnd = now;

    const range = globalEnd - globalStart || 1;

    // Sort by start time, show up to 15
    list.sort((a, b) => new Date(a.first_timestamp).getTime() - new Date(b.first_timestamp).getTime());
    const shown = list.slice(-15);

    let html = '';
    shown.forEach(s => {
      const st = new Date(s.first_timestamp).getTime();
      const en = new Date(s.last_timestamp).getTime();
      const left = ((st - globalStart) / range * 100).toFixed(2);
      const width = Math.max(0.5, ((en - st) / range * 100));
      const label = s.title || s.session_id.substring(0, 8);
      const cls = s.is_active ? 'active' : '';

      html += '<div class="timeline-row">' +
        '<div class="timeline-label" title="' + (s.title || s.session_id) + '">' + truncate(label, 10) + '</div>' +
        '<div class="timeline-track">' +
        '<div class="timeline-bar ' + cls + '" style="left:' + left + '%;width:' + width.toFixed(2) + '%"></div>' +
        '</div></div>';
    });
    document.getElementById('timeline').innerHTML = html;
  }

  function renderSessionTable() {
    const list = Object.values(sessions);
    list.sort((a, b) => {
      // Active first, then by last_timestamp desc
      if (a.is_active !== b.is_active) return b.is_active ? 1 : -1;
      const ta = a.last_timestamp ? new Date(a.last_timestamp).getTime() : 0;
      const tb = b.last_timestamp ? new Date(b.last_timestamp).getTime() : 0;
      return tb - ta;
    });

    if (list.length === 0) {
      document.getElementById('sessionTableBody').innerHTML =
        '<tr><td colspan="10" class="empty-state">No sessions found</td></tr>';
      return;
    }

    let html = '';
    list.forEach(s => {
      const u = s.total_usage || {};
      const totalTok = (u.input_tokens || 0) + (u.output_tokens || 0) +
        (u.cache_creation_input_tokens || 0) + (u.cache_read_input_tokens || 0);
      const statusBadge = s.is_active
        ? '<span class="badge badge-active">ACTIVE</span>'
        : '<span class="badge badge-idle">idle</span>';
      const title = s.title || s.session_id.substring(0, 12) + '...';
      const model = s.model ? truncate(s.model.replace('Vendor2/', ''), 24) : '--';

      html += '<tr>' +
        '<td>' + statusBadge + '</td>' +
        '<td title="' + s.session_id + '">' + truncate(title, 30) + '</td>' +
        '<td class="mono">' + truncate(s.project_dir, 20) + '</td>' +
        '<td class="mono">' + model + '</td>' +
        '<td class="mono">' + formatNumber(totalTok) + '</td>' +
        '<td class="mono cost">' + formatCost(s.estimated_cost_usd) + '</td>' +
        '<td class="mono">' + (s.total_tool_calls || 0) + '</td>' +
        '<td class="mono' + (s.tool_errors > 0 ? ' cost' : '') + '">' + (s.tool_errors || 0) + '</td>' +
        '<td class="mono">' + formatDuration(s.duration_seconds) + '</td>' +
        '<td class="mono">' + timeAgo(s.last_timestamp) + '</td>' +
        '</tr>';
    });
    document.getElementById('sessionTableBody').innerHTML = html;
  }

  function renderAlerts() {
    if (alerts.length === 0) {
      document.getElementById('alertsPanel').innerHTML = '<div class="empty-state">No alerts</div>';
      return;
    }

    let html = '';
    alerts.slice().reverse().slice(0, 50).forEach(a => {
      const iconCls = a.severity === 'error' ? 'error' : 'warning';
      const icon = a.severity === 'error' ? '!' : '!';
      const time = a.timestamp ? new Date(a.timestamp).toLocaleTimeString() : '';

      html += '<div class="alert-item">' +
        '<div class="alert-icon ' + iconCls + '">' + icon + '</div>' +
        '<div style="flex:1">' +
        '<div>' + a.message + '</div>' +
        '<div class="alert-time">' + time + '</div>' +
        '</div></div>';
    });
    document.getElementById('alertsPanel').innerHTML = html;
  }

  function renderAll() {
    renderSummary();
    renderToolChart();
    renderTimeline();
    renderSessionTable();
    renderAlerts();
  }

  // --- Toast notifications ---
  function showToast(message, type) {
    const container = document.getElementById('toastContainer');
    const toast = document.createElement('div');
    toast.className = 'toast' + (type === 'alert' ? ' alert-toast' : '');
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => { toast.remove(); }, 5000);
  }

  // --- WebSocket ---
  function connectWS() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = proto + '//' + location.host + '/ws';
    ws = new WebSocket(url);

    ws.onopen = function() {
      document.getElementById('wsDot').classList.add('connected');
      document.getElementById('wsStatus').textContent = 'Connected';
      if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    };

    ws.onclose = function() {
      document.getElementById('wsDot').classList.remove('connected');
      document.getElementById('wsStatus').textContent = 'Disconnected';
      reconnectTimer = setTimeout(connectWS, WS_RECONNECT_DELAY);
    };

    ws.onerror = function() {
      ws.close();
    };

    ws.onmessage = function(evt) {
      try {
        const data = JSON.parse(evt.data);
        handleWSMessage(data);
      } catch(e) {}
    };

    // Keepalive ping
    setInterval(function() {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({type: 'ping'}));
      }
    }, 30000);
  }

  function handleWSMessage(data) {
    switch(data.event) {
      case 'initial_state':
        sessions = {};
        (data.sessions || []).forEach(s => { sessions[s.session_id] = s; });
        alerts = data.alerts || [];
        renderAll();
        break;

      case 'session_update':
        if (data.session) {
          sessions[data.session.session_id] = data.session;
          renderAll();
        }
        break;

      case 'new_session':
        if (data.session) {
          sessions[data.session.session_id] = data.session;
          showToast('New session: ' + (data.session.title || data.session.session_id.substring(0, 12)), 'info');
          renderAll();
        }
        break;

      case 'alert':
        if (data.alert) {
          alerts.push(data.alert);
          showToast(data.alert.message, 'alert');
          renderAlerts();
        }
        break;

      case 'pong':
        break;
    }
  }

  // --- Export ---
  window.exportJSON = function() {
    window.open('/api/export/json', '_blank');
  };

  window.exportCSV = function() {
    window.open('/api/export/csv', '_blank');
  };

  // --- Periodic refresh for time-dependent displays ---
  setInterval(function() {
    renderSessionTable();
    renderTimeline();
  }, 10000);

  // --- Fetch summary for wsClients count ---
  async function fetchSummary() {
    try {
      const resp = await fetch('/api/summary');
      const data = await resp.json();
      document.getElementById('wsClients').textContent = data.ws_clients || 0;
    } catch(e) {}
  }

  setInterval(fetchSummary, 15000);

  // --- Init ---
  connectWS();
  fetchSummary();

})();
</script>
</body>
</html>"""
