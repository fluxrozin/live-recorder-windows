import tomllib
from importlib.metadata import version
from pathlib import Path


def _authored_version() -> str:
    # インストールメタデータは PEP 440 で 0.1.0a3 に正規化されるため、画面と API は pyproject.toml の表記を使う。
    for parent in Path(__file__).resolve().parents:
        pyproject = parent / "pyproject.toml"
        if pyproject.is_file() and (parent / "src" / "live_recorder_windows").is_dir():
            with pyproject.open("rb") as handle:
                return str(tomllib.load(handle)["project"]["version"])
    return version("live-recorder-windows")


__version__ = _authored_version()


def hello() -> str:
    return "Hello from live-recorder-windows!"
