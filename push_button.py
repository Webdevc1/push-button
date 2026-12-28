#!/usr/bin/env python3
"""The big red button.

Finds every git project in your projects folder, shows what changed, and when you press the
button, commits and pushes each one to GitHub under your own git name. Python standard library
only; the window is a page served on 127.0.0.1 and opened in Edge's app mode.

Safety rules (a project is skipped, or a file left out, rather than guessing):
- files that look like keys or passwords (.env, *.pem, id_rsa, a line with a GitHub/OpenAI/AWS
  token...) are never committed;
- files over 50 MB and junk folders (node_modules, .venv, __pycache__) are left out;
- a project with an unfinished merge, a detached HEAD, no GitHub remote, or 400+ changed files
  is not touched;
- if GitHub has newer commits, they're brought in first (fast-forward, or a rebase that's undone
  if it clashes), and nothing is ever force-pushed;
- if your commits are signed with an SSH key that has a passphrase, the window asks for it once.
  It's kept in memory until the window closes, and never written to disk or logged.

Projects that aren't on GitHub yet are listed too. Tick one and the button creates its repo (private
unless you choose public) and uploads it, using the GitHub sign-in git already has.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if os.name == "nt":                     # an Anaconda Python started by double-click can't find its own HTTPS files
    _dlls = Path(sys.executable).parent / "Library" / "bin"
    if _dlls.is_dir():
        os.add_dll_directory(str(_dlls))
        os.environ["PATH"] += os.pathsep + str(_dlls)

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402
from urllib.error import HTTPError  # noqa: E402
from urllib.parse import parse_qs, urlparse  # noqa: E402
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen  # noqa: E402

HERE = Path(__file__).resolve().parent
SETTINGS_FILE = HERE / "settings.json"
DEFAULTS = {
    "roots": [str(HERE.parent)],        # every git project directly inside these folders
    "skip": [],                         # project folder names to leave alone
    "ai_messages": False,               # let the local Ollama model write commit messages
    "model": "",                        # Ollama model for that; empty = pick one
    "browser": "edge",                  # "edge" (its own window) or "default"
}

BIG_FILE = 50 * 1024 * 1024             # GitHub warns at 50 MB and refuses 100 MB
TOO_MANY = 400                          # more changed files than this: probably a missing .gitignore
JUNK_DIRS = ("node_modules/", ".venv/", "venv/", "env/", "__pycache__/", ".pytest_cache/",
             ".mypy_cache/", ".ipynb_checkpoints/", ".next/", ".parcel-cache/")
JUNK_SUFFIXES = (".pyc", ".pyo")
SECRET_NAME = re.compile(
    r"(^|/)(\.env(\.(?!example$|sample$|template$|dist$)[^/]+)?"
    r"|id_(rsa|dsa|ecdsa|ed25519)(\.[^/]*)?"
    r"|[^/]*\.(pem|key|p12|pfx|keystore|jks)"
    r"|credentials\.json|client_secret[^/]*\.json|service[-_]account[^/]*\.json|\.pypirc|\.netrc)$",
    re.I)
SECRET_TEXT = [
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("a GitHub token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{50,}")),
    ("an OpenAI/Anthropic-style key", re.compile(r"\bsk-(ant-|proj-)?[A-Za-z0-9_\-]{20,}")),
    ("an AWS key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("a Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("a Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("a Groq key", re.compile(r"\bgsk_[A-Za-z0-9]{40,}\b")),
]
NO_WINDOW = 0x08000000 if os.name == "nt" else 0          # don't flash a console per git call
NO_REMOTE = "no GitHub remote (origin)"
TRY_SECONDS = 15                        # a signing test that takes longer than this is stuck
DONE_LINES = ["Shipped. Nathan Drake would be proud.", "Pushed. The dinosaurs are safe.",
              "Done. Your contribution graph says thanks.", "All on GitHub. Go touch grass."]


# ---------- git ----------

def git(repo, *args, timeout=60, signer=None, stdin="", more_env=None):
    """(exit code, stdout, stderr) of a git command in repo; never raises, never prompts.

    Pass a signer for commands that make commits, so git can sign them."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", **(more_env or {}))
    config = []
    if signer:
        config, more = signer.for_git()
        env.update(more)
    try:
        p = subprocess.Popen(["git", "-C", str(repo), *config, *args],
                             stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             errors="replace", env=env, creationflags=NO_WINDOW,
                             start_new_session=os.name != "nt")      # no terminal, so nothing can wait for typing
    except OSError as e:
        return 127, "", f"couldn't run git: {e}"
    try:
        so, se = p.communicate(input=stdin or None, timeout=timeout)
        return p.returncode, so, se
    except subprocess.TimeoutExpired:
        kill_tree(p)
        return 124, "", f"git took longer than {timeout}s and was stopped"


