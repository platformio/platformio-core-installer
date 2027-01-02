"""Fast tests: no network and no real installation of PlatformIO Core.

Run them with: python -m unittest tests/test_fast.py
"""

import ast
import contextlib
import http.client
import importlib.util
import io
import json
import ntpath
import os
import pathlib
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "get-platformio.py"
)
BIN = "Scripts" if os.name == "nt" else "bin"
EXE = ".exe" if os.name == "nt" else ""
JSON_FIELDS = [
    "schema",
    "status",
    "command",
    "core_version",
    "core_dir",
    "penv_dir",
    "penv_bin_dir",
    "python_exe",
    "python_version",
    "installer_version",
    "warning",
    "error",
]
OLD_USAGE = [
    ["check"],
    ["check", "core"],
    ["check", "python"],
    ["check", "core", "--dump-state", "state.json"],
    ["check", "core", "--dump-state=state.json"],
    ["check", "core", "--global"],
    ["check", "core", "--version-spec", ">=6"],
    ["check", "core", "--auto-upgrade"],
    ["check", "core", "--no-auto-upgrade"],
    ["--dev"],
    ["--ignore-python", "/usr/bin/python3"],
    ["--pypi-index-url=https://example.com/simple"],
    ["--shutdown-piohome"],
    ["--no-shutdown-piohome"],
    ["--no-shutdown-piohome", "check", "core", "--json"],
    ["pack"],
]


def load_installer():
    spec = importlib.util.spec_from_file_location("get_platformio", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(module)
    return module


installer = load_installer()

NOT_FOUND = """\
ERROR: Could not find a version that satisfies the requirement platformio (from \
versions: none)
ERROR: No matching distribution found for platformio
"""
RETRY = (
    "WARNING: Retrying (Retry(total=0, connect=None, read=None, redirect=None, "
    "status=None)) after connection broken by '%s': /simple/platformio/\n"
)
# The code, a part of the message, and what pip or the system says. The texts of pip
# are from the versions 26.3 and 23.0.1.
FAILURES = [
    (
        "network",
        "cannot reach pypi.org",
        RETRY
        % (
            "NameResolutionError(\"HTTPSConnection(host='pypi.org', port=443): Failed "
            "to resolve 'pypi.org' ([Errno -3] Temporary failure in name resolution)\")"
        )
        + NOT_FOUND,
    ),
    (
        "network",
        "cannot reach",
        RETRY
        % (
            "NewConnectionError('<pip._vendor.urllib3.connection.HTTPSConnection "
            "object at 0x7fcd124d2610>: Failed to establish a new connection: "
            "[Errno -3] Temporary failure in name resolution')"
        )
        + NOT_FOUND,
    ),
    (
        "network",
        "cannot reach 127.0.0.1",
        RETRY
        % (
            "NewConnectionError(\"HTTPSConnection(host='127.0.0.1', port=9): Failed to "
            'establish a new connection: [Errno 111] Connection refused")'
        )
        + NOT_FOUND,
    ),
    (
        "network",
        "damaged",
        "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE.",
    ),
    (
        "proxy",
        "login",
        RETRY
        % ("OSError('Tunnel connection failed: 407 Proxy Authentication Required')")
        + NOT_FOUND,
    ),
    (
        "proxy",
        "SOCKS",
        "ERROR: Could not install packages due to an OSError: Missing dependencies "
        "for SOCKS support.\n",
    ),
    (
        "certificate",
        "localhost",
        "Looking in indexes: https://localhost:18443/simple\n"
        "Could not fetch URL https://localhost:18443/simple/platformio/: There was a "
        "problem confirming the ssl certificate: [SSL: CERTIFICATE_VERIFY_FAILED] "
        "certificate verify failed: self-signed certificate (_ssl.c:1035) - skipping\n"
        + NOT_FOUND,
    ),
    (
        "certificate",
        "localhost",
        # Since version 24.2, pip asks macOS and Windows
        "Looking in indexes: https://localhost:55014/simple\n"
        + RETRY
        % (
            "SSLError(SSLCertVerificationError('\u201clocalhost\u201d certificate is not "
            "trusted'))"
        )
        + NOT_FOUND,
    ),
    (
        "certificate",
        "",
        "ERROR: Could not install packages due to an OSError: Could not find a "
        "suitable TLS CA certificate bundle, invalid path: /no/file\n",
    ),
    (
        "package",
        "127.0.0.1:18080",
        "Using pip 26.3 from /home/anna/v/lib/python3.13/site-packages/pip\n"
        "Looking in indexes: http://127.0.0.1:18080/simple\n" + NOT_FOUND,
    ),
    (
        "package",
        "platformio==99.0.0",
        RETRY % "ReadTimeoutError('one bad moment')"
        + "ERROR: Could not find a version that satisfies the requirement "
        "platformio==99.0.0 (from versions: 0.10.2, 6.2.0)\n"
        "ERROR: No matching distribution found for platformio==99.0.0\n",
    ),
    (
        "disk-full",
        "",
        "Downloading requests-2.34.2-py3-none-any.whl (407 kB)\n"
        "ERROR: Could not install packages due to an OSError: [Errno 28] No space "
        "left on device\n",
    ),
    ("disk-full", "", "[WinError 112] Es steht nicht genug Speicherplatz bereit"),
    ("permission", "", "Error: [Errno 13] Permission denied: '/home/anna/ro'"),
    ("permission", "", "[Errno 30] Read-only file system: '/ro'"),
    ("permission", "", "[WinError 5] Zugriff verweigert: 'C:\\\\x'"),
    ("in-use", "", "[WinError 32] The process cannot access the file"),
    ("blocked", "", "[WinError 4551] An Application Control policy has blocked this"),
    ("blocked", "", "[WinError 1260] blocked by group policy"),
    ("blocked", "", "[WinError 225] virus or potentially unwanted software"),
    (
        # pip connected again, so this is not about the network
        "permission",
        "",
        RETRY % "ReadTimeoutError('one bad moment')"
        + "ERROR: Could not install packages due to an OSError: [Errno 13] Permission "
        "denied: '/home/anna/x'\n",
    ),
    ("internal", "surprise", "first line\nERROR: surprise\n"),
]


def snapshot(folder):
    """Every path below the folder with its size and the time of its last change"""
    result = {}
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(root, name)
            info = os.lstat(path)
            result[path] = (info.st_size, info.st_mtime_ns)
    return result


class InstallerTestCase(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="installer-test-"))
        self.addCleanup(shutil.rmtree, self.home)
        self.core_dir = os.path.join(self.home, "core")
        self.penv_dir = os.path.join(self.core_dir, "penv")
        self.python_exe = os.path.join(self.penv_dir, BIN, "python" + EXE)
        self.env = dict(
            os.environ,
            HOME=self.home,
            USERPROFILE=self.home,
            PLATFORMIO_CORE_DIR=self.core_dir,
            # Apple's Python keeps byte code in the home folder, for any program.
            # The installer starts the Python in penv with -I, which ignores this.
            PYTHONDONTWRITEBYTECODE="1",
        )
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_script(self, *args, **kwargs):
        """Run the file as a user does"""
        return subprocess.run(
            [sys.executable, SCRIPT] + list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=kwargs.get("env", self.env),
            cwd=kwargs.get("cwd", self.home),
        )

    def run_main(self, *args):
        """Run main() in this process, so that a test can replace its parts.

        A real hand-over would replace the process of the tests.
        """
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(installer, "start_again"), contextlib.redirect_stdout(
            stdout
        ), contextlib.redirect_stderr(stderr):
            code = installer.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def create_penv(self, version="6.2.0", starts=True, state=True):
        """A real environment with a tiny package in the place of PlatformIO Core"""
        subprocess.check_call(
            [sys.executable, "-m", "venv", "--without-pip", self.penv_dir]
        )
        site_dir = subprocess.check_output(
            [
                self.python_exe,
                "-c",
                "import sysconfig; print(sysconfig.get_path('purelib'))",
            ],
            universal_newlines=True,
        ).strip()
        package_dir = os.path.join(site_dir, "platformio")
        os.mkdir(package_dir)
        with open(os.path.join(package_dir, "__init__.py"), "w") as fp:
            fp.write("__version__ = %r\n" % version)
        with open(os.path.join(package_dir, "__main__.py"), "w") as fp:
            fp.write(
                "print('PlatformIO Core')\n" if starts else "import no_such_module\n"
            )
        if state:
            # The fields and values that installer 1.2.2 writes
            with open(os.path.join(self.penv_dir, "state.json"), "w") as fp:
                json.dump(
                    {
                        "created_on": 1700000000,
                        "python": {"path": self.python_exe, "version": "3.9.6"},
                        "installer_version": "1.2.2",
                        "platform": {
                            "platform": platform.platform(),
                            "release": platform.release(),
                        },
                    },
                    fp,
                )
        return package_dir


