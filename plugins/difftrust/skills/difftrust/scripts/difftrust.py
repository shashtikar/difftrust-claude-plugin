#!/usr/bin/env python3
"""difftrust: the helper behind /difftrust, DiffTrust's Claude Code plugin.

Publishes the changes in the current git repository as a pull request on a DiffTrust server, with
the agent session traces that wrote them, as the DiffTrust account signed in on this machine.

  difftrust.py status  [--session ID] [--quick]      what would be published, and who is signed in
  difftrust.py login   [--code CODE] [--no-browser]  sign in; without a code it gives the page for one
  difftrust.py logout                                revoke this machine's token and forget it
  difftrust.py publish --scope session|branch [--session ID] [--sessions auto|current|none|ID,...]
                       [--title TEXT] [--body TEXT | --body-stdin] [--dry-run] [--no-open]
  difftrust.py server  [URL]                         show, or change, the DiffTrust server

Every command prints one JSON object on stdout (progress goes to stderr). The exit status is 0 on
success, 1 on a problem, and 2 when the person has to sign in first.

What leaves the machine, and only on `publish`: the diff and the commit subjects, authors and dates
from git, the git user name, the repository, branch and base names, and the chosen agent session
transcripts, trimmed to what DiffTrust reads and with credentials in well-known formats blanked.
`status` asks the server only who is signed in and which pull requests are already open.

The git and session work is DiffTrust's own command line tool, `mom`, vendored unchanged in
vendor/mom.py. Python 3.8 or newer, standard library only.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import sys
import urllib.parse
from datetime import timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True  # the plugin's folder stays as it was installed
sys.path.insert(0, str(HERE / "vendor"))
import mom  # noqa: E402  vendor/mom.py: git, agent sessions, trimming and redaction, HTTP

# stdout carries one JSON object: anything mom says goes to stderr, without colour codes.
mom.say = lambda line="": (sys.stderr.write(line + "\n"), sys.stderr.flush()) and None
mom.T.depth = 0
mom.T.unicode = True

VERSION = "0.1.0"
DEFAULT_SERVER = "https://difftrust.com"
CLIENT = "Claude Code (difftrust plugin %s)" % VERSION
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{5,80}$")
# Files that usually hold secrets: never committed by /difftrust without the person saying so.
SECRET_FILE = re.compile(
    r"(^|/)(\.env(\.(?!example$|sample$|template$|dist$)[\w.-]+)?|\.envrc|id_(rsa|dsa|ecdsa|ed25519)|"
    r"[^/]*\.(pem|key|p12|pfx|keystore|jks)|\.npmrc|\.pypirc|\.netrc|\.pgpass|credentials(\.json)?|"
    r"\.git-credentials|kubeconfig|secrets?\.(ya?ml|json|toml)|service-account[^/]*\.json)$", re.I)
LIST_LIMIT = 40


# ════════════════════════════════════════════════════════════════ output ══


class Problem(mom.Fail):
    """Something the person can act on, with a stable code for the skill to branch on."""

    def __init__(self, code: str, message: str, hint: str | None = None, status: int = 0, exit_code: int = 1):
        super().__init__(message, hint)
        self.code, self.status, self.exit_code = code, status, exit_code


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def progress(text: str) -> None:
    sys.stderr.write("difftrust: %s\n" % text)
    sys.stderr.flush()


# ════════════════════════════════════════════════════════════════ config ══


def config_path() -> Path:
    base = os.environ.get("DIFFTRUST_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(str(Path.home()), ".config"), "difftrust")
    return Path(base) / "config.json"


def load_config() -> dict:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(config: dict) -> None:
    """The file holds the token: readable by its owner only, from the moment it exists."""
    path = config_path()
    if not path.parent.is_dir():  # a folder of its own, private; one that exists already is left as it is
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(str(path.parent), 0o700)
        except OSError:
            pass
    tmp = path.with_name(path.name + ".part")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2)
        fh.write("\n")
    os.replace(str(tmp), str(path))


def server_of(args, config: dict) -> str:
    chosen = getattr(args, "server", None) or os.environ.get("DIFFTRUST_SERVER") or config.get("server")
    try:
        return mom.normalize_server(chosen or DEFAULT_SERVER)
    except mom.Fail as e:
        raise Problem("bad_server", str(e), e.hint) from None


def saved_login(config: dict, server: str) -> dict | None:
    entry = (config.get("logins") or {}).get(server)
    return entry if isinstance(entry, dict) and entry.get("token") else None


def remember_login(config: dict, server: str, token: str, account: dict) -> None:
    config.setdefault("logins", {})[server] = {"token": token, "account": account}
    save_config(config)


def forget_login(config: dict, server: str) -> None:
    if (config.get("logins") or {}).pop(server, None) is not None:
        save_config(config)


# ══════════════════════════════════════════════════════════════════ http ══


class Api(mom.Api):
    """The DiffTrust API, signed in with an account's token (Authorization: Bearer)."""

    def __init__(self, server: str, token: str = "") -> None:
        super().__init__(server, "")
        self.bearer = token

    def headers(self, extra: dict | None = None) -> dict:
        h = super().headers(extra)
        h["User-Agent"] = "difftrust-plugin/%s" % VERSION
        if self.bearer:
            h["Authorization"] = "Bearer " + self.bearer
        return h

    def error(self, status: int, raw: bytes) -> Problem:
        code, message = "server_error", "DiffTrust answered %d." % status
        try:
            detail = json.loads(raw.decode("utf-8")).get("detail")
            if isinstance(detail, dict):
                code, message = detail.get("code") or code, detail.get("message") or message
            elif isinstance(detail, str):
                message = detail
            elif isinstance(detail, list) and detail:
                first = detail[0]
                message = "%s: %s" % (".".join(str(p) for p in first.get("loc", [])[1:]), first.get("msg", ""))
        except (ValueError, AttributeError):
            pass
        if status == 401:
            return Problem("signed_out", "DiffTrust did not accept this machine's sign-in.",
                           "Sign in again: /difftrust login", status, exit_code=2)
        if status == 403 and code == "accounts_disabled":
            return Problem(code, message, "Ask whoever runs the DiffTrust server to turn it on.", status)
        if status == 413:
            return Problem(code if code != "server_error" else "too_large", message, None, status)
        return Problem(code, message, None, status)