def kill_tree(p):
    """Stop git and whatever it started. Killing git alone leaves a stuck helper holding our pipes."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=15)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        p.kill()
        p.communicate(timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass


def out(repo, *args, timeout=60):
    code, so, _ = git(repo, *args, timeout=timeout)
    return so.strip() if code == 0 else None


def find_repos(roots, skip=()):
    repos, seen = [], set()
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for d in [root] + sorted((c for c in root.iterdir() if c.is_dir()), key=lambda c: c.name.lower()):
            if (d / ".git").exists() and d.name not in skip and d.resolve() not in seen:
                seen.add(d.resolve())
                repos.append(d)
    return repos


def parse_status(text):
    """git status --porcelain -z -> [(XY, path, old_path or None)]."""
    parts, entries, i = text.split("\0"), [], 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if len(item) < 4:
            continue
        xy, path, old = item[:2], item[3:], None
        if "R" in xy or "C" in xy:
            old = parts[i] if i < len(parts) else None
            i += 1
        entries.append((xy, path, old))
    return entries


def kind_of(xy):
    if xy == "??" or "A" in xy:
        return "added"
    if "D" in xy:
        return "deleted"
    if "R" in xy:
        return "renamed"
    return "changed"


def added_lines(repo):
    """{path: [(line number, text)]} of lines added to tracked files since the last commit."""
    code, diff, _ = git(repo, "-c", "core.quotePath=false", "diff", "-U0", "--no-color", "--no-ext-diff", "HEAD", "--",
                        timeout=60)
    found, path, line = {}, None, 0
    if code != 0:
        return found
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            line = int(m.group(1)) if m else 0
        elif raw.startswith("+") and path:
            found.setdefault(path, []).append((line, raw[1:]))
            line += 1
    return found


def secret_in(lines):
    for n, text in lines:
        for what, rx in SECRET_TEXT:
            if rx.search(text):
                return f"line {n} looks like {what}"
    return None


def file_lines(path):
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return []
        data = path.read_bytes()
    except OSError:
        return []
    if b"\0" in data[:8192]:
        return []                                       # binary
    return list(enumerate(data.decode("utf-8", "replace").splitlines(), 1))


def sort_files(repo, entries, added, has_head):
    """(files that go up, files left out and why)"""
    files, left_out = [], []
    for xy, path, old in entries:
        f = {"path": path, "old": old, "kind": kind_of(xy)}
        full = repo / path
        why = None
        if path.endswith("/"):
            why = "has its own git history"
        elif xy == "??" and (path.endswith(JUNK_SUFFIXES) or any(path.startswith(j) or f"/{j}" in path for j in JUNK_DIRS)):
            why = "junk folder"
        elif SECRET_NAME.search(path) and f["kind"] != "deleted":
            why = "looks like a key or password file"
        elif f["kind"] != "deleted" and full.is_file() and full.stat().st_size > BIG_FILE:
            why = f"{full.stat().st_size // (1024 * 1024)} MB: too big for GitHub"
        elif f["kind"] != "deleted":
            why = secret_in(file_lines(full) if xy == "??" or not has_head else added.get(path, []))
        if why:
            left_out.append({"path": path, "why": why})
        else:
            files.append(f)
    return files, left_out


def scan_repo(repo, fetch=True):
    """What this project has to commit, push or bring down, and anything that stops it."""
    repo = Path(repo)
    r = {"name": repo.name, "path": str(repo), "branch": None, "upstream": None, "ahead": 0, "behind": 0,
         "files": [], "left_out": [], "blocked": None, "warning": None, "identity": None}
    for marker, why in (("MERGE_HEAD", "a merge is half done"), ("rebase-merge", "a rebase is half done"),
                        ("rebase-apply", "a rebase is half done"), ("CHERRY_PICK_HEAD", "a cherry-pick is half done"),
                        ("REVERT_HEAD", "a revert is half done"), ("index.lock", "git is busy (or left an index.lock file)")):
        p = out(repo, "rev-parse", "--git-path", marker)
        if p and (repo / p if not Path(p).is_absolute() else Path(p)).exists():
            r["blocked"] = why
            return r
    r["branch"] = out(repo, "symbolic-ref", "--short", "-q", "HEAD")
    if not r["branch"]:
        r["blocked"] = "not on a branch (detached HEAD)"
        return r
    name, email = out(repo, "config", "user.name"), out(repo, "config", "user.email")
    if not name or not email:
        r["blocked"] = "git doesn't know your name/email (git config --global user.name ...)"
        return r
    r["identity"] = f"{name} <{email}>"
    if "origin" not in (out(repo, "remote") or "").split():
        r["blocked"] = NO_REMOTE
        return r
    if fetch:
        code, _, err = git(repo, "fetch", "--quiet", "--prune", "origin", timeout=90)
        if code != 0:
            r["warning"] = "couldn't reach GitHub: " + (err.strip().splitlines() or ["no answer"])[-1]
    r["upstream"] = out(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    has_head = out(repo, "rev-parse", "--verify", "-q", "HEAD") is not None
    if r["upstream"]:
        counts = (out(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}") or "0 0").split()
        r["ahead"], r["behind"] = int(counts[0]), int(counts[1])
    elif has_head:
        r["ahead"] = int(out(repo, "rev-list", "--count", "HEAD", "--not", "--remotes=origin") or 0)

    code, status, err = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if code != 0:
        r["blocked"] = "git status failed: " + err.strip()[:120]
        return r
    entries = parse_status(status)
    if any(xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU") for xy, _, _ in entries):
        r["blocked"] = "there's an unresolved merge conflict"
        return r
    if len(entries) > TOO_MANY:
        r["blocked"] = f"{len(entries)} files changed: too many, a .gitignore is probably missing"
        return r
    r["files"], r["left_out"] = sort_files(repo, entries, added_lines(repo) if has_head else {}, has_head)
    return r


def find_new(roots, skip=()):
    """Project folders that git isn't tracking at all. Folders named _like_this or .this are skipped, and so are
    folders that only hold other git projects."""
    new = []
    for root in map(Path, roots):
        if not root.is_dir() or (root / ".git").exists():
            continue
        for d in sorted((c for c in root.iterdir() if c.is_dir()), key=lambda c: c.name.lower()):
            if d.name[0] in "._" or d.name in skip or (d / ".git").exists():
                continue
            inside = list(d.iterdir())
            if inside and not any((c / ".git").exists() for c in inside if c.is_dir()):
                new.append(d)
    return new


def repo_name(text):
    """A folder name as GitHub would accept it: letters, digits, - _ and . only."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:100] or "project"


