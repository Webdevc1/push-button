"""Tests for the push button against real git repos with local 'GitHub' remotes.

Run: python -m pytest -q test_push_button.py
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import push_button as pb  # noqa: E402


def run(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(autouse=True)
def own_git(tmp_path, monkeypatch):
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = Test User\n\temail = test@example.com\n"
                   "[commit]\n\tgpgsign = false\n[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def project(root, name, files=None):
    """A project folder with one pushed commit and its own bare 'GitHub' remote."""
    remote = root / "github" / f"{name}.git"
    run(root, "init", "-q", "--bare", str(remote))
    repo = root / "projects" / name
    repo.mkdir(parents=True)
    run(repo, "init", "-q")
    for path, text in (files or {"README.md": "hello\n", "a.txt": "one\ntwo\nthree\n"}).items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "first")
    run(repo, "remote", "add", "origin", str(remote))
    run(repo, "push", "-q", "-u", "origin", "main")
    return repo, remote


def someone_else_pushes(root, remote, path, text, msg="from github"):
    other = root / f"other-{remote.stem}-{len(list(root.glob('other-*')))}"
    run(root, "clone", "-q", str(remote), str(other))
    (other / path).write_text(text)
    run(other, "commit", "-qam", msg)
    run(other, "push", "-q")


def remote_log(remote):
    return run(remote, "log", "--format=%an|%s", "main").splitlines()


def test_commits_safe_files_and_leaves_secrets_out(tmp_path):
    repo, remote = project(tmp_path, "app")
    (repo / "a.txt").write_text("one\ntwo\nthree\nfour\n")
    (repo / "new.py").write_text("print('hi')\n")
    (repo / ".env").write_text("OPENAI_KEY=abc\n")
    (repo / "node_modules" / "x").mkdir(parents=True)
    (repo / "node_modules" / "x" / "index.js").write_text("module.exports = 1\n")
    (repo / "config.js").write_text("const token = 'ghp_" + "a" * 36 + "'\n")
    (repo / "README.md").write_text("hello\naws = AKIA" + "B" * 16 + "\n")
    s = pb.scan_repo(repo)
    assert sorted(f["path"] for f in s["files"]) == ["a.txt", "new.py"]
    why = {f["path"]: f["why"] for f in s["left_out"]}
    assert why[".env"] == "looks like a key or password file"
    assert why["node_modules/x/index.js"] == "junk folder"
    assert why["config.js"] == "line 1 looks like a GitHub token"
    assert why["README.md"] == "line 2 looks like an AWS key"

    r = pb.push_repo(repo, log=lambda line: None)
    assert r["ok"] and r["committed"] == 2 and r["pushed"] == 1
    assert remote_log(remote)[0] == "Test User|Update a.txt and new.py"
    left = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo,
                          capture_output=True, text=True).stdout.splitlines()
    assert sorted(left) == [" M README.md", "?? .env", "?? config.js", "?? node_modules/x/index.js"]


def test_brings_down_new_commits_when_only_github_moved(tmp_path):
    repo, remote = project(tmp_path, "behind")
    someone_else_pushes(tmp_path, remote, "a.txt", "changed on github\n")
    r = pb.push_repo(repo, log=lambda line: None)
    assert r["ok"] and r["pulled"] == 1 and r["pushed"] == 0
    assert (repo / "a.txt").read_text() == "changed on github\n"


def test_puts_your_commit_after_githubs_and_pushes(tmp_path):
    repo, remote = project(tmp_path, "diverged")
    someone_else_pushes(tmp_path, remote, "README.md", "hello from github\n")
    (repo / "a.txt").write_text("one\ntwo\nthree\nmine\n")
    r = pb.push_repo(repo, message="My change", log=lambda line: None)
    assert r["ok"] and r["committed"] == 1 and r["pulled"] == 1 and r["pushed"] == 1
    assert [x.split("|")[1] for x in remote_log(remote)] == ["My change", "from github", "first"]


def test_a_clash_is_undone_and_nothing_is_pushed(tmp_path):
    repo, remote = project(tmp_path, "clash")
    someone_else_pushes(tmp_path, remote, "a.txt", "theirs\n")
    (repo / "a.txt").write_text("mine\n")
    r = pb.push_repo(repo, log=lambda line: None)
    assert not r["ok"] and r["committed"] == 1 and r["pushed"] == 0
    assert "same lines" in r["notes"][-1]
    assert (repo / "a.txt").read_text() == "mine\n"                     # their work is kept, committed
    assert run(repo, "log", "-1", "--format=%s") == "Update a.txt"
    assert pb.scan_repo(repo, fetch=False)["blocked"] is None            # no half-done rebase left behind
    assert len(remote_log(remote)) == 2


def test_new_branch_gets_pushed_and_tracked(tmp_path):
    repo, remote = project(tmp_path, "feature")
    run(repo, "checkout", "-q", "-b", "idea")
    (repo / "idea.txt").write_text("x\n")
    r = pb.push_repo(repo, log=lambda line: None)
    assert r["ok"] and r["pushed"] == 1
    assert run(remote, "log", "-1", "--format=%s", "idea") == "Add idea.txt"
    assert run(repo, "rev-parse", "--abbrev-ref", "@{u}") == "origin/idea"


def test_projects_it_wont_touch(tmp_path):
    repo, _ = project(tmp_path, "detached")
    run(repo, "checkout", "-q", "--detach")
    assert pb.scan_repo(repo)["blocked"] == "not on a branch (detached HEAD)"
    lone = tmp_path / "projects" / "lone"
    lone.mkdir()
    run(lone, "init", "-q")
    (lone / "x").write_text("x")
    assert pb.scan_repo(lone)["blocked"] == "no GitHub remote (origin)"
    busy, _ = project(tmp_path, "busy")
    (busy / ".git" / "index.lock").write_text("")
    assert "index.lock" in pb.scan_repo(busy)["blocked"]
    many, _ = project(tmp_path, "many")
    for i in range(pb.TOO_MANY + 1):
        (many / f"f{i}.txt").write_text("x")
    assert "too many" in pb.scan_repo(many)["blocked"]
    assert pb.push_repo(lone, log=lambda line: None)["ok"] is False


def test_finds_projects_and_skips_listed_ones(tmp_path):
    project(tmp_path, "one")
    project(tmp_path, "two")
    (tmp_path / "projects" / "not-git").mkdir()
    names = [p.name for p in pb.find_repos([tmp_path / "projects"], skip=["two"])]
    assert names == ["one"]


def test_messages():
    f = lambda *paths: [{"path": p, "kind": "changed"} for p in paths]  # noqa: E731
    assert pb.auto_message(f("src/app.js")) == "Update src/app.js"
    assert pb.auto_message(f("a/x.js", "b/y.js")) == "Update x.js and y.js"
    assert pb.auto_message(f("a", "b", "c", "d", "e")) == "Update a, b, c and 2 more"
    assert pb.auto_message([{"path": "n.txt", "kind": "added"}, {"path": "m.txt", "kind": "added"}]) == "Add n.txt and m.txt"


@pytest.fixture
def server(tmp_path):
    settings = dict(pb.DEFAULTS, roots=[str(tmp_path / "projects")])
    app = pb.App(settings)
    port = [0]
    srv = pb.ThreadingHTTPServer(("127.0.0.1", 0), pb.make_handler(app, port))
    port[0] = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{port[0]}"
    srv.shutdown()


def call(url, token=None, body=None, host=None):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST")
    if token:
        req.add_header("X-Token", token)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def test_only_its_own_window_can_use_it(tmp_path, server):
    project(tmp_path, "one")
    app, base = server
    assert call(base + "/")[0] == 403                                   # no token in the address
    assert call(base + "/api/scan")[0] == 403                           # no token header
    assert call(base + "/api/push", body={})[0] == 403
    assert call(base + "/api/scan", token=app.token, host="evil.example:80")[0] == 403   # DNS rebinding
    code, page = call(base + "/?t=" + app.token)
    assert code == 200 and app.token.encode() in page
    code, data = call(base + "/api/scan", token=app.token)
    assert code == 200 and [r["name"] for r in json.loads(data)["repos"]] == ["one"]


def test_the_button_end_to_end(tmp_path, server):
    """Open the real page in Chromium, press the button, check GitHub got the commit."""
    playwright = pytest.importorskip("playwright.sync_api")
    import re
    expect = playwright.expect
    repo, remote = project(tmp_path, "site")
    clean, _ = project(tmp_path, "tidy")
    (repo / "index.html").write_text("<h1>new</h1>\n")
    (repo / ".env").write_text("SECRET=1\n")
    app, base = server
    shots = os.environ.get("PUSH_BUTTON_SHOTS")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 560, "height": 820})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/?t=" + app.token)
        expect(page.locator("#big")).to_have_text(re.compile("^PUSH"), timeout=20000)
        assert "1 project to send" in page.text_content("#caption")
        assert "left out: .env" in page.text_content("#todo")
        assert "tidy" in page.text_content("#clean")
        assert "Test User <test@example.com>" in page.text_content("#who")
        if shots:
            page.screenshot(path=f"{shots}/before.png")
        page.click("#big")
        expect(page.locator("#big")).to_have_text(re.compile("^DONE"), timeout=30000)
        log = page.text_content("#log")
        assert "site: committed 1 file" in log and "site: pushed 1 commit" in log
        if shots:
            page.screenshot(path=f"{shots}/after.png")
        expect(page.locator("#big")).to_have_text(re.compile("^ALL"), timeout=15000)
        assert "left out: .env" in page.text_content("#kept") and not page.text_content("#todo")
        if shots:
            page.screenshot(path=f"{shots}/clean.png")
            page.emulate_media(color_scheme="dark")
            page.screenshot(path=f"{shots}/dark.png")
        browser.close()
    assert not errors
    assert remote_log(remote)[0] == "Test User|Add index.html"


def test_local_ai_writes_the_message_and_falls_back(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class FakeOllama(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"models": [{"name": "llama3.1:8b"}, {"name": "qwen2.5-coder:7b"}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert asked["model"] == "qwen2.5-coder:7b" and "+print('hi')" in asked["prompt"]
            body = json.dumps({"response": '"Add a greeting script"\n'}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(pb, "OLLAMA", f"http://127.0.0.1:{srv.server_address[1]}")
    repo, remote = project(tmp_path, "ai")
    (repo / "hi.py").write_text("print('hi')\n")
    assert pb.push_repo(repo, ai=True, log=lambda line: None)["ok"]
    assert remote_log(remote)[0] == "Test User|Add a greeting script"
    srv.shutdown()

    monkeypatch.setattr(pb, "OLLAMA", "http://127.0.0.1:9")            # nothing listening
    (repo / "bye.py").write_text("print('bye')\n")
    lines = []
    assert pb.push_repo(repo, ai=True, log=lines.append)["ok"]
    assert remote_log(remote)[0] == "Test User|Add bye.py"
    assert any("didn't answer" in x for x in lines)


def test_same_change_already_on_github_isnt_pushed_twice(tmp_path):
    repo, remote = project(tmp_path, "twice")
    someone_else_pushes(tmp_path, remote, "a.txt", "fixed\n", msg="Fix a.txt")
    (repo / "a.txt").write_text("fixed\n")                            # the same edit, not committed here
    r = pb.push_repo(repo, log=lambda line: None)
    assert r["ok"] and r["pushed"] == 0
    assert [x.split("|")[1] for x in remote_log(remote)] == ["Fix a.txt", "first"]
    assert run(repo, "status", "--porcelain") == ""


# ---------- a signing key with a passphrase ----------

SECRET = """it's a "50%" $HOME & <b>é</b> \\n"""                 # everything a shell could trip over


