"""Install pinned tooling and the locked development environment inside this repository."""

import argparse
import subprocess
import sys
import venv
from pathlib import Path

from _managed_python import managed_python
from _support import (
    ROOT,
    UV_VERSION,
    configure_process_environment,
    executable,
    require_supported_python,
    run,
)

# Reviewed wheel/hash from the Python security notice and PyPI release metadata:
# https://discuss.python.org/t/109576
# https://pypi.org/pypi/pip/26.3/json
# Python's ensurepip may seed an older pip with compromised CA trust. Its first
# download must verify this independent hash before installing or executing code.
PIP_BOOTSTRAP = (
    "pip @ https://files.pythonhosted.org/packages/07/25/"
    "ee8c38ae72d66b844ce8eb9711ba905dba21ca1a8a0c960057c41cd23337/"
    "pip-26.3-py3-none-any.whl"
    "#sha256=f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13"
)


def check_existing(python: Path) -> None:
    if python.is_file():
        result = subprocess.run(
            [python, "-E", "-s", "-S", "-B", __file__, "--check-runtime"], check=False
        )
        if result.returncode:
            raise RuntimeError(
                f"Cannot reuse {python}. Close Loan Tape and move the old .tools and .venv "
                "directories aside for rollback before rerunning setup."
            )


def main() -> int:
    require_supported_python()
    tools_directory = ROOT / ".tools"
    tools_python = executable(tools_directory, "python")
    check_existing(tools_python)
    check_existing(executable(ROOT / ".venv", "python"))
    configure_process_environment()
    if not tools_python.is_file():
        venv.EnvBuilder(with_pip=True).create(tools_directory)

    run(
        [
            tools_python,
            "-m",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "install",
            "--no-index",
            "--no-deps",
            "--no-cache-dir",
            "--only-binary=:all:",
            "--require-hashes",
            PIP_BOOTSTRAP,
        ]
    )
    run(
        [
            tools_python,
            "-m",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "install",
            "--no-cache-dir",
            "--index-url",
            "https://pypi.org/simple",
            "--only-binary=:all:",
            "--no-deps",
            f"uv=={UV_VERSION}",
        ]
    )
    run(
        [
            executable(tools_directory, "uv"),
            "sync",
            "--locked",
            "--python",
            sys.executable,
        ]
    )
    print("Setup complete. Run run.bat --help and check.bat on Windows.")
    return 0


if __name__ == "__main__":
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--managed-python", action="store_true")
        modes.add_argument("--check-runtime", action="store_true")
        args = parser.parse_args()
        if args.managed_python:
            python = managed_python()
            raise SystemExit(subprocess.call([python, __file__]))
        if args.check_runtime:
            require_supported_python()
            raise SystemExit(0)
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
