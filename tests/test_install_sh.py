"""Regression tests for install.sh under POSIX / macOS Bash 3.2 (`set -euo pipefail`)."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"


def _bash_bin() -> str | None:
    if sys.platform == "win32":
        return None
    if Path("/bin/bash").is_file():
        return "/bin/bash"
    return shutil.which("bash")


@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is for macOS/Linux")
def test_install_sh_syntax_and_no_unguarded_empty_identities_expansion() -> None:
    bash = _bash_bin()
    assert bash is not None
    res = subprocess.run([bash, "-n", str(INSTALL_SH)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr

    src = INSTALL_SH.read_text(encoding="utf-8")
    assert '${IDENTITIES[@]+"${IDENTITIES[@]}"}' in src
    assert 'init "${init[@]}" "${IDENTITIES[@]}"' not in src


@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is for macOS/Linux")
def test_bash32_empty_and_populated_identities_expansion() -> None:
    bash = _bash_bin()
    assert bash is not None
    script = r'''
set -euo pipefail
IDENTITIES=()
set -- "before" ${IDENTITIES[@]+"${IDENTITIES[@]}"} "after"
printf '%s\n' "$#" "$1" "$2"
IDENTITIES+=(--identity "slack:T1=U1" --identity "teams:two words")
set -- "before" ${IDENTITIES[@]+"${IDENTITIES[@]}"} "after"
printf '%s\n' "$#" "$2" "$3" "$4" "$5" "$6"
'''
    res = subprocess.run([bash, "-c", script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [
        "2",
        "before",
        "after",
        "6",
        "--identity",
        "slack:T1=U1",
        "--identity",
        "teams:two words",
        "after",
    ]
