"""Fast tests: no network and no real installation of PlatformIO Core.

Run them with: python -m unittest tests/test_fast.py
"""

import ast
import contextlib
import importlib.util
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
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
        """Run main() in this process, so that a test can replace its parts"""
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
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
            "Help: https://go.piolabs.com/install/network\n",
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
        code, stdout, stderr = self.fail(ValueError("surprise"), "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["error"]["code"], "internal")
        self.assertNotIn("Traceback", stderr)


class OutputTest(InstallerTestCase):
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