def server_info(server: str) -> dict:
    try:
        return Api(server).call("GET", "/api/v1/cli", timeout=20)
    except Problem:
        raise
    except mom.Fail as e:  # unreachable, or not a DiffTrust server
        raise Problem("unreachable", str(e), e.hint) from None


def signed_in_api(args, config: dict) -> tuple:
    """The API with this machine's token, and the account it belongs to. Exit 2 without one."""
    server = server_of(args, config)
    login = saved_login(config, server)
    if not login:
        info = server_info(server)
        raise Problem("signed_out", "Not signed in to DiffTrust at %s." % server,
                      "Sign in: /difftrust login (the page is %s)" % connect_url(server, info), exit_code=2)
    api = Api(server, login["token"])
    try:
        who = api.call("GET", "/api/v1/cli/whoami", timeout=20)
    except Problem as p:
        if p.status == 401:
            forget_login(config, server)
        raise
    return api, who["account"]


def connect_url(server: str, info: dict | None) -> str:
    return ((info or {}).get("accounts") or {}).get("connect_url") or server + "/cli/connect"


# ═══════════════════════════════════════════════════════════════════ git ══


def load_repo(args, fetch: bool = True):
    repo = mom.Repo(base=getattr(args, "base", None))
    repo.fetched_ok = refresh(repo) if fetch and not getattr(args, "no_fetch", False) else None
    repo.load()
    return repo


def refresh(repo) -> bool:
    """Fetches the mainline, so the branch is compared with what the remote has now. A fetch that
    fails or hangs (offline, a key that wants a passphrase) leaves the last fetched one in place."""
    if not repo.remote or not repo.base_ref.startswith(repo.remote + "/"):
        return True
    try:
        mom.git("fetch", "--quiet", "--no-tags", repo.remote, repo.base, timeout=45)
        return True
    except mom.Fail:
        return False


