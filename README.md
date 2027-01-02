# line-cli-skills: Claude Code skills for LINE and media attachments

English | [繁體中文（台灣）](README.zh-TW.md) | [日本語](README.ja.md) | [ภาษาไทย](README.th.md)

[![CI](https://github.com/Sung-tsan/line-cli-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/Sung-tsan/line-cli-skills/actions/workflows/ci.yml)

Claude Code skills for working with a **personal LINE account** and the media people send you.

This is a **modified fork** of [timliudev/line-cli-skills](https://github.com/timliudev/line-cli-skills) (based on its v0.4.0) by Tim Liu. It talks to LINE through [kongesque/line-cli](https://github.com/kongesque/line-cli), a separate program. The fork is maintained on its own; see [What this fork adds](#what-this-fork-adds).

Version: **line-cli 0.4.0+sung.4, media-digest 0.4.0 (early software)**. Reading, syncing and sending were used on a real account on macOS; some parts have only been tested with a simulated `line`. Details under [Status](#status).

<a id="disclaimer"></a>

## Disclaimer

- **Unofficial project.** It is not affiliated with, endorsed by, or sponsored by LINE Corporation / LY Corporation. "LINE" is a trademark of its owner and is used here only to describe what the software works with.
- It relies on the **unofficial** [kongesque/line-cli](https://github.com/kongesque/line-cli) client, which talks to LINE outside the official apps. **Using it may put your LINE account at risk of suspension.** Use at your own risk, preferably with an account you can afford to lose.
- Archived chats are **private conversations**. Keep the archive outside this repository and **never commit or publish it**.

## What this fork adds

Compared with [timliudev/line-cli-skills](https://github.com/timliudev/line-cli-skills) v0.4.0:

- **A preview before anything that reaches other people.** The skill's send command never sends on the first run: it returns a preview (the chat, the exact text and, for a file, its path and SHA-256) and a code. Sending needs that code. It works once, expires after 24 hours and no longer fits if the text or the file changes. Reactions, unsending, read receipts, group invitations and blocking work the same way: you see the chat and the message (or the person) first. This guards against mistakes, not against an assistant that ignores the skill and calls `line` directly.
- **Checks on files before they are sent.** Private keys, files with names typical of keys or passwords, hidden files, symbolic links and anything inside the chat archive are refused. A secret inside an ordinary file is not detected. You can also limit sending to folders you choose.
- **Attachments are not lost silently.** The archive records every attachment it could not save and why. Later syncs try again while LINE still has it, a limited number per run. Some can never be fetched, for example files over 20 MiB.
- **Moving an archive to new chat IDs.** Chat IDs change when you switch from the LINE for Chrome login to the newer one. `migrate_archive.py` shows a preview first and, after you agree, reconnects the old folders it can match.
- **Optional daily sync for macOS.** [`tools/daily-sync/`](tools/daily-sync/README.md) syncs the chats you already archive once a day and lists new chats (name and ID only, no messages). It is read-only, is not part of the plugins, and you set it up yourself (its instructions and output are in Traditional Chinese).

The full list is in the [changelog](CHANGELOG.md), in the versions marked `+sung`.

## What is in this repo

Two independent Claude Code plugins:

- **line-cli** - read and search your **personal LINE** chats, groups and contacts, download attachments, and (with explicit confirmation every time) send, react to or unsend messages, through the [kongesque/line-cli](https://github.com/kongesque/line-cli) client.
  - Guided first-time setup in plain language: installs `line` for you after you agree (pinned release, checksum-verified, no admin rights), then walks you through login.
  - Safe by design: Claude shows the chat, the exact text and the action and waits for your "yes". Writes are never retried automatically. Sends require end-to-end encryption by default: if a chat has none, nothing is sent unless you explicitly agree to a send without it. A single message is previewed first (chat, exact text, hidden characters, or a file's path and SHA-256), and your yes covers exactly that preview for one attempt within 24 hours of the preview: a changed text, a repeat or an older preview needs a new yes. This guards against mistakes, not against an assistant that ignores its instructions.
  - Chat names are resolved to IDs; ambiguous names, and lookups that could not be completed, are put to you, never guessed.
  - Local archive: `sync.py` saves each chat's messages (a `.jsonl` record plus a readable `.md`) in a folder on your machine and downloads new attachments right away, so Claude can tell you what is new. An attachment that is still missing from an earlier sync is fetched by a later one while LINE still has it (about 7 days for files such as PDFs, about 14 for photos and videos), a limited number per sync, and the result says how many are left. A sync pages back through the history LINE still serves until it reaches what you already have, so messages missed between syncs are filled in automatically, and your history is kept from the day you start syncing; a first sync reads the latest 100 unless you ask for `--backfill`. Saved sender names and "Me" stay correct when a new login changes LINE's IDs. Chat IDs change as well: `migrate_archive.py` moves your existing folders to the new IDs (preview first, only after your yes) and tells you which matches it could not prove and which period is missing.
  - Who replied or reacted: `thread.py` lists the replies and reactions to one archived message, and `emoji.py` keeps short labels for the LINE emoji reactions that sync caches once per emoji (shared across chats).
  - Broadcast, live archive and VIP alerts: `broadcast.py` sends one message to many chats (dry run first, sends only after your yes, stops at the first failure, never retries); `watch.py` keeps the archive of the chats you chose live in the background (other chats are ignored), catches up after missed events and shows a Windows notification for new messages in your VIP chats; a sync reports a `gap` only when it stopped before reaching your archive (for example it hit the page limit); sync again with a higher `--max-pages` to fill it. An attached file is checked first (keys, hidden files, links and the archive are refused), though this cannot stop someone who can already run commands: read the path before you say yes.
- **media-digest** - turn videos and audio into keyframes plus a timestamped transcript Claude can read. Works with any local file, not only LINE.
  - Videos: keyframes by scene detection (with timestamps) and a transcript, merged into one `digest.md` timeline.
  - Audio and voice messages: transcript with timestamps.
  - Pluggable speech-to-text: local `faster-whisper` and `whisper.cpp`, any OpenAI-compatible service (OpenAI, Groq, vLLM, Speaches), or your own program. Local first; a cloud service is only used if you configure it.
- Images and PDFs need no processing; Claude reads them directly.

`line-cli` does not depend on `media-digest`. If both are installed, Claude uses `media-digest` for LINE videos and voice messages.

### Requirements

- Claude Code, and Python 3.11 or newer on your PATH (Windows, macOS or Linux).
- `line-cli` plugin: the `line` program. You do not install it by hand; Claude offers to do it.
- `media-digest` plugin (all optional, Claude offers to help install each when needed): `ffmpeg` for video and audio, `uv` plus a speech-to-text engine for transcripts (a local model download of about 1.6 GB by default).

## Install

**Option A (recommended): inside Claude Code.** Open Claude Code (the terminal app, or the Code tab of the Claude desktop app) and type these into its chat box, one line at a time, pressing Enter after each:

```text
/plugin marketplace add Sung-tsan/line-cli-skills
/plugin install line-cli@line-cli-skills
/plugin install media-digest@line-cli-skills
```

Then start a new Claude Code session so the plugins load.

**Option B: from a terminal.** If the `claude` command is installed, open PowerShell, Terminal or bash and run:

```bash
claude plugin marketplace add Sung-tsan/line-cli-skills
claude plugin install line-cli@line-cli-skills
claude plugin install media-digest@line-cli-skills
```

**Important:** lines that start with `/` are **not** terminal commands. Typing them into PowerShell, Terminal or bash gives "'/plugin' is not recognized". They only work inside Claude Code. In a terminal, use the `claude plugin ...` form of Option B.

**Option C: other agents (Codex, Gemini CLI, Cursor, Copilot, OpenCode…).** Both skills follow the open [Agent Skills](https://agentskills.io) format, so any agent that supports it can use them. In a terminal (needs Node.js):

```bash
npx skills add Sung-tsan/line-cli-skills
```

- It finds both skills (`line-cli`, `media-digest`), asks which agents to install for, and installs them under `.agents/skills/` (with links into each agent's own skills folder, for Claude Code `.claude/skills/`).
- Scope: by default the skills go into the **current project folder** only; add `-g` (`npx skills add -g Sung-tsan/line-cli-skills`) to install for **all your projects** (`~/.agents/skills/`).
- Update later with `npx skills update`.
- **Do not install the same skill both ways on one machine.** If you used Option A or B and also Option C, Claude Code sees two `line-cli` skills. Pick one route; to switch, remove the other first (`claude plugin uninstall line-cli@line-cli-skills`, or `npx skills remove line-cli`).

**Already installed the original?** Both use the marketplace name `line-cli-skills`, so you can have only one of them. Remove the original first (this also uninstalls its plugins; your LINE login and archive are not touched), then add this fork:

```bash
claude plugin marketplace remove line-cli-skills
claude plugin marketplace add Sung-tsan/line-cli-skills
claude plugin install line-cli@line-cli-skills
claude plugin install media-digest@line-cli-skills
```

### Quick start

1. In Claude Code say, for example: "Check my LINE group Family for new messages."
2. The first time, Claude checks for `line`, explains in plain words what it would install, and asks for your OK. Then it asks to log you in: a new terminal window opens where you scan a QR code with your phone. **Logging in adds an extra Android device to your LINE account and may sign out another LINE login of that type (for example line-cli on another computer); your phone and LINE in Chrome stay signed in.**
3. After that, ask normally: read a chat, find a contact, "what was the video Anna sent about?" (needs `media-digest`), or "reply OK to Anna". Anything that sends, reacts or unsends is confirmed with you first, every time.

See the [user guide](docs/GUIDE.md) for details, configuration and troubleshooting.

## Status

**This is early software.** The versions are line-cli 0.4.0+sung.4 and media-digest 0.4.0. How far each part has been tested:

- **Tested live on Windows** (a real LINE account, by the original project with earlier `line` versions): guided install, login, chat-name resolution, sync and archive, attachment downloads, group names.
- **Tested live on macOS** (a real LINE account, by this fork with line-cli v0.9.2): login with a QR code, chat-name resolution, sync and archive, attachment downloads, the daily sync, and the two-step send. The send was used for one text message and one file; both arrived at LINE end-to-end encrypted. The guided install was not tried on macOS.
- **Linux:** automated tests only, not tried with a real account. The automated tests are set up to run on Ubuntu, macOS and Windows (the badge at the top shows the latest result); they use a simulated `line` and never contact LINE.
- **Sending works** (verified live on Windows with line-cli v0.4.0: a text message to a direct chat was delivered, end-to-end encrypted; re-verified on v0.5.0 in a group chat, including @mentions, @All and a reply to an older message; on v0.9.0 a text message to a group). It failed only for some peers whose Letter Sealing key is an old version (LINE rejects it with TalkException 86; upstream does not fall back); v0.9.0 fixed this upstream (not re-tested against such a peer; the pinned release is now v0.9.2). If a send still fails that way, nothing is delivered, Claude tells you the message was not sent, and you send it from the LINE app. Reacting and unsending are implemented (confirmed every time) but have not been tried live. Since v0.5.0, `line` falls back to HTTPS/TLS (no end-to-end encryption, LINE can read the content) when LINE reports that a chat has no E2EE; the skill blocks this by default (`--require-e2ee`): such a send fails with `encryption_required`, nothing is sent, and Claude only sends without E2EE if you explicitly agree. A picture goes as a file unless you ask for it to appear inline; an inline picture (`--image`) is confirmed like any send, arrives re-encoded (smaller JPEG, metadata removed), and has not been tried live.
- **Tested against a fake `line` only:** moving an archive to new chat IDs (on a real archive only the preview was run), fetching attachments that an earlier sync left out, the refusal of files that must not be sent, and the preview of reactions, unsending, read receipts, invitations and blocking.
- **media-digest:** keyframe extraction was tested on synthetic media made with ffmpeg, not on real recordings. The speech-to-text adapters (faster-whisper, whisper.cpp, OpenAI-compatible, custom command) have **not** been run against a real engine or service yet; their unit tests use fakes.
- **Evals:** the 7 plugin evals ([docs/EVALS.md](docs/EVALS.md)) were run once each for v0.1.0 (3 runs per case) and all 7 passed; they have not been run since. They check skill triggering and ask-before-writing behavior, not LINE itself.
- **Known limit:** if upstream `chats --search` fails, name search covers active chats only (the user guide's troubleshooting table has this and two other fixes).
- **@mentions:** real mentions are possible: Claude looks the member up with `line members` and builds the mention (@All works in groups). Typing "@name" as plain text alone still does not notify anyone.
- **Known limit:** one device at a time. LINE shows a line-cli login as an extra Android device and may sign out another login of that type, so logging in with line-cli on a second computer can log the first one out (it then fails with "LINE session was invalidated or replaced by another client"). Claude asks before logging in again, because that can sign the other device out. Sessions saved by line-cli v0.8.0 or earlier still use LINE for Chrome, which LINE ends on 2027-01-26; `setup.py --doctor` flags it, and switching means `line logout` then logging in again (Claude asks first).

See the [user guide](docs/GUIDE.md) and the [changelog](CHANGELOG.md).

## Credits

- **Tim Liu**, author of [timliudev/line-cli-skills](https://github.com/timliudev/line-cli-skills). Both plugins, the archive format and the four-language docs come from that project.
- **Kongesque**, author of [kongesque/line-cli](https://github.com/kongesque/line-cli) (MIT), the program that talks to LINE. This repo ships none of its code; you install `line` yourself.

**Feedback:** Report a problem or suggest an idea in [Issues](https://github.com/Sung-tsan/line-cli-skills/issues). Fixes are welcome as a [pull request](https://github.com/Sung-tsan/line-cli-skills/pulls); see [CONTRIBUTING.md](CONTRIBUTING.md). Please do not report problems with this fork to the original authors unless they also happen with the original version. Never paste chat content, account names or IDs into a public report.

## License

MIT, the same license and copyright notice as the original - see [LICENSE](LICENSE).
