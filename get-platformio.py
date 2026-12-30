# Copyright (c) 2014-present PlatformIO <contact@platformio.org>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Install, upgrade and check PlatformIO Core.

    get-platformio.py            make Core ready: install it, or repair it
    get-platformio.py upgrade    build a clean new environment with the newest Core
    get-platformio.py status     show the state; changes nothing

Everything lives in one folder, ~/.platformio. Remove it to remove PlatformIO.

This file is the source itself. It uses only the standard library and must stay
readable for Python 3.6.
"""

import argparse
import json
import os
import re
import subprocess
import sys

VERSION = "2.0.0"
IS_WINDOWS = os.name == "nt"
HELP_URL = "https://go.piolabs.com/install/"

EXIT_READY = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_NOT_READY = 3

USAGE = """get-platformio.py [upgrade | status] [options]

commands:
  (none)                make PlatformIO Core ready: install it, or repair it
  upgrade               build a clean new environment with the newest Core
  status                show the state; changes nothing"""

# Commands and options of version 1.x
OLD_USAGE = {
    "check",
    "pack",
    "--auto-upgrade",
    "--dev",
    "--dump-state",
    "--global",
    "--ignore-python",
    "--no-auto-upgrade",
    "--no-shutdown-piohome",
    "--pypi-index-url",
    "--shutdown-piohome",
    "--version-spec",
}
OLD_USAGE_ANSWER = (
    "%s belongs to version 1.x. Use: get-platformio.py status --json, or version 1.2.2 "
    "at https://raw.githubusercontent.com/platformio/platformio-core-installer/v1.2.2/"
    "get-platformio.py"
)

# Runs inside the environment of Core
STATE_CODE = (
    "import json, platform, platformio;"
    "print(json.dumps([platformio.__version__, platform.python_version()]))"
)


class InstallerError(Exception):
    """A failure that the user can understand, with one next step"""

    def __init__(self, code, message, hint):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


# Command line


def usage_error(message):
    say("error: " + message, sys.stderr)
    sys.exit(EXIT_USAGE)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="get-platformio.py", usage=USAGE, allow_abbrev=False
    )
    parser.error = usage_error
    parser.add_argument("--python", metavar="PATH", help="the Python for Core")
    parser.add_argument(
        "--core-version",
        metavar="VERSION",
        help="an exact version of Core, or 'dev' for the development version",
    )
    parser.add_argument(
        "--json", action="store_true", help="print one JSON object on stdout"
    )
    parser.add_argument(
        "--verbose", action="store_true", help="show the output of pip on stderr"
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + VERSION)

    # argparse finds an optional command only before the options, so look for it here
    args, words = parser.parse_known_args(argv)
    for word in words:
        if word.split("=")[0] in OLD_USAGE:
            usage_error(OLD_USAGE_ANSWER % word.split("=")[0])
    args.command = "install"
    if words and words[0] in ("upgrade", "status"):
        args.command = words.pop(0)
    if words:
        usage_error("unknown argument: %r. See --help" % words[0])

    if args.command == "status" and (args.python, args.core_version) != (None, None):
        usage_error("status does not use --python and --core-version")
    if args.python == "":
        usage_error("--python needs a path")
    if args.core_version is not None and not re.match(
        r"(dev|\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?)\Z", args.core_version
    ):
        usage_error(
            "--core-version needs an exact version like 7.0.0, or dev, not %r"
            % args.core_version
        )
    return args


# Folders


def get_core_dir():
    path = os.environ.get("PLATFORMIO_CORE_DIR") or os.path.join("~", ".platformio")
    return os.path.abspath(expand_home(path))


def expand_home(path):
    # Before Python 3.8, expanduser() on Windows prefers HOME. Core uses USERPROFILE.
    if IS_WINDOWS and path.startswith("~") and "USERPROFILE" in os.environ:
        return os.environ["USERPROFILE"] + path[1:]
    return os.path.expanduser(path)


def get_penv_dir(core_dir):
    return os.path.join(core_dir, "penv")


def get_bin_dir(penv_dir):
    return os.path.join(penv_dir, "Scripts" if IS_WINDOWS else "bin")


def get_program(penv_dir, name):
    return os.path.join(get_bin_dir(penv_dir), name + (".exe" if IS_WINDOWS else ""))


# State of Core


def run_in_penv(penv_dir, *args):
    """Return the output of the Python in penv, or None when it fails.

    -I keeps away the code in the working folder and in PYTHONPATH, -B writes no
    files with byte code.
    """
    try:
        return subprocess.run(
            [get_program(penv_dir, "python"), "-I", "-B"] + list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None


def core_starts(penv_dir):
    return run_in_penv(penv_dir, "-m", "platformio", "--version") is not None


def is_finished(penv_dir):
    """The installer writes state.json last, so without it penv is only a part"""
    try:
        with open(os.path.join(penv_dir, "state.json"), encoding="utf-8") as fp:
            return isinstance(json.load(fp), dict)
    except (OSError, ValueError):
        return False


def read_state(core_dir, start_core):
    """Describe Core, with all fields of the JSON object.

    The fast check imports the package. It does not see a missing dependency, so
    start Core before a decision that depends on it.
    """
    penv_dir = get_penv_dir(core_dir)
    python_exe = get_program(penv_dir, "python")
    state = {
        "schema": 1,
        "status": "broken",
        "command": [python_exe, "-m", "platformio"],
        "core_version": None,
        "core_dir": core_dir,
        "penv_dir": penv_dir,
        "penv_bin_dir": get_bin_dir(penv_dir),
        "python_exe": python_exe,
        "python_version": None,
        "installer_version": VERSION,
        "warning": None,
        "error": None,
    }
    if not os.path.lexists(penv_dir) and not os.path.lexists(penv_dir + ".old"):
        state["status"] = "missing"
        return state
    if not is_finished(penv_dir):
        return state
    output = run_in_penv(penv_dir, "-c", STATE_CODE)
    if output is None or (start_core and not core_starts(penv_dir)):
        return state
    try:
        versions = json.loads(output)
    except ValueError:
        return state
    state["core_version"], state["python_version"] = versions
    state["status"] = "ready"
    return state


# Commands


def show_status(core_dir):
    state = read_state(core_dir, start_core=False)
    if state["status"] == "ready":
        pio = get_program(state["penv_dir"], "pio")
        return state, [ready_line(state), "Run it with: " + pio]
    if state["status"] == "missing":
        return state, [
            "PlatformIO Core is not installed in " + core_dir,
            "To install it: get-platformio.py",
        ]
    return state, [
        "PlatformIO Core is broken in " + state["penv_dir"],
        "To repair it: get-platformio.py",
    ]


def make_ready(core_dir, args):
    state = read_state(core_dir, start_core=True)
    if (
        args.command == "install"
        and state["status"] == "ready"
        and args.python is None
        and args.core_version is None
    ):
        return state, [ready_line(state), "To upgrade: get-platformio.py upgrade"]
    replace_penv(core_dir, args)
    state = read_state(core_dir, start_core=True)
    pio = get_program(state["penv_dir"], "pio")
    return state, [ready_line(state), "Run it with: " + pio]


def replace_penv(core_dir, args):
    raise InstallerError(
        "internal", "this version cannot install PlatformIO Core yet", "Wait for it."
    )


# Output


def say(text, stream):
    """Print a line. Escape the letters that the console cannot show."""
    encoding = getattr(stream, "encoding", None) or "ascii"
    print(text.encode(encoding, "backslashreplace").decode(encoding), file=stream)


def ready_line(state):
    return "PlatformIO Core %s is ready." % state["core_version"]


def describe_failure(state):
    """The state of Core after a failure, in one line"""
    if state["status"] == "ready":
        return (
            "PlatformIO Core %s still works. Nothing changed." % state["core_version"]
        )
    if state["status"] == "missing":
        return "PlatformIO Core is not installed."
    return "PlatformIO Core does not work."


def run_command(core_dir, args):
    """Return the state, the lines for the user and the exit code"""
    try:
        if args.command == "status":
            state, lines = show_status(core_dir)
            ready = state["status"] == "ready"
            return state, lines, EXIT_READY if ready else EXIT_NOT_READY
        state, lines = make_ready(core_dir, args)
        return state, lines, EXIT_READY
    except InstallerError as exc:
        error = exc
    except KeyboardInterrupt:
        error = InstallerError("cancelled", "stopped by the user", "Run it again.")
    except Exception as exc:  # pylint: disable=broad-except
        error = InstallerError(
            "internal", "%s: %s" % (type(exc).__name__, exc), "Open the help page."
        )
    state = read_state(core_dir, start_core=True)
    state["error"] = {
        "code": error.code,
        "message": error.message,
        "hint": error.hint,
        "help": HELP_URL + error.code,
    }
    say("error: %s (%s)" % (error.message, error.code), sys.stderr)
    say(describe_failure(state), sys.stderr)
    say("Next: " + error.hint, sys.stderr)
    say("Help: " + HELP_URL + error.code, sys.stderr)
    return state, [], EXIT_FAILED


def main(argv):
    args = parse_args(argv)
    state, lines, exit_code = run_command(get_core_dir(), args)
    if args.json:
        lines = [json.dumps(state)]
    for line in lines:
        say(line, sys.stdout)
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
