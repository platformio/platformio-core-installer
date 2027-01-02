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
import http.client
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
import traceback
import urllib.parse
import urllib.request

VERSION = "2.0.0"
CORE_PYTHON = (3, 9)  # the oldest Python for Core; this file also runs on 3.6
IS_WINDOWS = os.name == "nt"
LOCK_TIMEOUT = 10 * 60
DEVELOP_URL = "https://github.com/platformio/platformio-core/archive/develop.zip"
HELP_URL = "https://go.piolabs.com/install/"
ISSUE_URL = "https://github.com/platformio/platformio-core-installer/issues/new"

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


# Errors: each code has a page behind HELP_URL and one next step

HINTS = {
    "python": (
        "install Python %d.%d or later from https://www.python.org/downloads/, "
        "or name one with --python PATH." % CORE_PYTHON
    ),
    "system": "use Linux, macOS 64-bit or Windows 64-bit with the usual Python.",
    "sudo": "run this command again without sudo.",
    "busy": "wait until the other installer is done, then run this command again.",
    "in-use": "close VS Code, serial monitors and terminals, then run this again.",
    "permission": (
        "make yourself the owner of this folder, or set PLATFORMIO_CORE_DIR to "
        "another one."
    ),
    "disk-full": "free some space, then run this command again.",
    "network": (
        "check the internet connection. Behind a proxy, set HTTPS_PROXY, then run "
        "this command again."
    ),
    "proxy": "set HTTPS_PROXY to http://USER:PASSWORD@HOST:PORT of an HTTP proxy.",
    "certificate": (
        "set PIP_CERT to the certificate file of your company, or use Python 3.10 or "
        "later."
    ),
    "package": "check the version and the address of the package index.",
    "blocked": "open the help page.",
    "core": "read the log, then report the problem on GitHub.",
    "internal": "read the log, then report the problem on GitHub.",
    "cancelled": "run this command again.",
}

# What pip and the system say. The first match counts, so the causes stand before
# their consequences: without a network, the last line of pip says that there is no
# such version. The numbers of errors are safe, but Windows translates the words.
CAUSES = [
    (r"Errno (28|69|122)\]|WinError 112\]", "disk-full", "the disk is full"),
    (
        r"WinError (4551|1260|225)\]",
        "blocked",
        "a rule of this computer blocks a program",
    ),
    (r"WinError 32\]", "in-use", "another program uses files of PlatformIO Core"),
    (r"from versions: (?!none)", "package", "{index} does not offer {package}"),
    (
        r"407 (Proxy|Client)|HTTP Error 407",
        "proxy",
        "the proxy wants a login, or refuses this one",
    ),
    (r"SOCKS|unknown url type: socks", "proxy", "SOCKS proxies are not supported"),
    (
        r"CERTIFICATE_VERIFY_FAILED|SSLCertVerificationError|TLS CA certificate bundle",
        "certificate",
        "cannot check the certificate of {index}",
    ),
    (
        r"DO NOT MATCH THE HASHES",
        "network",
        "a damaged file arrived from {index}",
    ),
    (
        r"connection broken|timed out|NewConnectionError|NameResolutionError"
        r"|MaxRetryError|ConnectionResetError|RemoteDisconnected|IncompleteRead"
        r"|incomplete-download",
        "network",
        "cannot reach {host}",
    ),
    (r"Errno (1|13|30)\]|WinError 5\]", "permission", "no right to write"),
    (
        r"Could not find a version|No matching distribution|HTTP Error 4",
        "package",
        "{index} does not offer {package}, or refuses to answer",
    ),
]


class InstallerError(Exception):
    """A failure that the user can understand, with one next step"""

    def __init__(self, code, message, hint=None):
        super().__init__(message)
        self.code = code
        self.message = hide_logins(" ".join(message.split()))
        self.hint = hint or HINTS[code]