def scan_new(folder):
    """What would go up from a project that isn't on GitHub. Doesn't touch the folder."""
    folder = Path(folder)
    r = {"name": folder.name, "path": str(folder), "new": True, "repo": repo_name(folder.name), "branch": None,
         "upstream": None, "ahead": 0, "behind": 0, "files": [], "left_out": [], "blocked": None, "warning": None,
         "identity": None, "size": 0}
    name, email = out(folder, "config", "user.name"), out(folder, "config", "user.email")
    if not name or not email:
        r["blocked"] = "git doesn't know your name/email (git config --global user.name ...)"
        return r
    r["identity"] = f"{name} <{email}>"
    status = ("status", "--porcelain=v1", "-z", "--untracked-files=all")
    if (folder / ".git").exists():
        r["ahead"] = int(out(folder, "rev-list", "--count", "HEAD") or 0)
        code, text, err = git(folder, *status)
    else:
        with temp_folder() as tmp:                          # git's own .gitignore rules, with its files kept elsewhere
            git(tmp, "init", "-q")
            code, text, err = git(folder, f"--git-dir={Path(tmp, '.git')}", f"--work-tree={folder}", *status)
    if code != 0:
        r["blocked"] = "couldn't read the folder: " + err.strip()[:120]
        return r
    has_head = r["ahead"] > 0
    files, left_out = sort_files(folder, parse_status(text), added_lines(folder) if has_head else {}, has_head)
    junk = {}
    for f in left_out:                                      # thousands of node_modules files become one line
        if f["why"] == "junk folder":
            f["path"] = re.sub(r"((?:^|/)(?:%s)).*" % "|".join(map(re.escape, JUNK_DIRS)), r"\1", f["path"])
        junk[f["path"]] = f
    r["files"], r["left_out"] = files, list(junk.values())
    if len(files) > TOO_MANY:
        r["blocked"] = f"{len(files)} files: too many, a .gitignore is probably missing"
        r["files"] = []
    r["size"] = sum((folder / f["path"]).stat().st_size for f in r["files"] if (folder / f["path"]).is_file())
    if not r["blocked"] and not r["files"] and not has_head:
        r["blocked"] = "nothing in it to upload"
    return r


