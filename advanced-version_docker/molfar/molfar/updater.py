"""Оновлення Мольфара з GitHub.

Перевірка (яка версія є в репозиторії) робиться тут, від користувача molfar, через GitHub API.
Встановлення — лише через root-помічник /usr/local/sbin/molfar-update (sudo -n … start REF SHA):
він завантажує архів, запускає install.sh нової версії і при збої відкочує код назад.

Канали:
  stable — останній реліз GitHub, а якщо релізів немає — найновіший тег vX.Y.Z;
           якщо немає й тегів — гілка за замовчуванням (і про це видно в інтерфейсі);
  main   — останній коміт гілки за замовчуванням.
"""
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

from . import __version__

log = logging.getLogger("molfar.update")

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD_FILE = os.path.join(APP_ROOT, "BUILD.json")
HELPER = "/usr/local/sbin/molfar-update"
CONF = "/etc/molfar-update.conf"
STATE_DIR = "/var/lib/molfar-update"
STATUS_FILE = os.path.join(STATE_DIR, "status.json")
LOG_FILE = os.path.join(STATE_DIR, "update.log")

DEFAULT_REPO = "Mister-YR/Molfar"
DEFAULT_SUBDIR = "advanced-version/molfar"
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
SUBDIR_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){0,5}$")
REF_RE = re.compile(r"^(?![-/])(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]{1,100}(?<!/)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CHANNELS = ("stable", "main")
RUNNING = ("queued", "downloading", "installing", "checking")
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
TIMEOUT = 15


class UpdateError(Exception):
    """code — ключ i18n (e_upd_…), kw — параметри повідомлення."""

    def __init__(self, err_code, **kw):
        super().__init__(err_code)
        self.code, self.kw = err_code, kw


# ---------- конфіг і що встановлено ----------
def read_conf():
    repo, subdir = DEFAULT_REPO, DEFAULT_SUBDIR
    try:
        with open(CONF, encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                v = v.strip().strip('"').strip("'")
                if k.strip() == "REPO" and REPO_RE.match(v):
                    repo = v
                elif k.strip() == "SUBDIR" and SUBDIR_RE.match(v.strip("/")) and ".." not in v.split("/"):
                    subdir = v.strip("/")
    except OSError:
        pass
    return repo, subdir


def mode():
    """native — можна оновлювати кнопкою; docker — оновлюється образ на хості; nohelper — помічника немає."""
    if os.path.exists("/.dockerenv") or os.environ.get("MOLFAR_DOCKER"):
        return "docker"
    if not os.access(HELPER, os.X_OK):
        return "nohelper"
    return "native"


def installed():
    b = {}
    try:
        with open(BUILD_FILE, encoding="utf-8") as f:
            b = json.load(f) or {}
    except (OSError, ValueError):
        pass
    sha = b.get("sha") if isinstance(b.get("sha"), str) and SHA_RE.match(b.get("sha") or "") else None
    # BUILD.json від іншої версії (код поміняли вручну, без install.sh) — коміту не віримо
    if b.get("version") and b.get("version") != __version__:
        sha = None
    return {"version": __version__, "sha": sha, "ref": b.get("ref") if sha else None,
            "source": b.get("source") or "manual", "ts": b.get("ts")}


def parse_ver(s):
    """'v1.4.10' → (1, 4, 10); не версія → None."""
    m = re.match(r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(s or ""))
    return tuple(int(x or 0) for x in m.groups()) if m else None


def newer(a, b):
    pa, pb = parse_ver(a), parse_ver(b)
    return bool(pa and pb and pa > pb)


# ---------- GitHub ----------
def _get(url, raw=False):
    req = urllib.request.Request(url, headers={
        "User-Agent": f"molfar/{__version__}",
        "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError("e_upd_404", url=url)
        if e.code in (403, 429) and e.headers.get("X-RateLimit-Remaining") == "0":
            reset = int(e.headers.get("X-RateLimit-Reset") or 0)
            raise UpdateError("e_upd_rate", mins=max(1, (reset - int(time.time())) // 60 + 1))
        raise UpdateError("e_upd_http", code=e.code)
    except (urllib.error.URLError, OSError) as e:
        raise UpdateError("e_upd_net", err=str(getattr(e, "reason", e))[:120])
    return body.decode("utf-8", "replace") if raw else json.loads(body or b"null")


def _remote_version(repo, subdir, sha):
    try:
        txt = _get(f"{RAW}/{repo}/{sha}/{subdir}/molfar/__init__.py", raw=True)
    except UpdateError:
        return None
    m = re.search(r"__version__\s*=\s*[\"']([^\"']{1,40})[\"']", txt)
    return m.group(1) if m else None


def _first_line(s, n=200):
    return (s or "").strip().splitlines()[0][:n] if (s or "").strip() else ""


def _compare(repo, subdir, base, head):
    """Коміти між base і head (новіші першими) і чи змінився код у subdir."""
    try:
        c = _get(f"{API}/repos/{repo}/compare/{base}...{head}")
    except UpdateError:
        return None, None
    commits = [{"sha": x["sha"], "msg": _first_line(x["commit"]["message"]),
                "date": x["commit"]["committer"]["date"]} for x in (c.get("commits") or [])][::-1][:30]
    files = c.get("files")
    # GitHub віддає до 300 файлів; якщо список обрізаний — вважаємо, що код змінився
    code = None if files is None or len(files) >= 300 else any(f["filename"].startswith(subdir + "/") for f in files)
    if c.get("status") == "behind":           # встановлене новіше за ціль (напр. з іншої гілки)
        code = False
    return commits, code


def check(channel="stable"):
    """Що доступно в репозиторії для каналу. Повертає словник для /api/update і стану БД."""
    if channel not in CHANNELS:
        channel = "stable"
    repo, subdir = read_conf()
    inst = installed()
    res = {"channel": channel, "repo": repo, "subdir": subdir, "checked_at": int(time.time()),
           "fallback": None, "notes": "", "commits": [], "url": None, "title": None}
    ref = sha = date = tag = None
    if channel == "stable":
        try:
            rel = _get(f"{API}/repos/{repo}/releases/latest")
            if not (rel or {}).get("tag_name"):
                raise UpdateError("e_upd_404", url="releases/latest")
            tag = rel.get("tag_name")
            res.update(title=rel.get("name") or tag, notes=(rel.get("body") or "")[:6000], url=rel.get("html_url"))
            date = rel.get("published_at")
        except UpdateError as e:
            if e.code != "e_upd_404":
                raise
            tags = _get(f"{API}/repos/{repo}/tags?per_page=100") or []
            vt = [t for t in tags if parse_ver(t.get("name")) and REF_RE.match(t.get("name") or "")]
            if vt:
                best = max(vt, key=lambda t: parse_ver(t["name"]))
                tag, sha = best["name"], best["commit"]["sha"]
                res.update(title=tag, url=f"https://github.com/{repo}/releases/tag/{tag}")
            else:
                res["fallback"] = "no_releases"
        if tag:
            if not REF_RE.match(tag):
                raise UpdateError("e_upd_ref", ref=tag)
            ref = tag
    if not ref:
        info = _get(f"{API}/repos/{repo}")
        ref = info.get("default_branch") or "main"
    if not sha or not date:
        c = _get(f"{API}/repos/{repo}/commits/{ref}")
        sha = c["sha"]
        date = date or c["commit"]["committer"]["date"]
        if not res["title"]:
            res["title"] = _first_line(c["commit"]["message"], 120)
        if not res["url"]:
            res["url"] = c.get("html_url")
    if not SHA_RE.match(sha or ""):
        raise UpdateError("e_upd_ref", ref=str(sha)[:40])
    version = _remote_version(repo, subdir, sha)
    if version is None:
        raise UpdateError("e_upd_no_code", subdir=subdir, ref=ref)
    res.update(ref=ref, sha=sha, date=date, version=version, tag=tag)

    code_changed = None
    if inst["sha"] and inst["sha"] != sha:
        res["commits"], code_changed = _compare(repo, subdir, inst["sha"], sha)
        res["commits"] = res["commits"] or []
    res["code_changed"] = code_changed
    if inst["sha"]:
        # знаємо встановлений коміт: є оновлення, якщо коміт інший і в папці Мольфара щось змінилось
        res["available"] = inst["sha"] != sha and code_changed is not False and not newer(__version__, version)
    else:
        # встановлено вручну (коміт невідомий): порівнюємо номери версій
        res["available"] = newer(version, __version__)
    res["base_sha"] = inst["sha"]
    res["base_version"] = __version__
    res["same"] = inst["sha"] == sha or (not inst["sha"] and version == __version__)
    return res


def refresh_available(lat, inst):
    """Перерахувати «є оновлення» для збереженої перевірки, якщо встановлена версія відтоді змінилась."""
    lat = dict(lat)
    if lat.get("base_sha") == inst["sha"] and lat.get("base_version") == inst["version"]:
        return lat
    same = bool(inst["sha"]) and inst["sha"] == lat.get("sha")
    lat["same"] = same or (not inst["sha"] and lat.get("version") == inst["version"])
    lat["available"] = (not same) and newer(lat.get("version"), inst["version"]) if not inst["sha"] \
        else (not same and not newer(inst["version"], lat.get("version")))
    lat["commits"] = [] if same else lat.get("commits") or []
    return lat


# ---------- встановлення ----------
def job_status(log_lines=80):
    st = {}
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            st = json.load(f) or {}
    except (OSError, ValueError):
        pass
    if st.get("state") in RUNNING and time.time() - (st.get("updated_ts") or 0) > 50 * 60:
        st["state"], st["error"] = "failed", "stale"
    tail = ""
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 24 * 1024))
            tail = "\n".join(f.read().decode("utf-8", "replace").splitlines()[-log_lines:])
    except OSError:
        pass
    st["log"] = tail
    st["running"] = st.get("state") in RUNNING
    return st


def start(ref, sha):
    if not REF_RE.match(ref or "") or not SHA_RE.match(sha or ""):
        raise UpdateError("e_upd_ref", ref=str(ref)[:60])
    try:
        r = subprocess.run(["sudo", "-n", HELPER, "start", ref, sha], capture_output=True, text=True, timeout=40)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError("e_upd_helper", err=str(e)[:200])
    try:
        res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except ValueError:
        res = {}
    if r.returncode != 0 or not res.get("ok"):
        code = res.get("code") or (r.stderr.strip()[:200] or "unknown")
        if code == "busy":
            raise UpdateError("e_upd_busy")
        raise UpdateError("e_upd_helper", err=code)
    return res
