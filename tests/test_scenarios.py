"""Real installations from a local package index.

Run them with: python -m unittest tests/test_scenarios.py

Most scenarios install a tiny package in the place of PlatformIO Core. The ones
with the real packages need a folder with their files:

    pip download --only-binary=:all: -d FOLDER platformio pip
    INSTALLER_TEST_PACKAGES=FOLDER python -m unittest tests/test_scenarios.py
"""

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TESTS_DIR)

from package_index import PackageIndex, create_core_wheel

REPO_DIR = os.path.dirname(TESTS_DIR)
SCRIPT = os.path.join(REPO_DIR, "get-platformio.py")
PACKAGES = os.environ.get("INSTALLER_TEST_PACKAGES")
# The path of a pio.exe that a rule of Windows blocks, see ci.yml
BLOCKED = os.environ.get("INSTALLER_TEST_BLOCKED")
IS_WINDOWS = os.name == "nt"
BIN = "Scripts" if IS_WINDOWS else "bin"
EXE = ".exe" if IS_WINDOWS else ""

# Loads the installer, lets a test replace a part of it, and runs it
DRIVER = """
import importlib.util, os, signal, sys
spec = importlib.util.spec_from_file_location("get_platformio", %r)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
def die(*args, **kwargs):
    if os.name == "nt":
        os._exit(9)  # like a kill: nothing cleans up
    os.kill(os.getpid(), signal.SIGKILL)
%%s
sys.exit(m.main(sys.argv[1:]))
""" % SCRIPT