@pytest.fixture
def locked_key(tmp_path):
    """Sign every commit with an SSH key that has a passphrase, like a real setup."""
    if not shutil.which("ssh-keygen"):
        pytest.skip("needs ssh-keygen")
    key = tmp_path / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", SECRET, "-C", "", "-f", str(key)], check=True)
    (tmp_path / "allowed").write_text("test@example.com " + (tmp_path / "id_ed25519.pub").read_text())

    def turn_on():
        for k, v in (("gpg.format", "ssh"), ("user.signingkey", str(key)), ("commit.gpgsign", "true"),
                     ("gpg.ssh.allowedSignersFile", str(tmp_path / "allowed"))):
            run(tmp_path, "config", "--global", k, v)
    return turn_on


def signatures(repo):
    return run(repo, "log", "--format=%G?|%s").splitlines()                # G = good signature, N = none


def test_locked_key_is_noticed_and_the_work_is_kept(tmp_path, locked_key):
    repo, remote = project(tmp_path, "app")
    locked_key()
    (repo / "a.txt").write_text("mine\n")
    now = pb.Signer().check([repo])
    assert now["state"] == "locked" and now["key"] == "id_ed25519"
    r = pb.push_repo(repo, log=lambda line: None)
    assert not r["ok"] and "signing key is locked" in r["notes"][-1]
    assert (repo / "a.txt").read_text() == "mine\n" and len(remote_log(remote)) == 1
    assert [f["path"] for f in pb.scan_repo(repo)["files"]] == ["a.txt"]