def commits_in(rng: str) -> list:
    out = []
    for entry in mom.git("log", "--reverse", "--format=%H%x1f%an%x1f%aI%x1f%s%x1e", rng).split("\x1e"):
        parts = entry.strip("\n").split("\x1f")
        if len(parts) == 4:
            out.append({"sha": parts[0], "author": parts[1], "date": parts[2], "subject": parts[3]})
    return out


def session_range(repo, started: str) -> tuple:
    """(base commit, commits) of what was committed since the session started: the newest commits
    on the branch's first-parent line made at or after its start, stopping at the base branch."""
    start = mom.parse_time(started)
    if start is None:
        return repo.head, []
    start -= timedelta(seconds=5)
    on_base = repo.branch == repo.base
    stop = None if on_base else repo.merge_base
    base = None
    for line in mom.git("log", "--first-parent", "-n", "2000", "--format=%H%x1f%cI", "HEAD").splitlines():
        sha, _, when = line.partition("\x1f")
        if sha == stop:
            base = sha
            break
        moment = mom.parse_time(when.strip())
        if moment is not None and moment < start:
            base = sha
            break
    if base is None:  # the whole history is newer than the session: the root commit has no parent
        base = stop or repo.merge_base
    if base == repo.head:
        return base, []
    return base, commits_in("%s..HEAD" % base)


def diff_stats(base: str) -> dict:
    files = additions = deletions = 0
    for line in mom.git("diff", "--numstat", "-M", base, "HEAD").splitlines():
        cols = line.split("\t")
        if len(cols) >= 3:
            files += 1
            additions += int(cols[0]) if cols[0].isdigit() else 0
            deletions += int(cols[1]) if cols[1].isdigit() else 0
    return {"files": files, "additions": additions, "deletions": deletions}


def patch_of(base: str) -> str:
    """`git diff <base> HEAD` in the plain a/ b/ form, whatever the person's git config says."""
    return mom.git("-c", "core.quotepath=off", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
                   "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M",
                   "--src-prefix=a/", "--dst-prefix=b/", base, "HEAD", timeout=300)


def uncommitted() -> list:
    """Changed, staged and untracked files: [{"status": "M", "path": ...}]. Ignored files are left out."""
    raw = mom.git("-c", "core.quotepath=off", "status", "--porcelain=v1", "-z", "--untracked-files=all")
    items, parts, i = [], raw.split("\0"), 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:  # a rename's or copy's original path comes next
            i += 1
        items.append({"status": "?" if code == "??" else (code.strip() or code)[0], "path": path})
    return items


# ══════════════════════════════════════════════════════════════ sessions ══


def transcript_of(session_id: str | None) -> Path | None:
    """This Claude Code session's transcript, wherever its project folder is."""
    if not session_id or not SESSION_ID_RE.match(session_id):
        return None
    projects = mom.claude_home() / "projects"
    if not projects.is_dir():
        return None
    for path in sorted(projects.glob("*/%s.jsonl" % session_id)):
        if path.is_file():
            return path
    return None


def newest_transcript(repo) -> Path | None:
    """When the session id is not known: the transcript most recently written for this repository."""
    projects = mom.claude_home() / "projects"
    if not projects.is_dir():
        return None
    names = {mom.project_dir_name(os.path.realpath(p)) for p in repo.worktrees()}
    found = [p for folder in projects.iterdir() if folder.is_dir()
             and any(folder.name == n or folder.name.startswith(n + "-") for n in names)
             for p in folder.glob("*.jsonl")]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def current_session(given: str | None, repo) -> tuple:
    """(Session, how it was found) for the Claude Code session /difftrust runs in, or (None, why)."""
    wanted = (given or "").strip() or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID")
    path = transcript_of(wanted)
    how = "id"
    if path is None:
        path, how = newest_transcript(repo), "newest"
    if path is None:
        return None, "No Claude Code transcript was found for this repository."
    session = mom.scanned(mom.Session(path).scan, mom.CLAUDE_CODE)
    if session is None or not session.started:
        return None, "This session's transcript could not be read yet."
    return session, how


