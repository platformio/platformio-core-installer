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
import base64
import configparser
import contextlib
import hashlib
import html
import json
import os
import platform
import re
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request

VERSION = "2.0.0"
CORE_PYTHON = (3, 9)  # the oldest Python for Core; this file also runs on 3.6
IS_WINDOWS = os.name == "nt"
LOCK_TIMEOUT = 10 * 60
DEVELOP_URL = "https://github.com/platformio/platformio-core/archive/develop.zip"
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

# Runs with any Python that the search finds
PROBE_CODE = (
    "import json, os, struct, sys, sysconfig; from importlib.util import find_spec;"
    "print(json.dumps({"
    "'version': sys.version_info[:3],"
    "'bits': struct.calcsize('P') * 8,"
    "'platform': sysconfig.get_platform(),"
    "'executable': sys.executable,"
    "'prefix': sys.prefix,"
    "'base_prefix': sys.base_prefix,"
    "'conda': os.path.isdir(os.path.join(sys.base_prefix, 'conda-meta')),"
    "'venv': find_spec('venv') is not None,"
    "'ensurepip': find_spec('ensurepip') is not None}))"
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


# Python


def run_python(python_exe, *args):
    """Return the output of a Python, or None when it fails.

    -I keeps away the code in the working folder and in PYTHONPATH, -B writes no
    files with byte code.
    """
    try:
        return subprocess.run(
            [python_exe, "-I", "-B"] + list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None


def probe_python(python_exe):
    """Describe a Python, or return None when it does not start.

    For a Python inside a virtual environment, describe the one outside: the
    environment can be the one that the installer is going to replace.
    """
    for _ in range(5):  # an environment can be made from another environment
        try:
            info = json.loads(run_python(python_exe, "-c", PROBE_CODE) or "null")
        except ValueError:
            return None
        if info is None or info["prefix"] == info["base_prefix"]:
            return info
        python_exe = find_base_python(info)
    return None


def find_base_python(info):
    # sys._base_executable is wrong before Python 3.11, so read the configuration
    home = ""
    try:
        with open(os.path.join(info["prefix"], "pyvenv.cfg"), encoding="utf-8") as fp:
            for line in fp:
                key, _, value = line.partition("=")
                if key.strip().lower() == "home":
                    home = value.strip()
    except (OSError, ValueError):
        pass
    names = ["python%d.%d" % tuple(info["version"][:2]), "python3", "python"]
    for name in ["python.exe"] if IS_WINDOWS else names:
        if home and os.path.isfile(os.path.join(home, name)):
            return os.path.join(home, name)
    return ""


def why_unsuitable(info):
    """Say why Core cannot use this Python, or return None when it can"""
    if tuple(info["version"][:2]) < CORE_PYTHON:
        return "is Python %d.%d.%d" % tuple(info["version"])
    if info["conda"]:
        return "belongs to Conda"
    if info["platform"].startswith(("mingw", "msys")):
        return "belongs to MSYS2"
    if info["platform"].startswith("cygwin"):
        return "belongs to Cygwin"
    if info["platform"].startswith("win") and info["bits"] == 32:
        return "is a 32-bit Python"
    if not info["venv"]:
        return "has no module venv"
    return None


def is_apple_stub(path):
    """Without the Command Line Tools, this program only opens a window"""
    return (
        sys.platform == "darwin"
        and path == "/usr/bin/python3"
        and subprocess.call(
            ["/usr/bin/xcode-select", "-p"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        != 0
    )


def search_python():
    """Return the newest suitable Python in PATH, or None"""
    seen = set()
    found = []
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isabs(folder) or not os.path.isdir(folder):
            continue
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            path = os.path.join(folder, name)
            if (
                not re.match(r"python(3(\.\d+)?)?(\.exe)?\Z", name)
                or os.path.realpath(path) in seen
                or is_apple_stub(path)
            ):
                continue
            seen.add(os.path.realpath(path))
            info = probe_python(path)
            if info and not why_unsuitable(info):
                found.append(info)
    # max() returns the first one of equal versions, as PATH does
    return max(found, key=lambda info: info["version"]) if found else None


def choose_python(wished):
    """Return the Python for Core: the wished, the running, or the newest in PATH"""
    hint = (
        "install Python %d.%d or later from https://www.python.org/downloads/, "
        "or name one with --python PATH." % CORE_PYTHON
    )
    path = wished or sys.executable
    info = probe_python(path)
    reason = why_unsuitable(info) if info else "does not start"
    if reason is None:
        return info
    if wished:
        raise InstallerError("python", "%s %s" % (wished, reason), hint)
    info = search_python()
    if info is None:
        needs = "PlatformIO Core needs Python %d.%d or later" % CORE_PYTHON
        raise InstallerError("python", "%s; %s %s" % (needs, path, reason), hint)
    return info


def is_same_python(first, second):
    # On Linux, all versions can live in one folder, /usr
    return first["version"] == second["version"] and os.path.realpath(
        first["base_prefix"]
    ) == os.path.realpath(second["base_prefix"])


def hand_over(info, argv):
    """Continue with the chosen Python. Return only when it is the running one."""
    running = {"version": list(sys.version_info[:3]), "base_prefix": sys.base_prefix}
    if sys.prefix == sys.base_prefix and is_same_python(info, running):
        return
    if "__file__" not in globals():
        raise InstallerError(
            "python",
            "cannot start %s without a file" % info["executable"],
            "save get-platformio.py as a file, then run this file.",
        )
    env = dict(os.environ)
    for name in ("PYTHONHOME", "PYTHONPATH"):  # they belong to the running Python
        env.pop(name, None)
    start_again([info["executable"], os.path.abspath(__file__)] + argv, env)


def start_again(command, env):
    sys.stdout.flush()
    sys.stderr.flush()
    if not IS_WINDOWS:
        os.execve(command[0], command, env)
    # On Windows, the caller of this process would not wait for a replacement
    process = subprocess.Popen(command, env=env)
    while True:
        try:
            sys.exit(process.wait())
        except KeyboardInterrupt:
            pass  # the second process gets it too, and answers


# State of Core


def core_starts(penv_dir):
    python_exe = get_program(penv_dir, "python")
    return run_python(python_exe, "-m", "platformio", "--version") is not None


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
    output = run_python(python_exe, "-c", STATE_CODE)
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


def make_ready(core_dir, args, argv):
    if os.path.lexists(get_penv_dir(core_dir) + ".old"):
        # Needs no suitable Python, so do it before the search for one
        with lock_core_dir(core_dir):
            recover(core_dir)
    state = read_state(core_dir, start_core=True)
    nothing_wished = args.python is None and args.core_version is None
    if args.command == "install" and state["status"] == "ready" and nothing_wished:
        return state, ready_lines(state)

    info = choose_python(args.python)
    hand_over(info, argv)
    with lock_core_dir(core_dir) as lock:
        # Another installer could work while this one was waiting
        recover(core_dir)
        state = read_state(core_dir, start_core=True)
        if args.command == "install" and is_as_wished(state, args, info):
            return state, ready_lines(state)
        replace_penv(core_dir, args, info, lock)
    state = read_state(core_dir, start_core=True)
    pio = get_program(state["penv_dir"], "pio")
    return state, [ready_line(state), "Run it with: " + pio]


def is_as_wished(state, args, info):
    if state["status"] != "ready" or args.core_version == "dev":
        return False
    if args.core_version and version_key(args.core_version) != version_key(
        state["core_version"]
    ):
        return False
    present = probe_python(state["python_exe"]) if args.python else info
    return present is not None and is_same_python(present, info)


def version_key(version):
    """Make 7.0 and 7.0.0 equal, also 7.0rc1 and 7.0.0rc1"""
    release = re.match(r"[\d.]*\d", version).group()
    numbers = [int(number) for number in release.split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return numbers, version[len(release) :]


# Replacement of penv
#
# The present environment moves to penv.old and comes back after any failure.
# state.json is written last: a penv without it is not finished.


@contextlib.contextmanager
def lock_core_dir(core_dir):
    """Let only one installer work. The system frees the lock with the process."""
    os.makedirs(core_dir, exist_ok=True)
    with open(os.path.join(core_dir, ".installer.lock"), "a") as lock:
        end = time.monotonic() + LOCK_TIMEOUT
        if not try_lock(lock):
            say("Waiting for another installer ...", sys.stderr)
            while not try_lock(lock):
                if time.monotonic() > end:
                    raise InstallerError(
                        "busy",
                        "another installer is still working",
                        "wait until it is done, then run this command again.",
                    )
                time.sleep(0.5)
        yield lock


def try_lock(lock):
    # pylint: disable=import-outside-toplevel,import-error
    try:
        if IS_WINDOWS:
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    except OSError as exc:
        # Some network disks have no locks. Without one, work as a single installer.
        say("Cannot lock the folder: %s" % exc, sys.stderr)
    return True


def recover(core_dir):
    """Finish what an interrupted run left behind"""
    penv_dir = get_penv_dir(core_dir)
    old_dir = penv_dir + ".old"
    if not os.path.lexists(old_dir):
        return
    if is_finished(penv_dir) and core_starts(penv_dir):
        remove_old(old_dir)
    else:
        bring_back(penv_dir, old_dir)


def replace_penv(core_dir, args, info, lock):
    penv_dir = get_penv_dir(core_dir)
    old_dir = penv_dir + ".old"
    is_first = not os.path.lexists(penv_dir)
    if not is_first:
        # When this fails, nothing has changed, and penv.old is only a leftover
        rename(penv_dir, old_dir)
    try:
        say(
            "Creating the environment with Python %d.%d ..."
            % tuple(info["version"][:2]),
            sys.stderr,
        )
        create_penv(penv_dir, info, lock)
        say("Installing PlatformIO Core ...", sys.stderr)
        install_core(penv_dir, args.core_version, lock)
        if not core_starts(penv_dir):
            raise InstallerError(
                "core", "the new PlatformIO Core does not start", "open the help page."
            )
        write_state_file(penv_dir, info)
    except BaseException:  # also Ctrl+C
        if is_first:
            with no_interruption():
                remove_tree(penv_dir)
        else:
            bring_back(penv_dir, old_dir)
        raise
    remove_old(old_dir)


def bring_back(penv_dir, old_dir):
    with no_interruption():
        # First of all, mark the new environment as not finished
        with contextlib.suppress(OSError):
            os.remove(os.path.join(penv_dir, "state.json"))
        remove_tree(penv_dir)
        rename(old_dir, penv_dir)


def remove_old(old_dir):
    # A failure is no error: the next run tries it again
    with no_interruption(), contextlib.suppress(OSError):
        remove_tree(old_dir)


def rename(source, target):
    # On Windows, antivirus programs hold files for a moment
    for _ in range(10 if IS_WINDOWS else 0):
        try:
            return os.rename(source, target)
        except OSError:
            time.sleep(0.5)
    return os.rename(source, target)


def remove_tree(path):
    if os.path.islink(path):
        os.remove(path)
    if not os.path.lexists(path):
        return
    try:
        shutil.rmtree(path)
    except OSError:
        # Something has no right to write: give it, but not through links
        for root, dirs, files in os.walk(path):
            os.chmod(root, stat.S_IRWXU)
            for name in dirs + files:
                name = os.path.join(root, name)
                if not os.path.islink(name):
                    os.chmod(name, stat.S_IRWXU)
        shutil.rmtree(path)


def write_state_file(penv_dir, info):
    """Installer 1.2.2 needs these fields. Without them it deletes the environment."""
    state = {
        "created_on": int(time.time()),
        "python": {
            "path": get_program(penv_dir, "python"),
            "version": "%d.%d.%d" % tuple(info["version"]),
        },
        "installer_version": VERSION,
        "platform": {"platform": platform.platform(), "release": platform.release()},
    }
    with open(os.path.join(penv_dir, "state.json"), "w", encoding="utf-8") as fp:
        json.dump(state, fp)


STOP_SIGNALS = [
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGHUP")
    if hasattr(signal, name)
]


def stop_like_ctrl_c():
    """Give the installer time to bring the old Core back when it is stopped"""

    def stop(*_):
        raise KeyboardInterrupt

    for number in STOP_SIGNALS:
        if signal.getsignal(number) == signal.SIG_DFL:
            signal.signal(number, stop)


@contextlib.contextmanager
def no_interruption():
    handlers = [(number, signal.getsignal(number)) for number in STOP_SIGNALS]
    for number, _ in handlers:
        signal.signal(number, signal.SIG_IGN)
    try:
        yield
    finally:
        for number, handler in handlers:
            signal.signal(number, handler)


# Installation


def create_penv(penv_dir, info, lock):
    command = [info["executable"], "-I", "-m", "venv", penv_dir]
    if info["ensurepip"]:
        run_step(command, lock)
    else:
        # Debian and Ubuntu have ensurepip in a package of its own
        run_step(command + ["--without-pip"], lock)
        install_pip(penv_dir, info, lock)
    # Later, platforms install their packages with pip into this environment
    with open(os.path.join(penv_dir, "pip.conf"), "w", encoding="utf-8") as fp:
        fp.write("[global]\nuser = no\n")


def install_core(penv_dir, version, lock):
    run_step(pip_install(penv_dir, "pip") + [core_requirement(version)], lock)


def core_requirement(version):
    if version == "dev":
        return DEVELOP_URL
    return "platformio==" + version if version else "platformio"


def pip_install(penv_dir, pip):
    """The command of pip. The last two options win over the configuration of pip."""
    python_exe = get_program(penv_dir, "python")
    start = ["-m", pip] if pip == "pip" else [pip]
    options = ["install", "--prefix", penv_dir, "--target="]
    return [python_exe, "-I"] + start + options


def run_step(command, lock):
    """Run a program that changes penv"""
    env = dict(os.environ)
    for name in (
        "PIP_PREFIX",
        "PIP_ROOT",
        "PIP_TARGET",
        "PYTHONHOME",
        "PYTHONPATH",
    ):  # they would send the packages to another place
        env.pop(name, None)
    env.update(PIP_USER="0", PIP_NO_INPUT="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    if env.get("PIP_RETRIES") == "0":
        env["PIP_RETRIES"] = "1"  # without a retry, pip hides the cause of a failure
    process = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        # When the installer is killed, this program goes on and still has the lock
        **({} if IS_WINDOWS else {"pass_fds": [lock.fileno()]}),
        check=False,
    )
    if process.returncode != 0:
        lines = process.stdout.decode("utf-8", "replace").strip().splitlines()
        raise InstallerError(
            "internal", lines[-1] if lines else "no output", "open the help page."
        )


def install_pip(penv_dir, info, lock):
    """Install the newest pip for this Python from the package index"""
    index_url = read_pip_option("index-url") or "https://pypi.org/simple"
    page_url = index_url.rstrip("/") + "/pip/"
    found = find_pip(
        fetch(page_url).decode("utf-8", "replace"), page_url, info["version"]
    )
    if not found:
        raise InstallerError(
            "package", "the package index does not offer pip", "check PIP_INDEX_URL."
        )
    url, sha256 = found
    content = fetch(url)
    if hashlib.sha256(content).hexdigest() != sha256:
        raise InstallerError(
            "network",
            "the package index sent a damaged file",
            "run this command again, or check the proxy or the mirror.",
        )
    wheel = os.path.join(penv_dir, urllib.parse.urlsplit(url).path.split("/")[-1])
    with open(wheel, "wb") as fp:
        fp.write(content)
    # Python can start pip from its own package
    command = pip_install(penv_dir, os.path.join(wheel, "pip"))
    run_step(command + ["--no-index", wheel], lock)
    os.remove(wheel)


def find_pip(page, page_url, python_version):
    """Return the address and the SHA-256 of the newest pip, or None"""
    found = []
    for attributes in re.findall(r"<a\s([^>]*)>", page):
        values = {
            name: html.unescape(value)
            for name, value in re.findall(r'([\w-]+)\s*=\s*"([^"]*)"', attributes)
        }
        link = re.search(
            r"/pip-(\d+(?:\.\d+)*)-[^/]*-none-any\.whl#sha256=(\w+)$",
            values.get("href", ""),
        )
        needs = re.search(r">=\s*(\d+)\.(\d+)", values.get("data-requires-python", ""))
        if (
            link
            and "data-yanked" not in values
            and (not needs or [int(x) for x in needs.groups()] <= python_version[:2])
        ):
            version = [int(number) for number in link.group(1).split(".")]
            url = urllib.parse.urljoin(page_url, values["href"].split("#")[0])
            found.append((version, url, link.group(2)))
    return max(found)[1:] if found else None


def read_pip_option(name):
    """Read a setting of pip while there is no pip yet, on Linux"""
    value = os.environ.get("PIP_" + name.upper().replace("-", "_"))
    if value:
        return value
    config_home = os.environ.get("XDG_CONFIG_HOME") or expand_home("~/.config")
    for path in (
        os.environ.get("PIP_CONFIG_FILE", ""),
        os.path.join(config_home, "pip", "pip.conf"),
        expand_home("~/.pip/pip.conf"),
        "/etc/pip.conf",
    ):
        config = configparser.RawConfigParser()
        try:
            config.read(path, encoding="utf-8")
        except (configparser.Error, ValueError):
            continue
        for section in ("install", "global"):
            if config.has_option(section, name):
                return config.get(section, name)
    return None


def fetch(url):
    """Download a file with the proxy, the certificate and the login of pip"""
    parts = urllib.parse.urlsplit(url)
    address = parts._replace(netloc=parts.netloc.rpartition("@")[2])
    request = urllib.request.Request(
        address.geturl(), headers={"User-Agent": "get-platformio.py/" + VERSION}
    )
    if parts.username:
        login = "%s:%s" % (parts.username, parts.password or "")
        login = base64.b64encode(urllib.parse.unquote(login).encode()).decode()
        request.add_unredirected_header("Authorization", "Basic " + login)
    handlers = []
    proxy = read_pip_option("proxy")
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    try:
        cert = read_pip_option("cert")
        if cert:
            context = ssl.create_default_context(cafile=cert)
            handlers.append(urllib.request.HTTPSHandler(context=context))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(request, timeout=30) as response:
            return response.read()
    except OSError as exc:
        raise InstallerError(
            "network",
            "cannot download from %s: %s" % (address.hostname, exc),
            "check the internet connection.",
        )


# Output


def say(text, stream):
    """Print a line. Escape the letters that the console cannot show."""
    encoding = getattr(stream, "encoding", None) or "ascii"
    print(text.encode(encoding, "backslashreplace").decode(encoding), file=stream)


def ready_line(state):
    return "PlatformIO Core %s is ready." % state["core_version"]


def ready_lines(state):
    return [ready_line(state), "To upgrade: get-platformio.py upgrade"]


def describe_failure(state):
    """The state of Core after a failure, in one line"""
    if state["status"] == "ready":
        return (
            "PlatformIO Core %s still works. Nothing changed." % state["core_version"]
        )
    if state["status"] == "missing":
        return "PlatformIO Core is not installed."
    return "PlatformIO Core does not work."


def run_command(core_dir, args, argv):
    """Return the state, the lines for the user and the exit code"""
    try:
        if args.command == "status":
            state, lines = show_status(core_dir)
            ready = state["status"] == "ready"
            return state, lines, EXIT_READY if ready else EXIT_NOT_READY
        state, lines = make_ready(core_dir, args, argv)
        return state, lines, EXIT_READY
    except InstallerError as exc:
        error = exc
    except KeyboardInterrupt:
        error = InstallerError("cancelled", "stopped by the user", "run it again.")
    except Exception as exc:  # pylint: disable=broad-except
        error = InstallerError(
            "internal", "%s: %s" % (type(exc).__name__, exc), "open the help page."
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
    stop_like_ctrl_c()
    state, lines, exit_code = run_command(get_core_dir(), args, argv)
    if args.json:
        lines = [json.dumps(state)]
    for line in lines:
        say(line, sys.stdout)
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