def scan_all(settings, fetch=True):
    repos = find_repos(settings["roots"], settings["skip"])
    new = find_new(settings["roots"], settings["skip"])
    with ThreadPoolExecutor(max_workers=6) as pool:
        known = list(pool.map(lambda p: scan_repo(p, fetch), repos))
        known = [scan_new(r["path"]) if r["blocked"] == NO_REMOTE else r for r in known]
        return known + list(pool.map(scan_new, new))


def temp_folder():
    tidy = {"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {}
    return tempfile.TemporaryDirectory(prefix="push-button-", **tidy)


# ---------- signing ----------

# ssh-keygen runs this to ask for the key's passphrase. It only answers that one question.
ASKPASS = """#!/bin/sh
case "$1" in
  *passphrase*) printf '%s\\n' "$PUSH_BUTTON_KEY" ;;
  *) exit 1 ;;
esac
"""
# Plan B, if ssh-keygen can't start that helper: a stand-in for ssh-keygen that adds the passphrase itself.
SIGN = """#!/bin/sh
exec "$PUSH_BUTTON_KEYGEN" -P "$PUSH_BUTTON_KEY" "$@"
"""
SIGNING_KEYS = ("commit.gpgsign", "gpg.format", "gpg.ssh.program", "user.signingkey", "user.name", "user.email")


def helper(name, text):
    """Path of a small shell script next to this file, (re)written if it isn't exactly right."""
    path = HERE / name
    want = text.encode()                                    # bytes: Windows line endings would break it
    if not path.exists() or path.read_bytes() != want:
        path.write_bytes(want)
    if os.name != "nt" and not os.access(path, os.X_OK):
        path.chmod(0o700)
    return path.as_posix()


def signing_config(repo):
    """This project's signing settings, or None if its commits aren't signed with an SSH key."""
    found = {}
    for line in (out(repo, "config", "--get-regexp", r"^(commit|gpg|gpg\.ssh|user)\.") or "").splitlines():
        key, _, value = line.partition(" ")
        if key in SIGNING_KEYS:
            found[key] = value
    on = out(repo, "config", "--type=bool", "commit.gpgsign") == "true"
    if not on or found.get("gpg.format") != "ssh":          # a GPG key has its own pop-up for this
        return None
    found["commit.gpgsign"] = "true"
    return found


def bundled_ssh_keygen():
    """Git for Windows' own ssh-keygen, which can run askpass.sh (the one in System32 can't)."""
    if os.name != "nt":
        return None
    where = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, creationflags=NO_WINDOW,
                           stdin=subprocess.DEVNULL).stdout.strip()
    for folder in Path(where).parents:
        if (folder / "usr" / "bin" / "ssh-keygen.exe").is_file():
            return (folder / "usr" / "bin" / "ssh-keygen.exe").as_posix()
    return None


class Signer:
    """Lets git sign commits with a passphrase-protected SSH key, without a terminal."""

    def __init__(self):
        self.unsigned = False
        self.forget()

    def forget(self):
        self.passphrase = None                              # memory only
        self.keygen = None                                  # which ssh-keygen to use; None = git's own choice
        self.direct = False                                 # True = plan B

    def program(self):
        return helper("sign.sh", SIGN) if self.direct else self.keygen

    def for_git(self):
        if self.unsigned:
            return ["-c", "commit.gpgsign=false"], {}
        if self.passphrase is None and os.name == "nt":     # fails at once by itself when the key is locked
            return [], {}
        env = {"SSH_ASKPASS": helper("askpass.sh", ASKPASS), "SSH_ASKPASS_REQUIRE": "force",
               "DISPLAY": os.environ.get("DISPLAY") or ":0", "PUSH_BUTTON_KEY": self.passphrase or "",
               "PUSH_BUTTON_KEYGEN": self.keygen or "ssh-keygen"}
        return (["-c", f"gpg.ssh.program={self.program()}"] if self.program() else []), env

    def try_config(self, config):
        """Make one signed commit in a throwaway folder. Returns "" if it worked, else git's reason."""
        with temp_folder() as tmp:
            git(tmp, "init", "-q")
            args = [x for k, v in config.items() for x in ("-c", f"{k}={v}")]
            if self.program():                              # after the project's own setting, so it wins
                args += ["-c", f"gpg.ssh.program={self.program()}"]
            code, _, err = git(tmp, *args, "commit", "-q", "--allow-empty", "--no-verify", "-m", "test",
                               timeout=TRY_SECONDS, signer=self)
            return "" if code == 0 else (err.strip() or "no reason given")

    def check(self, repos):
        """Can git sign commits in these projects right now? {"state": off | ok | locked | broken, ...}"""
        configs = []
        for repo in repos:
            c = signing_config(repo)
            if c and c not in configs:
                configs.append(c)
        for c in configs:
            why = self.try_config(c)
            if why:
                key = Path(c.get("user.signingkey", "").replace("\\", "/")).name or "your signing key"
                locked = "incorrect passphrase" in why or (self.passphrase is None and "took longer" in why)
                return {"state": "locked" if locked else "broken", "key": key, "why": why[:300]}
        return {"state": "ok" if configs else "off", "key": "", "why": ""}

    def unlock(self, repos, passphrase):
        """Try the passphrase; keep it only if it really signs."""
        self.forget()
        self.passphrase, self.keygen = passphrase, bundled_ssh_keygen()
        now = self.check(repos)
        if now["state"] == "broken":
            self.direct = True
            second = self.check(repos)
            now = second if second["state"] != "broken" else now
        if now["state"] not in ("ok", "off"):
            self.forget()
        return now