def relative(path: str, root: str) -> str:
    real = os.path.realpath(path)
    return real[len(root) + 1:] if real.startswith(root + os.sep) else path


def describe_session(s, repo=None) -> dict:
    out = {"id": s.id, "harness": s.harness, "title": mom.clip(s.label, 120), "started": s.started,
           "ended": s.ended, "when": mom.when(s.ended), "model": s.model, "prompts": s.prompts,
           "tool_calls": s.tool_calls, "subagents": s.subagents, "bytes": s.size}
    if s.reason:
        out["reason"] = s.reason
    if repo is not None:
        root = os.path.realpath(repo.root)
        out["files_edited"] = sorted({relative(p, root) for p in s.edited})[:LIST_LIMIT]
    return out


def choose_sessions(want: str, repo, current) -> list:
    """The sessions a branch-wide pull request attaches: `auto` is this session and the earlier ones
    that edited the branch's files or ran on it; `current`, `none`, or ids (prefixes are enough)."""
    want = (want or "auto").strip()
    if want == "none":
        return []
    if want == "current":
        return [current] if current else []
    found = mom.find_sessions(repo)
    if want == "auto":
        picked = ([current] if current else []) + [s for s in found if s.suggested]
    else:
        picked = []
        for token in [t.strip() for t in want.split(",") if t.strip()]:
            if token == "current":
                if current:
                    picked.append(current)
                continue
            matches = [s for s in found if s.id.startswith(token)]
            if current and current.id.startswith(token):
                matches = [current]
            if len(matches) != 1:
                raise Problem("unknown_session", "%r matches %d recorded sessions here." % (token, len(matches)),
                              "/difftrust status lists them.")
            picked.append(matches[0])
    unique = {}
    for s in picked:
        unique.setdefault(s.id, s)
    return list(unique.values())


# ══════════════════════════════════════════════════════════════ commands ══


def cmd_status(args) -> int:
    config = load_config()
    server = server_of(args, config)
    out = {"ok": True, "server": server, "helper": VERSION}
    out["sign_in"] = sign_in_state(server, config)
    try:
        repo = load_repo(args)
    except mom.Fail as e:
        out["repo"] = None
        out["repo_problem"] = {"message": str(e), "hint": e.hint}
        emit(out)
        return 0
    changes = uncommitted()
    out["repo"] = {
        "root": repo.root, "name": repo.name, "url": repo.web_url, "branch": repo.branch or None,
        "detached": not repo.branch, "base": repo.base, "base_ref": repo.base_ref, "fetched": repo.fetched_ok,
        "on_base": bool(repo.branch) and repo.branch == repo.base, "head": repo.head,
        "author": repo.author,
        "branch_commits": [{"sha": k["sha"][:12], "subject": k["subject"]} for k in repo.commits[-LIST_LIMIT:]],
        "branch_commit_count": len(repo.commits),
        "branch_stats": {"files": repo.files, "additions": repo.additions, "deletions": repo.deletions},
        "uncommitted": changes[:200], "uncommitted_count": len(changes),
        "likely_secrets": [c["path"] for c in changes if SECRET_FILE.search(c["path"])],
    }
    session, how = current_session(args.session, repo)
    if session is None:
        out["session"] = {"found": False, "why": how}
    else:
        base, commits = session_range(repo, session.started)
        out["session"] = {"found": True, "found_by": how, **describe_session(session, repo),
                          "base_sha": base,
                          "commits": [{"sha": k["sha"][:12], "subject": k["subject"]} for k in commits[-LIST_LIMIT:]],
                          "commit_count": len(commits),
                          "stats": diff_stats(base) if commits else {"files": 0, "additions": 0, "deletions": 0}}
    if not args.quick:
        found = mom.find_sessions(repo)
        mom.SKIPPED.clear()
        earlier = [s for s in found if session is None or s.id != session.id]
        out["earlier_sessions"] = [dict(describe_session(s), suggested=s.suggested) for s in earlier[:LIST_LIMIT]]
        out["earlier_session_count"] = len(earlier)
    out["existing"] = existing_prs(server, config, repo, session)
    emit(out)
    return 0