def test_right_passphrase_signs_and_wrong_one_is_forgotten(tmp_path, locked_key):
    repo, remote = project(tmp_path, "app")
    locked_key()
    (repo / "a.txt").write_text("mine\n")
    signer = pb.Signer()
    assert signer.unlock([repo], "nope")["state"] == "locked" and signer.passphrase is None
    assert signer.unlock([repo], SECRET)["state"] == "ok"
    lines = []
    r = pb.push_repo(repo, log=lines.append, signer=signer)
    assert r["ok"] and r["pushed"] == 1
    assert signatures(repo) == ["G|Update a.txt", "N|first"]
    assert remote_log(remote)[0] == "Test User|Update a.txt"
    assert SECRET not in "\n".join(lines) and SECRET not in (Path(pb.HERE) / "askpass.sh").read_text()


def test_commits_moved_after_githubs_are_signed_again(tmp_path, locked_key):
    repo, remote = project(tmp_path, "diverged")
    someone_else_pushes(tmp_path, remote, "README.md", "hello from github\n")
    locked_key()
    (repo / "a.txt").write_text("mine\n")
    signer = pb.Signer()
    signer.unlock([repo], SECRET)
    r = pb.push_repo(repo, message="My change", log=lambda line: None, signer=signer)
    assert r["ok"] and r["pulled"] == 1 and r["pushed"] == 1
    assert signatures(repo) == ["G|My change", "N|from github", "N|first"]


