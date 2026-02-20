<h1 align="center">
  <br>
  <img src="https://img.shields.io/badge/C-monitor-blue?style=for-the-badge&labelColor=0d1117&color=58a6ff" alt="Claude Code Monitor">
  <br>
  Claude Code Monitor
  <br>
</h1>

<p align="center">
  <strong>Real-time monitoring dashboard for your Claude Code sessions</strong>
  <br>
  Know exactly where your tokens go. Track costs, tool usage, and errors across every session.
</p>

<p align="center">
  <a href="https://pypi.org/project/claude-code-monitor/"><img src="https://img.shields.io/pypi/v/claude-code-monitor?color=58a6ff&style=flat-square" alt="PyPI"></a>
  <a href="https://pypi.org/project/claude-code-monitor/"><img src="https://img.shields.io/pypi/pyversions/claude-code-monitor?color=3fb950&style=flat-square" alt="Python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/hzt/claude-code-monitor?color=bc8cff&style=flat-square" alt="License"></a>
</p>

---

## Screenshot

```
 +----------------------------------------------------------------------------------+
 |  [C] Claude Code Monitor                          [*] Connected   [JSON] [CSV]   |
 +----------------------------------------------------------------------------------+
 |                                                                                  |
 |  +------------+  +------------+  +------------+  +--------+  +-------+  +-----+  |
 |  | Active     |  | Tokens     |  | Cost       |  | Tools  |  | Error |  | WS  |  |
 |  |    2       |  |   1.2M     |  |  $0.34     |  |  847   |  | 2.1%  |  |  3  |  |
 |  | 14 total   |  | 89K/1.1M   |  | 14 sess.   |  | 12 err |  |       |  |     |  |
 |  +------------+  +------------+  +------------+  +--------+  +-------+  +-----+  |
 |                                                                                  |
 |  Session Timeline               Tool Usage                                      |
 |  +----------------------------+ +--------------------------------------------+   |
 |  | refactor  [====      ]     | | Bash           [========================] 312 ||
 |  | api-work  [  ====    ]     | | Read           [=================]        198 ||
 |  | debug     [      ====] *  | | Edit           [===========]              124 ||
 |  | tests     [    ==    ]     | | Grep           [=========]               102 ||
 |  +----------------------------+ | Write          [======]                    67 ||
 |                                 | Glob           [====]                     43 ||
 |                                 +--------------------------------------------+   |
 |  Sessions                                                                        |
 |  +--------------------------------------------------------------------------+    |
 |  | Status | Title       | Project  | Model      | Tokens | Cost   | Tools  |    |
 |  |--------|-------------|----------|------------|--------|--------|--------|    |
 |  | ACTIVE | debug-api   | -share   | opus-4-5   | 234K   | $0.12  |   89   |    |
 |  | ACTIVE | refactor    | -root    | opus-4-5   | 891K   | $0.18  |  312   |    |
 |  | idle   | setup-nginx | -root    | opus-4-5   | 45K    | $0.02  |   23   |    |
 |  +--------------------------------------------------------------------------+    |
 +----------------------------------------------------------------------------------+
```

## Why?

If you use Claude Code extensively, you know the feeling:

- **"How much have I spent today?"** -- No easy way to see cumulative token costs across sessions
- **"Which tools are failing?"** -- Tool errors silently pile up, wasting tokens on retries
- **"Is my session still running?"** -- Tab away for 5 minutes, come back wondering
- **"What did that session do?"** -- Session history is opaque JSONL files

**Claude Code Monitor** watches your session files in real-time and gives you a live dashboard with all the metrics you care about. Zero config -- just run it.

## Quick Start

```bash
# Install
pip install claude-code-monitor

# Run (opens dashboard at http://localhost:9876)
ccmonitor

# Or with Python module syntax
python -m claude_code_monitor
```

That's it. Open `http://localhost:9876` in your browser.

## Features

| Feature | Description |
|---------|------------|
| **Live session monitoring** | Watches `~/.claude/projects/` and updates in real-time via WebSocket |
| **Token tracking** | Input, output, cache creation, cache read tokens per session and cumulative |
| **Cost estimation** | Per-session and total cost using Anthropic pricing |
| **Tool analytics** | Which tools are used most, success/failure rates, error details |
| **Session timeline** | Visual timeline showing when sessions were active |
| **Multi-instance** | Monitor multiple Claude Code instances simultaneously |
| **Alert system** | Configurable thresholds for cost and error rate |
| **Export** | Download session data as JSON or CSV |
| **REST API** | Full API for integration with other tools |
| **WebSocket** | Real-time push updates to connected clients |
| **Zero config** | Works out of the box with default Claude Code paths |
| **Single file dashboard** | Embedded HTML/CSS/JS -- no frontend build step |

## CLI Usage

```bash
# Start the dashboard (default)
ccmonitor serve

# Custom port and host
ccmonitor serve --port 8080 --host 127.0.0.1

# Watch additional directories
ccmonitor serve --watch-dirs ~/.claude/projects/ /other/sessions/

# Set alert thresholds
ccmonitor serve --cost-threshold 2.0 --error-rate-threshold 0.1

# Parse sessions to JSON
ccmonitor parse -d ~/.claude/projects/
ccmonitor parse -f ~/.claude/projects/-root/session-id.jsonl

# Quick summary in terminal
ccmonitor summary
```