def sign_in_state(server: str, config: dict) -> dict:
    try:
        info = server_info(server)
    except Problem as p:
        return {"reachable": False, "signed_in": False, "message": str(p), "hint": p.hint}
    accounts = info.get("accounts") or {}
    state = {"reachable": True, "enabled": bool(accounts.get("enabled")), "mock": bool(accounts.get("mock", False)),
             "connect_url": connect_url(server, info), "signed_in": False}
    if not accounts:
        state["message"] = "This DiffTrust server does not offer Claude Code sign-in yet."
    login = saved_login(config, server)
    if login:
        try:
            state["account"] = Api(server, login["token"]).call("GET", "/api/v1/cli/whoami", timeout=20)["account"]
            state["signed_in"] = True
        except Problem as p:
            if p.status == 401:
                forget_login(config, server)
                state["message"] = "The sign-in saved on this machine no longer works. Sign in again."
            else:
                state["message"] = str(p)
    return state


def existing_prs(server: str, config: dict, repo, session) -> dict:
    """The pull requests this account already has open for the branch: one per scope."""
    login = saved_login(config, server)
    out = {"branch": None, "session": None}
    if not login or not repo.branch:
        return out
    try:
        items = Api(server, login["token"]).call(
            "GET", "/api/v1/prs?" + urllib.parse.urlencode({"repo": repo.name, "branch": repo.branch}),
            timeout=20).get("items") or []
    except mom.Fail:
        return out
    mine = (login.get("account") or {}).get("id")
    for item in items:
        if mine and item.get("owner_account") != mine:
            continue
        scope = item.get("scope") or "branch"
        entry = {"number": item["number"], "url": server + item["path"], "title": item["title"],
                 "revisions": len(item.get("revisions") or [])}
        if scope == "branch":
            out["branch"] = out["branch"] or entry
        elif session is not None and scope == "session:" + session.id:
            out["session"] = out["session"] or entry
    return out


def cmd_login(args) -> int:
    config = load_config()
    server = server_of(args, config)
    info = server_info(server)
    accounts = info.get("accounts") or {}
    if not accounts.get("enabled"):
        raise Problem("accounts_disabled",
                      "%s does not let Claude Code sign in%s." % (server, "" if accounts else " (it is older than "
                                                                                              "the plugin)"),
                      "Ask whoever runs it to turn on sign-in.")
    url = connect_url(server, info)
    if not args.code:
        opened = False if args.no_browser else mom.open_browser(url)
        emit({"ok": True, "signed_in": False, "server": server, "connect_url": url, "opened_browser": opened,
              "mock": bool(accounts.get("mock", False)),
              "next": "Open the page, sign in, and paste the code it shows: login --code <CODE>"})
        return 0
    result = Api(server).call("POST", "/api/v1/cli/token", {"code": args.code, "client": CLIENT}, timeout=20)
    remember_login(config, server, result["token"], result["account"])
    emit({"ok": True, "signed_in": True, "server": server, "account": result["account"],
          "mock": bool(result.get("mock", False)), "saved_to": mom.tilde(config_path())})
    return 0


def cmd_logout(args) -> int:
    config = load_config()
    server = server_of(args, config)
    login = saved_login(config, server)
    revoked = False
    if login:
        try:
            Api(server, login["token"]).call("DELETE", "/api/v1/cli/token", timeout=20)
            revoked = True
        except mom.Fail:
            revoked = False  # forgotten here either way
        forget_login(config, server)
    emit({"ok": True, "signed_in": False, "server": server, "was_signed_in": bool(login), "revoked": revoked})
    return 0


def cmd_server(args) -> int:
    config = load_config()
    if args.url:
        config["server"] = mom.normalize_server(args.url)
        save_config(config)
    emit({"ok": True, "server": server_of(argparse.Namespace(server=None), config),
          "from": "DIFFTRUST_SERVER" if os.environ.get("DIFFTRUST_SERVER") else
          ("config" if config.get("server") else "default")})
    return 0


