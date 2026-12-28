# The big red button

One button that commits and pushes every project in `C:\The_5_Seas` to GitHub, as you.

**Start it:** double-click `PUSH.bat`. To get a desktop icon, double-click `Put on desktop.bat` once.

A window opens with every project that has changes. Press the button and, for each one, it:

1. **Commits** the changed files under your own git name, with a message it writes from the file
   names. You can type your own message instead, or tick the box to let your local Ollama model
   write them.
2. **Brings down** anything new on GitHub first. It puts your commits after GitHub's, and if they
   change the same lines it undoes that and tells you, so nothing is lost.
3. **Pushes.**

**New projects:** folders that aren't on GitHub yet are listed under "Not on GitHub yet". Tick one
(or "Tick all"), check its repo name, choose Private or Public, and press PUSH. It creates the repo
and uploads the project. Nothing goes up unless you tick it, and it's private unless you say otherwise.
To create the repo it uses the GitHub sign-in git already has, and sends it only to GitHub. A repo that
already has something in it is never overwritten. Folders whose name starts with `_` aren't listed, and
neither are folders that just hold other git projects.

**If your signing key has a passphrase:** when git signs your commits with an SSH key that's locked,
the window asks for its passphrase once and signs every project with it. It stays in memory until
you close the window, and it's never saved or logged. Forgot it, or in a hurry? Tick "Skip signing
this time": those commits just won't have the green Verified badge.

**What it won't do:**
- **Secret files:** it never commits `.env` files, keys (`.pem`, `id_rsa`...), or a file with a
  line that looks like a GitHub, OpenAI, AWS, Google, Hugging Face, Slack or Groq token. They're
  listed in amber as "left out".
- **Junk and huge files:** `node_modules`, `.venv` and `__pycache__` files, and anything over 50 MB, stay out.
- **Projects mid-merge:** it doesn't touch a project with an unfinished merge or rebase, a
  detached HEAD, or 400+ changed files (that usually means a missing
  `.gitignore`).
- **Force-pushing:** it never force-pushes.

**Settings** (optional): create `settings.json` next to `push_button.py`:

```json
{ "roots": ["C:\\The_5_Seas"], "skip": ["servellm"], "ai_messages": false, "model": "", "browser": "edge" }
```

**Without the window:** `python push_button.py --check` lists what would be pushed and exits.

**Tests:** `python -m pytest -q test_push_button.py` runs them against throwaway repos, with
local stand-ins for GitHub. One test clicks the real button in Chromium, if Playwright is
installed.
