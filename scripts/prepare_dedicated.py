import argparse
from pathlib import Path

from live_recorder_windows.runtime import prepare_dedicated


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, required=True)
    arguments = parser.parse_args()
    prepare_dedicated(Path(__file__).resolve().parents[1], arguments.root, arguments.port)


if __name__ == "__main__":
    main()