class SourceTest(unittest.TestCase):
    def setUp(self):
        with io.open(SCRIPT, encoding="utf-8") as fp:
            self.source = fp.read()

    @unittest.skipIf(sys.version_info < (3, 8), "ast cannot read an older syntax")
    def test_syntax_of_python_3_6(self):
        ast.parse(self.source, feature_version=(3, 6))

    def test_only_ascii(self):
        self.source.encode("ascii")

    def test_no_type_annotations(self):
        for node in ast.walk(ast.parse(self.source)):
            self.assertNotIsInstance(node, ast.AnnAssign)
            if isinstance(node, ast.FunctionDef):
                self.assertIsNone(node.returns, node.name)
            if isinstance(node, ast.arg):
                self.assertIsNone(node.annotation, node.arg)


class CommandLineTest(InstallerTestCase):
    def assert_usage_error(self, args, text):
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 2, args)
        self.assertEqual(result.stdout, "", args)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(text, result.stderr)
        self.assertFalse(os.path.exists(self.core_dir))

    def test_version(self):
        result = self.run_script("--version")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "get-platformio.py 2.0.0\n")

    def test_help(self):
        result = self.run_script("--help")
        self.assertEqual(result.returncode, 0)
        for word in (
            "upgrade",
            "status",
            "--python",
            "--core-version",
            "--json",
            "--verbose",
            "--version",
        ):
            self.assertIn(word, result.stdout)

    def test_wrong_usage(self):
        for args, text in (
            (["install"], "install"),
            (["status", "upgrade"], "upgrade"),
            (["status", "status"], "status"),
            (["--no-such-option"], "--no-such-option"),
            (["--python"], "--python"),
            (["--python", ""], "--python"),
            (["--json=yes"], "--json"),
        ):
            with self.subTest(args=args):
                self.assert_usage_error(args, text)

    def test_wrong_usage_with_json_prints_no_object(self):
        self.assert_usage_error(["install", "--json"], "install")

    def test_options_cannot_be_shortened(self):
        for option in ("--js", "--verb", "--core", "--py"):
            with self.subTest(option=option):
                self.assert_usage_error([option, "status"], option)

    def test_status_refuses_options_of_an_installation(self):
        self.assert_usage_error(["status", "--python", "python3"], "--python")
        self.assert_usage_error(["status", "--core-version", "dev"], "--core-version")

    def test_options_before_and_after_the_command(self):
        for args in (["--json", "status"], ["status", "--json"]):
            with self.subTest(args=args):
                result = self.run_script(*args)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(json.loads(result.stdout)["status"], "missing")

    def test_core_version(self):
        for version in ("7.0.0", "6.2", "7.0.0rc1", "7.0.0a1", "6.1.19.post1", "dev"):
            with self.subTest(version=version):
                args = installer.parse_args(["--core-version", version])
                self.assertEqual(args.core_version, version)
        for version in ("", ">=6", "latest", "6.*", "7.0.0 --pre", "../x", "7.0.0\n"):
            with self.subTest(version=version):
                self.assert_usage_error(["--core-version", version], "--core-version")

    def test_all_options_together(self):
        args = installer.parse_args(
            ["upgrade", "--python", "py", "--core-version=dev", "--json", "--verbose"]
        )
        self.assertEqual(
            (args.command, args.python, args.core_version, args.json, args.verbose),
            ("upgrade", "py", "dev", True, True),
        )
        self.assertEqual(installer.parse_args([]).command, "install")

    def test_old_usage(self):
        for args in OLD_USAGE:
            with self.subTest(args=args):
                self.assert_usage_error(args, "status --json")
                self.assert_usage_error(
                    args,
                    "https://raw.githubusercontent.com/platformio/"
                    "platformio-core-installer/v1.2.2/get-platformio.py",
                )


class CoreDirTest(InstallerTestCase):
    def test_from_the_variable(self):
        self.assertEqual(installer.get_core_dir(), self.core_dir)

    def test_default(self):
        for value in (None, ""):
            with self.subTest(value=value):
                os.environ.pop("PLATFORMIO_CORE_DIR", None)
                if value is not None:
                    os.environ["PLATFORMIO_CORE_DIR"] = value
                self.assertEqual(
                    installer.get_core_dir(), os.path.join(self.home, ".platformio")
                )

    def test_home_sign_and_relative_path_as_in_core(self):
        os.environ["PLATFORMIO_CORE_DIR"] = os.path.join("~", "pio")
        self.assertEqual(installer.get_core_dir(), os.path.join(self.home, "pio"))
        os.environ["PLATFORMIO_CORE_DIR"] = "pio"
        self.assertEqual(installer.get_core_dir(), os.path.abspath("pio"))


