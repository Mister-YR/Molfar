"""Оновлення з GitHub: перевірка версій (updater.py) і root-помічник deploy/molfar-update.
Запуск: python3 -m unittest discover -s tests"""
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from molfar import __version__, updater  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
REPO = "Mister-YR/Molfar"


def load_helper():
    path = os.path.join(ROOT, "deploy", "molfar-update")
    loader = importlib.machinery.SourceFileLoader("molfar_update_helper", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def bump(v):
    p = list(updater.parse_ver(v))
    p[2] += 1
    return ".".join(map(str, p))


class FakeGitHub:
    """Відповіді GitHub API за URL; чого немає — 404."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, raw=False):
        self.calls.append(url)
        base = url.split("?")[0]
        for key, val in self.routes.items():
            # ключ із «/» в кінці — префікс, інакше точна адреса (без query)
            if (key.endswith("/") and url.startswith(key)) or base == key:
                return val
        raise updater.UpdateError("e_upd_404", url=url)


def init_py(v):
    return f'__version__ = "{v}"\n'


class VersionTests(unittest.TestCase):
    def test_parse_and_compare(self):
        self.assertEqual(updater.parse_ver("v1.4.10"), (1, 4, 10))
        self.assertEqual(updater.parse_ver("2"), (2, 0, 0))
        self.assertIsNone(updater.parse_ver("main"))
        self.assertTrue(updater.newer("1.4.10", "1.4.9"))
        self.assertFalse(updater.newer("1.4.2", "1.4.2"))
        self.assertFalse(updater.newer("main", "1.0"))

    def test_ref_regex(self):
        for ok in ("main", "v1.4.3", "release/1.5", "feature-x_2"):
            self.assertTrue(updater.REF_RE.match(ok), ok)
        for bad in ("-rf", "../etc", "a/../b", "/main", "main/", "a b", "x;rm", "a//b", ""):
            self.assertFalse(updater.REF_RE.match(bad), bad)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.build = os.path.join(self.tmp, "BUILD.json")
        p = [mock.patch.object(updater, "BUILD_FILE", self.build),
             mock.patch.object(updater, "CONF", os.path.join(self.tmp, "none.conf"))]
        for x in p:
            x.start()
            self.addCleanup(x.stop)

    def write_build(self, sha, version=__version__):
        with open(self.build, "w") as f:
            json.dump({"version": version, "sha": sha, "ref": "main", "source": "github"}, f)

    def run_check(self, routes, channel="stable"):
        fake = FakeGitHub(routes)
        with mock.patch.object(updater, "_get", fake):
            return updater.check(channel), fake

    def test_release_newer(self):
        new = bump(__version__)
        res, _ = self.run_check({
            f"{updater.API}/repos/{REPO}/releases/latest": {"tag_name": "v" + new, "name": "Molfar " + new,
                                                            "body": "fixes", "html_url": "u",
                                                            "published_at": "2026-12-01T00:00:00Z"},
            f"{updater.API}/repos/{REPO}/commits/v{new}": {"sha": SHA_B, "commit": {"message": "m", "committer": {"date": "d"}}},
            f"{updater.RAW}/{REPO}/{SHA_B}/": init_py(new),
        })
        self.assertTrue(res["available"])
        self.assertEqual((res["ref"], res["sha"], res["version"], res["notes"]), ("v" + new, SHA_B, new, "fixes"))

    def test_tags_when_no_releases(self):
        new = bump(__version__)
        res, _ = self.run_check({
            f"{updater.API}/repos/{REPO}/tags": [{"name": "v0.9.0", "commit": {"sha": SHA_A}},
                                                {"name": "v" + new, "commit": {"sha": SHA_B}},
                                                {"name": "nightly", "commit": {"sha": SHA_A}}],
            f"{updater.API}/repos/{REPO}/commits/v{new}": {"sha": SHA_B, "commit": {"message": "m", "committer": {"date": "d"}}},
            f"{updater.RAW}/{REPO}/{SHA_B}/": init_py(new),
        })
        self.assertEqual(res["ref"], "v" + new)
        self.assertTrue(res["available"])
        self.assertIsNone(res["fallback"])

    def test_fallback_to_default_branch(self):
        res, _ = self.run_check({
            f"{updater.API}/repos/{REPO}/tags": [],
            f"{updater.API}/repos/{REPO}/commits/main": {"sha": SHA_B, "html_url": "c",
                                                        "commit": {"message": "fix ping\n\nbody", "committer": {"date": "d"}}},
            f"{updater.API}/repos/{REPO}": {"default_branch": "main"},
            f"{updater.RAW}/{REPO}/{SHA_B}/": init_py(__version__),
        })
        self.assertEqual(res["fallback"], "no_releases")
        self.assertEqual(res["ref"], "main")
        self.assertEqual(res["title"], "fix ping")
        # той самий номер версії, коміт невідомий (встановлено вручну) — оновлення не пропонуємо
        self.assertFalse(res["available"])
        self.assertTrue(res["same"])

    def test_main_channel_new_commit(self):
        self.write_build(SHA_A)
        routes = {
            f"{updater.API}/repos/{REPO}/compare/{SHA_A}...{SHA_B}": {
                "status": "ahead",
                "commits": [{"sha": "1" * 40, "commit": {"message": "first", "committer": {"date": "d"}}},
                            {"sha": "2" * 40, "commit": {"message": "second\nmore", "committer": {"date": "d"}}}],
                "files": [{"filename": "advanced-version/molfar/molfar/app.py"}, {"filename": "README.md"}]},
            f"{updater.API}/repos/{REPO}/commits/main": {"sha": SHA_B, "commit": {"message": "x", "committer": {"date": "d"}}},
            f"{updater.API}/repos/{REPO}": {"default_branch": "main"},
            f"{updater.RAW}/{REPO}/{SHA_B}/": init_py(__version__),
        }
        res, _ = self.run_check(routes, "main")
        self.assertTrue(res["available"])
        self.assertTrue(res["code_changed"])
        self.assertEqual([c["msg"] for c in res["commits"]], ["second", "first"])   # новіші першими

    def test_main_channel_docs_only(self):
        self.write_build(SHA_A)
        res, _ = self.run_check({
            f"{updater.API}/repos/{REPO}/compare/": {"status": "ahead", "commits": [],
                                                    "files": [{"filename": "docs/ARCHITECTURE.md"}]},
            f"{updater.API}/repos/{REPO}/commits/main": {"sha": SHA_B, "commit": {"message": "docs", "committer": {"date": "d"}}},
            f"{updater.API}/repos/{REPO}": {"default_branch": "main"},
            f"{updater.RAW}/{REPO}/{SHA_B}/": init_py(__version__),
        }, "main")
        self.assertFalse(res["available"])
        self.assertIs(res["code_changed"], False)

    def test_stale_build_file_ignored(self):
        self.write_build(SHA_A, version="0.0.1")      # код змінили вручну після оновлення
        self.assertIsNone(updater.installed()["sha"])

    def test_refresh_after_update(self):
        self.write_build(SHA_A)
        lat = {"sha": SHA_B, "version": bump(__version__), "available": True, "commits": [{"sha": "x"}],
               "base_sha": SHA_A, "base_version": __version__}
        self.assertTrue(updater.refresh_available(lat, updater.installed())["available"])
        self.write_build(SHA_B)                        # оновились до цього коміту
        r = updater.refresh_available(lat, updater.installed())
        self.assertFalse(r["available"])
        self.assertTrue(r["same"])

    def test_missing_code_in_ref(self):
        with self.assertRaises(updater.UpdateError) as cm:
            self.run_check({
                f"{updater.API}/repos/{REPO}/tags": [],
                f"{updater.API}/repos/{REPO}/commits/main": {"sha": SHA_B, "commit": {"message": "x", "committer": {"date": "d"}}},
                f"{updater.API}/repos/{REPO}": {"default_branch": "main"},
            })
        self.assertEqual(cm.exception.code, "e_upd_no_code")


def make_archive(path, files, sha=SHA_B, top="Molfar-main", extra=None):
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": sha}) as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            data = data.encode()
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            tf.addfile(info, io.BytesIO(data))
        for info in extra or []:
            tf.addfile(info)


MOLFAR_FILES = {
    "advanced-version/molfar/install.sh": "#!/bin/bash\necho installing\n",
    "advanced-version/molfar/molfar/__init__.py": init_py("9.9.9"),
    "advanced-version/molfar/molfar/app.py": "# app\n",
    "advanced-version/molfar/static/index.html": "<html></html>\n",
    "basic-version/molfar/molfar/__init__.py": init_py("0.1"),
    "README.md": "readme",
}


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.h = load_helper()
        self.tmp = tempfile.mkdtemp()

    def test_extract_only_subdir(self):
        arc = os.path.join(self.tmp, "a.tgz")
        link = tarfile.TarInfo("Molfar-main/advanced-version/molfar/static/evil")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/shadow"
        make_archive(arc, MOLFAR_FILES, extra=[link])
        job = mock.Mock()
        dest = os.path.join(self.tmp, "src")
        sha = self.h.extract(job, arc, "advanced-version/molfar", dest)
        self.assertEqual(sha, SHA_B)
        self.assertEqual(self.h.app_version(dest), "9.9.9")
        self.assertFalse(os.path.lexists(os.path.join(dest, "static", "evil")))    # посилання пропущено
        self.assertFalse(os.path.exists(os.path.join(dest, "README.md")))
        self.assertTrue(os.stat(os.path.join(dest, "install.sh")).st_mode & stat.S_IXUSR)

    def test_extract_rejects_traversal(self):
        arc = os.path.join(self.tmp, "b.tgz")
        make_archive(arc, {**MOLFAR_FILES, "advanced-version/molfar/../../../x": "boom"})
        with self.assertRaises(self.h.Fail) as cm:
            self.h.extract(mock.Mock(), arc, "advanced-version/molfar", os.path.join(self.tmp, "s"))
        self.assertEqual(cm.exception.code, "bad_archive")

    def test_extract_requires_molfar(self):
        arc = os.path.join(self.tmp, "c.tgz")
        make_archive(arc, {"advanced-version/molfar/README.md": "x"})
        with self.assertRaises(self.h.Fail) as cm:
            self.h.extract(mock.Mock(), arc, "advanced-version/molfar", os.path.join(self.tmp, "s"))
        self.assertEqual(cm.exception.code, "not_molfar")

    def _run_env(self, install_rc=0, healthy=True):
        """cmd_run у пісочниці: свої шляхи, фальшиві systemctl і архів."""
        h, t = self.h, self.tmp
        app = os.path.join(t, "opt")
        os.makedirs(os.path.join(app, "molfar"))
        os.makedirs(os.path.join(app, "static"))
        with open(os.path.join(app, "molfar", "__init__.py"), "w") as f:
            f.write(init_py("1.0.0"))
        with open(os.path.join(app, "BUILD.json"), "w") as f:
            f.write('{"version": "1.0.0"}')
        state = os.path.join(t, "state")
        files = dict(MOLFAR_FILES)
        # фальшивий install.sh «встановлює» новий код у APP_DIR, як справжній
        files["advanced-version/molfar/install.sh"] = (
            "#!/bin/bash\nset -e\necho \"opts $EXTRA_TOOLS $WIFI_SCAN $IP_FORWARD $TIMEZONE $MOLFAR_BUILD_SHA\"\n"
            f"rm -rf {app}/molfar && cp -r molfar {app}/\nexit {install_rc}\n")
        arc = os.path.join(t, "src.tgz")
        make_archive(arc, files)
        bindir = os.path.join(t, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "systemctl"), "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(bindir, "systemctl"), 0o755)
        patches = {"APP_DIR": app, "STATE_DIR": state, "STATUS": os.path.join(state, "status.json"),
                   "LOG": os.path.join(state, "update.log"), "LOCK": os.path.join(state, "lock"),
                   "WORK": os.path.join(state, "work"), "CONF": os.path.join(t, "u.conf"),
                   "INSTALL_CONF": os.path.join(t, "i.conf")}
        with open(patches["INSTALL_CONF"], "w") as f:
            f.write("EXTRA_TOOLS=0\nWIFI_SCAN=auto\nIP_FORWARD=0\nEVIL=$(rm -rf /)\n")
        for k, v in patches.items():
            setattr(h, k, v)
        h.ensure_state_dir = lambda: (os.makedirs(state, exist_ok=True), 0)[1]
        h.download = lambda job, repo, url, path: __import__("shutil").copy(arc, path)
        h.healthy = lambda job: healthy
        env = {"INVOCATION_ID": "x", "PATH": bindir + ":" + os.environ["PATH"]}
        with mock.patch.dict(os.environ, env), mock.patch.object(os, "fchown"), mock.patch.object(os, "chown"):
            os.environ.pop("SUDO_USER", None)
            try:
                h.cmd_run("main", SHA_B)
                code = 0
            except SystemExit as e:
                code = e.code
        with open(patches["STATUS"]) as f:
            st = json.load(f)
        with open(patches["LOG"]) as f:
            log = f.read()
        return code, st, log, app

    def test_run_success(self):
        code, st, log, app = self._run_env()
        self.assertEqual(code, 0)
        self.assertEqual(st["state"], "done")
        self.assertEqual((st["from_version"], st["to_version"], st["sha"]), ("1.0.0", "9.9.9", SHA_B))
        self.assertIn(f"opts 0 auto 0 keep {SHA_B}", log)   # параметри встановлення збережено
        self.assertNotIn("EVIL", log)
        self.assertEqual(self.h.app_version(app), "9.9.9")

    def test_run_rollback_on_install_failure(self):
        code, st, log, app = self._run_env(install_rc=3)
        self.assertEqual(code, 1)
        self.assertEqual((st["state"], st["error"], st["rolled_back"]), ("failed", "install_failed", True))
        self.assertEqual(st["failed_step"], "installing")
        self.assertEqual(self.h.app_version(app), "1.0.0")    # повернуто стару версію

    def test_run_rollback_when_unhealthy(self):
        code, st, log, app = self._run_env(healthy=False)
        self.assertEqual((st["state"], st["error"], st["rolled_back"]), ("failed", "unhealthy", True))
        self.assertEqual(self.h.app_version(app), "1.0.0")

    def test_run_refuses_via_sudo(self):
        with mock.patch.dict(os.environ, {"SUDO_USER": "molfar", "INVOCATION_ID": "x"}):
            with self.assertRaises(self.h.Fail) as cm:
                self.h.cmd_run("main", SHA_B)
        self.assertEqual(cm.exception.code, "run_only_from_systemd")

    def test_start_validates_ref(self):
        for bad in ("-x", "../../etc", "a b"):
            with self.assertRaises(self.h.Fail):
                self.h.cmd_start(bad, "")


if __name__ == "__main__":
    unittest.main()
