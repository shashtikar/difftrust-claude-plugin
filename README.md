# DiffTrust for Claude Code

Type `/difftrust` in Claude Code to publish your changes as a pull request on
[DiffTrust](https://difftrust.com), together with the Claude Code session that wrote them.
Reviewers see the diff next to the prompts, reasoning and tool calls that produced it.

## Before you start

You need:

- **Claude Code.** [Install it](https://claude.com/claude-code) if you don't have it yet.
- **Git**, and a project that is a git repository.
- **Python 3.8 or newer**, which runs the plugin's helper script. Check by running
  `python3 --version` (or `python --version`) in a terminal. If it's missing, install it from
  [python.org](https://www.python.org/downloads/).

  There's nothing else to install. The plugin uses only Python's standard library, so it adds no
  packages and no virtual environment to your computer.
- **A DiffTrust account.** You don't need to set anything up beforehand: the first time you run
  `/difftrust`, it walks you through signing in.

## Install

### Option 1: inside Claude Code

1. Open a terminal and start Claude Code:

   ```
   claude
   ```

2. Add the DiffTrust plugin marketplace. This tells Claude Code where to find the plugin:

   ```
   /plugin marketplace add shashtikar/difftrust-claude-plugin
   ```

3. Install the plugin:

   ```
   /plugin install difftrust@difftrust
   ```

   `difftrust@difftrust` means "the `difftrust` plugin from the `difftrust` marketplace".

4. Restart Claude Code so it loads the plugin: type `/exit`, then run `claude` again.

5. Type `/` and look for `/difftrust` in the list. If you see it, the plugin is installed.

### Option 2: from your terminal

Run these two commands, then start Claude Code as usual:

```
claude plugin marketplace add shashtikar/difftrust-claude-plugin
claude plugin install difftrust@difftrust
```

## Publish your first pull request

1. Start Claude Code in your project's folder and work on your code with Claude as you normally
   would.
2. When you want a review, type:

   ```
   /difftrust
   ```

3. **The first time only, you sign in:**
   - Claude gives you a link to DiffTrust, and opens it in your browser if it can.
   - Sign in on that page, either with your email or with a provider such as GitHub.
   - The page then shows a code like `ABCD-EFGH`. Paste it into Claude Code. Each code works once,
     for 10 minutes.

   After that you stay signed in on this computer, so you won't be asked again.

4. **Answer a few quick questions.** Claude only asks the ones that apply:
   - **What to publish:** the commits from this Claude Code session, or every commit on your
     branch.
   - **Uncommitted changes:** commit them all, commit only the files this session changed, or
     leave them out. Files that look like secrets (such as `.env` files and keys) are left out
     unless you name them.
   - **Where to commit:** if you're on your main branch, Claude offers to create a new branch
     first.

5. **Get your link.** Claude publishes the pull request and gives you its link on DiffTrust.

If you run `/difftrust` again for the same session or branch, it adds a new revision to the same
pull request. It does not open a new one.

## Commands

| Type this | What it does |
| --- | --- |
| `/difftrust` | Takes you through everything above: choosing what to publish, committing, signing in if needed, and publishing. |
| `/difftrust session` | Publishes the commits made in this Claude Code session, with this session. |
| `/difftrust branch` | Publishes every commit on your branch, with this session and the earlier AI coding sessions that worked on those files. |
| `/difftrust status` | Shows who you're signed in as and what would be published. Publishes nothing. |
| `/difftrust login` | Signs you in to DiffTrust. |
| `/difftrust logout` | Signs you out and deletes the saved sign-in from this computer. |

## Your code and your privacy

- **You're in control.** Claude never runs `/difftrust` on its own. It runs only when you type
  it, and it commits only after you say so.
- **Nothing is pushed.** The plugin never runs `git push`, and it never sends uncommitted changes.
- **One destination.** It sends data only to `difftrust.com`, and it has no telemetry.
- **Private by default.** Only you can see the pull requests you publish.
- **Secrets are blanked out.** Before session transcripts leave your computer, the plugin blanks
  out credentials in common formats, such as API keys, tokens, private keys and passwords. This
  is a safety net, not a guarantee.
- **Your sign-in stays local.** It's saved in `~/.config/difftrust/config.json`, which only your
  user account can read. It stops working when you run `/difftrust logout`, or after 90 days
  without use.

For exactly what the plugin runs, reads and sends, see
[plugins/difftrust/README.md](plugins/difftrust/README.md).

## Updating

Run these in your terminal, then restart Claude Code:

```
claude plugin marketplace update difftrust
claude plugin update difftrust@difftrust
```

## Uninstalling

First, inside Claude Code, sign out so your saved sign-in is revoked and deleted:

```
/difftrust logout
```

Then, in your terminal:

```
claude plugin uninstall difftrust@difftrust
claude plugin marketplace remove difftrust
```

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `/difftrust` doesn't appear when you type `/` | Restart Claude Code. If it's still missing, run `claude plugin list` in your terminal to check that `difftrust` is installed. |
| `/plugin marketplace add` fails | Check the name is spelled exactly `shashtikar/difftrust-claude-plugin`, that git is installed, and that you can reach github.com. |
| It says Python 3.8 or newer is needed | Install Python 3 from [python.org](https://www.python.org/downloads/), then restart Claude Code. |
| It says this isn't a git repository | Start Claude Code from inside your project's folder. If the project doesn't use git yet, run `git init` and make a first commit. |
| The sign-in code doesn't work | Each code works only once, and only for 10 minutes. Choose "Show the link again" to get a new code, or run `/difftrust login`. |
| It can't reach the DiffTrust server | Check your internet connection and try again. |
| It says there is nothing to publish | There are no commits to publish yet. Commit your changes, or let `/difftrust` commit them when it asks. |

Still stuck? [Open an issue](https://github.com/shashtikar/difftrust-claude-plugin/issues).

## License

MIT. See [LICENSE](LICENSE).