class StatusTest(InstallerTestCase):
    def status(self, *args, **kwargs):
        before = snapshot(self.home)
        result = self.run_script("status", "--json", *args, **kwargs)
        self.assertEqual(snapshot(self.home), before, "status changed a file")
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        state = json.loads(result.stdout)
        self.assertEqual(list(state), JSON_FIELDS)
        self.assertEqual(state["schema"], 1)
        self.assertEqual(state["core_dir"], self.core_dir)
        self.assertEqual(state["penv_dir"], self.penv_dir)
        self.assertEqual(state["penv_bin_dir"], os.path.join(self.penv_dir, BIN))
        self.assertEqual(state["python_exe"], self.python_exe)
        self.assertEqual(state["command"], [self.python_exe, "-m", "platformio"])
        self.assertEqual(state["installer_version"], "2.0.0")
        self.assertIsNone(state["warning"])
        self.assertIsNone(state["error"])
        if state["status"] != "ready":
            self.assertEqual(result.returncode, 3)
            self.assertIsNone(state["core_version"])
            self.assertIsNone(state["python_version"])
        return result.returncode, state

    def test_missing(self):
        self.assertEqual(self.status()[1]["status"], "missing")
        os.mkdir(self.core_dir)
        self.assertEqual(self.status()[1]["status"], "missing")

    def test_ready_with_an_environment_of_1_2_2(self):
        self.create_penv(version="6.1.18")
        code, state = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["core_version"], "6.1.18")
        self.assertEqual(state["python_version"], platform.python_version())

    def test_broken_without_python(self):
        self.create_penv()
        os.remove(self.python_exe)
        self.assertEqual(self.status()[1]["status"], "broken")

    def test_broken_without_the_package(self):
        shutil.rmtree(self.create_penv())
        self.assertEqual(self.status()[1]["status"], "broken")

    def test_broken_when_core_does_not_start(self):
        self.create_penv(starts=False)
        self.assertEqual(self.status()[1]["status"], "broken")

    def test_broken_without_a_finished_installation(self):
        self.create_penv(state=False)
        self.assertEqual(self.status()[1]["status"], "broken")
        for text in ("", "[]", "{"):
            with open(os.path.join(self.penv_dir, "state.json"), "w") as fp:
                fp.write(text)
            self.assertEqual(self.status()[1]["status"], "broken")

    def test_broken_when_only_the_old_environment_is_left(self):
        os.makedirs(self.penv_dir + ".old")
        self.assertEqual(self.status()[1]["status"], "broken")

    def test_other_code_does_not_disturb(self):
        self.create_penv()
        project_dir = os.path.join(self.home, "project")
        os.makedirs(os.path.join(project_dir, "platformio"))
        with open(os.path.join(project_dir, "platformio", "__init__.py"), "w") as fp:
            fp.write("raise SystemExit('wrong code')\n")
        env = dict(self.env, PYTHONPATH=project_dir)
        code, state = self.status(cwd=project_dir, env=env)
        self.assertEqual((code, state["core_version"]), (0, "6.2.0"))

    def test_text(self):
        result = self.run_script("status")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core is not installed in %s\n"
            "To install it: get-platformio.py\n" % self.core_dir,
        )
        self.create_penv()
        result = self.run_script("status")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core 6.2.0 is ready.\n"
            "Run it with: %s\n" % os.path.join(self.penv_dir, BIN, "pio" + EXE),
        )
        os.remove(self.python_exe)
        result = self.run_script("status")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core is broken in %s\n"
            "To repair it: get-platformio.py\n" % self.penv_dir,
        )


class ReadyCoreTest(InstallerTestCase):
    def test_plain_command_changes_nothing(self):
        self.create_penv()
        before = snapshot(self.home)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core 6.2.0 is ready.\n"
            "To upgrade: get-platformio.py upgrade\n",
        )
        result = self.run_script("--json")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["status"], "ready")
        self.assertEqual(snapshot(self.home), before)

    def test_plain_command_really_starts_core(self):
        self.create_penv(starts=False)
        with mock.patch.object(installer, "replace_penv") as replace_penv:
            self.run_main()
        replace_penv.assert_called_once()


