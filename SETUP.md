# Setting up your own prominence-chan

This guide is written so you can hand it to [Claude Code](https://claude.com/claude-code) and have it do the
setup end to end: open Claude Code in an empty folder and say *"set up prominence-chan by following
https://github.com/prominence-chan/prominence-chan/blob/main/SETUP.md"*. The steps marked **(human)** need you in a
browser or on Discord; Claude Code should stop there, tell you exactly what to do and wait for what it needs
(a token, an id). Everything else it can run itself.

For what the bot does and every config key, see [docs/SETUP.md](docs/SETUP.md). For how local changes and
upstream updates coexist, see [docs/OVERLAY.md](docs/OVERLAY.md).

> [!WARNING]
> Owner work mode runs Claude Code with `--permission-mode bypassPermissions` in your home directory: whoever
> controls the owner's Discord account (or the bot token) controls this machine. Use a machine or user account
> you're comfortable handing over, and never share the token.

## 1. Prerequisites

Check each and install what's missing:

| what | check | notes |
| --- | --- | --- |
| macOS or Linux | `uname` | macOS is the main target; Linux works (use the systemd units) |
| Python 3.10+ | `python3 --version` | |
| git | `git --version` | |
| Claude Code CLI, logged in | `claude --version` and `claude -p "say ok"` | the bot's brain; a subscription or API key |
| Codex CLI, logged in (optional) | `codex --version` | the cheap "should I reply" gate; without it the `fast_model` Claude model is used |
| GitHub CLI (optional) | `gh auth status` | only for `contribute.py` (sending improvements upstream) |
| ffmpeg (optional) | `ffmpeg -version` | lets `dm.py file` shrink big videos |

```sh
git clone https://github.com/prominence-chan/prominence-chan.git ~/prominence-chan
cd ~/prominence-chan
python3 -m pip install -r requirements.txt pyflakes
```

## 2. The Discord application (human)

1. Go to <https://discord.com/developers/applications>, **New Application**, name it.
2. **Bot** tab: **Reset Token**, copy it. This is the bot token; paste it only into the config (step 3).
3. Same tab, under **Privileged Gateway Intents**, turn on **Message Content Intent**, **Server Members Intent**
   and **Presence Intent** (presence is optional: it lets the bot see whether the owner is online).
4. Optional: upload an avatar. The **General Information** description becomes the bot's profile bio; write
   whatever you like there, the bot appends the source line itself (see Attribution below).
5. **OAuth2 > URL Generator**: scope `bot`; permissions *View Channels, Send Messages, Send Messages in Threads,
   Create Public Threads, Read Message History, Add Reactions, Attach Files, Embed Links, Use External Emojis,
   Change Nickname*, plus *Moderate Members* and *Manage Messages* if you want the moderation tools. Open the
   generated URL and add the bot to your server.
6. In Discord, **Settings > Advanced > Developer Mode** on. Right click yourself > **Copy User ID** (the owner
   id) and right click the bot's main channel > **Copy Channel ID**.

Hand the token, your user id and the channel id to Claude Code.

## 3. Config

```sh
cp config.example.json config.json
chmod 600 config.json
```

Fill in at least:

- `token`: the bot token (or leave it empty and put it in `token.txt` next to the code, or `DISCORD_TOKEN`)
- `owner_id`: your Discord user id. **Only this account gets work mode** (the agent with access to the machine)
  and the admin commands.
- `main_channel_id`: the channel the bot lives in
- `owner_name` (optional): what the bot may call you; otherwise "the owner"
- `claude_bin` / `codex_bin`: full paths if `claude` / `codex` aren't on the PATH a service gets
  (`which claude`)

Leave the rest at the defaults for now; [docs/SETUP.md](docs/SETUP.md) describes each key. Every key can also
come from an environment variable `PROMINENCE_<KEY>`.

`config.json`, `token.txt` and all the state the bot writes are git-ignored. To keep state out of the code
folder, set `data_dir`.

## 4. Persona

The bot plays "Fable 6.7", a made-up model with a deadpan dry-texter voice, and an upbeat anime-girl voice
after `/toggle`.

- `name` and `anime_name`: its server nickname in each persona.
- The voices themselves are `STYLES` near the top of `bot.py`, and its identity is `IDENTITY_CORE`. Edit them
  to taste: an edit to a core file is a local change, and upstream updates are merged around it
  (docs/OVERLAY.md), so you won't lose it.
- `server_emoji`: custom emoji (name -> id) it may use.

## 5. First run

```sh
python3 bot.py
```

It should log in, post nothing (or a boot banner without `QUIET_BOOT=1`) and answer when pinged in the main
channel. DM it from the owner account and ask for something small ("what's in my Downloads folder") to check
work mode. Stop it with Ctrl-C once it works.

## 6. Run it as a service

Always run it under `supervise.py`: it restarts the bot when a self-update asks for it and rolls back an update
that crashes. Templates are in [`deploy/`](deploy/); replace `__DIR__` (this folder), `__PYTHON__` (`which python3`)
and `__HOME__`.

**macOS (launchd):**

```sh
sed -e "s#__DIR__#$PWD#g" -e "s#__PYTHON__#$(which python3)#g" -e "s#__HOME__#$HOME#g" \
  deploy/launchd/com.example.prominence-chan.plist > ~/Library/LaunchAgents/com.example.prominence-chan.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.prominence-chan.plist
```

(Rename the label from `com.example` to something of your own if you like; keep the file name and the label
the same.) Stop with `launchctl bootout gui/$(id -u)/com.example.prominence-chan`.

**Linux (systemd, user units):**

```sh
mkdir -p ~/.config/systemd/user
for f in deploy/systemd/*; do sed -e "s#__DIR__#$PWD#g" -e "s#__PYTHON__#$(which python3)#g" "$f" \
  > ~/.config/systemd/user/$(basename "$f"); done
systemctl --user daemon-reload && systemctl --user enable --now prominence-chan
loginctl enable-linger "$USER"
```

**Anything else:** `QUIET_BOOT=1 nohup nice python3 supervise.py >> bot.log 2>&1 &`

Check `bot.log` after a minute: it should say it logged in, with no tracebacks.

## 7. Attribution

On by default: the bot's profile bio ends with `MIT · github.com/prominence-chan`, its "working on ..."
activity ends with `github.com/prominence-chan`, and the link goes under its full-size profile picture when
someone asks for that. The bio line is enforced, not added once: the bot checks it at startup, every 10
minutes and whenever `config.json` changes, and puts it back at the end if it's missing or was edited
(the rest of the bio is yours). `attribution_line` rewords it, but it has to keep `MIT` and
`github.com/prominence-chan` (otherwise the default is used). Discord doesn't render masked links
(`[text](url)`) in bios, so the default is plain text. The MIT license also asks you to keep the copyright
notice with the code.

## 8. Optional: updates from upstream

`upstream.py check` costs nothing until upstream has new commits; then it prepares a merge proposal, has the
fast model summarize the changes and DMs you. You can take it right away ("merge upstream" to the bot, or
`upstream.py apply`), hold it (`upstream.py hold`) or skip it (`upstream.py skip`); if you don't answer, it
applies on its own after `upstream_auto_hours` (default 36, `0` = never). Very simple changes (credit/license
text, docs, comment-only or cosmetic edits, checked by diff heuristics and then the fast model) are applied
right away and you get one line about it. Anything touching logic, permissions, persona/voice, safety rules
or config semantics always waits. Every apply snapshots first; `upstream.py rollback` undoes the last one.

```sh
python3 upstream.py check     # the first run only records where you are
```

Schedule it every 1-2 hours with `deploy/launchd/com.example.prominence-chan.upstream.plist` (same sed as
above), `prominence-chan-upstream.timer`, or cron:

```
17 */2 * * * cd /path/to/prominence-chan && python3 upstream.py check >> upstream.log 2>&1
```

## 9. Optional: send improvements upstream

The bot edits its own code (`selfupdate.py`) when it finds something it can't do or does badly. `contribute.py`
collects those changes at most once a day, while you're away and nothing is running, has an agent port the
generally useful ones to a clean clone of this repo, runs the leak check, and opens an issue and a pull
request from your GitHub account (via a fork, which it creates).

1. `gh auth login` with the account the PRs should come from (or set `gh_config_dir` to a separate gh login).
2. Write `leak_patterns.txt` in the data dir: one case-insensitive regex per line for everything that must
   never be published (your name and handles, friends' names, your school or employer, project names). The
   leak check already catches tokens, keys, emails, Discord ids, IPs, home paths and everything in
   `config.json`. A hit doesn't stop the batch: flagged lines that aren't essential get rewritten, changes
   that need them are dropped, and the rest still goes out.
3. `python3 contribute.py init`, then `python3 contribute.py run --force --dry-run` once and look at the
   commit it leaves in `contrib/repo` (in the data dir); `contribute.py send` publishes it, `discard` drops it.
   Set `"contrib_review": true` to always get that look first (the bot DMs you when a batch is ready).
4. Schedule `contribute.py run` hourly (`com.example.prominence-chan.contribute.plist`,
   `prominence-chan-contribute.timer`, or cron). It exits right away unless a batch is due.

## 10. Optional tools

- `guest_channel_ids`: channels where anyone's `!` request gets a web-research agent.
- `guest_code_channels` / `guest_code_guilds`: channels (or servers) where people can ask for real work inside
  one project folder; see the example in `config.example.json`.
- `passive_channel_ids`: other servers' chats it hangs out in.
- `partner_agent`: a shared channel with another team's AI agent.
- `doc_roots`, `project_roots`: folders the owner agent indexes for its memory (`context.py`).
- Scheduled workflows: give recurring checks a zero-LLM `--preflight` so most runs never wake a model, and tune
  the model tiers, quiet hours and background upkeep (`workflow_*`, `night_hours`, `auto_memory`,
  `weekly_review`); see "Scheduled workflows and their gates" in [docs/SETUP.md](docs/SETUP.md).
- `tools/`: small extras the agent can use.
- Your own scripts and notes go in `local/` (git-ignored, never touched by updates).

## Troubleshooting

- **"couldn't log in to Discord"**: wrong token, or it has a stray space.
- **It never talks**: Message Content intent is off, or `main_channel_id` is wrong. It's also shy by design:
  ping it to be sure.
- **"presence intent refused"** in the log: harmless; turn on Presence Intent if you want it.
- **The service can't find `claude`**: set `claude_bin` to the full path, or extend PATH in the plist/unit.
- **A self-update broke it**: `python3 selfupdate.py rollback` (the supervisor also does this by itself if the new
  code dies within 10 minutes).