def test_can_skip_signing(tmp_path, locked_key):
    repo, remote = project(tmp_path, "app")
    locked_key()
    (repo / "a.txt").write_text("mine\n")
    signer = pb.Signer()
    signer.unsigned = True
    assert pb.push_repo(repo, log=lambda line: None, signer=signer)["ok"]
    assert signatures(repo)[0] == "N|Update a.txt"
    assert run(repo, "config", "commit.gpgsign") == "true"                 # only skipped, not switched off


def test_a_missing_key_says_so(tmp_path, locked_key):
    repo, _ = project(tmp_path, "app")
    locked_key()
    run(tmp_path, "config", "--global", "user.signingkey", str(tmp_path / "gone"))
    now = pb.Signer().check([repo])
    assert now["state"] == "broken" and now["key"] == "gone" and "No such file" in now["why"]


def test_unsigned_setups_are_never_asked(tmp_path):
    repo, _ = project(tmp_path, "app")
    assert pb.Signer().check([repo])["state"] == "off"


def test_the_helper_only_answers_for_the_key(tmp_path):
    env = dict(os.environ, PUSH_BUTTON_KEY=SECRET)
    ask = lambda q: subprocess.run([pb.helper("askpass.sh", pb.ASKPASS), q], env=env, capture_output=True)  # noqa: E731
    assert ask('Enter passphrase for "C:\\x": ').stdout.decode() == SECRET + "\n"
    r = ask("Password for 'https://github.com': ")
    assert r.returncode == 1 and r.stdout == b""


