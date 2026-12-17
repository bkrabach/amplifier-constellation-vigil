"""Native user-service rendering, shared by the installers and their no-effects previews."""

from __future__ import annotations

import argparse
import plistlib
from pathlib import Path
from xml.sax.saxutils import escape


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


def windows_task_xml(home: Path, slug: str, *, user_id: str | None = None) -> bytes:
    """Per-user Windows Scheduled Task XML (LogonTrigger + RestartOnFailure, no admin needed)."""
    vigil_exe = escape(str(home / "venv" / "Scripts" / "vigil.exe"))
    home_str = escape(str(home))
    args = escape(f'--home "{home}" serve')
    desc = escape(f"Vigil daemon for {slug}")
    user_block = f"\n      <UserId>{escape(user_id)}</UserId>" if user_id else ""
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{desc}</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>{user_block}
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">{user_block}
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{vigil_exe}</Command>
      <Arguments>{args}</Arguments>
      <WorkingDirectory>{home_str}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""
    return xml.encode("utf-16")


def main() -> None:
    import sys

    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--slug", required=True)
    parser.add_argument("--platform", choices=("macos", "windows"), default="macos")
    parser.add_argument("--user", default=None, help="Windows DOMAIN\\User for LogonTrigger/Principal")
    parser.add_argument("--output", type=Path, default=None, help="Write exact rendered bytes to this file")
    args = parser.parse_args()
    data = windows_task_xml(args.home, args.slug, user_id=args.user) if args.platform == "windows" else launch_agent(args.home, args.slug)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(data)
    else:
        sys.stdout.buffer.write(data)


if __name__ == "__main__":
    main()