def cmd_publish(args) -> int:
    config = load_config()
    api, account = signed_in_api(args, config)
    repo = load_repo(args)
    if not repo.branch:
        raise Problem("detached", "HEAD is detached, so there is no branch to open a pull request for.",
                      "Check out a branch first: git switch -c <name>")
    session, how = current_session(args.session, repo)
    if args.scope == "session":
        if session is None:
            raise Problem("no_session", "This Claude Code session was not found. %s" % how,
                          "Publish the whole branch instead: --scope branch")
        base, commits = session_range(repo, session.started)
        picked = [session]
        scope = "session:" + session.id
    else:
        base, commits = repo.merge_base, repo.commits
        picked = choose_sessions(args.sessions, repo, session)
        scope = "branch"
    if not commits:
        what = "since this session started" if args.scope == "session" else "that %s does not have" % repo.base_ref
        raise Problem("nothing_to_publish", "There are no commits %s." % what,
                      "Commit the changes first; uncommitted changes are never published.")
    if len(commits) > 5000:
        raise Problem("too_many_commits", "%d commits is more than DiffTrust takes in one pull request." % len(commits))
    title = (args.title or "").strip() or default_title(repo, commits, session if args.scope == "session" else None)
    body = sys.stdin.read() if args.body_stdin else (args.body or "")
    patch = patch_of(base)
    stats = diff_stats(base)
    summary = {"server": api.server, "account": account, "scope": args.scope, "repo": repo.name,
               "branch": repo.branch, "base": repo.base, "base_sha": base, "head_sha": repo.head,
               "commits": len(commits), **stats, "title": title,
               "sessions": [describe_session(s) for s in picked]}
    if args.dry_run:
        emit({"ok": True, "dry_run": True, **summary,
              "patch_bytes": len(patch.encode("utf-8")), "note": "Nothing was sent."})
        return 0

    sent = upload_sessions(api, picked)
    attached = [s.id for s in picked if s.id in sent["attached"]]
    payload = {
        "repo": repo.name, "repo_url": repo.web_url, "title": title[:300], "body": body[:50_000],
        "author": repo.author, "branch": repo.branch, "base": repo.base, "base_sha": base, "head_sha": repo.head,
        "commits": commits, "patch": patch, "sessions": attached,
        "harness": " + ".join(dict.fromkeys(s.harness for s in picked)) or "Claude Code",
        "cli_version": "difftrust-plugin/%s" % VERSION, "scope": scope,
    }
    progress("opening the pull request")
    result = api.call("POST", "/api/v1/prs", payload, timeout=300)
    pr = result["pr"]
    url = api.server + pr["path"]
    opened = False if args.no_open else mom.open_browser(url)
    by_id = {s.id: s for s in picked}
    emit({"ok": True, **summary, "url": url, "number": pr["number"], "id": pr["id"],
          "created": result["created"], "new_revision": result["new_revision"], "revision": result["revision"],
          "sessions": {
              "attached": [describe_session(by_id[i]) for i in pr.get("sessions") or [] if i in by_id],
              "refused": sorted(set(sent["refused"]) | set(result.get("refused_sessions") or [])),
              "missing": result.get("missing_sessions") or [],
              "unreadable_files": sent["unreadable"]},
          "credentials_blanked": sent["redactions"], "uploaded_bytes": sent["bytes"], "opened_browser": opened})
    return 0


def default_title(repo, commits: list, session) -> str:
    if session is not None and session.title:
        return mom.clip(session.title, 120)
    if len(commits) == 1:
        return commits[0]["subject"]
    repo.commits = commits
    return mom.default_title(repo)