def load_installer():
    spec = importlib.util.spec_from_file_location("get_platformio", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load_installer()
RUNNING_PYTHON = installer.probe_python(sys.executable)


def restore_ctrl_c():
    signal.signal(signal.SIGINT, signal.default_int_handler)


def setUpModule():
    reason = installer.why_unsuitable(RUNNING_PYTHON)
    if reason:
        raise unittest.SkipTest("the Python that runs the tests " + reason)


class ScenarioTestCase(unittest.TestCase):
    def setUp(self):
        folder = os.path.realpath(tempfile.mkdtemp(prefix="installer-test-"))
        self.addCleanup(installer.remove_tree, folder)
        self.home = os.path.join(folder, "secret-user")
        os.mkdir(self.home)
        self.packages = os.path.join(self.home, "packages")
        os.mkdir(self.packages)
        if not RUNNING_PYTHON["ensurepip"] and PACKAGES:
            # Without ensurepip, as on Debian, pip comes from the index too
            for name in os.listdir(PACKAGES):
                if name.startswith("pip-"):
                    shutil.copy(os.path.join(PACKAGES, name), self.packages)
        self.index = PackageIndex(self.packages)
        self.index.__enter__()
        self.addCleanup(self.index.__exit__)
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PIP_", "PLATFORMIO_", "PYTHON"))
        }
        self.env.update(
            HOME=self.home,
            USERPROFILE=self.home,
            PIP_INDEX_URL=self.index.url,
            # Apple's Python keeps byte code in the home folder, for any program
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.set_core_dir(os.path.join(self.home, "core"))

    def set_core_dir(self, path):
        self.core_dir = path
        self.penv_dir = os.path.join(path, "penv")
        self.env["PLATFORMIO_CORE_DIR"] = path

    def add_core(self, *versions, **kwargs):
        for version in versions:
            create_core_wheel(self.packages, version, **kwargs)

    def command(self, *args, **kwargs):
        patch = kwargs.get("patch")
        start = ["-c", DRIVER % patch] if patch else [SCRIPT]
        return [kwargs.get("python", sys.executable)] + start + list(args)

    def popen(self, *args, **kwargs):
        process = subprocess.Popen(
            self.command(*args, **kwargs),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            cwd=self.home,
            start_new_session=not IS_WINDOWS,
            # A shell can start the tests with SIGINT switched off
            preexec_fn=None if IS_WINDOWS else restore_ctrl_c,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stderr.close)
        return process

    def run_script(self, *args, **kwargs):
        """Return the exit code and the JSON object"""
        process = subprocess.run(
            self.command(*(args + ("--json",)), **kwargs),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            cwd=self.home,
        )
        self.stderr = process.stderr.decode("utf-8", "replace").replace("\r\n", "\n")
        # The address of the report holds the end of the log
        self.assertNotIn("Traceback", self.stderr.split("\nReport: ")[0])
        self.assert_nothing_secret(self.stderr + process.stdout.decode())
        state = json.loads(process.stdout.decode()) if process.stdout else None
        return process.returncode, state

    def read_log(self):
        path = os.path.join(self.core_dir, ".cache", "installer.log")
        if not os.path.isfile(path):
            return ""
        with open(path, encoding="utf-8") as fp:
            return fp.read()

    def assert_nothing_secret(self, output):
        self.assertNotIn("secret-password", output)
        log = self.read_log()
        for text in ("secret-user", "secret-password", "secret-login"):
            self.assertNotIn(text, log)

    def install(self, *args, **kwargs):
        code, state = self.run_script(*args, **kwargs)
        self.assertEqual((code, state["error"]), (0, None), self.stderr)
        self.assert_core(state["core_version"])
        return state

    def assert_core(self, version):
        """Core starts in both ways, and nothing is left from the replacement"""
        for command in (
            [os.path.join(self.penv_dir, BIN, "python" + EXE), "-m", "platformio"],
            [os.path.join(self.penv_dir, BIN, "pio" + EXE)],
        ):
            output = subprocess.check_output(
                command + ["--version"], env=self.env, cwd=self.home
            )
            self.assertIn(version, output.decode())
        self.assertFalse(os.path.lexists(self.penv_dir + ".old"))
        with open(os.path.join(self.penv_dir, "state.json")) as fp:
            state = json.load(fp)
        self.assertEqual(
            set(state), {"created_on", "python", "installer_version", "platform"}
        )
        self.assertEqual(set(state["platform"]), {"platform", "release"})

    def penv_id(self):
        """Changes with each new penv"""
        info = os.stat(self.penv_dir)
        return info.st_ino, info.st_ctime_ns

    def wait_for(self, condition):
        end = time.time() + 60
        while not condition():
            self.assertLess(time.time(), end, "nothing happened")
            time.sleep(0.005)


class InstallationTest(ScenarioTestCase):
    def test_install_twice_and_status(self):
        self.add_core("1.0.0")
        self.assertEqual(self.run_script("status")[1]["status"], "missing")
        self.assertFalse(os.path.exists(self.core_dir))
        state = self.install()
        self.assertEqual(state["core_version"], "1.0.0")
        self.assertIsNone(state["warning"])
        self.assertIn("Creating the environment with Python", self.stderr)
        self.assertIn("Installing PlatformIO Core", self.stderr)
        self.assertEqual(self.run_script("status")[0], 0)
        before, requests = self.penv_id(), len(self.index.requests)
        self.add_core("2.0.0")
        self.assertEqual(self.install()["core_version"], "1.0.0")
        self.assertEqual(self.penv_id(), before)
        self.assertEqual(len(self.index.requests), requests)

    def test_upgrade_always_builds_a_new_environment(self):
        self.add_core("1.0.0")
        self.assertEqual(self.install("upgrade")["core_version"], "1.0.0")
        marker = os.path.join(self.penv_dir, "package-of-the-user")
        os.mkdir(marker)
        self.install("upgrade")
        self.assertFalse(os.path.exists(marker))
        self.add_core("2.0.0")
        self.assertEqual(self.install("upgrade")["core_version"], "2.0.0")

    def test_core_version_forward_and_back(self):
        self.add_core("1.0.0", "2.0.0", "3.0.0rc1")
        self.assertEqual(self.install()["core_version"], "2.0.0")
        for wished, expected in (
            ("1.0", "1.0.0"),
            ("3.0.0rc1", "3.0.0rc1"),
            ("2.0.0", "2.0.0"),
        ):
            before = self.penv_id()
            state = self.install("--core-version", wished)
            self.assertEqual(state["core_version"], expected)
            self.assertNotEqual(self.penv_id(), before)
            before = self.penv_id()
            self.install("--core-version", wished)
            self.assertEqual(self.penv_id(), before)

    def test_another_python(self):
        others = [
            info
            for info in map(installer.probe_python, self.find_pythons())
            if info
            and not installer.why_unsuitable(info)
            and info["version"][:2] != RUNNING_PYTHON["version"][:2]
        ]
        if not others:
            self.skipTest("no other suitable Python")
        self.add_core("1.0.0")
        self.install()
        other = others[0]
        state = self.install("--python", other["executable"])
        self.assertEqual(
            state["python_version"].split(".")[:2],
            [str(part) for part in other["version"][:2]],
        )
        before = self.penv_id()
        self.install("--python", other["executable"])
        self.assertEqual(self.penv_id(), before)
        self.install()
        self.assertEqual(self.penv_id(), before)
        self.install("--python", sys.executable)
        self.assertNotEqual(self.penv_id(), before)

    @staticmethod
    def find_pythons():
        for folder in os.environ["PATH"].split(os.pathsep):
            for name in ["python3"] + ["python3.%d" % minor for minor in range(9, 30)]:
                path = os.path.join(folder, name + EXE)
                if os.path.isabs(folder) and os.path.isfile(path):
                    yield path

    def test_repair(self):
        self.add_core("1.0.0")
        self.install()
        os.remove(os.path.join(self.penv_dir, BIN, "python" + EXE))
        self.assertEqual(self.run_script("status")[1]["status"], "broken")
        self.install()

    def test_start_with_the_python_inside_penv(self):
        if IS_WINDOWS:
            self.skipTest("Windows locks the running python.exe")
        self.add_core("1.0.0")
        self.install()
        self.add_core("2.0.0")
        python_exe = os.path.join(self.penv_dir, BIN, "python")
        state = self.install("upgrade", python=python_exe)
        self.assertEqual(state["core_version"], "2.0.0")

    def test_folder_names(self):
        self.add_core("1.0.0", "2.0.0")
        # Windows starts no program with a path of more than 260 letters
        count = 5 if IS_WINDOWS else 20
        for name in (
            "with space",
            "J\u00f6rg",
            "\u0418\u0432\u0430\u043d",
            os.path.join("long" * count, "path" * count),
        ):
            with self.subTest(name=name):
                self.set_core_dir(os.path.join(self.home, name, ".platformio"))
                self.install("--core-version", "1.0.0")
                self.assertEqual(self.install("upgrade")["core_version"], "2.0.0")

    @unittest.skipUnless(
        IS_WINDOWS and os.environ.get("CI") and not os.path.exists("C:\\.platformio"),
        "creates C:\\.platformio, so only on a Windows computer of the CI",
    )
    def test_folder_in_the_root_of_the_disk(self):
        self.add_core("1.0.0")
        self.env["USERPROFILE"] = "C:\\Users\\J\u00f6rg"
        self.set_core_dir("C:\\.platformio")
        del self.env["PLATFORMIO_CORE_DIR"]
        self.addCleanup(installer.remove_tree, "C:\\.platformio")
        self.run_script("status")
        self.assertFalse(os.path.exists("C:\\.platformio"))
        self.assertEqual(self.install()["core_dir"], "C:\\.platformio")
        self.assertEqual(self.run_script("status")[1]["status"], "ready")

    @unittest.skipUnless(IS_WINDOWS, "only Windows has pio.exe")
    def test_pio_exe_that_does_not_start(self):
        self.add_core("1.0.0")
        patch = (
            "real = m.check_launcher\n"
            "def check(state):\n"
            "    with open(m.get_program(state['penv_dir'], 'pio'), 'w') as fp:\n"
            "        fp.write('not a program')\n"
            "    return real(state)\n"
            "m.check_launcher = check"
        )
        code, state = self.run_script(patch=patch)
        self.assertEqual((code, state["status"], state["error"]), (0, "ready", None))
        self.assertIn("WinError", state["warning"])
        self.assertIn("-m platformio", state["warning"])
        self.assertEqual(subprocess.call(state["command"], env=self.env), 0)

    def test_settings_that_send_packages_elsewhere(self):
        self.add_core("1.0.0")
        elsewhere = os.path.join(self.home, "elsewhere")
        config = os.path.join(self.home, "pip.conf")
        self.env["PIP_CONFIG_FILE"] = config
        for text in ("user = yes", "target = " + elsewhere, "prefix = " + elsewhere):
            with self.subTest(text=text):
                with open(config, "w") as fp:
                    fp.write("[global]\n%s\n" % text)
                self.install("upgrade")
        os.remove(config)
        for name in (
            "PIP_TARGET",
            "PIP_PREFIX",
            "PIP_ROOT",
            "PYTHONPATH",
            "PYTHONHOME",
        ):
            if name == "PYTHONHOME":
                continue  # the starting Python itself cannot run with a wrong one
            with self.subTest(name=name):
                self.env[name] = elsewhere
                self.install("upgrade")
                del self.env[name]
        self.env["PIP_USER"] = "yes"
        self.install("upgrade")
        self.assertFalse(os.path.exists(elsewhere))

    def test_two_installers_at_once(self):
        self.add_core("1.0.0")
        self.index.mode = "hold-files"
        first = self.popen("--json")
        self.assertTrue(self.index.file_requested.wait(60))
        second = self.popen("--json")
        lines = []
        while "Waiting for another installer" not in "".join(lines):
            line = second.stderr.readline().decode()
            self.assertTrue(line, lines)
            lines.append(line)
        self.index.release()
        for process in (first, second):
            stdout, stderr = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout.decode())["status"], "ready")
        self.assertEqual(
            len([path for path in self.index.requests if "/files/platformio" in path]),
            1,
        )
        self.assert_core("1.0.0")


