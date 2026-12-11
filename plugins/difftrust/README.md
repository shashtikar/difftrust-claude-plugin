# DiffTrust for Claude Code

`/difftrust` publishes the changes in your repository as a pull request on
[DiffTrust](https://difftrust.com), together with the Claude Code session that wrote them. Reviewers
see the diff beside the prompts, reasoning and tool calls that produced it.

## Install

```
/plugin marketplace add shashtikar/difftrust-claude-plugin
/plugin install difftrust@difftrust
```

It needs git and Python 3.8 or newer (`python3`) on your machine. The helper uses only Python's
standard library.

## Use

| Command | What it does |
| --- | --- |
| `/difftrust` | Asks what to publish, offers to commit uncommitted changes, signs you in if needed, publishes, and gives you the link. |
| `/difftrust session` | Publishes the commits made in this Claude Code session, with this session's trace. |
| `/difftrust branch` | Publishes every commit on the branch that the mainline does not have, with this session and the earlier agent sessions that worked on those files. |
| `/difftrust status` | Says who is signed in and what would be published. Sends nothing but the questions below. |
| `/difftrust login`, `/difftrust logout` | Signs in, or revokes and deletes this machine's sign-in. |

Each publish of the same session, or the same branch, adds a revision to the pull request it opened
before.

Claude Code only runs `/difftrust` when you type it: Claude never starts it on its own.

## Signing in

The first time, `/difftrust` gives you a link to the DiffTrust page that connects Claude Code, and
opens it in your browser when there is one. Sign in to your DiffTrust account there (a link or code
by email, or a provider such as GitHub). The page then shows a code, such as `ABCD-EFGH`, that works
once, for 10 minutes. Paste it into Claude Code. The plugin trades it for a token and keeps the token
in `~/.config/difftrust/config.json`, a file only you can read.

Pull requests the plugin publishes belong to your DiffTrust account: only you can read them. The
token stops working when you run `/difftrust logout` (which revokes it on the server and deletes
it), when you sign that machine out under Settings on DiffTrust, or after 90 days without use.

## What it runs

- `python3 <plugin>/skills/difftrust/scripts/difftrust.py`, pre-approved while `/difftrust` runs.
  It reads the repository with git (`status`, `log`, `diff`, `merge-base`, `rev-parse`, `remote`,
  `config user.name`, `worktree list`) and runs `git fetch <remote> <mainline>` so the branch is
  compared with the mainline the remote has now.
- Only after you agree to commit: `git switch -c <branch>` (when you are on the mainline and choose a
  new branch), `git add -- <the files you chose>` and `git commit`. Files that look like credentials
  (`.env`, `*.pem`, keys) are left out unless you name them. Hooks are never skipped.
- It never runs `git push`.

## What it reads

- The repository: its history, the diff, and which files are uncommitted.
- Agent session transcripts kept on this machine for this repository: Claude Code's in
  `~/.claude/projects`, and, for the branch's earlier sessions, those Codex, OpenCode, Cursor and
  GitHub Copilot recorded for the same repository.

## What it sends, and where

Everything goes to one place: the DiffTrust server, `https://difftrust.com`, or the server you set
in `DIFFTRUST_SERVER`. There is no telemetry and no other destination.

- Every command: a request for the server's settings, and with a sign-in, who it belongs to.
- `/difftrust status` also asks whether you already have a pull request for this repository and
  branch, sending their names.
- `/difftrust login` sends the code you paste, and the name of this client.
- Publishing sends the diff of the commits chosen, as committed; the commits' hashes, subjects,
  author names and dates; the repository, branch and mainline names and the remote's web address;
  your git user name; the title and description; and the chosen session transcripts. Transcripts
  are trimmed to what DiffTrust reads, and credentials in well-known formats (private keys, AWS,
  GitHub, Anthropic, OpenAI, Slack, Stripe and Google keys, JWTs, passwords in URLs, and
  `NAME=value` settings whose name says secret, token, password or key) are replaced before they
  leave your machine. That is a safety net, not a guarantee.
- Uncommitted changes are never sent.

A pull request you publish is visible to your DiffTrust account, and to anyone the DiffTrust
server's operator lets in.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `DIFFTRUST_SERVER` | `https://difftrust.com` | The DiffTrust server to publish to. |
| `DIFFTRUST_CONFIG_DIR` | `~/.config/difftrust` | Where the sign-in token is kept. |

`python3 <plugin>/skills/difftrust/scripts/difftrust.py server <url>` saves another server instead.

## Files

- `skills/difftrust/SKILL.md`: what Claude does when you type `/difftrust`.
- `skills/difftrust/scripts/difftrust.py`: the helper. It prints one JSON object per command.
- `skills/difftrust/scripts/vendor/mom.py`: DiffTrust's command line tool, unchanged, which the
  helper uses for git, finding sessions, trimming and redaction.

## License

MIT. See [LICENSE](LICENSE).