def upload_sessions(api: Api, sessions: list) -> dict:
    """Sends each session's files (trimmed, credentials blanked) that the server does not have yet.
    A session the server refuses, because someone else holds it, is left off the pull request."""
    files, unreadable, redactions = [], [], 0
    for s in sessions:
        for upload in s.uploads():
            try:
                data, n, _ = upload.prepare(slim=True, blank=True)
            except Exception:
                unreadable.append(upload.name)
                continue
            redactions += n
            if data.strip():
                files.append({"session": s.id, "name": upload.name, "data": data, "size": len(data),
                              "sha256": hashlib.sha256(data).hexdigest()})
    if not files:
        return {"attached": set(), "refused": [], "unreadable": unreadable, "redactions": redactions, "bytes": 0}
    check = api.call("POST", "/api/v1/uploads/check",
                     {"files": [{k: f[k] for k in ("name", "size", "sha256")} for f in files]})
    needed = set(check.get("needed") or [])
    refused, sent = set(), 0
    for f in files:
        if f["name"] not in needed or f["session"] in refused:
            continue
        progress("uploading %s (%s)" % (f["name"], mom.human_size(f["size"])))
        try:
            api.put("/api/v1/uploads/" + urllib.parse.quote(f["name"]), gzip.compress(f["data"], 6),
                    {"Content-Type": "application/x-ndjson", "Content-Encoding": "gzip"})
        except Problem as p:
            if p.status == 409:  # someone else holds this session: it stays off the pull request
                refused.add(f["session"])
                continue
            raise
        sent += f["size"]
    have = {f["session"] for f in files}
    return {"attached": have - refused, "refused": sorted(refused), "unreadable": unreadable,
            "redactions": redactions, "bytes": sent}


# ══════════════════════════════════════════════════════════════════ main ══


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="difftrust.py", description="Publish pull requests to DiffTrust from Claude Code.")
    p.add_argument("--server", help="DiffTrust server (default: DIFFTRUST_SERVER, the saved one, or %s)" % DEFAULT_SERVER)
    sub = p.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="what would be published, and who is signed in")
    status.add_argument("--session", help="this Claude Code session's id")
    status.add_argument("--base", help="the mainline branch (default: the remote's default branch)")
    status.add_argument("--quick", action="store_true", help="skip listing earlier sessions")
    status.add_argument("--no-fetch", action="store_true", help="compare with the last fetched mainline")
    status.set_defaults(run=cmd_status)

    login = sub.add_parser("login", help="sign in to DiffTrust")
    login.add_argument("--code", help="the code the sign-in page showed")
    login.add_argument("--no-browser", action="store_true", help="do not open the sign-in page")
    login.set_defaults(run=cmd_login)

    sub.add_parser("logout", help="revoke this machine's token and forget it").set_defaults(run=cmd_logout)

    server = sub.add_parser("server", help="show or change the DiffTrust server")
    server.add_argument("url", nargs="?")
    server.set_defaults(run=cmd_server)

    pub = sub.add_parser("publish", help="open or update the pull request")
    pub.add_argument("--scope", choices=("session", "branch"), required=True,
                     help="session: what this session committed; branch: every commit not on the mainline")
    pub.add_argument("--session", help="this Claude Code session's id")
    pub.add_argument("--sessions", default="auto",
                     help="branch scope: auto (this and earlier related sessions), current, none, or ids")
    pub.add_argument("--base", help="the mainline branch (default: the remote's default branch)")
    pub.add_argument("--title")
    pub.add_argument("--body")
    pub.add_argument("--body-stdin", action="store_true", help="read the description from stdin")
    pub.add_argument("--dry-run", action="store_true", help="say what would be sent, send nothing")
    pub.add_argument("--no-open", action="store_true", help="do not open the review in a browser")
    pub.add_argument("--no-fetch", action="store_true", help="compare with the last fetched mainline")
    pub.set_defaults(run=cmd_publish)
    return p


def main(argv: list | None = None) -> int:
    if sys.version_info < (3, 8):
        emit({"ok": False, "error": "python_too_old", "message": "difftrust needs Python 3.8 or newer."})
        return 1
    args = parser().parse_args(argv)
    try:
        return args.run(args)
    except Problem as p:
        emit({"ok": False, "error": p.code, "message": str(p), "hint": p.hint})
        return p.exit_code
    except mom.Fail as e:
        emit({"ok": False, "error": "failed", "message": str(e), "hint": e.hint})
        return 1
    except KeyboardInterrupt:
        emit({"ok": False, "error": "cancelled", "message": "Cancelled."})
        return 130


if __name__ == "__main__":
    sys.exit(main())