def test_unlocking_in_the_window(tmp_path, server, locked_key):
    playwright = pytest.importorskip("playwright.sync_api")
    import re
    expect = playwright.expect
    one, remote1 = project(tmp_path, "one")
    two, remote2 = project(tmp_path, "two")
    locked_key()
    (one / "a.txt").write_text("1\n")
    (two / "a.txt").write_text("2\n")
    app, base = server
    shots = os.environ.get("PUSH_BUTTON_SHOTS")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 560, "height": 820}, device_scale_factor=2)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/?t=" + app.token)
        big = page.locator("#big")
        expect(big).to_have_text(re.compile("^PUSH"), timeout=20000)
        expect(page.locator("#lock")).to_be_visible()
        assert "id_ed25519" in page.text_content("#lock-title")
        if shots:
            page.screenshot(path=f"{shots}/locked.png")
        big.click()                                                         # nothing typed: asks, doesn't push
        expect(page.locator("#caption")).to_have_text("Type your key's passphrase first.")
        page.fill("#pass", "wrong")
        big.click()
        expect(page.locator("#lock-why")).to_contain_text("didn't open the key", timeout=20000)
        assert page.input_value("#pass") == "" and len(remote_log(remote1)) == 1
        if shots:
            page.screenshot(path=f"{shots}/wrong.png")
        page.fill("#pass", SECRET)
        page.press("#pass", "Enter")
        expect(big).to_have_text(re.compile("^DONE"), timeout=30000)
        expect(page.locator("#lock")).to_be_hidden()
        assert SECRET not in page.content()
        expect(big).to_have_text(re.compile("^ALL"), timeout=20000)
        (one / "a.txt").write_text("again\n")                               # stays unlocked while it's open
        page.evaluate("scan()")
        expect(big).to_have_text(re.compile("^PUSH"), timeout=20000)
        expect(page.locator("#lock")).to_be_hidden()
        browser.close()
    assert not errors
    assert signatures(one)[0] == "G|Update a.txt" and signatures(two)[0] == "G|Update a.txt"
    assert len(remote_log(remote1)) == 2 and len(remote_log(remote2)) == 2


def test_plan_b_when_the_helper_gets_stuck(tmp_path, locked_key, monkeypatch):
    """The passphrase helper hangs (as it does with Windows Git under Wine): stop it, sign the other way."""
    repo, _ = project(tmp_path, "app")
    locked_key()
    (repo / "a.txt").write_text("mine\n")
    monkeypatch.setattr(pb, "ASKPASS", "#!/bin/sh\nsleep 60\n")
    monkeypatch.setattr(pb, "HERE", tmp_path)
    monkeypatch.setattr(pb, "TRY_SECONDS", 2)
    signer = pb.Signer()
    t0 = time.time()
    assert signer.check([repo])["state"] == "locked"
    assert signer.unlock([repo], "nope")["state"] == "locked"
    assert signer.unlock([repo], SECRET)["state"] == "ok" and signer.direct
    assert time.time() - t0 < 20                                            # nothing waited for the sleep
    assert pb.push_repo(repo, log=lambda line: None, signer=signer)["ok"]
    assert signatures(repo)[0] == "G|Update a.txt"


# ---------- projects that aren't on GitHub yet ----------

TOKEN = "gho_" + "t" * 36


