import argparse
import sys
from datetime import datetime
from pathlib import Path

from live_recorder_windows.runtime import Target
from live_recorder_windows.twitcasting import LiveGrant, probe_live


def main() -> int:
    parser = argparse.ArgumentParser(description="Explicitly authorized, single-target TwitCasting probe.")
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--account", required=True)
    parser.add_argument("--expires", required=True, type=datetime.fromisoformat)
    parser.add_argument("--duration", required=True, type=int)
    parser.add_argument("--api-requests", required=True, type=int)
    parser.add_argument("--confirmed-shared-budget", required=True, action="store_true")
    args = parser.parse_args()
    if args.expires.tzinfo is None:
        parser.error("--expires requires a timezone")
    try:
        session, media = probe_live(Target.resolve(args.project_root), LiveGrant(
            args.account, args.expires.timestamp(), args.api_requests, args.duration, args.confirmed_shared_budget,
        ))
    except Exception as exc:
        print(f"取得保留: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"{session}: {'媒体確定' if media else '媒体保留'}")
    return int(media is None)


if __name__ == "__main__":
    raise SystemExit(main())