# ---------- commit messages ----------

def auto_message(files):
    kinds = {f["kind"] for f in files}
    verb = "Add" if kinds == {"added"} else "Delete" if kinds == {"deleted"} else "Update"
    if len(files) == 1:
        return f"{verb} {files[0]['path']}"
    names = []
    for f in files:
        n = Path(f["path"]).name
        if n not in names:
            names.append(n)
    if len(names) <= 3:
        return f"{verb} {', '.join(names[:-1])} and {names[-1]}" if len(names) > 1 else f"{verb} {names[0]}"
    return f"{verb} {', '.join(names[:3])} and {len(names) - 3} more"


OLLAMA = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")


def ollama_model(preferred=""):
    try:
        with urlopen(OLLAMA + "/api/tags", timeout=3) as resp:
            names = [m["name"] for m in json.load(resp).get("models", [])]
    except Exception:
        return None
    for want in [preferred, "qwen2.5-coder:7b", "llama3.1:8b"]:
        if want and want in names:
            return want
    return names[0] if names else None


def ai_message(repo, model):
    """A one-line commit message from the local model, or None."""
    stat = out(repo, "diff", "--cached", "--stat") or ""
    diff = (out(repo, "diff", "--cached", "--no-color", "-U2") or "")[:6000]
    prompt = ("Write a git commit message for this change: ONE line, imperative mood, at most 65 "
              "characters, no quotes, no prefix like 'feat:'. Reply with the line only.\n\n"
              f"{stat}\n\n{diff}")
    body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                       "options": {"temperature": 0.2, "num_predict": 40}}).encode()
    try:
        req = Request(OLLAMA + "/api/generate", data=body, headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=120) as resp:
            text = json.load(resp).get("response", "")
    except Exception:
        return None
    line = next((x.strip().strip("\"'`*") for x in text.splitlines() if x.strip()), "")
    line = re.sub(r"^(commit message|message)\s*:\s*", "", line, flags=re.I)
    return line[:72] if 8 <= len(line) else None


# ---------- the push ----------

def stage(repo, files):
    """Stage exactly these files. Returns "" or what went wrong."""
    paths = []
    for f in files:
        paths += [f["path"]] + ([f["old"]] if f.get("old") else [])
    for i in range(0, len(paths), 100):                     # stay under Windows' command-line limit
        code, _, err = git(repo, "add", "-A", "--", *paths[i:i + 100])
        if code != 0:
            git(repo, "reset", "-q")
            return err.strip()[:200] or "no reason given"
    return ""


def commit(repo, msg, signer):
    """Commit what's staged. Returns "" or what went wrong (with everything unstaged again)."""
    code, _, err = git(repo, "commit", "-q", "-m", msg, timeout=120, signer=signer)
    if code == 0:
        return ""
    git(repo, "reset", "-q")
    if "incorrect passphrase" in err:
        return "commit failed: your signing key is locked. Nothing was changed; unlock it and press again."
    return "commit failed: " + (err.strip() or "no reason given")[:300]