class FakeGitHub:
    """The few API calls the button makes, with bare repos on disk behind them."""

    def __init__(self, root):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.root, self.repos, self.calls, self.accept = root, {}, [], True
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_it(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                hub.calls.append((self.command, self.path, body))
                if self.headers["Authorization"] != "Bearer " + TOKEN or not hub.accept:
                    return self.answer(401, {"message": "Bad credentials"})
                if self.path == "/user":
                    return self.answer(200, {"login": "me"})
                if (self.command, self.path) == ("POST", "/user/repos"):
                    if body["name"].lower() in hub.repos:
                        return self.answer(422, {"message": "Repository creation failed."})
                    return self.answer(201, hub.add(body["name"], body["private"]))
                name = self.path.split("/")[3].lower()
                if name not in hub.repos:
                    return self.answer(404, {"message": "Not Found"})
                if self.path.endswith("/branches"):
                    return self.answer(200, [{"name": b} for b in run(hub.bare(name), "branch", "--format=%(refname:short)").split()])
                return self.answer(200, hub.repos[name])
            do_GET = do_POST = handle_it

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def bare(self, name):
        return self.root / "hub" / f"{name.lower()}.git"

    def add(self, name, private):
        run(self.root, "init", "-q", "--bare", str(self.bare(name)))
        self.repos[name.lower()] = {"full_name": f"me/{name}", "private": private, "clone_url": str(self.bare(name)),
                                    "html_url": f"https://github.com/me/{name}"}
        return self.repos[name.lower()]


@pytest.fixture
def hub(tmp_path, monkeypatch):
    h = FakeGitHub(tmp_path)
    monkeypatch.setattr(pb, "API", f"http://127.0.0.1:{h.server.server_address[1]}")
    run(tmp_path, "config", "--global", "credential.helper",
        f"!f() {{ test \"$1\" = get && echo username=me && echo password={TOKEN}; }}; f")
    yield h
    h.server.shutdown()


def folder(root, name, files):
    d = root / "projects" / name
    for path, text in files.items():
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        (d / path).write_text(text)
    return d


def test_finds_new_projects_without_touching_them(tmp_path):
    project(tmp_path, "known")
    d = folder(tmp_path, "keeper", {"a.py": "1\n", "data/private.txt": "x\n", ".gitignore": "data/\n", ".env": "K=1\n",
                                    "node_modules/x/i.js": "1\n", "node_modules/y/i.js": "1\n",
                                    "ui/node_modules/z.js": "1\n", "key.txt": "ghp_" + "a" * 36})
    folder(tmp_path, "_to_delete", {"a": "1"})
    (tmp_path / "projects" / "empty").mkdir()
    folder(tmp_path, "small-projects", {"push.bat": "x"})
    run(tmp_path, "init", "-q", str(tmp_path / "projects" / "small-projects" / "chess"))
    settings = dict(pb.DEFAULTS, roots=[str(tmp_path / "projects")])
    new = [r for r in pb.scan_all(settings) if r.get("new")]
    assert [r["name"] for r in new] == ["keeper"]
    assert sorted(f["path"] for f in new[0]["files"]) == [".gitignore", "a.py"]
    assert {f["path"]: f["why"] for f in new[0]["left_out"]} == {
        ".env": "looks like a key or password file", "node_modules/": "junk folder",
        "ui/node_modules/": "junk folder", "key.txt": "line 1 looks like a GitHub token"}
    assert not (d / ".git").exists() and not pb.needs_work(new[0])


def test_puts_a_new_project_on_github(tmp_path, hub):
    d = folder(tmp_path, "keeper", {"a.py": "1\n", "data/private.txt": "x\n", ".gitignore": "data/\n", ".env": "K=1\n"})
    lines = []
    r = pb.publish(d, "keeper", log=lines.append)
    assert r["ok"] and r["committed"] == 2 and r["pushed"] == 1
    assert hub.calls[1] == ("POST", "/user/repos", {"name": "keeper", "private": True, "auto_init": False})
    assert remote_log(hub.bare("keeper")) == ["Test User|First commit"]
    assert sorted(run(hub.bare("keeper"), "ls-tree", "-r", "--name-only", "main").split()) == [".gitignore", "a.py"]
    assert TOKEN not in "\n".join(lines) and TOKEN not in (d / ".git" / "config").read_text()
    (d / "a.py").write_text("2\n")                                         # from now on it's an ordinary project
    s = pb.scan_all(dict(pb.DEFAULTS, roots=[str(tmp_path / "projects")]))[0]
    assert not s.get("new") and [f["path"] for f in s["files"]] == ["a.py"]
    assert pb.push_repo(d, log=lambda line: None)["pushed"] == 1


def test_a_taken_name_is_never_overwritten(tmp_path, hub):
    hub.add("Keeper", True)
    other = tmp_path / "other"
    run(tmp_path, "clone", "-q", str(hub.bare("keeper")), str(other))
    (other / "mine.txt").write_text("old work\n")
    run(other, "add", "-A")
    run(other, "commit", "-qm", "old work")
    run(other, "push", "-q", "origin", "HEAD:main")
    d = folder(tmp_path, "keeper", {"a.py": "1\n"})
    r = pb.publish(d, "keeper", log=lambda line: None)
    assert not r["ok"] and "already have a repo called me/Keeper" in r["notes"][-1]
    assert remote_log(hub.bare("keeper")) == ["Test User|old work"]
    assert pb.scan_new(d)["ahead"] == 1                                    # still offered, with its commit kept
    assert pb.publish(d, "keeper-2", private=False, log=lambda line: None)["ok"]
    assert hub.repos["keeper-2"]["private"] is False


def test_picks_up_where_it_stopped(tmp_path, hub, monkeypatch):
    d = folder(tmp_path, "keeper", {"a.py": "1\n"})
    real = pb.git
    monkeypatch.setattr(pb, "git", lambda repo, *a, **k: (1, "", "the internet went away") if a[0] == "push" else real(repo, *a, **k))
    r = pb.publish(d, "keeper", log=lambda line: None)
    assert not r["ok"] and "push failed: the internet went away" in r["notes"][-1]
    monkeypatch.setattr(pb, "git", real)
    assert [s["name"] for s in pb.scan_all(dict(pb.DEFAULTS, roots=[str(tmp_path / "projects")])) if s.get("new")] == ["keeper"]
    assert pb.publish(d, "keeper", log=lambda line: None)["ok"]            # uses the empty repo it made before
    assert remote_log(hub.bare("keeper")) == ["Test User|First commit"]


def test_an_empty_public_repo_isnt_used_for_a_private_project(tmp_path, hub):
    hub.add("keeper", False)
    d = folder(tmp_path, "keeper", {"a.py": "1\n"})
    assert not pb.publish(d, "keeper", private=True, log=lambda line: None)["ok"]
    assert run(hub.bare("keeper"), "branch") == ""


def test_sign_in_problems_are_said_plainly(tmp_path, hub):
    d = folder(tmp_path, "keeper", {"a.py": "1\n"})
    hub.accept = False
    r = pb.publish(d, "keeper", log=lambda line: None)
    assert not r["ok"] and "didn't accept git's sign-in (401: Bad credentials)" in r["notes"][-1]
    run(tmp_path, "config", "--global", "--unset", "credential.helper")
    r = pb.publish(d, "keeper", log=lambda line: None)
    assert not r["ok"] and "no GitHub sign-in saved" in r["notes"][-1] and not hub.repos


def test_only_projects_the_window_showed_can_be_uploaded(tmp_path, server, hub):
    folder(tmp_path, "keeper", {"a.py": "1\n"})
    secret = folder(tmp_path, "../elsewhere", {"diary.txt": "x\n"})
    app, base = server
    call(base + "/api/scan", token=app.token)
    call(base + "/api/push", token=app.token, body={"new": [{"path": str(secret), "repo": "x", "private": False}]})
    for _ in range(100):
        if not app.running:
            break
        time.sleep(.1)
    assert not hub.repos and not (secret / ".git").exists()


def test_new_projects_in_the_window(tmp_path, server, hub, locked_key):
    playwright = pytest.importorskip("playwright.sync_api")
    import re
    expect = playwright.expect
    for name in ("keeper", "magic box", "undo-button"):
        folder(tmp_path, name, {"README.md": f"# {name}\n", "app.py": "print(1)\n", ".env": "K=1\n"})
    locked_key()
    app, base = server
    shots = os.environ.get("PUSH_BUTTON_SHOTS")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 560, "height": 1250}, device_scale_factor=2)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/?t=" + app.token)
        big = page.locator("#big")
        expect(big).to_have_text("PUSHTICK SOME BELOW", timeout=20000)      # nothing goes up unless it's ticked
        expect(big).to_be_disabled()
        expect(page.locator("#lock")).to_be_hidden()
        page.click("#tick-all")
        expect(page.locator("#caption")).to_have_text("3 new projects to put on GitHub. Press it.")
        page.get_by_role("checkbox", name="undo-button").uncheck()
        assert page.get_by_label("Repo name for magic box").input_value() == "magic-box"
        page.get_by_label("Repo name for keeper").fill("gpu-keeper")
        page.get_by_label("Who can see keeper").select_option("public")
        expect(page.locator("#lock")).to_be_visible()                       # new commits get signed too
        if shots:
            page.screenshot(path=f"{shots}/new.png")
        page.fill("#pass", SECRET)
        big.click()
        expect(big).to_have_text(re.compile("^DONE"), timeout=40000)
        log = page.text_content("#log")
        assert "created me/gpu-keeper (public)" in log and "created me/magic-box (private)" in log
        if shots:
            page.screenshot(path=f"{shots}/new-done.png")
        expect(big).to_have_text("PUSHTICK SOME BELOW", timeout=20000)
        assert page.locator("#new .repo").count() == 1
        browser.close()
    assert not errors and sorted(hub.repos) == ["gpu-keeper", "magic-box"]
    assert signatures(tmp_path / "projects" / "keeper") == ["G|First commit"]
    assert not (tmp_path / "projects" / "undo-button" / ".git").exists()