class OldCoreSurvivesTest(ScenarioTestCase):
    def setUp(self):
        super().setUp()
        self.add_core("1.0.0")
        self.install()
        self.add_core("2.0.0")

    def assert_failed(self, code, state, error=None):
        self.assertEqual(code, 1)
        if error:
            self.assertEqual(state["error"]["code"], error, state["error"])
            self.assertIn("(%s)\n" % error, self.stderr)
            self.assertEqual(self.stderr.count("\nNext: "), 1, self.stderr)
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["core_version"], "1.0.0")
        self.assertIsNotNone(state["error"])
        self.assertIn("PlatformIO Core 1.0.0 still works.", self.stderr)
        self.assert_core("1.0.0")

    def test_no_network(self):
        self.env["PIP_INDEX_URL"] = "http://127.0.0.1:9/simple"
        self.assert_failed(*self.run_script("upgrade"), error="network")
        # Without ensurepip, the installer itself asks the index for pip
        text = "Retrying" if RUNNING_PYTHON["ensurepip"] else "127.0.0.1:9/simple/pip/"
        self.assertIn(text, self.read_log())
        self.assertNotIn("Retrying", self.stderr)

    def test_silent_index(self):
        self.index.mode = "silent"
        self.env.update(PIP_TIMEOUT="1", PIP_RETRIES="0")
        self.assert_failed(*self.run_script("upgrade"), error="network")

    def test_wrong_file(self):
        self.index.mode = "wrong-file"
        self.assert_failed(*self.run_script("upgrade"), error="network")

    def test_version_that_does_not_exist(self):
        code, state = self.run_script("--core-version", "9.0.0")
        self.assert_failed(code, state, error="package")
        self.assertIn("platformio==9.0.0", state["error"]["message"])

    def test_mirror_that_refuses(self):
        self.index.mode = "forbidden"
        code, state = self.run_script("upgrade")
        self.assert_failed(code, state, error="package")
        self.assertIn(self.index.address, state["error"]["message"])

    def test_verbose(self):
        self.env["PIP_INDEX_URL"] = self.index.url.replace(
            "://", "://secret-login:secret-password@"
        )
        self.install("upgrade", "--verbose")
        self.assertIn("Successfully installed platformio-2.0.0", self.stderr)
        self.install("upgrade")
        self.assertNotIn("Successfully installed", self.stderr)
        self.assertIn("Successfully installed platformio-2.0.0", self.read_log())

    def test_proxy(self):
        proxy = "http://%s" + self.index.address
        self.env.update(
            PIP_INDEX_URL="http://index.test/simple",
            PIP_TRUSTED_HOST="index.test",
            HTTP_PROXY=proxy % "",
        )
        self.install("upgrade")
        self.index.proxy_login = "secret-login:secret-password"
        self.env["HTTP_PROXY"] = proxy % "secret-login:secret-password@"
        self.install("upgrade")
        self.add_core("1.0.0")
        self.install("--core-version", "1.0.0")
        self.env["PIP_INDEX_URL"] = "https://index.test/simple"
        self.env["HTTPS_PROXY"] = proxy % ""
        self.assert_failed(*self.run_script("upgrade"), error="proxy")
        self.env["HTTPS_PROXY"] = "socks5://secret-login:secret-password@127.0.0.1:9"
        self.assert_failed(*self.run_script("upgrade"), error="proxy")

    def test_unknown_certificate(self):
        pem = os.path.join(self.home, "certificate.pem")
        config = os.path.join(self.home, "openssl.cnf")
        with open(config, "w") as fp:
            fp.write(
                "[req]\ndistinguished_name = dn\nx509_extensions = ext\nprompt = no\n"
                "[dn]\nCN = localhost\n[ext]\nsubjectAltName = DNS:localhost\n"
                "basicConstraints = critical,CA:TRUE\nkeyUsage = critical,"
                "digitalSignature,keyCertSign\nextendedKeyUsage = serverAuth\n"
            )
        try:
            subprocess.check_output(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes"]
                + ["-days", "2", "-config", config, "-keyout", pem, "-out", pem + "2"],
                stderr=subprocess.STDOUT,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            self.skipTest("openssl does not work: %s" % exc)
        with open(pem, "a") as target, open(pem + "2") as source:
            target.write(source.read())
        with PackageIndex(self.packages, certificate=pem) as index:
            self.env["PIP_INDEX_URL"] = index.url
            self.assert_failed(*self.run_script("upgrade"), error="certificate")
            self.env["PIP_CERT"] = pem + "2"
            self.assertEqual(self.install("upgrade")["core_version"], "2.0.0")

    @unittest.skipIf(IS_WINDOWS or os.geteuid() == 0, "root may write everywhere")
    def test_no_right_to_write(self):
        before = self.penv_id()
        os.chmod(self.core_dir, 0o555)
        self.addCleanup(os.chmod, self.core_dir, 0o755)
        self.assert_failed(*self.run_script("upgrade"), error="permission")
        self.assertEqual(self.penv_id(), before)

    @unittest.skipUnless(IS_WINDOWS, "only Windows holds open files")
    def test_open_file(self):
        before = self.penv_id()
        with open(os.path.join(self.penv_dir, "state.json")):
            self.assert_failed(*self.run_script("upgrade"), error="in-use")
            self.assertEqual(self.penv_id(), before)
        self.assertEqual(self.install("upgrade")["core_version"], "2.0.0")

    @unittest.skipUnless(
        sys.platform == "linux" and os.environ.get("CI") and shutil.which("sudo"),
        "needs sudo without a password, as on a computer of the CI",
    )
    def test_sudo_in_the_home_of_another_user(self):
        before = self.penv_id()
        variables = ["%s=%s" % item for item in self.env.items()]
        process = subprocess.run(
            ["sudo", "-n", "env"] + variables + self.command("upgrade", "--json"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.home,
        )
        self.stderr = process.stderr.decode()
        state = json.loads(process.stdout.decode())
        self.assert_failed(process.returncode, state, error="sudo")
        self.assertEqual(self.penv_id(), before)
        for name in os.listdir(self.core_dir):
            path = os.path.join(self.core_dir, name)
            self.assertEqual(os.lstat(path).st_uid, os.getuid(), path)

    def test_another_installer_works_too_long(self):
        self.index.mode = "hold-files"
        self.index.file_requested.clear()
        first = self.popen("upgrade")
        self.assertTrue(self.index.file_requested.wait(60))
        code, state = self.run_script("upgrade", patch="m.LOCK_TIMEOUT = 1")
        self.assertEqual((code, state["error"]["code"]), (1, "busy"))
        self.assertNotIn("Log: ", self.stderr)
        self.index.release()
        self.assertEqual(first.wait(120), 0)
        self.assert_core("2.0.0")
        self.assertIn("Installing PlatformIO Core", self.read_log())

    def test_new_core_does_not_start(self):
        self.add_core("3.0.0", starts=False)
        code, state = self.run_script("upgrade")
        self.assert_failed(code, state, error="core")
        self.assertIn("\nReport: https://github.com/", self.stderr)
        self.assertIn("no_such_module", self.read_log())

    def test_leftover_that_cannot_be_deleted(self):
        leftover = os.path.join(self.penv_dir + ".old", "file")
        os.mkdir(os.path.dirname(leftover))
        with open(leftover, "w"):
            pass
        before = self.penv_id()
        code, state = self.run_script(
            "upgrade", patch="m.remove_old = lambda path: None"
        )
        self.assertEqual((code, state["core_version"]), (1, "1.0.0"), self.stderr)
        error = "in-use" if IS_WINDOWS else "permission"
        self.assertEqual(state["error"]["code"], error)
        self.assertIn("penv.old", state["error"]["message"])
        self.assertEqual(self.penv_id(), before)
        self.assertTrue(os.path.isfile(leftover))
        # Once the leftover can be deleted, everything works again
        self.assertEqual(self.install("upgrade")["core_version"], "2.0.0")

    def test_first_installation_fails(self):
        self.set_core_dir(os.path.join(self.home, "new"))
        self.env["PIP_INDEX_URL"] = "http://127.0.0.1:9/simple"
        code, state = self.run_script()
        self.assertEqual((code, state["status"]), (1, "missing"))

    @unittest.skipIf(IS_WINDOWS, "signals of POSIX")
    def test_stop_signals(self):
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                self.index.mode = "hold-files"
                self.index.file_requested.clear()
                process = self.popen("upgrade", "--json")
                self.assertTrue(self.index.file_requested.wait(60))
                process.send_signal(number)
                stdout, stderr = process.communicate(timeout=60)
                self.stderr = stderr.decode()
                self.assertNotIn("Traceback", self.stderr)
                state = json.loads(stdout.decode())
                self.assert_failed(process.returncode, state, error="cancelled")

    @unittest.skipUnless(sys.platform == "darwin", "makes a small disk with hdiutil")
    def test_full_disk(self):
        image = os.path.join(self.home, "disk.dmg")
        disk = os.path.join(self.home, "disk")
        subprocess.check_call(
            ["hdiutil", "create", "-quiet", "-size", "30m", "-fs", "HFS+", image]
        )
        subprocess.check_call(
            ["hdiutil", "attach", "-quiet", "-nobrowse", "-mountpoint", disk, image]
        )
        self.addCleanup(
            subprocess.check_call, ["hdiutil", "detach", "-quiet", "-force", disk]
        )
        self.set_core_dir(os.path.join(disk, "core"))
        self.install("--core-version", "1.0.0")
        free = os.statvfs(disk).f_bavail * os.statvfs(disk).f_frsize
        with open(os.path.join(disk, "big-file"), "wb") as fp:
            fp.write(b"0" * max(free - 5000000, 0))
        self.assert_failed(*self.run_script("upgrade"), error="disk-full")


@unittest.skipUnless(BLOCKED, "needs a rule of Windows that blocks pio.exe")
class BlockedTest(ScenarioTestCase):
    def test_core_works_without_pio_exe(self):
        self.set_core_dir(os.path.dirname(os.path.dirname(os.path.dirname(BLOCKED))))
        self.addCleanup(installer.remove_tree, self.core_dir)
        self.add_core("1.0.0")
        code, state = self.run_script()
        self.assertEqual((code, state["status"], state["error"]), (0, "ready", None))
        with self.assertRaises(OSError) as context:
            subprocess.call([BLOCKED, "--version"])
        self.assertEqual(context.exception.winerror, 4551)
        self.assertIn("WinError 4551", state["warning"])
        self.assertEqual(subprocess.call(state["command"], env=self.env), 0)
        self.assertEqual(self.run_script("status")[0], 0)
        # A blocked pio.exe is no reason to install again
        before = self.penv_id()
        self.assertEqual(self.run_script()[0], 0)
        self.assertEqual(self.penv_id(), before)


class KillTest(ScenarioTestCase):
    """After "kill -9" at any moment, the next run brings a working Core back"""

    def setUp(self):
        super().setUp()
        self.add_core("1.0.0")
        self.install()
        self.add_core("2.0.0")

    def kill_in(self, patch):
        process = subprocess.run(
            self.command("upgrade", patch=patch),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            cwd=self.home,
        )
        killed = 9 if IS_WINDOWS else -signal.SIGKILL
        self.assertEqual(process.returncode, killed, process.stderr)

    def assert_next_run_repairs(self, version="1.0.0", status="broken"):
        self.assertEqual(self.run_script("status")[1]["status"], status)
        # Without the network: the old Core comes back, nothing is installed
        self.env["PIP_INDEX_URL"] = "http://127.0.0.1:9/simple"
        self.assertEqual(self.install()["core_version"], version)

    def test_after_the_rename(self):
        self.kill_in("m.create_penv = die")
        self.assert_next_run_repairs()

    def test_while_the_environment_is_created(self):
        process = self.popen("upgrade")
        config = os.path.join(self.penv_dir, "pyvenv.cfg")
        self.wait_for(lambda: os.path.lexists(self.penv_dir + ".old"))
        self.wait_for(lambda: os.path.lexists(config))
        process.kill()
        process.wait()
        if IS_WINDOWS:
            time.sleep(5)  # the program that creates the environment goes on alone
        self.assert_next_run_repairs()

    @unittest.skipUnless(IS_WINDOWS, "on other systems, pip still has the lock")
    def test_while_pip_works_and_goes_on_alone_on_windows(self):
        self.index.mode = "hold-files"
        self.index.file_requested.clear()
        process = self.popen("upgrade")
        self.assertTrue(self.index.file_requested.wait(60))
        process.kill()
        process.wait()
        self.env["PIP_INDEX_URL"] = "http://127.0.0.1:9/simple"
        # Nobody can delete the running python.exe, so the old Core has to wait
        code, state = self.run_script()
        self.assertEqual((code, state["error"]["code"]), (1, "in-use"), self.stderr)
        self.assertTrue(os.path.isdir(self.penv_dir + ".old"))
        self.index.release()
        self.wait_for(lambda: self.run_script()[0] == 0)
        self.assert_core("1.0.0")

    @unittest.skipIf(IS_WINDOWS, "a lock of Windows ends with the installer")
    def test_while_pip_works_and_goes_on_alone(self):
        self.index.mode = "hold-files"
        self.index.file_requested.clear()
        process = self.popen("upgrade")
        self.assertTrue(self.index.file_requested.wait(60))
        process.kill()
        process.wait()
        self.env["PIP_INDEX_URL"] = "http://127.0.0.1:9/simple"
        next_run = self.popen("--json")
        line = next_run.stderr.readline().decode()
        self.assertIn("Waiting for another installer", line)
        # pip now writes its files, and the next run must wait until it is done
        self.index.release()
        stdout, stderr = next_run.communicate(timeout=120)
        self.assertEqual(next_run.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout.decode())["core_version"], "1.0.0")
        self.assert_core("1.0.0")

    def test_with_half_of_the_package(self):
        self.kill_in(
            "real = m.install_core\n"
            "def half(penv_dir, *args):\n"
            "    real(penv_dir, *args)\n"
            "    for root, _, files in os.walk(penv_dir):\n"
            "        if root.endswith('platformio') and 'cli.py' in files:\n"
            "            os.remove(os.path.join(root, 'cli.py'))\n"
            "    die()\n"
            "m.install_core = half"
        )
        self.assert_next_run_repairs()

    def test_before_the_end(self):
        self.kill_in("m.write_state_file = die")
        self.assert_next_run_repairs()

    def test_while_the_old_environment_is_deleted(self):
        self.kill_in(
            "real = m.remove_tree\n"
            "def half(path):\n"
            "    if path.endswith('.old'):\n"
            "        real(m.get_bin_dir(path))\n"
            "        die()\n"
            "    real(path)\n"
            "m.remove_tree = half"
        )
        # A new Core that does not start once is still better than half of the old one
        slow = "real = m.core_starts\nanswers = [False]\n"
        slow += "m.core_starts = lambda path: answers.pop() if answers else real(path)"
        self.env["PIP_INDEX_URL"] = "http://127.0.0.1:9/simple"
        state = self.run_script(patch=slow)[1]
        self.assertEqual(state["core_version"], "2.0.0", self.stderr)
        self.assert_core("2.0.0")

    def test_while_the_old_core_comes_back(self):
        self.kill_in(
            "def fail(*args):\n"
            "    raise ValueError('surprise')\n"
            "m.install_core = fail\n"
            "real = m.remove_tree\n"
            "def half(path):\n"
            "    if not path.endswith('.old'):\n"
            "        real(m.get_bin_dir(path))\n"
            "        die()\n"
            "    real(path)\n"
            "m.remove_tree = half"
        )
        self.assert_next_run_repairs()

    def test_old_core_comes_back_without_a_suitable_python(self):
        self.kill_in("m.create_penv = die")
        code, state = self.run_script(patch="m.CORE_PYTHON = (9, 0)")
        self.assertEqual((code, state["core_version"]), (0, "1.0.0"), self.stderr)


@unittest.skipUnless(PACKAGES, "INSTALLER_TEST_PACKAGES is not set")
class RealPackagesTest(ScenarioTestCase):
    def setUp(self):
        super().setUp()
        for name in os.listdir(PACKAGES):
            shutil.copy(os.path.join(PACKAGES, name), self.packages)

    def test_real_core(self):
        version = self.install()["core_version"]
        self.assertTrue(re.match(r"\d+\.\d+\.\d+", version))
        self.assertEqual(self.install("upgrade")["core_version"], version)

    @unittest.skipIf(IS_WINDOWS, "only Linux has a Python without ensurepip")
    def test_python_without_ensurepip(self):
        patch = (
            "m.PROBE_CODE = m.PROBE_CODE.replace(\"find_spec('ensurepip')\", 'None')"
        )
        self.install(patch=patch)
        self.assertIn("/simple/pip/", self.index.requests)
        self.index.mode = "wrong-file"
        code, state = self.run_script("upgrade", patch=patch)
        self.assertEqual((code, state["status"]), (1, "ready"))
        self.assertEqual(state["error"]["code"], "network")

    @unittest.skipUnless(
        RUNNING_PYTHON and RUNNING_PYTHON["ensurepip"],
        "without ensurepip, version 1.2.2 downloads files from the internet",
    )
    def test_installer_1_2_2(self):
        old_script = os.path.join(self.home, "get-platformio-1.2.2.py")
        with open(old_script, "wb") as fp:
            try:
                subprocess.check_call(
                    ["git", "show", "v1.2.2:get-platformio.py"], cwd=REPO_DIR, stdout=fp
                )
            except (OSError, subprocess.CalledProcessError):
                self.skipTest("the tag v1.2.2 is not here")

        def run_old(*args):
            subprocess.check_output(
                [sys.executable, old_script, "--no-shutdown-piohome"] + list(args),
                stderr=subprocess.STDOUT,
                env=self.env,
                cwd=self.home,
            )

        self.install()
        run_old("check", "core", "--no-auto-upgrade")
        shutil.rmtree(self.core_dir)
        run_old()
        self.assertEqual(self.run_script("status")[0], 0)
        with open(os.path.join(self.penv_dir, "state.json")) as fp:
            self.assertEqual(json.load(fp)["installer_version"], "1.2.2")
        self.install("upgrade")
        with open(os.path.join(self.penv_dir, "state.json")) as fp:
            self.assertEqual(json.load(fp)["installer_version"], "2.0.0")


if __name__ == "__main__":
    unittest.main()