class FailureTest(InstallerTestCase):
    def fail(self, error, *args):
        with mock.patch.object(installer, "replace_penv", side_effect=error):
            return self.run_main(*args)

    def test_text(self):
        self.create_penv()
        error = installer.InstallerError("network", "cannot reach pypi.org", "Wait.")
        code, stdout, stderr = self.fail(error, "upgrade")
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(
            stderr,
            "error: cannot reach pypi.org (network)\n"
            "PlatformIO Core 6.2.0 still works. Nothing changed.\n"
            "Next: Wait.\n"
            "Help: https://go.piolabs.com/install/network\n"
            "Log: %s\n" % os.path.join(self.core_dir, ".cache", "installer.log"),
        )

    def test_json(self):
        error = installer.InstallerError("network", "cannot reach pypi.org", "Wait.")
        code, stdout, _ = self.fail(error, "--json")
        state = json.loads(stdout)
        self.assertEqual((code, state["status"]), (1, "missing"))
        self.assertEqual(list(state), JSON_FIELDS)
        self.assertEqual(
            state["error"],
            {
                "code": "network",
                "message": "cannot reach pypi.org",
                "hint": "Wait.",
                "help": "https://go.piolabs.com/install/network",
            },
        )

    def test_core_that_does_not_start_is_not_called_working(self):
        self.create_penv(starts=False)
        error = installer.InstallerError("network", "cannot reach pypi.org", "Wait.")
        _, stdout, stderr = self.fail(error, "--json")
        self.assertEqual(json.loads(stdout)["status"], "broken")
        self.assertNotIn("still works", stderr)

    def test_ctrl_c(self):
        self.create_penv()
        code, stdout, stderr = self.fail(KeyboardInterrupt(), "upgrade", "--json")
        state = json.loads(stdout)
        self.assertEqual(code, 1)
        self.assertEqual(state["error"]["code"], "cancelled")
        self.assertEqual(state["status"], "ready")
        self.assertNotIn("Traceback", stderr)

    def test_unknown_error(self):
        error = ValueError("surprise in %s https://anna:secret@example.com" % self.home)
        code, stdout, stderr = self.fail(error, "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["error"]["code"], "internal")
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("secret", stdout + stderr)
        path = os.path.join(self.core_dir, ".cache", "installer.log")
        self.assertIn("Log: %s\n" % path, stderr)
        with open(path) as fp:
            log = fp.read()
        self.assertIn("Traceback", log)
        self.assertIn("ValueError: surprise in ~", log)
        self.assertNotIn("secret", log)
        self.assertNotIn(self.home, log)
        # The text for GitHub
        link = re.search(
            r"^Report: (https://github\.com/platformio/platformio-core-installer"
            r"/issues/new\?\S+)$",
            stderr,
            re.MULTILINE,
        ).group(1)
        self.assertLess(len(link), 4000)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        body = query["body"][0]
        for text in ("internal", "2.0.0", platform.python_version(), "ValueError"):
            self.assertIn(text, body)
        self.assertNotIn("secret", body)
        self.assertNotIn(self.home, body)

    def test_known_error_of_the_system(self):
        stderr = self.fail(OSError(28, "Kein Platz", "/x"))[2]
        self.assertIn("error: the disk is full (disk-full)\n", stderr)
        stderr = self.fail(installer.explain("ERROR: surprise"))[2]
        self.assertIn("error: surprise (internal)\n", stderr)

    def test_only_unknown_errors_ask_for_a_report(self):
        for code in installer.HINTS:
            error = installer.InstallerError(code, "message")
            stderr = self.fail(error)[2]
            with self.subTest(code=code):
                self.assertEqual("Report: " in stderr, code in ("core", "internal"))
                self.assertIn("(%s)\n" % code, stderr)
                self.assertEqual(stderr.count("Next: "), 1)
                self.assertIn(
                    "Help: https://go.piolabs.com/install/%s\n" % code, stderr
                )
                self.assertIsNone(re.search(r"[^\x00-\x7f]", stderr))


def python_info(version=(3, 12, 1), **changes):
    """What probe_python() returns for a good Python"""
    info = {
        "version": list(version),
        "bits": 64,
        "platform": "linux-x86_64",
        "executable": "/py/%d.%d/bin/python3" % tuple(version[:2]),
        "prefix": "/py/%d.%d" % tuple(version[:2]),
        "base_prefix": "/py/%d.%d" % tuple(version[:2]),
        "conda": False,
        "venv": True,
        "ensurepip": True,
    }
    info.update(changes)
    return info


class PythonProbeTest(InstallerTestCase):
    def test_running_python(self):
        info = installer.probe_python(sys.executable)
        self.assertEqual(info["version"], list(sys.version_info[:3]))
        self.assertEqual(info["prefix"], info["base_prefix"])
        self.assertTrue(info["venv"])

    def test_environment_gives_the_python_outside(self):
        self.create_penv()
        info = installer.probe_python(self.python_exe)
        self.assertEqual(info["version"], list(sys.version_info[:3]))
        self.assertEqual(info["prefix"], info["base_prefix"])
        self.assertFalse(info["executable"].startswith(self.home))

    def test_environment_inside_an_environment(self):
        self.create_penv()
        inner = os.path.join(self.home, "inner")
        subprocess.check_call([self.python_exe, "-m", "venv", "--without-pip", inner])
        info = installer.probe_python(os.path.join(inner, BIN, "python" + EXE))
        self.assertFalse(info["executable"].startswith(self.home))

    def test_not_a_python(self):
        text_file = os.path.join(self.home, "python3")
        with open(text_file, "w") as fp:
            fp.write("no program")
        os.chmod(text_file, 0o755)
        for path in ("", self.home, text_file, os.path.join(self.home, "nothing")):
            with self.subTest(path=path):
                self.assertIsNone(installer.probe_python(path))

    def test_variables_of_another_python_do_not_disturb(self):
        os.environ["PYTHONHOME"] = self.home
        self.assertIsNotNone(installer.probe_python(sys.executable))

    def test_unsuitable(self):
        self.assertIsNone(installer.why_unsuitable(python_info((3, 9, 0))))
        self.assertIsNone(installer.why_unsuitable(python_info((3, 20, 0))))
        self.assertIsNone(installer.why_unsuitable(python_info((4, 0, 0))))
        for info, text in (
            (python_info((3, 8, 20)), "3.8.20"),
            (python_info((2, 7, 18)), "2.7.18"),
            (python_info(conda=True), "Conda"),
            (python_info(platform="mingw_x86_64_ucrt_gnu"), "MSYS2"),
            (python_info(platform="msys-3.5-x86_64"), "MSYS2"),
            (python_info(platform="cygwin-3.5-x86_64"), "Cygwin"),
            (python_info(platform="win32", bits=32), "32-bit"),
            (python_info(venv=False), "venv"),
        ):
            with self.subTest(info=info):
                self.assertIn(text, installer.why_unsuitable(info))
        # Raspberry Pi OS has a 32-bit variant
        self.assertIsNone(
            installer.why_unsuitable(python_info(platform="linux-armv7l", bits=32))
        )


class PythonSearchTest(InstallerTestCase):
    def setUp(self):
        super().setUp()
        self.pythons = {}
        self.probed = []
        patcher = mock.patch.object(installer, "probe_python", side_effect=self.probe)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The stub of Apple in /usr/bin has its own test
        os.environ["PATH"] = ""

    def probe(self, path):
        self.probed.append(path)
        return self.pythons.get(path)

    def add(self, folder, name, info):
        """Put a program into a folder of PATH"""
        folder = os.path.join(self.home, folder)
        if not os.path.isdir(folder):
            os.mkdir(folder)
            os.environ["PATH"] += os.pathsep + folder
        path = os.path.join(folder, name + EXE)
        with open(path, "w"):
            pass
        self.pythons[path] = info
        return path

    def choose(self, running, wished=None):
        self.pythons[sys.executable] = running
        return installer.choose_python(wished)

    def assert_no_python(self, texts, running, wished=None):
        with self.assertRaises(installer.InstallerError) as context:
            self.choose(running, wished)
        self.assertEqual(context.exception.code, "python")
        for text in texts:
            self.assertIn(text, context.exception.message)
        self.assertIn("3.9", context.exception.hint)
        self.assertIn("--python", context.exception.hint)

    def test_the_running_python_wins_over_a_newer_one(self):
        self.add("a", "python3.14", python_info((3, 14, 0)))
        self.assertEqual(self.choose(python_info((3, 9, 6)))["version"], [3, 9, 6])
        self.assertEqual(self.probed, [sys.executable])

    def test_the_wished_python_wins(self):
        path = self.add("a", "python3.10", python_info((3, 10, 1)))
        chosen = self.choose(python_info((3, 14, 0)), path)
        self.assertEqual(chosen["version"], [3, 10, 1])

    def test_an_unsuitable_wished_python_is_not_replaced(self):
        path = self.add("a", "python3", python_info((3, 8, 1)))
        self.assert_no_python([path, "3.8.1"], python_info(), path)
        self.assert_no_python(["/no/python"], python_info(), "/no/python")

    def test_the_newest_in_path(self):
        self.add("a", "python", python_info((2, 7, 18)))
        self.add("a", "python3", python_info((3, 6, 8)))
        self.add("a", "python3.9", python_info((3, 9, 1)))
        self.add("b", "python3.14", python_info((3, 14, 2)))
        self.add("b", "python3.15", python_info((3, 15, 0), conda=True))
        self.add("c", "python3.10", python_info((3, 10, 1)))
        for running in (
            python_info((3, 6, 8)),
            python_info((3, 14, 0), conda=True),
            None,
        ):
            with self.subTest(running=running):
                self.assertEqual(self.choose(running)["version"], [3, 14, 2])

    def test_the_first_of_two_equal_versions(self):
        first = self.add("a", "python3", python_info((3, 12, 1), executable="first"))
        self.add("b", "python3", python_info((3, 12, 1), executable="second"))
        self.assertTrue(first)
        self.assertEqual(self.choose(None)["executable"], "first")

    def test_names(self):
        good = {
            self.add("a", name, None)
            for name in ("python", "python3", "python3.9", "python3.123")
        }
        for name in ("python2", "python3-config", "python3.9-config", "pythonw", "py"):
            self.add("a", name, None)
        self.assert_no_python([], None)
        self.assertEqual(set(self.probed) - {sys.executable}, good)

    def test_folders_that_are_not_absolute(self):
        os.mkdir(os.path.join(self.home, "rel"))
        self.add("rel", "python3", python_info())
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.home)
        with open("python3" + EXE, "w"):
            pass
        os.environ["PATH"] = os.pathsep.join(["rel", ".", "", "/no/such/folder"])
        self.assert_no_python([], None)
        self.assertEqual(self.probed, [sys.executable])

    @unittest.skipIf(os.name == "nt", "links need more rights on Windows")
    def test_links_to_the_same_python_are_probed_once(self):
        path = self.add("a", "python3.12", python_info())
        for name in ("python", "python3"):
            link = os.path.join(os.path.dirname(path), name)
            os.symlink(path, link)
            self.pythons[link] = python_info()
        self.choose(None)
        self.assertEqual(len(self.probed), 2)

    def test_nothing_suitable(self):
        self.add("a", "python3.8", python_info((3, 8, 1)))
        self.assert_no_python(["3.9", "3.6.8"], python_info((3, 6, 8)))
        self.assert_no_python(["Conda"], python_info(conda=True))

    def test_stub_of_apple_opens_no_window(self):
        with mock.patch.object(installer.sys, "platform", "darwin"):
            with mock.patch.object(installer.subprocess, "call", return_value=2):
                self.assertTrue(installer.is_apple_stub("/usr/bin/python3"))
                self.assertFalse(installer.is_apple_stub("/usr/local/bin/python3"))
            with mock.patch.object(installer.subprocess, "call", return_value=0):
                self.assertFalse(installer.is_apple_stub("/usr/bin/python3"))
        with mock.patch.object(installer.sys, "platform", "linux"):
            self.assertFalse(installer.is_apple_stub("/usr/bin/python3"))


