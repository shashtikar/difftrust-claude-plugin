---
name: difftrust
description: Publish the changes in this repository as a pull request on DiffTrust, with the trace of this Claude Code session, and optionally the branch's earlier commits and sessions. Signs in to DiffTrust first when needed.
argument-hint: "[session | branch | status | login [CODE] | logout]"
disable-model-invocation: true
allowed-tools:
  - Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" *)
  - Bash(git status *)
  - Bash(git diff *)
  - Bash(git log *)
  - Bash(git add *)
  - Bash(git commit *)
  - Bash(git switch -c *)
  - AskUserQuestion
---

# /difftrust

Publish the changes in this repository as a pull request on DiffTrust, a review tool that shows a
diff beside the agent sessions that wrote it. The user typed: `/difftrust $ARGUMENTS`

Do every DiffTrust step with the helper, run exactly as written below:
`python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" <command>`. It prints one JSON object: read
`ok`, and on failure `error`, `message` and `hint`. Summarise it in plain words; do not paste the
JSON. If `python3` is missing, run the same thing with `python`; if neither exists, say DiffTrust
needs Python 3.8 or newer and stop. Never send anything to DiffTrust any other way, and never
`git push`: DiffTrust takes the diff from this checkout.

## Arguments

- empty: the whole flow below.
- `session` or `branch`: the whole flow, with that scope already chosen in step 3.
- `status`: step 1, then say who is signed in and what would be published, and stop.
- `login`: step 2, then stop. `login CODE`: run
  `python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" login --code CODE`, say who is signed in, stop.
- `logout`: run `python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" logout`, say it is done, stop.

## 1. Look

Run `python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" status --session ${CLAUDE_SESSION_ID}`

- `sign_in.reachable` false: say the DiffTrust server cannot be reached (`message`, `hint`) and stop.
- `sign_in.enabled` false: say this DiffTrust server does not let Claude Code sign in yet, and stop.
- `repo` null: say why (`repo_problem`) and stop.
- `sign_in.signed_in` false: go to step 2. Otherwise go to step 3.

## 2. Sign in

Run `python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" login`. It returns `connect_url`, and opens
that page in the browser when it can (`opened_browser`).

Write the link in your message, then wait for the code with AskUserQuestion. Put the whole link in
the question, since the dialog can hide your message:

- header "Sign in"; question "Open <connect_url>, sign in to DiffTrust, then type or paste the code
  the page shows (like ABCD-EFGH)."; options "Show the link again" and "Cancel". The person types the
  code as their own answer.
- Signing in on that page is DiffTrust's own (an emailed link or code, or a provider such as GitHub).
  The code connects Claude Code to that account: what it publishes is theirs, and only they can read it.

Then:

- A code: run `python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" login --code <CODE>` and say
  "Signed in to DiffTrust as <account.name>". Never invent a code.
- `invalid_code`: say the code did not work (each works once, for 10 minutes) and ask again.
- "Show the link again": run `login` again and ask again. "Cancel": stop.
- If the person closes the question and sends the code in a message instead, use it the same way.

Then carry on from step 1 with the original arguments.

## 3. Choose

What the status says:

- `session`: this conversation. `commits` and `commit_count` are the commits made since it started;
  `stats` is their size; `files_edited` are the files it changed. `found` false means its trace
  could not be read, so only the branch can be published.
- `repo.branch_commits`, `repo.branch_commit_count`, `repo.branch_stats`: every commit on
  `repo.branch` that `repo.base_ref` does not have.
- `earlier_sessions` with `suggested` true: other agent sessions (Claude Code, Codex, Cursor and
  others) that edited the branch's changed files or worked on the branch.
- `repo.uncommitted`: changes not committed yet. `repo.likely_secrets`: the ones that look like
  credentials.
- `existing.session`, `existing.branch`: a pull request this account already has for this session
  or branch. Publishing that scope again adds a revision to it.

Ask with one AskUserQuestion call holding only the questions that apply:

1. **What to publish**, unless the arguments chose it or only one choice exists:
   - "This session": the commits made in this session with this session's trace. Offer it only
     when `session.found` is true.
   - "Whole branch": every commit on the branch with this session and the suggested earlier
     sessions; name them by title in the description.
   Give counts in each description, and "adds a revision to #N" when `existing` has one.
2. **Uncommitted changes**, only when `repo.uncommitted_count` is above 0:
   - "Commit all N files" (name a few; leave out `likely_secrets` and say so).
   - "Commit only this session's N files", when the uncommitted files this session edited are
     fewer than all of them, and not none.
   - "Leave them out": publish only what is committed.
3. **Where to commit**, only when `repo.on_base` is true and changes will be committed:
   - "New branch <name> (Recommended)", with a short kebab-case name for the work, like
     `difftrust/fix-login-redirect`.
   - "Commit on <base>".

If nothing would be published (no commits in the chosen scope, and nothing to commit), say so and stop.

## 4. Commit, only if the user said so

- New branch: `git switch -c <name>`. The uncommitted changes come along.
- `git add -- <files>` with exactly the files chosen. Never `git add -A` or `git add .`, and never a
  file in `likely_secrets` unless the user named it.
- Read `git diff --cached --stat` (and `git diff --cached` when it is short) and
  `git log --oneline -5`, then commit with a concise message in the repository's style:
  `git commit -m "<message>"`.
- If a hook rejects the commit, show why and stop. Never use `--no-verify`.

## 5. Publish

Run:

`python3 "${CLAUDE_SKILL_DIR}/scripts/difftrust.py" publish --scope <session|branch> --session ${CLAUDE_SESSION_ID} --no-open --title "<title>" --body "<description>"`

- Title: what the change does, under 72 characters.
- Description: two to five plain sentences from this conversation: what changed, why, and what a
  reviewer should look at. No secrets.
- Branch scope attaches this session and the suggested earlier ones (`--sessions auto`, the
  default). If the user picked sessions, add their ids instead, like
  `--sessions current,<id>,<id>`, or `--sessions none`.

On `signed_out`, do step 2, then publish again. On `nothing_to_publish`, explain it. On any other
error, show `message` and `hint` and stop.

## 6. Report

In a few lines:

- "Opened #<number>", or "Added revision <revision> to #<number>" when `created` is false, with
  `url` as a link.
- What it holds: commits, files changed (+additions −deletions), and the attached sessions by title.
- `sessions.refused`: those sessions belong to another DiffTrust account and were left off.
- `credentials_blanked` above 0: that many credential-like strings were blanked in the traces
  before they were sent.
