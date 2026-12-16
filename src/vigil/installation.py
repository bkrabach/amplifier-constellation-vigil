"""Native user-service rendering, shared by the installer and its no-effects preview."""

from __future__ import annotations

import argparse
import plistlib
from pathlib import Path


def launch_agent(home: Path, slug: str, *, path: str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin") -> bytes:
    """KeepAlive belongs to the daemon, not to the Instance's short-lived ACP shim."""
    return plistlib.dumps({
        "Label": f"io.vigil.{slug}",
        "ProgramArguments": [str(home / "venv/bin/vigil"), "--home", str(home), "serve"],
        "WorkingDirectory": str(home),
        "EnvironmentVariables": {"PATH": path},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 3,
        "ExitTimeOut": 75,
        "AbandonProcessGroup": False,
        "UMask": 0o077,
        "StandardOutPath": str(home / "logs/launchd.stdout.log"),
        "StandardErrorPath": str(home / "logs/launchd.stderr.log"),
    }, sort_keys=True)


def main() -> None:
    import sys

    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--slug", required=True)
    args = parser.parse_args()
    sys.stdout.buffer.write(launch_agent(args.home, args.slug))


if __name__ == "__main__":
    main()