def explain(text):
    """Find the cause of a failure in the output of pip or in an error"""

    def find(pattern, default):
        match = re.search(pattern, text)
        return match.group(1) if match else default

    index = find(r"Looking in indexes: ([^\s,]+)", "https://pypi.org/simple")
    index = urllib.parse.urlsplit(hide_logins(index)).netloc
    # A warning can be about a problem that pip solved, so its errors count first. But
    # when pip finds no version, the cause stands in the warnings.
    errors = re.findall(r"(?m)^ERROR: (?!Could not find a|No matching).*", text)
    for source in ("\n".join(errors), text):
        for pattern, code, message in CAUSES:
            if re.search(pattern, source):
                message = message.format(
                    index=index,
                    host=find(r"host='([^']+)'", index),
                    package=find(r"satisfies the requirement (\S+)", "this package"),
                )
                return InstallerError(code, message)
    lines = text.strip().splitlines() or ["no output"]
    return InstallerError("internal", re.sub(r"^ERROR: ", "", lines[-1]))


def explain_exception(exc):
    error = explain(str(exc)) if isinstance(exc, OSError) else None
    if error is None or error.code == "internal":
        return InstallerError("internal", "%s: %s" % (type(exc).__name__, exc))
    if error.code == "permission" and exc.filename:
        error.message += " to %s" % exc.filename
    return error


# Log


def hide_logins(text):
    text = re.sub(r"://[^/\s'\"]*@", "://", text)
    return re.sub(r"[^\s/'\"@:]+:[^\s/'\"]+@(?=\w)", "", text)


def clean(text):
    """Remove the names of users and the logins in addresses"""
    text = hide_logins(text)
    home = expand_home("~")
    if os.path.dirname(home) != home:
        forms = {home, os.path.realpath(home)}
        forms |= {repr(form)[1:-1] for form in forms} | {
            ascii(form)[1:-1] for form in forms
        }
        forms.add(urllib.parse.quote(home.replace(os.sep, "/"), safe="/:"))
        for form in sorted(forms, key=len, reverse=True):
            flags = re.IGNORECASE if IS_WINDOWS else 0
            text = re.sub(re.escape(form) + r"(?![\w-])", "~", text, flags=flags)
    # Other users, and the short names of Windows like ANNA~1
    text = re.sub(r"(?i)\b[a-z]:[\\/]+users[\\/]+[^\\/:*?\"<>|\r\n]+", "~", text)
    return re.sub(r"(?<![\w.])/(home|Users)/[^/\s:'\"]+", "~", text)


class Log:
    """Keeps everything that happens, for one run. It never leaves the computer.

    The file is open only while this installer has the lock.
    """

    def __init__(self, verbose=False):
        self.verbose = verbose  # also show the output of pip
        self.path = None
        self.lines = []
        self.file = None

    def open(self, core_dir):
        if self.file:
            return
        path = os.path.join(core_dir, ".cache", "installer.log")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.file = open(path, "w", encoding="utf-8", errors="backslashreplace")
        except OSError:
            return  # the installation is more important than its log
        self.path = path
        self._save(self.lines)

    def write(self, text):
        lines = clean(text).splitlines()
        self.lines.extend(lines)
        self._save(lines)

    def _save(self, lines):
        if self.file:
            with contextlib.suppress(OSError):  # the disk can be full
                self.file.write("".join(line + "\n" for line in lines))
                self.file.flush()

    def close(self):
        if self.file:
            with contextlib.suppress(OSError):
                self.file.close()
            self.file = None


LOG = Log()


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


def get_core_dir(create=False):
    """Return the folder of Core, as Core itself finds it.

    Many tools for Windows fail in a folder with special letters, as in the name of
    a user. For them, an installation creates a folder in the root of the disk.
    """
    path = os.environ.get("PLATFORMIO_CORE_DIR")
    if path:
        return os.path.abspath(expand_home(path))
    path = os.path.abspath(expand_home(os.path.join("~", ".platformio")))
    if not IS_WINDOWS:
        return path
    short_path = get_short_core_dir(path)
    penv_dir = get_penv_dir(path)
    if (
        create
        and any(ord(letter) > 127 for letter in path)
        and not os.path.lexists(penv_dir)  # never leave a present Core behind
        and not os.path.lexists(penv_dir + ".old")
    ):
        with contextlib.suppress(OSError):  # it exists, or this user may not do it
            os.mkdir(short_path)
    return short_path if os.path.isdir(short_path) else path