def push_repo(repo, message="", ai=False, model="", log=print, signer=None):
    """Commit what's safe, bring in GitHub's new commits, push. Returns a result dict."""
    signer = signer or Signer()
    s = scan_repo(repo, fetch=True)
    name = s["name"]
    res = {"name": name, "committed": 0, "pushed": 0, "pulled": 0, "ok": True, "notes": []}

    def say(text):
        log(f"{name}: {text}")

    def fail(text):
        res["ok"] = False
        res["notes"].append(text)
        say(text)
        return res

    if s["blocked"]:
        return fail("skipped, " + s["blocked"])
    for f in s["left_out"]:
        res["notes"].append(f"left out {f['path']} ({f['why']})")
        say(f"left out {f['path']} ({f['why']})")
    if s["warning"]:
        return fail(s["warning"])

    if s["files"]:
        err = stage(repo, s["files"])
        if err:
            return fail("couldn't stage files: " + err)
        msg = message.strip()
        if not msg and ai:
            m = ollama_model(model)
            msg = ai_message(repo, m) if m else None
            if not msg:
                say("the local AI didn't answer, so the message is a plain one")
        msg = msg or auto_message(s["files"])
        err = commit(repo, msg, signer)
        if err:
            return fail(err)
        res["committed"] = len(s["files"])
        say(f"committed {len(s['files'])} file{'s' * (len(s['files']) != 1)}: \"{msg}\"")

    upstream = out(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    ahead = behind = 0
    if upstream:
        a, b = (out(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}") or "0 0").split()
        ahead, behind = int(a), int(b)
    else:
        ahead = int(out(repo, "rev-list", "--count", "HEAD", "--not", "--remotes=origin") or 0)

    if behind and not ahead:
        code, _, err = git(repo, "merge", "--ff-only", "-q", "@{u}", timeout=120)
        if code != 0:
            return fail("GitHub has newer commits, but your unsaved edits are in the way. Run git pull yourself.")
        res["pulled"] = behind
        say(f"brought down {behind} new commit{'s' * (behind != 1)} from GitHub")
    elif behind and ahead:
        code, _, err = git(repo, "rebase", "-q", "--autostash", "@{u}", timeout=180, signer=signer)
        if code != 0:
            git(repo, "rebase", "--abort", timeout=120)
            if "incorrect passphrase" in err:
                return fail("push failed: your signing key is locked. Your work is safe, it's committed; "
                            "unlock the key and press again.")
            return fail("your commits and GitHub's newer ones change the same lines, so nothing was pushed. "
                        "Open the project and run git pull to sort it out (your work is safe, it's committed).")
        res["pulled"] = behind
        say(f"put your commits after {behind} newer one{'s' * (behind != 1)} from GitHub")
        ahead = int((out(repo, "rev-list", "--count", "@{u}..HEAD") or "0"))   # GitHub may already have some

    if ahead:
        args = ["push", "-q"] if upstream else ["push", "-q", "-u", "origin", s["branch"]]
        code, _, err = git(repo, *args, timeout=240)
        if code != 0:
            return fail("push failed: " + (err.strip().splitlines() or ["no reason given"])[-1][:300])
        res["pushed"] = ahead
        say(f"pushed {ahead} commit{'s' * (ahead != 1)} to GitHub ({s['branch']})")
    return res


# ---------- putting a new project on GitHub ----------

API = "https://api.github.com"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *a):                         # never carry the sign-in to another address
        return None


def github_token():
    """The GitHub sign-in git already uses for pushing (Git Credential Manager on Windows), or None."""
    code, text, _ = git(HERE, "credential", "fill", stdin="protocol=https\nhost=github.com\n\n", timeout=30,
                        more_env={"GCM_INTERACTIVE": "never"})
    found = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return found.get("password") if code == 0 else None


def github(token, method, path, body=None):
    """(status, answer) from GitHub's API. Status 0 means it couldn't be reached."""
    req = Request(API + path, method=method, data=None if body is None else json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "push-button", "Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect).open(req, timeout=30) as resp:
            return resp.status, json.load(resp)
    except HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {}
    except (OSError, ValueError) as e:
        return 0, {"message": str(e)}


def create_repo(token, name, private):
    """(repo, "") for a new repo, or an empty one left from an earlier try. (None, reason) otherwise."""
    status, me = github(token, "GET", "/user")
    if status != 200:
        return None, f"GitHub didn't accept git's sign-in ({status}: {me.get('message', 'no answer')})"
    status, repo = github(token, "POST", "/user/repos", {"name": name, "private": private, "auto_init": False})
    if status == 201:
        return repo, ""
    if status == 422:
        seen, old = github(token, "GET", f"/repos/{me['login']}/{name}")
        if seen == 200:
            _, branches = github(token, "GET", f"/repos/{me['login']}/{name}/branches")
            if branches == [] and old.get("private") == private:
                return old, ""
            return None, f"you already have a repo called {old.get('full_name', name)}. Type another name for this one"
    return None, f"GitHub wouldn't create the repo ({status}: {repo.get('message', 'no answer')})"


def publish(folder, name, private=True, message="", log=print, signer=None):
    """Commit a project that isn't on GitHub, create its repo and push. Safe to run again if it stops halfway."""
    folder, signer = Path(folder), signer or Signer()
    res = {"name": folder.name, "committed": 0, "pushed": 0, "pulled": 0, "ok": True, "notes": []}

    def say(text):
        log(f"{folder.name}: {text}")

    def fail(text):
        res["ok"] = False
        res["notes"].append(text)
        say(text)
        return res

    if name != repo_name(name):
        return fail("upload failed: a repo name can only have letters, digits, - _ and .")
    s = scan_new(folder)
    if s["blocked"]:
        return fail("skipped, " + s["blocked"])
    for f in s["left_out"]:
        res["notes"].append(f"left out {f['path']} ({f['why']})")
        say(f"left out {f['path']} ({f['why']})")
    token = github_token()
    if not token:
        return fail("upload failed: git has no GitHub sign-in saved. Push any project once by hand, then try again.")
    if not (folder / ".git").exists():
        code, _, err = git(folder, "init", "-q", "-b", "main")
        if code != 0:
            return fail("upload failed: git init said " + err.strip()[:200])
    if s["files"]:
        err = stage(folder, s["files"])
        if err:
            return fail("upload failed: couldn't stage files: " + err)
        err = commit(folder, message.strip() or "First commit", signer)
        if err:
            return fail(err)
        res["committed"] = len(s["files"])
        say(f"committed {len(s['files'])} file{'s' * (len(s['files']) != 1)}")
    repo, why = create_repo(token, name, private)
    if not repo:
        return fail("upload failed: " + why + ".")
    say(f"created {repo['full_name']} ({'private' if repo['private'] else 'public'})")
    branch = out(folder, "symbolic-ref", "--short", "-q", "HEAD") or "main"
    git(folder, "remote", "add", "origin", repo["clone_url"])
    code, _, err = git(folder, "push", "-q", "-u", "origin", branch, timeout=600)
    if code != 0:
        git(folder, "remote", "remove", "origin")           # so it's offered again next time
        return fail("push failed: " + (err.strip().splitlines() or ["no reason given"])[-1][:300])
    res["pushed"] = int(out(folder, "rev-list", "--count", "HEAD") or 1)
    say(f"uploaded to {repo['html_url']}")
    return res


def needs_work(s):
    return not s.get("new") and not s["blocked"] and (s["files"] or s["ahead"] or s["behind"])


def will_commit(s):
    """Pushing this project makes new commits (its own, or replayed after GitHub's), so it needs the key."""
    return not s["blocked"] and bool(s["files"] or (s["ahead"] and s["behind"]))      # new projects included


# ---------- the window ----------

class App:
    def __init__(self, settings):
        self.settings = settings
        self.token = secrets.token_urlsafe(18)
        self.lock = threading.Lock()
        self.log, self.results, self.running = [], [], False
        self.last_ping, self.pinged = time.time(), False
        self.signer, self.to_sign = Signer(), []
        self.new = set()                                    # new projects the window was shown

    def push_all(self, message, ai, new=()):
        try:
            for s in scan_all(self.settings, fetch=True):
                if not needs_work(s):
                    continue
                repo = Path(s["path"])
                self.add_log(f"{repo.name}: working...")
                r = push_repo(repo, message, ai, self.settings.get("model", ""), log=self.add_log,
                              signer=self.signer)
                with self.lock:
                    self.results.append(r)
            for n in new:
                self.add_log(f"{Path(n['path']).name}: putting it on GitHub...")
                r = publish(n["path"], n["repo"], n["private"], message, log=self.add_log, signer=self.signer)
                with self.lock:
                    self.results.append(r)
            ok = all(r["ok"] for r in self.results)
            did = any(r["committed"] or r["pushed"] or r["pulled"] for r in self.results)
            self.add_log(secrets.choice(DONE_LINES) if ok and did else
                         "Nothing needed pushing." if ok else "Done, but some projects need a look (in red above).")
        except Exception as e:                              # never leave the button spinning
            self.add_log(f"something went wrong: {e}")
            with self.lock:
                self.results.append({"name": "?", "ok": False, "notes": [str(e)], "committed": 0, "pushed": 0, "pulled": 0})
        finally:
            with self.lock:
                self.running = False

    def add_log(self, line):
        with self.lock:
            self.log.append(line)


def make_handler(app, port_box):
    page = (HERE / "ui.html").read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def guard(self, need_token=True):
            if self.headers.get("Host") != f"127.0.0.1:{port_box[0]}":
                self.send_error(403)
                return False
            if need_token and self.headers.get("X-Token") != app.token:
                self.send_error(403)
                return False
            return True

        def send_json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/":
                if not self.guard(need_token=False):
                    return
                if parse_qs(u.query).get("t", [""])[0] != app.token:
                    return self.send_error(403)
                body = page.replace("__TOKEN__", app.token).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/scan":
                if self.guard():
                    repos = scan_all(app.settings, fetch=True)
                    ids = sorted({r["identity"] for r in repos if r["identity"]})
                    for r in repos:
                        r["signs"] = will_commit(r)
                    app.to_sign = [r["path"] for r in repos if r["signs"]]
                    app.new = {r["path"] for r in repos if r.get("new")}
                    if not app.running:
                        app.signer.unsigned = False
                    self.send_json({"repos": repos, "identities": ids, "ai": app.settings["ai_messages"],
                                    "signing": app.signer.check(app.to_sign)})
            elif u.path == "/api/progress":
                if self.guard():
                    with app.lock:
                        self.send_json({"running": app.running, "log": list(app.log), "results": list(app.results)})
            else:
                self.send_error(404)

        def do_POST(self):
            u = urlparse(self.path)
            if not self.guard():
                return
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if u.path == "/api/ping":
                app.last_ping, app.pinged = time.time(), True
                self.send_json({"ok": True})
            elif u.path == "/api/unlock":
                with app.lock:
                    if app.running:
                        return self.send_json({"state": "locked", "why": "a push is running"})
                self.send_json(app.signer.unlock(app.to_sign, str(data.get("passphrase", ""))))
            elif u.path == "/api/push":
                new = [{"path": n["path"], "repo": str(n.get("repo", "")), "private": n.get("private") is not False}
                       for n in data.get("new", []) if n.get("path") in app.new]
                with app.lock:
                    if app.running:
                        return self.send_json({"started": False})
                    app.running, app.log, app.results = True, [], []
                app.signer.unsigned = bool(data.get("unsigned"))
                ai = bool(data.get("ai"))
                if ai != app.settings["ai_messages"]:
                    app.settings["ai_messages"] = ai
                    save_settings(app.settings)
                threading.Thread(target=app.push_all, args=(str(data.get("message", ""))[:200], ai, new), daemon=True).start()
                self.send_json({"started": True})
            elif u.path == "/api/quit":
                self.send_json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_error(404)

    return Handler


def load_settings():
    s = dict(DEFAULTS)
    try:
        s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    try:
        SETTINGS_FILE.write_text(json.dumps(s, indent=2), encoding="utf-8")
    except OSError:
        pass


def open_window(url, how):
    if os.name == "nt" and how == "edge":
        try:
            subprocess.Popen(["cmd", "/c", "start", "", "msedge", f"--app={url}", "--window-size=560,820"],
                             creationflags=NO_WINDOW)
            return
        except OSError:
            pass
    webbrowser.open(url)


def watchdog(app, server):
    """Quit once the window has been closed for a while (no pings), unless a push is running."""
    while True:
        time.sleep(5)
        quiet = time.time() - app.last_ping
        if not app.running and quiet > (40 if app.pinged else 180):
            server.shutdown()
            return


def main(argv=None):
    ap = argparse.ArgumentParser(description="The big red button: commit and push all your projects.")
    ap.add_argument("--roots", nargs="*", help="folders holding your projects (default: the one above this script)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-open", action="store_true", help="don't open a window (prints the address)")
    ap.add_argument("--check", action="store_true", help="just print what would be pushed, then exit")
    a = ap.parse_args(argv)
    settings = load_settings()
    if a.roots:
        settings["roots"] = a.roots
    if a.check:
        for s in scan_all(settings):
            what = s["blocked"] or (f"not on GitHub yet: {len(s['files'])} files" if s.get("new") else
                                    f"{len(s['files'])} to commit, {s['ahead']} to push, {s['behind']} to bring down"
                                    if needs_work(s) else "clean")
            print(f"{s['name']:24} {what}")
            for f in s["left_out"]:
                print(f"{'':24}   left out {f['path']}: {f['why']}")
        return 0
    app = App(settings)
    port_box = [0]
    server = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(app, port_box))
    port_box[0] = server.server_address[1]
    url = f"http://127.0.0.1:{port_box[0]}/?t={app.token}"
    if a.no_open:
        print(url, flush=True)
    else:
        open_window(url, settings.get("browser", "edge"))
    threading.Thread(target=watchdog, args=(app, server), daemon=True).start()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:                                       # pythonw has no console: leave a note instead
        import traceback
        (HERE / "push_button_error.txt").write_text(traceback.format_exc(), encoding="utf-8")
        raise