class HandOverTest(InstallerTestCase):
    """Real processes: a Python inside an environment hands over to the one outside"""

    def setUp(self):
        super().setUp()
        self.create_penv()
        # A copy that tells what arrives at the installation
        self.script = os.path.join(self.home, "J\u00f6rg's files", "get-platformio.py")
        os.mkdir(os.path.dirname(self.script))
        with open(SCRIPT) as fp:
            source = fp.read()
        with open(self.script, "w") as fp:
            fp.write(
                source.replace(
                    'if __name__ == "__main__":',
                    "def replace_penv(core_dir, args, info, lock):\n"
                    "    seen = dict(vars(args), exe=sys.executable, core=core_dir)\n"
                    "    seen['pid'] = os.getpid()\n"
                    "    print(json.dumps(seen))\n"
                    "    sys.exit(7)\n\n\n"
                    'if __name__ == "__main__":',
                )
            )

    def start(self, python, *args, **env):
        return subprocess.run(
            [python, self.script] + list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=dict(self.env, **env),
            cwd=self.home,
        )

    def test_options_and_exit_code(self):
        result = self.start(
            self.python_exe, "upgrade", "--core-version", "7.0.0rc1", "--json"
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        seen = json.loads(result.stdout)
        self.assertFalse(seen["exe"].startswith(self.home), seen["exe"])
        self.assertEqual(seen["core"], self.core_dir)
        self.assertEqual(
            (seen["command"], seen["core_version"], seen["json"], seen["verbose"]),
            ("upgrade", "7.0.0rc1", True, False),
        )
        # The user did not ask for a certain Python
        self.assertIsNone(seen["python"])

    def test_without_a_replaced_process_as_on_windows(self):
        with mock.patch.object(installer, "IS_WINDOWS", True):
            with self.assertRaises(SystemExit) as context:
                installer.start_again(
                    [sys.executable, "-c", "raise SystemExit(7)"], self.env
                )
        self.assertEqual(context.exception.code, 7)

    @unittest.skipIf(
        installer.why_unsuitable(installer.probe_python(sys.executable)),
        "the Python that runs the tests is not suitable for Core",
    )
    def test_wished_python(self):
        result = self.start(sys.executable, "upgrade", "--python", self.python_exe)
        self.assertEqual(result.returncode, 7, result.stderr)
        seen = json.loads(result.stdout)
        self.assertEqual(seen["python"], self.python_exe)
        self.assertFalse(seen["exe"].startswith(self.home), seen["exe"])

    def test_same_python_does_not_start_again(self):
        with mock.patch.object(installer, "start_again") as start_again:
            info = installer.probe_python(sys.executable)
            installer.hand_over(info, [])
            start_again.assert_not_called()
            installer.hand_over(python_info(), [])
            start_again.assert_called_once()

    def test_two_versions_in_the_same_folder(self):
        """On many Linux systems, all versions of Python live in /usr"""
        info = installer.probe_python(sys.executable)
        info["version"] = [3, info["version"][1] + 1, 0]
        with mock.patch.object(installer, "start_again") as start_again:
            installer.hand_over(info, [])
        start_again.assert_called_once()

    def test_variables_of_the_old_python_stay_behind(self):
        result = self.start(self.python_exe, "upgrade", PYTHONPATH=self.home)
        self.assertEqual(result.returncode, 7, result.stderr)
        with open(os.path.join(self.home, "argparse.py"), "w") as fp:
            fp.write("raise SystemExit('wrong code')\n")
        with mock.patch.object(installer, "start_again") as start_again:
            os.environ["PYTHONPATH"] = os.environ["PYTHONHOME"] = self.home
            installer.hand_over(python_info(), [])
        env = start_again.call_args[0][1]
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONHOME", env)

    def test_healthy_core_needs_no_other_python(self):
        with mock.patch.object(installer, "choose_python") as choose_python:
            code, stdout, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("is ready", stdout)
        choose_python.assert_not_called()

    @unittest.skipIf(os.name == "nt", "too long for a command line of Windows")
    def test_without_a_file(self):
        """python -c "$(curl ...)" works, but cannot start the file again"""
        with open(SCRIPT) as fp:
            source = fp.read()
        result = subprocess.run(
            [self.python_exe, "-c", source, "upgrade"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=self.env,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("(python)", result.stderr)
        self.assertIn("save get-platformio.py", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_error_after_a_wrong_python(self):
        result = self.start(sys.executable, "--python", "/no/python", "--json")
        self.assertEqual(result.returncode, 1)
        state = json.loads(result.stdout)
        self.assertEqual(state["error"]["code"], "python")
        self.assertEqual(state["status"], "ready")


class VersionTest(unittest.TestCase):
    def test_same_version(self):
        for first, second, same in (
            ("7.0.0", "7.0.0", True),
            ("7.0", "7.0.0", True),
            ("7.0.0rc1", "7.0rc1", True),
            ("6.1.19.post1", "6.1.19.post1", True),
            ("7.0.0rc1", "7.0.0", False),
            ("6.1.19.post1", "6.1.19", False),
            ("6.1.1", "6.1.10", False),
        ):
            with self.subTest(first=first, second=second):
                self.assertEqual(
                    installer.version_key(first) == installer.version_key(second), same
                )


class PipTest(InstallerTestCase):
    PAGE = """
        <a href="../../files/pip-9.0.3-py2.py3-none-any.whl#sha256=aa"
           data-requires-python="&gt;=2.6,!=3.0.*">pip-9.0.3-py2.py3-none-any.whl</a>
        <a href="/files/pip-26.0.1-py3-none-any.whl#sha256=bb"
           data-requires-python="&gt;=3.9">pip-26.0.1-py3-none-any.whl</a>
        <a href="/files/pip-26.4b1-py3-none-any.whl#sha256=cc">beta</a>
        <a href="/files/pip-26.3.1-py3-none-any.whl#sha256=dd"
           data-requires-python="&gt;=3.10">pip-26.3.1-py3-none-any.whl</a>
        <a href="/files/pip-26.4-py3-none-any.whl#sha256=ee" data-yanked="bad">y</a>
        <a href="/files/pip-27.0.tar.gz#sha256=ff">source</a>
    """

    def test_newest_pip_for_a_python(self):
        for version, name, digest in (
            ([3, 9, 6], "pip-26.0.1", "bb"),
            ([3, 10, 0], "pip-26.3.1", "dd"),
            ([3, 8, 0], "pip-9.0.3", "aa"),
        ):
            with self.subTest(version=version):
                url, sha256 = installer.find_pip(
                    self.PAGE, "https://u:p@example.com/a/simple/pip/", version
                )
                self.assertIn(name, url)
                self.assertTrue(url.startswith("https://u:p@example.com/"), url)
                self.assertEqual(sha256, digest)
        self.assertIsNone(installer.find_pip("<html>", "https://x/", [3, 9, 0]))

    def test_options_of_pip(self):
        config = os.path.join(self.home, "pip.conf")
        with open(config, "w") as fp:
            fp.write("[global]\nindex-url = https://a/simple\n[install]\ncert = c\n")
        with mock.patch.dict(os.environ, {"PIP_CONFIG_FILE": config}):
            os.environ.pop("PIP_INDEX_URL", None)
            self.assertEqual(installer.read_pip_option("index-url"), "https://a/simple")
            self.assertEqual(installer.read_pip_option("cert"), "c")
            self.assertIsNone(installer.read_pip_option("proxy"))
            os.environ["PIP_INDEX_URL"] = "https://b/simple"
            self.assertEqual(installer.read_pip_option("index-url"), "https://b/simple")

    def test_socks_proxy(self):
        """pip says it, but this download works without pip"""
        for name in ("HTTPS_PROXY", "PIP_PROXY"):
            with mock.patch.dict(os.environ, {name: "socks5://127.0.0.1:9"}):
                with self.assertRaises(installer.InstallerError) as context:
                    installer.fetch("https://index.test/simple/pip/")
            self.assertEqual(context.exception.code, "proxy")

    def assert_fetch_fails(self, url, code, part):
        with self.assertRaises(installer.InstallerError) as context:
            installer.fetch(url)
        self.assertEqual(context.exception.code, code)
        self.assertIn(part, context.exception.message)

    def test_connection_lost_in_the_middle(self):
        with mock.patch("urllib.request.OpenerDirector.open") as open_url:
            response = open_url.return_value.__enter__.return_value
            response.read.side_effect = http.client.IncompleteRead(b"abc", 997)
            self.assert_fetch_fails("https://index.test/pip/", "network", "index.test")

    def test_wrong_address_of_the_index(self):
        for address in ("index.test/simple/pip/", "index.test:8080/simple/pip/"):
            with self.subTest(address=address):
                self.assert_fetch_fails(address, "package", address)

    def test_certificate_that_cannot_be_read(self):
        wrong = os.path.join(self.home, "wrong.pem")
        with open(wrong, "w") as fp:
            fp.write("no certificate")
        for path in (wrong, os.path.join(self.home, "missing.pem")):
            with self.subTest(path=path), mock.patch.dict(
                os.environ, {"PIP_CERT": path}
            ):
                self.assert_fetch_fails("https://127.0.0.1:9/", "certificate", path)

    def test_development_version(self):
        self.assertEqual(installer.core_requirement(None), "platformio")
        self.assertEqual(installer.core_requirement("7.0.0"), "platformio==7.0.0")
        self.assertEqual(
            installer.core_requirement("dev"),
            "https://github.com/platformio/platformio-core/archive/develop.zip",
        )


class RemoveTreeTest(InstallerTestCase):
    @unittest.skipIf(os.name == "nt", "links need more rights on Windows")
    def test_links_and_files_without_the_right_to_write(self):
        outside = os.path.join(self.home, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, "file"), "w"):
            pass
        os.chmod(os.path.join(outside, "file"), 0o444)
        tree = os.path.join(self.home, "tree")
        os.makedirs(os.path.join(tree, "locked"))
        os.symlink(outside, os.path.join(tree, "locked", "folder"))
        os.symlink(os.path.join(outside, "file"), os.path.join(tree, "locked", "file"))
        os.chmod(os.path.join(tree, "locked"), 0o555)
        installer.remove_tree(tree)
        self.assertFalse(os.path.lexists(tree))
        mode = os.stat(os.path.join(outside, "file")).st_mode & 0o777
        self.assertEqual(mode, 0o444)
        os.symlink(outside, tree)
        installer.remove_tree(tree)
        self.assertFalse(os.path.lexists(tree))
        self.assertTrue(os.path.isfile(os.path.join(outside, "file")))
        installer.remove_tree(tree)


class ExplainTest(unittest.TestCase):
    def test_texts(self):
        for code, part, text in FAILURES:
            with self.subTest(text=text):
                error = installer.explain(text)
                self.assertEqual(error.code, code)
                self.assertIn(part, error.message)
                self.assertTrue(error.message)
                self.assertTrue(error.hint)
                self.assertNotIn("\n", error.message + error.hint)

    def test_errors_of_the_system(self):
        self.assertEqual(
            installer.explain(str(OSError(28, "Kein Platz", "/x"))).code, "disk-full"
        )
        self.assertEqual(
            installer.explain(str(PermissionError(13, "Nein", "/x"))).code,
            "permission",
        )

    def test_each_code_has_one_next_step(self):
        self.assertEqual(
            set(installer.HINTS),
            set(
                "python system sudo busy in-use permission disk-full network proxy "
                "certificate package blocked core internal cancelled".split()
            ),
        )

    def test_login_of_the_index_stays_secret(self):
        error = installer.explain(
            "Looking in indexes: https://anna:secret@example.com/simple\n" + NOT_FOUND
        )
        self.assertIn("example.com", error.message)
        self.assertNotIn("secret", error.message)
        self.assertNotIn("anna", error.message)


class CleanTest(InstallerTestCase):
    def test_home(self):
        home = os.path.join(self.home, "J\u00f6rg")
        os.environ["HOME"] = os.environ["USERPROFILE"] = home
        for text in (
            "File '%s/x'" % home,
            "File %r" % (home + "/x"),
            "File %a" % (home + "/x"),
            pathlib.Path(home, "x").as_uri(),
        ):
            with self.subTest(text=text):
                cleaned = installer.clean(text)
                self.assertIn("~/x", cleaned)
                self.assertNotIn("rg", cleaned)
        self.assertEqual(installer.clean(home + "/a:" + home), "~/a:~")

    def test_other_homes(self):
        for text in (
            "/home/anna/x",
            "/Users/anna/x",
            "C:\\Users\\Anna Lena\\x",
            "c:\\\\users\\\\ANNA~1\\\\x",
        ):
            with self.subTest(text=text):
                self.assertTrue(installer.clean(text).startswith("~"))
                self.assertNotIn("anna", installer.clean(text).lower())

    def test_home_of_root_and_no_home(self):
        for home, text, cleaned in (
            ("/", "/usr/bin/python3", "/usr/bin/python3"),
            ("/root", "/root/x /rootfs", "~/x /rootfs"),
        ):
            os.environ["HOME"] = os.environ["USERPROFILE"] = home
            self.assertEqual(installer.clean(text), cleaned)

    def test_logins(self):
        for text in (
            "https://anna:secret@example.com/simple",
            "https://token-secret@example.com/simple",
            "http://anna:p@secret@example.com:8080/",
            "proxy anna:secret@example.com:8080",
        ):
            with self.subTest(text=text):
                cleaned = installer.clean(text)
                self.assertNotIn("secret", cleaned)
                self.assertNotIn("anna", cleaned)
                self.assertIn("example.com", cleaned)
        for text in ("https://example.com/a@b", "python@3.15", "no login here: a, b"):
            self.assertEqual(installer.clean(text), text)


class LogTest(InstallerTestCase):
    def test_new_and_clean_at_each_run(self):
        log = installer.Log()
        path = os.path.join(self.core_dir, ".cache", "installer.log")
        log.write("before the file is open, in " + self.home)
        log.open(self.core_dir)
        log.write("https://anna:secret@example.com")
        with open(path) as fp:
            text = fp.read()
        self.assertIn("before the file is open, in ~", text)
        self.assertNotIn("secret", text)
        log.close()
        log = installer.Log()
        log.open(self.core_dir)
        log.close()
        self.assertEqual(os.path.getsize(path), 0)

    def test_a_log_that_cannot_be_written_is_no_error(self):
        with open(self.core_dir, "w"):
            pass
        log = installer.Log()
        log.open(self.core_dir)
        log.write("text")
        self.assertIsNone(log.path)
        self.assertEqual(log.lines, ["text"])


class StepTest(InstallerTestCase):
    def run_step(self, code, verbose):
        stderr = io.StringIO()
        log = installer.Log(verbose)
        with mock.patch.object(installer, "LOG", log), tempfile.TemporaryFile() as lock:
            with contextlib.redirect_stderr(stderr):
                installer.run_step([sys.executable, "-c", code], lock)
        return stderr.getvalue(), "\n".join(log.lines)

    def test_output(self):
        code = "print('see https://anna:secret@example.com')"
        shown, log = self.run_step(code, verbose=False)
        self.assertEqual(shown, "")
        self.assertIn("see https://example.com", log)
        shown, log = self.run_step(code, verbose=True)
        self.assertIn("see https://example.com", shown)
        self.assertNotIn("secret", shown + log)

    def test_failure(self):
        with self.assertRaises(installer.InstallerError) as context:
            self.run_step("raise SystemExit('[Errno 28] voll')", verbose=False)
        self.assertEqual(context.exception.code, "disk-full")


class ChecksTest(InstallerTestCase):
    def assert_refused(self, code, *texts):
        with self.assertRaises(installer.InstallerError) as context:
            installer.check_before_change(self.core_dir)
        self.assertEqual(context.exception.code, code)
        for text in texts:
            self.assertIn(text, context.exception.message + context.exception.hint)

    def test_good(self):
        installer.check_before_change(self.core_dir)
        self.assertFalse(os.path.exists(self.core_dir))

    def test_system(self):
        for name in ("android", "cygwin", "msys"):
            with mock.patch.object(installer.sys, "platform", name):
                self.assert_refused("system")
        with mock.patch.object(
            installer.sys, "getandroidapilevel", lambda: 30, create=True
        ):
            self.assert_refused("system")
        for native, refused in ((None, True), ("AMD64", False)):
            env = {"PROCESSOR_ARCHITECTURE": "x86"}
            if native:  # a 32-bit Python on a 64-bit Windows
                env["PROCESSOR_ARCHITEW6432"] = native
            with mock.patch.object(installer, "IS_WINDOWS", True):
                with mock.patch.dict(os.environ, env):
                    if refused:
                        self.assert_refused("system")
                    else:
                        installer.check_system()

    @unittest.skipIf(os.name == "nt", "there is no sudo")
    def test_sudo(self):
        def refused(user, sudo_uid, owner, core_dir):
            env = {"SUDO_UID": sudo_uid} if sudo_uid else {}
            with mock.patch.object(installer.os, "geteuid", lambda: user):
                with mock.patch.dict(os.environ, env):
                    if not sudo_uid:
                        os.environ.pop("SUDO_UID", None)
                    with mock.patch.object(installer, "get_owner", lambda _: owner):
                        try:
                            installer.check_sudo(core_dir)
                        except installer.InstallerError as exc:
                            self.assertEqual(exc.code, "sudo")
                            return True
            return False

        self.assertTrue(refused(0, "1000", 1000, self.core_dir))
        # a normal user; root in a container; root in its own home; another folder
        self.assertFalse(refused(1000, None, 1000, self.core_dir))
        self.assertFalse(refused(0, None, 1001, self.core_dir))
        self.assertFalse(refused(0, "1000", 0, self.core_dir))
        self.assertFalse(refused(0, "1000", 1000, "/opt/platformio"))

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "root may write everywhere")
    def test_no_right_to_write(self):
        os.makedirs(self.penv_dir)
        for path in (self.penv_dir, self.core_dir, self.home):
            if path == self.home:
                shutil.rmtree(self.core_dir)
            os.chmod(path, 0o555)
            try:
                self.assert_refused("permission", path)
            finally:
                os.chmod(path, 0o755)


def windows_error(number, kind=OSError):
    """An error as Windows gives it, also on other systems"""
    exc = kind("[WinError %d] Zugriff verweigert" % number)
    exc.winerror = number
    return exc


class WindowsCoreDirTest(InstallerTestCase):
    """The folder in the root of the disk, for user names with special letters"""

    def setUp(self):
        super().setUp()
        self.short_dir = os.path.join(self.home, "root", ".platformio")
        os.mkdir(os.path.dirname(self.short_dir))
        del os.environ["PLATFORMIO_CORE_DIR"]
        for name, value in (
            ("IS_WINDOWS", True),
            ("get_short_core_dir", lambda path: self.short_dir),
        ):
            patcher = mock.patch.object(installer, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def set_user(self, name):
        home = os.path.join(self.home, name)
        os.environ["USERPROFILE"] = home
        return os.path.join(home, ".platformio")

    def test_usual_name(self):
        core_dir = self.set_user("Anna Lena")
        self.assertEqual(installer.get_core_dir(create=True), core_dir)
        self.assertFalse(os.path.exists(self.short_dir))

    def test_existing_folder_wins(self):
        os.mkdir(self.short_dir)
        for name in ("Anna", "J\u00f6rg"):
            self.set_user(name)
            self.assertEqual(installer.get_core_dir(), self.short_dir)
        os.environ["PLATFORMIO_CORE_DIR"] = self.core_dir
        self.assertEqual(installer.get_core_dir(create=True), self.core_dir)

    def test_special_letters(self):
        core_dir = self.set_user("J\u00f6rg")
        self.assertEqual(installer.get_core_dir(), core_dir)
        self.assertFalse(os.path.exists(self.short_dir), "status changes nothing")
        self.assertEqual(installer.get_core_dir(create=True), self.short_dir)
        self.assertTrue(os.path.isdir(self.short_dir))
        self.assertEqual(installer.get_core_dir(), self.short_dir)

    def test_no_right_to_create_the_folder(self):
        core_dir = self.set_user("J\u00f6rg")
        with mock.patch.object(installer.os, "mkdir", side_effect=PermissionError):
            self.assertEqual(installer.get_core_dir(create=True), core_dir)

    def test_present_core_is_not_left_behind(self):
        core_dir = self.set_user("J\u00f6rg")
        for name in ("penv", "penv.old"):
            os.makedirs(os.path.join(core_dir, name))
            self.assertEqual(installer.get_core_dir(create=True), core_dir)
            os.rmdir(os.path.join(core_dir, name))
        self.assertFalse(os.path.exists(self.short_dir))

    def test_only_an_installation_creates_the_folder(self):
        core_dir = self.set_user("J\u00f6rg")
        with mock.patch.object(installer, "run_command") as run_command:
            run_command.return_value = ({}, [], 0)
            self.run_main("status")
            self.assertEqual(run_command.call_args[0][0], core_dir)
            self.run_main()
            self.assertEqual(run_command.call_args[0][0], self.short_dir)


class WindowsTest(InstallerTestCase):
    """The parts for Windows, with simulated errors, on every system"""

    def setUp(self):
        super().setUp()
        for target, name, value in (
            (installer, "IS_WINDOWS", True),
            (installer.time, "sleep", mock.Mock()),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_names_of_files(self):
        with mock.patch.object(installer.os, "path", ntpath):
            self.assertEqual(
                installer.get_program("C:\\x\\penv", "pio"),
                "C:\\x\\penv\\Scripts\\pio.exe",
            )
            self.assertEqual(
                installer.get_short_core_dir("D:\\Users\\J\u00f6rg\\.platformio"),
                "D:\\.platformio",
            )

    def test_disk_that_does_not_exist(self):
        real, count = ntpath.dirname, []

        def dirname(path):
            count.append(path)
            self.assertLess(len(count), 50, "endless loop")
            return real(path)

        with mock.patch.object(installer.os, "path", ntpath), mock.patch.object(
            ntpath, "exists", return_value=False
        ), mock.patch.object(ntpath, "dirname", dirname):
            with self.assertRaises(installer.InstallerError) as context:
                installer.check_writable("Z:\\pio\\core")
        self.assertEqual(context.exception.code, "permission")
        self.assertIn("Z:\\", context.exception.message)

    def test_the_same_python_in_other_letters(self):
        first = python_info(base_prefix="C:\\Python313")
        second = python_info(base_prefix="c:\\python313")
        with mock.patch.object(installer.os, "path", ntpath):
            self.assertTrue(installer.is_same_python(first, second))

    def test_configuration_of_pip(self):
        for is_windows, name in ((True, "pip.ini"), (False, "pip.conf")):
            penv_dir = os.path.join(self.home, name + "-test")
            os.mkdir(penv_dir)
            with mock.patch.object(installer, "IS_WINDOWS", is_windows):
                with mock.patch.object(installer, "run_step"):
                    installer.create_penv(penv_dir, python_info(ensurepip=True), None)
            self.assertEqual(os.listdir(penv_dir), [name])

    def test_antivirus_holds_a_file_for_a_moment(self):
        os.makedirs(self.penv_dir)
        old_dir = self.penv_dir + ".old"
        real_rename, errors = os.rename, [windows_error(5, PermissionError)] * 3

        def rename(source, target):
            if errors:
                raise errors.pop()
            real_rename(source, target)

        with mock.patch.object(installer.os, "rename", rename):
            installer.insist(installer.os.rename, self.penv_dir, old_dir)
        self.assertTrue(os.path.isdir(old_dir))

    def test_old_core_comes_back_when_a_file_is_held_for_a_moment(self):
        old_dir = self.penv_dir + ".old"
        os.makedirs(self.penv_dir)
        os.makedirs(os.path.join(old_dir, "good"))
        real_rmtree, errors = shutil.rmtree, [windows_error(32, PermissionError)] * 4

        def rmtree(path):
            if errors:
                raise errors.pop()
            real_rmtree(path)

        with mock.patch.object(installer.shutil, "rmtree", rmtree):
            installer.bring_back(self.penv_dir, old_dir)
        self.assertTrue(os.path.isdir(os.path.join(self.penv_dir, "good")))
        self.assertFalse(os.path.exists(old_dir))

    def test_in_use(self):
        os.makedirs(os.path.join(self.penv_dir, "good"))
        before = snapshot(self.home)
        args = installer.parse_args(["upgrade"])
        # Windows says "access denied" for a folder with an open file
        for number in (5, 32):
            error = windows_error(number, PermissionError)
            with mock.patch.object(installer.os, "rename", side_effect=error):
                with self.assertRaises(installer.InstallerError) as context:
                    installer.replace_penv(self.core_dir, args, python_info(), None)
            self.assertEqual(context.exception.code, "in-use")
            self.assertIn("VS Code", context.exception.hint)
        self.assertEqual(snapshot(self.home), before)

    def test_other_systems_do_not_wait(self):
        with mock.patch.object(installer, "IS_WINDOWS", False):
            with self.assertRaises(FileNotFoundError):
                installer.insist(os.rename, self.penv_dir, self.penv_dir + ".old")
        installer.time.sleep.assert_not_called()

    def test_blocked_program(self):
        for number in (4551, 1260, 225):
            error = windows_error(number)
            with mock.patch.object(installer.subprocess, "Popen", side_effect=error):
                with self.assertRaises(OSError) as context:
                    installer.run_step(["python.exe"], None)
            error = installer.explain_exception(context.exception)
            self.assertEqual(error.code, "blocked")

    def test_no_right_to_write_names_the_folder(self):
        error = installer.explain_exception(PermissionError(13, "Nein", "/some/folder"))
        self.assertEqual(error.code, "permission")
        self.assertIn("/some/folder", error.message)

    def check_launcher(self, **kwargs):
        state = installer.read_state(self.core_dir)
        with mock.patch.object(installer.subprocess, "run", **kwargs) as run:
            warning = installer.check_launcher(state)
        return state, warning, run

    def test_launcher_that_starts(self):
        _, warning, run = self.check_launcher()
        self.assertIsNone(warning)
        self.assertEqual(
            run.call_args[0][0],
            [os.path.join(self.penv_dir, "Scripts", "pio.exe"), "--version"],
        )

    def test_blocked_launcher(self):
        state, warning, _ = self.check_launcher(side_effect=windows_error(4551))
        self.assertIn("WinError 4551", warning)
        self.assertTrue(warning.endswith(state["python_exe"] + " -m platformio"))
        self.assertNotIn("Zugriff", warning)

    def test_slow_launcher_is_not_blocked(self):
        error = subprocess.TimeoutExpired("pio.exe", 60)
        self.assertIsNone(self.check_launcher(side_effect=error)[1])

    def test_other_systems_do_not_start_the_launcher(self):
        with mock.patch.object(installer, "IS_WINDOWS", False):
            _, warning, run = self.check_launcher()
        self.assertIsNone(warning)
        run.assert_not_called()

    def test_ctrl_break(self):
        with mock.patch.object(signal, "SIGBREAK", signal.SIGABRT, create=True):
            self.assertIn(signal.SIGABRT, load_installer().STOP_SIGNALS)


class WarningTest(InstallerTestCase):
    """Core is ready, but Windows blocks pio.exe"""

    def upgrade(self, *args):
        self.create_penv()
        with mock.patch.object(installer, "replace_penv"), mock.patch.object(
            installer, "choose_python"
        ), mock.patch.object(installer, "hand_over"), mock.patch.object(
            installer, "check_launcher", return_value="pio.exe is blocked"
        ):
            return self.run_main("upgrade", *args)

    def test_text(self):
        code, stdout, stderr = self.upgrade()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "warning: pio.exe is blocked\n")
        self.assertEqual(
            stdout,
            "PlatformIO Core 6.2.0 is ready.\n"
            "Run it with: %s -m platformio\n" % self.python_exe,
        )

    def test_json(self):
        code, stdout, _ = self.upgrade("--json")
        state = json.loads(stdout)
        self.assertEqual((code, state["status"]), (0, "ready"))
        self.assertEqual(state["warning"], "pio.exe is blocked")
        self.assertIsNone(state["error"])


class OutputTest(InstallerTestCase):
    def test_code_pages(self):
        """Windows programs get the output in the code page of the system"""
        name = "J\u00f6rg \u0418\u0432\u0430\u043d \u5f20"
        env = dict(self.env, PLATFORMIO_CORE_DIR=os.path.join(self.home, name))
        for encoding in ("cp437", "cp1252", "cp1251", "cp932", "cp65001"):
            for args in (["status"], ["--python", os.path.join(self.home, name)]):
                with self.subTest(encoding=encoding, args=args):
                    env["PYTHONIOENCODING"] = encoding
                    try:
                        "".encode(encoding)
                    except LookupError:
                        continue  # cp65001 exists since Python 3.8, or on Windows
                    result = subprocess.run(
                        [sys.executable, SCRIPT] + args,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                    )
                    self.assertIn(result.returncode, (1, 3))
                    output = (result.stdout + result.stderr).decode(encoding)
                    shown = name.encode(encoding, "backslashreplace").decode(encoding)
                    self.assertIn(shown, output)
                    self.assertNotIn("Traceback", output)

    def test_path_with_letters_that_the_console_cannot_show(self):
        core_dir = os.path.join(self.home, "J\u00f6rg")
        for encoding, shown in (("utf-8", "J\u00f6rg"), ("ascii", "J\\xf6rg")):
            env = dict(self.env, PLATFORMIO_CORE_DIR=core_dir)
            env["PYTHONIOENCODING"] = encoding
            result = subprocess.run(
                [sys.executable, SCRIPT, "status"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertIn(shown, result.stdout.decode(encoding))

    def test_json_is_ascii(self):
        core_dir = os.path.join(self.home, "J\u00f6rg")
        env = dict(self.env, PLATFORMIO_CORE_DIR=core_dir)
        result = self.run_script("status", "--json", env=env)
        self.assertIsNone(re.search(r"[^\x00-\x7f]", result.stdout))
        self.assertEqual(json.loads(result.stdout)["core_dir"], core_dir)


if __name__ == "__main__":
    unittest.main()