### `ccmonitor summary` output

```
============================================================
  Claude Code Session Summary
============================================================
  Total sessions:     14
  Active sessions:    2
  Input tokens:       45,230
  Output tokens:      1,123,456
  Cache create:       892,100
  Cache read:         234,500
  Total tokens:       2,295,286
  Estimated cost:     $0.3412
  Tool calls:         847
  Tool errors:        12
  Error rate:         1.4%
============================================================

  Top sessions by cost:
    1. refactor-api                   $0.1832  (891,234 tok)
    2. debug-websocket                $0.0921  (412,100 tok)
    3. setup-nginx                    $0.0234  (98,430 tok)

  Tool usage:
    Bash                              312
    Read                              198
    Edit                              124
    Grep                              102
    Write                             67
    Glob                              43
```

## REST API

All endpoints return JSON.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/sessions` | List all sessions (add `?active=true` for active only) |
| `GET` | `/api/sessions/{id}` | Single session detail |
| `GET` | `/api/sessions/{id}/messages` | Messages for a session (`?limit=100&offset=0`) |
| `GET` | `/api/summary` | Aggregate dashboard summary |
| `GET` | `/api/alerts` | Recent alerts |
| `POST` | `/api/alerts/configure` | Update alert thresholds (JSON body) |
| `DELETE` | `/api/alerts` | Clear all alerts |
| `GET` | `/api/export/json` | Download all session data as JSON |
| `GET` | `/api/export/csv` | Download session summary as CSV |
| `GET` | `/api/health` | Health check |
| `WS` | `/ws` | WebSocket for real-time updates |

### WebSocket Events

Connect to `ws://localhost:9876/ws` to receive:

```json
{"event": "initial_state", "sessions": [...], "alerts": [...]}
{"event": "session_update", "session": {...}, "new_message_count": 5}
{"event": "new_session", "session": {...}}
{"event": "alert", "alert": {"type": "cost_threshold", "message": "..."}}
```

## Architecture

```
                          +-------------------+
    ~/.claude/projects/   |  SessionWatcher   |  (polling thread)
    +------------------+  |                   |
    | session1.jsonl   +-->  scan_once()      |
    | session2.jsonl   |  |  incremental read |
    | session3.jsonl   |  |  parse new lines  |
    +------------------+  +--------+----------+
                                   |
                           callbacks (thread-safe)
                                   |
                          +--------v----------+
                          | ClaudeCodeMonitor |  (orchestrator)
                          |                   |
                          |  asyncio bridge   |
                          +--------+----------+
                                   |
                          +--------v----------+
                          | DashboardServer   |
                          |                   |
                          | HTTP  /api/*      |
                          | WS    /ws         |
                          | HTML  / (embedded)|
                          +--------+----------+
                                   |
                          +--------v----------+
                          |    Browser(s)     |
                          |  WebSocket client |
                          |  Live dashboard   |
                          +-------------------+
```

### How It Works

1. **SessionWatcher** polls `~/.claude/projects/` every 2 seconds for new/modified `.jsonl` files
2. **SessionParser** incrementally reads only new bytes from changed files (efficient for large sessions)
3. Parsed data flows through thread-safe callbacks to the **DashboardServer**
4. The dashboard pushes updates to all connected browsers via **WebSocket**
5. The embedded HTML dashboard renders everything client-side -- no framework, no build step

### JSONL Format

Claude Code stores session data as JSONL with these record types:

| Type | Description |
|------|-------------|
| `assistant` | Model responses with token usage, tool calls, and text content |
| `user` | User messages and tool results (including errors) |
| `progress` | Hook and tool progress events |
| `system` | System events (stop hooks, etc.) |
| `file-history-snapshot` | File backup tracking |
| `custom-title` | User-assigned session title |

## Programmatic Usage

```python
from claude_code_monitor import ClaudeCodeMonitor, SessionParser

# Quick parse
parser = SessionParser()
sessions = parser.parse_directory("~/.claude/projects/")
for s in sessions:
    print(f"{s.title or s.session_id}: ${s.estimated_cost_usd:.4f}")

# Full monitor
monitor = ClaudeCodeMonitor(port=9876)
monitor.run()  # blocking
```

## Configuration

| Environment / Flag | Default | Description |
|--------------------|---------|-------------|
| `--host` | `0.0.0.0` | Dashboard bind address |
| `--port` | `9876` | Dashboard port |
| `--watch-dirs` | `~/.claude/projects/` | Directories to monitor |
| `--poll-interval` | `2.0` | File system poll interval (seconds) |
| `--cost-threshold` | `5.0` | Per-session cost alert threshold (USD) |
| `--error-rate-threshold` | `0.25` | Tool error rate alert threshold |

## Requirements

- Python 3.10+
- `aiohttp` (the only external dependency)
- Claude Code installed (for session data to exist)

## Contributing

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes
4. Push to the branch
5. Open a Pull Request

## License

[MIT](LICENSE)