def get_short_core_dir(path):
    return os.path.splitdrive(path)[0] + "\\.platformio"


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
            stderr=subprocess.PIPE,
            timeout=60,
            check=True,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as exc:
        output = getattr(exc, "stderr", None) or b""
        LOG.write("%s does not work: %s" % (python_exe, type(exc).__name__))
        LOG.write(output.decode("utf-8", "replace") or str(exc))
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
    path = wished or sys.executable
    info = probe_python(path)
    reason = why_unsuitable(info) if info else "does not start"
    if reason is None:
        return info
    if wished:
        raise InstallerError("python", "%s %s" % (wished, reason))
    info = search_python()
    if info is None:
        needs = "PlatformIO Core needs Python %d.%d or later" % CORE_PYTHON
        raise InstallerError("python", "%s; %s %s" % (needs, path, reason))
    return info


def is_same_python(first, second):
    # On Linux, all versions can live in one folder, /usr
    folders = {
        os.path.normcase(os.path.realpath(info["base_prefix"]))
        for info in (first, second)
    }
    return first["version"] == second["version"] and len(folders) == 1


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


def read_state(core_dir):
    """Describe Core, with all fields of the JSON object.

    Importing the package does not show a missing dependency, so also start Core.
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
    if output is None or not core_starts(penv_dir):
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
    state = read_state(core_dir)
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
    LOG.write("get-platformio.py %s %s" % (VERSION, " ".join(argv)))
    LOG.write("Python %s, %s" % (platform.python_version(), sys.executable))
    LOG.write(platform.platform())
    if os.path.lexists(get_penv_dir(core_dir) + ".old"):
        check_before_change(core_dir)
        # Needs no suitable Python, so do it before the search for one
        with lock_core_dir(core_dir):
            recover(core_dir)
    state = read_state(core_dir)
    nothing_wished = args.python is None and args.core_version is None
    if args.command == "install" and state["status"] == "ready" and nothing_wished:
        return state, ready_lines(state)

    check_before_change(core_dir)
    info = choose_python(args.python)
    hand_over(info, argv)
    with lock_core_dir(core_dir) as lock:
        # Another installer could work while this one was waiting
        recover(core_dir)
        state = read_state(core_dir)
        if args.command == "install" and is_as_wished(state, args, info):
            return state, ready_lines(state)
        replace_penv(core_dir, args, info, lock)
        state = read_state(core_dir)
        state["warning"] = check_launcher(state)
    pio = get_program(state["penv_dir"], "pio")
    if state["warning"]:
        say("warning: " + state["warning"], sys.stderr)
        pio = subprocess.list2cmdline(state["command"])
    return state, [ready_line(state), "Run it with: " + pio]


def check_launcher(state):
    """Windows can block pio.exe, which pip creates without a signature.

    Core works without it, so this is only a warning.
    """
    if not IS_WINDOWS:
        return None
    try:
        subprocess.run(
            [get_program(state["penv_dir"], "pio"), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pass  # slow, but not blocked
    except OSError as exc:
        LOG.write("pio.exe does not start: %s" % exc)
        return "Windows does not start pio.exe (WinError %s). Core works with: %s" % (
            getattr(exc, "winerror", None),
            subprocess.list2cmdline(state["command"]),
        )
    return None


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


# Checks before a change


def check_before_change(core_dir):
    check_system()
    check_sudo(core_dir)
    check_writable(core_dir)


def check_system():
    name = None
    if sys.platform == "android" or hasattr(sys, "getandroidapilevel"):
        name = "Android"
    elif sys.platform in ("cygwin", "msys"):
        name = "Cygwin and MSYS2"
    elif (
        IS_WINDOWS
        and os.environ.get("PROCESSOR_ARCHITECTURE") == "x86"
        and "PROCESSOR_ARCHITEW6432" not in os.environ
    ):
        name = "Windows 32-bit"
    if name:
        raise InstallerError("system", "%s: this system is not supported" % name)


def check_sudo(core_dir):
    """Refuse to leave files of root in the home folder of a normal user.

    Root without sudo is fine: containers work like this.
    """
    if IS_WINDOWS or os.geteuid() != 0 or os.environ.get("SUDO_UID", "0") == "0":
        return
    home = expand_home("~")
    if core_dir.startswith(home + os.sep) and get_owner(home) != 0:
        raise InstallerError("sudo", "sudo would give the files in %s to root" % home)


def get_owner(path):
    return os.stat(path).st_uid


def check_writable(core_dir):
    parent = core_dir
    while not os.path.exists(parent):
        if os.path.dirname(parent) == parent:
            raise InstallerError("permission", "there is no disk " + parent)
        parent = os.path.dirname(parent)
    penv_dir = get_penv_dir(core_dir)
    cache_dir = os.path.join(core_dir, ".cache")
    for path in (parent, cache_dir, penv_dir, penv_dir + ".old"):
        if os.path.exists(path) and not os.access(path, os.W_OK | os.X_OK):
            owner = "" if IS_WINDOWS or get_owner(path) else ", it belongs to root"
            raise InstallerError("permission", "no right to write to " + path + owner)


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
                    raise InstallerError("busy", "another installer is still working")
                time.sleep(0.5)
        LOG.open(core_dir)
        yield lock


def try_lock(lock):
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
    # Without its state.json, penv.old can be half deleted: never go back to it
    if is_finished(penv_dir) and (not is_finished(old_dir) or core_starts(penv_dir)):
        remove_old(old_dir)
    else:
        bring_back(penv_dir, old_dir)


def replace_penv(core_dir, args, info, lock):
    penv_dir = get_penv_dir(core_dir)
    old_dir = penv_dir + ".old"
    is_first = not os.path.lexists(penv_dir)
    if not is_first:
        if os.path.lexists(old_dir):  # a leftover, for example with files of root
            code = "in-use" if IS_WINDOWS else "permission"
            raise InstallerError(code, "cannot delete " + old_dir)
        # When this fails, nothing has changed
        insist(os.rename, penv_dir, old_dir)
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
            raise InstallerError("core", "the new PlatformIO Core does not start")
        write_state_file(penv_dir, info)
    except BaseException:  # also Ctrl+C
        if is_first:
            with no_interruption():
                insist(remove_tree, penv_dir)
        else:
            bring_back(penv_dir, old_dir)
        raise
    remove_old(old_dir)


def bring_back(penv_dir, old_dir):
    with no_interruption():
        # First of all, mark the new environment as not finished
        with contextlib.suppress(OSError):
            os.remove(os.path.join(penv_dir, "state.json"))
        insist(remove_tree, penv_dir)
        insist(os.rename, old_dir, penv_dir)


def remove_old(old_dir):
    # A failure is no error: the next run tries it again
    with no_interruption(), contextlib.suppress(OSError):
        # First of all, mark it as not finished, but not through a link
        if is_finished(old_dir) and not os.path.islink(old_dir):
            os.remove(os.path.join(old_dir, "state.json"))
        remove_tree(old_dir)


def insist(change, folder, *args):
    """Change a folder. On Windows, open files prevent it.

    Antivirus programs hold files for a moment, so try it for some seconds.
    """
    for _ in range(10):
        try:
            return change(folder, *args)
        except OSError as exc:
            if not IS_WINDOWS:
                raise
            LOG.write("Cannot change %s: %s" % (folder, exc))
            time.sleep(0.5)
    raise InstallerError("in-use", "another program uses files in " + folder)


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
    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK")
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
    # venv hides why pip cannot be installed, so this is a step of its own
    start = ["-I", "-X", "utf8", "-m"]
    run_step(
        [info["executable"]] + start + ["venv", "--without-pip", penv_dir],
        lock,
    )
    if info["ensurepip"]:
        python_exe = get_program(penv_dir, "python")
        run_step([python_exe] + start + ["ensurepip", "--default-pip"], lock)
    else:
        # Debian and Ubuntu have ensurepip in a package of its own
        install_pip(penv_dir, info, lock)
    # Later, platforms install their packages with pip into this environment
    name = "pip.ini" if IS_WINDOWS else "pip.conf"
    with open(os.path.join(penv_dir, name), "w", encoding="utf-8") as fp:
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
    return [python_exe, "-I", "-X", "utf8"] + start + options


def run_step(command, lock):
    """Run a program that changes penv, with its output in the log"""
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
    LOG.write("$ " + " ".join(command))
    output = []
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        # When the installer is killed, this program goes on and still has the lock
        **({} if IS_WINDOWS else {"pass_fds": [lock.fileno()]}),
    ) as process:
        try:
            for line in process.stdout:
                output.append(line.decode("utf-8", "replace").rstrip())
                LOG.write(output[-1])
                if LOG.verbose:
                    print_line(hide_logins(output[-1]), sys.stderr)
        except BaseException:  # also Ctrl+C
            process.kill()
            raise
    if process.returncode != 0:
        raise explain("\n".join(output))


def install_pip(penv_dir, info, lock):
    """Install the newest pip for this Python from the package index"""
    index_url = read_pip_option("index-url") or "https://pypi.org/simple"
    page_url = index_url.rstrip("/") + "/pip/"
    found = find_pip(
        fetch(page_url).decode("utf-8", "replace"), page_url, info["version"]
    )
    if not found:
        host = urllib.parse.urlsplit(page_url).hostname
        raise InstallerError("package", "%s does not offer pip" % host)
    url, sha256 = found
    content = fetch(url)
    if hashlib.sha256(content).hexdigest() != sha256:
        raise explain("THESE PACKAGES DO NOT MATCH THE HASHES")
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
    if parts.scheme not in ("http", "https"):
        raise InstallerError("package", "%s is not an address with https://" % url)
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
    elif address.hostname and not urllib.request.proxy_bypass(address.hostname):
        proxy = urllib.request.getproxies().get(address.scheme)
    if proxy and proxy.lower().startswith("socks"):
        raise explain("SOCKS")
    cert = read_pip_option("cert")
    if cert:
        try:
            context = ssl.create_default_context(cafile=cert)
        except OSError as exc:
            message = "cannot read the certificate file %s: %s" % (cert, exc)
            raise InstallerError("certificate", message) from exc
        handlers.append(urllib.request.HTTPSHandler(context=context))
    try:
        opener = urllib.request.build_opener(*handlers)
        with opener.open(request, timeout=30) as response:
            return response.read()
    except (OSError, http.client.HTTPException) as exc:
        LOG.write("%s: %s" % (address.geturl(), exc))
        error = explain("Looking in indexes: %s\n%s" % (address.geturl(), exc))
        if error.code == "internal":
            error = InstallerError("network", "cannot reach %s" % address.hostname)
        raise error from exc


# Output


def say(text, stream):
    LOG.write(text)
    print_line(text, stream)


def print_line(text, stream):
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
    except KeyboardInterrupt:
        error = InstallerError("cancelled", "stopped by the user")
    except Exception as exc:
        error = exc if isinstance(exc, InstallerError) else explain_exception(exc)
        if error.code == "internal" and args.command != "status":
            LOG.open(core_dir)
        LOG.write(traceback.format_exc())
    with no_interruption():
        state = read_state(core_dir)
        state["error"] = {
            "code": error.code,
            "message": error.message,
            "hint": error.hint,
            "help": HELP_URL + error.code,
        }
        print_failure(error, state)
    return state, [], EXIT_FAILED


def print_failure(error, state):
    say("error: %s (%s)" % (error.message, error.code), sys.stderr)
    say(describe_failure(state), sys.stderr)
    say("Next: " + error.hint, sys.stderr)
    say("Help: " + HELP_URL + error.code, sys.stderr)
    if LOG.path:
        print_line("Log: " + LOG.path, sys.stderr)
    if error.code in ("core", "internal"):
        print_line("Report: " + issue_url(error, state), sys.stderr)


def issue_url(error, state):
    """An address that fills in a new issue. The user sees it before sending it."""
    body = (
        "Code: %s\nInstaller: %s\nCore: %s\nPython: %s\nSystem: %s\n\n"
        "The end of the log:\n```\n%s\n```\n"
        % (
            error.code,
            VERSION,
            state["core_version"],
            platform.python_version(),
            platform.platform(),
            "\n".join(LOG.lines)[-1200:],
        )
    )
    title = "%s: %s" % (error.code, clean(error.message)[:100])
    return ISSUE_URL + "?" + urllib.parse.urlencode({"title": title, "body": body})


def main(argv):
    global LOG
    args = parse_args(argv)
    LOG = Log(args.verbose)
    stop_like_ctrl_c()
    core_dir = get_core_dir(create=args.command != "status")
    state, lines, exit_code = run_command(core_dir, args, argv)
    if args.json:
        lines = [json.dumps(state)]
    for line in lines:
        print_line(line, sys.stdout)
    LOG.close()
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
