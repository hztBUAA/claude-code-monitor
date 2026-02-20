"""Command-line interface for Claude Code Monitor."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

from claude_code_monitor import __version__


def _default_watch_dir() -> str:
    return os.path.expanduser("~/.claude/projects")


def cmd_serve(args: argparse.Namespace) -> None:
    """Start the monitoring dashboard server."""
    from claude_code_monitor.monitor import ClaudeCodeMonitor

    watch_dirs = args.watch_dirs or [_default_watch_dir()]
    monitor = ClaudeCodeMonitor(
        watch_dirs=watch_dirs,
        host=args.host,
        port=args.port,
        poll_interval=args.poll_interval,
        cost_threshold=args.cost_threshold,
        error_rate_threshold=args.error_rate_threshold,
    )
    monitor.run()


def cmd_parse(args: argparse.Namespace) -> None:
    """Parse session files and output JSON."""
    from claude_code_monitor.parser import SessionParser

    parser = SessionParser()

    if args.file:
        session = parser.parse_file(args.file, include_messages=args.include_messages)
        output = session.to_dict()
        if args.include_messages:
            output["messages"] = [m.to_dict() for m in session.messages]
    else:
        dirpath = args.directory or _default_watch_dir()
        sessions = parser.parse_directory(dirpath, include_messages=False)
        output = [s.to_summary_dict() for s in sessions]

    if args.output:
        with open(args.output, "w") as f:
            json.dump(output, f, indent=2)
        print(f"Written to {args.output}")
    else:
        print(json.dumps(output, indent=2))


def cmd_summary(args: argparse.Namespace) -> None:
    """Print a quick summary of all sessions."""
    from claude_code_monitor.parser import SessionParser

    parser = SessionParser()
    dirpath = args.directory or _default_watch_dir()
    sessions = parser.parse_directory(dirpath, include_messages=False)

    if not sessions:
        print("No sessions found.")
        return

    total_cost = sum(s.estimated_cost_usd for s in sessions)
    total_input = sum(s.total_usage.input_tokens for s in sessions)
    total_output = sum(s.total_usage.output_tokens for s in sessions)
    total_cache_c = sum(s.total_usage.cache_creation_input_tokens for s in sessions)
    total_cache_r = sum(s.total_usage.cache_read_input_tokens for s in sessions)
    total_tools = sum(s.total_tool_calls for s in sessions)
    total_errors = sum(s.tool_errors for s in sessions)
    active = [s for s in sessions if s.is_active]

    print("=" * 60)
    print("  Claude Code Session Summary")
    print("=" * 60)
    print(f"  Total sessions:     {len(sessions)}")
    print(f"  Active sessions:    {len(active)}")
    print(f"  Input tokens:       {total_input:,}")
    print(f"  Output tokens:      {total_output:,}")
    print(f"  Cache create:       {total_cache_c:,}")
    print(f"  Cache read:         {total_cache_r:,}")
    print(f"  Total tokens:       {total_input + total_output + total_cache_c + total_cache_r:,}")
    print(f"  Estimated cost:     ${total_cost:.4f}")
    print(f"  Tool calls:         {total_tools:,}")
    print(f"  Tool errors:        {total_errors:,}")
    if total_tools > 0:
        print(f"  Error rate:         {total_errors / total_tools:.1%}")
    print("=" * 60)

    # Top 5 sessions by cost
    if sessions:
        print("\n  Top sessions by cost:")
        top = sorted(sessions, key=lambda s: s.estimated_cost_usd, reverse=True)[:5]
        for i, s in enumerate(top, 1):
            title = s.title or s.session_id[:12]
            print(f"    {i}. {title:<30s}  ${s.estimated_cost_usd:.4f}  ({s.total_usage.total:,} tok)")

    # Tool usage
    tool_counts: dict[str, int] = {}
    for s in sessions:
        for name, count in s.tool_call_counts.items():
            tool_counts[name] = tool_counts.get(name, 0) + count
    if tool_counts:
        print("\n  Tool usage:")
        for name, count in sorted(tool_counts.items(), key=lambda x: -x[1])[:10]:
            print(f"    {name:<30s}  {count:,}")

    print()


def main(argv: Optional[List[str]] = None) -> None:
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="ccmonitor",
        description="Real-time monitoring dashboard for Claude Code sessions",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # serve
    serve_parser = subparsers.add_parser("serve", help="Start the monitoring dashboard")
    serve_parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    serve_parser.add_argument("--port", type=int, default=9876, help="Listen port (default: 9876)")
    serve_parser.add_argument(
        "--watch-dirs", nargs="+", metavar="DIR",
        help="Directories to watch (default: ~/.claude/projects/)",
    )
    serve_parser.add_argument("--poll-interval", type=float, default=2.0, help="Poll interval in seconds (default: 2)")
    serve_parser.add_argument(
        "--cost-threshold", type=float, default=5.0,
        help="Cost alert threshold per session in USD (default: 5.0)",
    )
    serve_parser.add_argument(
        "--error-rate-threshold", type=float, default=0.25,
        help="Tool error rate alert threshold (default: 0.25)",
    )
    serve_parser.set_defaults(func=cmd_serve)

    # parse
    parse_parser = subparsers.add_parser("parse", help="Parse session files to JSON")
    parse_parser.add_argument("-f", "--file", help="Single JSONL file to parse")
    parse_parser.add_argument("-d", "--directory", help="Directory to scan for JSONL files")
    parse_parser.add_argument("-o", "--output", help="Output file path (default: stdout)")
    parse_parser.add_argument("--include-messages", action="store_true", help="Include individual messages")
    parse_parser.set_defaults(func=cmd_parse)

    # summary
    summary_parser = subparsers.add_parser("summary", help="Print a quick summary")
    summary_parser.add_argument("-d", "--directory", help="Directory to scan (default: ~/.claude/projects/)")
    summary_parser.set_defaults(func=cmd_summary)

    args = parser.parse_args(argv)

    if not args.command:
        # Default to serve
        args.command = "serve"
        args.host = "0.0.0.0"
        args.port = 9876
        args.watch_dirs = None
        args.poll_interval = 2.0
        args.cost_threshold = 5.0
        args.error_rate_threshold = 0.25
        args.func = cmd_serve

    args.func(args)


if __name__ == "__main__":
    main()
