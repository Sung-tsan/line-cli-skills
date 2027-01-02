# Changelog

All notable changes to this project are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

## [0.4.0+sung.4] - 2027-01-02

### Changed
- `lineq.py run` now asks for a preview and a single-use plan for `react`, `unsend`, `read`,
  `invites accept|reject` and `contacts block|unblock` too, like `send` since 0.4.0+sung.1. **The old form
  `run --yes -- react ...` is refused** (exit 2): run it without `--yes` first, show the preview, then add
  `--yes --plan PLAN`. The preview names the chat, person or group and shows the message concerned;
  when that message cannot be shown, no plan is issued (`message_unavailable`), nor for unsending
  someone else's message or marking your own as read (`wrong_message_owner`). `read` now needs
  `--message`: without it, `line` marks whatever is newest when it runs. `--reaction` takes the
  six names, no longer an emoji, and targets must be full IDs. `logout`, `update` and `auth migrate` still
  need only `--yes`. Tested against a fake `line` only.
- Issues are open in this fork; README (4 languages) and CONTRIBUTING say so.

## [0.4.0+sung.3] - 2027-01-02

Documentation and metadata only; the plugin scripts are the same as in 0.4.0+sung.2.

### Added
- `tools/daily-sync/`: an optional macOS launchd job, not part of the plugin. Once a day it syncs the
  chats that already have an archive folder, goes back for messages missed in between, and lists
  chats that are new to the account (name and ID only). Read-only; see its README.

### Changed
- README (4 languages) says that this is a fork, what it adds to upstream 0.4.0, and which parts were
  used on a real account. Since 0.4.0+sung.1 the two-step send has been used live on macOS with
  line-cli v0.9.2, for one text message and one file; both were sent end-to-end encrypted.
- Install commands (README and GUIDE), `homepage` and `repository` in both `plugin.json` files and the
  marketplace owner now point to this fork. The marketplace is still called `line-cli-skills`, so
  remove the original before adding this one; the README has the steps.
- SKILL.md and `references/` no longer say that nothing was run live on line-cli v0.9.2.
- CONTRIBUTING explains how to send a change to this fork.
- The automated tests now run on GitHub for this fork (Ubuntu, macOS, Windows). Three test functions that
  failed only on Windows were fixed; the cause was in the tests, not in the scripts.

## [0.4.0+sung.2] - 2027-01-01

### Fixed
- Attachments that a sync left out were lost without a trace. After `--no-download`, a `--types` filter
  or a sync stopped by a login or storage error, a later sync looked only at the pages it had just read,
  and LINE keeps files (PDF, documents) for only about 7 days and photos and videos for about 14
  (observed, not promised by LINE). Now an ordinary sync also downloads
  attachments that are archived without a file, including those archived by older versions, while they
  are at most 15 days old: after the new messages' own (not limited), the first to expire first,
  whichever chat it is in, at most 20 attempts and 60 seconds per chat and 100 attempts and 300
  seconds per run. Those that LINE has probably dropped already (files over 7 days old, everything
  else on day 15) come last, with one attempt. Tested against a fake `line` only.
- One attachment that cannot be fetched no longer holds up the others: only a login, storage or network
  problem, `busy`, or three unexplained errors or timeouts in a row end the downloads. One that keeps
  failing is tried again after 6, 12, 24 and 48 hours instead of by every sync. A download during which
  the sync was killed counts as failed (`interrupted`), so the same slow file does not stop every sync.
- A full disk or an unwritable `files/` folder during a download (`archive_unwritable`) no longer ends
  `sync.py` without a summary.
- A file whose own name ends in `.part` is saved as `.bin`. As `.part` it was taken for an unfinished
  download and loaded again by later syncs.
- `messages.md` and `state.json` are also written before the downloads, and the next sync reports the
  new messages of a sync that was killed. Messages that `watch.py` adds during the downloads are no
  longer missing from `messages.md`, and two overlapping syncs do not save the same file twice (except
  one that both are loading at that moment) or remove each other's temporary file.
- A chat folder that the user deletes while its attachments, or those of another chat, are being
  downloaded no longer comes back. A `watch.py` step no longer clears the new messages that a killed
  `sync.py` had not reported yet.
- Merging two folders of one chat no longer lets a "not tried" note replace the result of a real
  download attempt.

### Added
- Every attachment without a file has a record in `failed_files` of `state.json`. New reasons:
  `no_download`, `type_excluded`, `stopped`, `queued`, and `aged_out` for one that was never saved and
  is now too old (`was` says why). `undecryptable` (error kind `attachment_undecryptable`) is for one
  that this login cannot decrypt; it is final after two such answers (`undecryptable_tries`); an interrupted
  download is not one. `tries` counts failed attempts.
  Older versions of the skill can read the records and simply try again. `messages.md` says
  "not downloaded yet (...)" or "not saved in time (...)" instead of "not downloaded".
- `missing_files` in the sync summary (`count`, `reasons`, `oldest`, `lost`), and a warning when a run
  leaves attachments behind that will be lost, with what to do about it. Attachments that are already
  lost are only counted.
- `watch.py` fetches attachments that earlier syncs left out in small steps while nothing else waits
  (at most 3 a minute, with pauses for a `send`), not when it is being stopped, and logs what it
  fetched and what is still missing. After a login, storage or network error it goes on 10 minutes
  later, and it also repeats a download that failed for now (a video LINE is still processing).

### Changed
- `new_files` can contain attachments of older messages, also when `new_messages` is 0.
- Attachments of older messages in the pages just read count towards the limits above as well.
- `message_not_found` and `lookup_incomplete` are final for a message outside the pages just read. A
  message marked possibly unsent is not asked for.
- SKILL.md tells the agent not to use `--no-download` just to save time, which timeouts a sync needs,
  and that a busy chat with documents needs a sync at least every few days.

## [0.4.0+sung.1] - 2026-12-31

First release of the `Sung-tsan` fork, on top of upstream 0.4.0.

Targets line-cli v0.9.2 (was v0.9.0). The installer scripts are byte-identical from v0.4.0 to
v0.9.2 (compared in a local upstream clone), so the pinned SHA-256 hashes did not change; `setup.py`
now pins v0.9.2 (and also knows v0.9.1). Nothing was run live on v0.9.2.

### Security
- `broadcast.py --file` now refuses (`attachment_blocked`, exit 2) symlinks and hard links, hidden
  files and folders, files whose names look like key, password or session files (private keys also by
  content), system and
  application-data folders, network loopback shares, and this skill's archive (downloaded media
  included), settings and data folder. Every recipient gets a private temporary copy of exactly the
  bytes that were hashed for the plan. The dry run's `file` gains `sha256` and shows the resolved
  path; plan hashes are unchanged.
- New optional `config.toml` table `[attachments] allowed_dirs`. A wrong key or value in it, or a
  misspelt table name, refuses every attachment (`config_invalid`) without affecting the other
  settings. A TOML syntax error still drops every setting, `archive_root` included: on Windows write
  folders with forward slashes or in single quotes.
- This is defence in depth against a one-step tricked send, not a boundary: an agent with a shell
  can copy a file elsewhere. `lineq.py run -- send --file/--image` runs the same check.
- **Breaking:** a single send now needs the plan of its preview. `lineq.py run -- send ...` is a dry
  run (exit 3) that returns `preview` (with a ready-to-show `display`) and `plan`; `run --yes --plan
  PLAN -- send ...` sends once, and only if chat, text, file bytes, reply target, mentions and the
  encryption setting are unchanged (`plan_mismatch`, exit 3). `run --yes -- send` without `--plan` is
  a usage error (exit 2). This guards against mistakes, not against an agent that calls `line`
  directly; `react`, `unsend`, `read`, invites and block still need only `--yes`.
- A plan works for one attempt, also after a timeout (`plan_used`, exit 3), so rerunning an approved
  command cannot deliver the message twice. Used plans are recorded as tiny files in `used-plans/` in
  the skill's data folder and are never deleted automatically; if one cannot be written nothing is
  sent (`plan_not_recorded`). Every dry run gives a new plan.
- An unused plan of a single send expires 24 hours after its dry run (`plan_expired`, exit 3, nothing
  sent, the plan is not marked as used). The issue time is part of the plan; one from the future is
  refused too. `broadcast.py` plans do not expire.
- When the chat's name cannot be looked up for the moment and the archive has none, no plan is issued
  (`chat_name_unavailable`); a name from the archive is labelled as such, and any other unknown name
  shows `NAME NOT VERIFIED`. This includes the generic `LINE request failed` that line v0.9.2 prints
  for a lost connection: the lookup is repeated once with `--error-format=json` to tell it from a
  refusal.
- The preview starts every line of the message with `| `, so a message cannot imitate the end of the
  preview, and also spells out blank letters (such as U+3164), private-use and unassigned characters, and
  joiners and variation selectors where they have no effect.
- More names count as password files (`passwords.*`, `*recovery-codes*`, password-manager exports). The
  check goes by name; only private keys are recognised by content. The temporary copy of an attachment
  is also removed when the script is terminated, and one left by a killed run after a day.

### Added
- `migrate_archive.py` moves archive folders to the new chat IDs after the login channel changed: a
  dry run, then `--yes --plan HASH`. A folder is `proven` when an archived message ID with the same
  time is in the history LINE serves for the chat found by name. Where LINE serves no such history the
  match is `name_only`; it is listed separately and applied only with `--accept-name-only` on both
  runs. Contradictions are never applied. If a sync already made a folder for the new ID, the two are
  merged without losing a message.
- It reports the period that neither the archive nor LINE covers (`unknown_history`) and keeps it in
  `state.json` (`gaps`, and the new key `id_migrations`), because no later sync would report it.
- Backups, a journal, the ID mapping and the plans are kept in `<archive_root>/_id_migration/`. A local
  failure is rolled back, an interrupted run is finished by the same command, and neither overwrites
  messages, gaps or failed downloads recorded meanwhile. A chat name known only from a folder name that
  may have been altered is never enough for `name_only`. It refuses to run while `line watch` runs.
  `config.toml` entries with old IDs are reported, not edited. Tested against a fake `line` only, not
  live.

### Fixed
- `may_have_been_delivered` follows one set of rules in `lineq.py` and `broadcast.py`. A lost answer is
  never reported as "not sent" because of the cause named inside the message, and refusals that prove
  nothing went out (blocked contact, failed preparation: new kinds `contact_blocked` and `not_sent`)
  are no longer reported as possibly delivered.
- `lineq.py resolve` marks a lookup that failed on a lost connection as `retryable`.
- `migrate_archive.py`: the folders are compared with the plan again right before the move; unreadable
  lines are kept in the backup of a rename; a name-only yes no longer covers a changed reason; warnings
  and rows finished before a crash are in the final report; a folder moved back by hand is migrated
  again; a rollback restores the old account ID; the printed recovery command has all its flags; a
  misspelt `archive_root` refuses the run.
- `migrate_archive.py`: a folder that was synced under its old chat ID after the new login is no longer
  reported as a chat the user left (`not_found`), nor as `doubtful_match` because of that sync's time.
  It gets the normal evidence levels with a warning. "Left" now needs an unchanged account ID, no
  `former_self_mids` and a chat ID in the current format.
- `watch.py`: own messages are also corrected later in chats whose full sync ran while `whoami` failed.
- The preview no longer calls an emoji newer than Python's Unicode data a hidden character. It is still
  shown as `<U+...>`, listed as `Unknown:`, with a `note` in `hidden_characters`.
- The `broadcast.py` display shows the type of every recipient (`[group]`, `[direct]`, `[room]`).
- Hints for `--error-format=json` errors match the message: a failed send with wrong arguments no longer
  points to `line help download`.
- `watch.py` archives chats whose folder name starts with `_`.
- `LINE rejected the recipient's Letter Sealing key ...` is reported as "nothing was sent" only when
  `line` says so. Its `inspect history before retrying` variant is now a plain `error` that may have
  been delivered.
- `lineq.py run -- send` reads its arguments strictly: a forgotten `--text` value no longer turns the
  added `--require-e2ee` into the message text, invalid UTF-8 on stdin is refused instead of altered,
  a chat name is refused (use the full ID), and `--stdin` on a terminal no longer waits forever.
- The `encryption_required` hint and docs say that a send without the end-to-end-encryption guard
  needs a new preview and plan with `--allow-non-e2ee`.
- The oversized-attachment error reworded in line v0.9.1 is classified as `attachment_too_large`
  again, so a sync records it as too large instead of asking for the file on every run. The error
  `send` prints for such a file (`attachment must be a regular file no larger than 20 MiB`) gets the
  same kind, so `lineq.py` and `broadcast.py` report that nothing was sent.
- The v0.9.2 refusal `LINE expects an encrypted image ...` is classified as `encryption_required`
  with its own hint (`--allow-non-e2ee` does not help), and `--max-size` errors as `usage`.
- Docs: `send --image` works in end-to-end encrypted chats (re-encoded JPEG; `--file` stays the
  default), and `download --max-size` can fetch files up to 1 GiB on request. The archive still
  stops at 20 MiB.
- Sender names no longer disappear from archives whose sender IDs changed with the login channel: a
  known name in `contacts.json` is never replaced by an empty lookup result. It is kept, marked
  `stale`, and asked again after a week (names of group members are still refreshed from chat text). A
  `stale` name never renames the archive of a direct chat that already has a name.
- The user's own messages from before such a change still show as `Me` in `messages.md` and
  `thread.py`: `sync.py` and `watch.py` keep the previous `self_mid` in the new `state.json` key
  `former_self_mids`. Archives whose IDs never changed are unaffected. When `whoami` fails during a
  sync, `messages.md` uses the stored `self_mid`, so own messages still read `Me`.
- Docs: after such a change a sync under the new chat ID starts a new archive folder; the old one is
  not continued until it is re-bound (`migrate_archive.py`).
- Tests can no longer run a `line` installed on the developer's machine: discovery is limited to
  each test's temporary directory, in-process and in spawned scripts (absolute known install paths
  such as `/opt/homebrew/bin/line` were still found).

### Changed
- A name lookup in which a search failed is no longer reported as `resolved` (exit 0) or
  `not_found` (exit 4). `lineq.py resolve` returns the new status `incomplete` (exit 3) with no
  `id`, only `candidates` and `failed_searches`; `ambiguous` and `candidates` carry the same
  markers. Searches still `busy` get one extra round after 5 s. `sync.py NAME` then exits 3 and
  writes nothing; `broadcast.py` lists the entry as `incomplete`, also with zero hits; `watch.py`
  skips the name entry, sends one notification naming it (a toast on Windows, a log line elsewhere)
  and adds `skipped_entries` to its final summary. On an account where `chats --search` always
  fails, every name lookup is now `incomplete`: use full chat IDs. The log line for skipped entries
  starts with `warning: `, not `[VIP] `, and the "searched active chats only" warning now names the
  kind of failure (for example `busy`) instead of always blaming upstream.
- `broadcast.py`: the dry run has `display` (to show unchanged), `hidden_characters`, `warnings` and a
  `name_status` per recipient. Recipients given as a full ID get their name looked up too, and
  `NAME NOT VERIFIED` when LINE does not confirm it. The approved run looks nobody up.
- `migrate_archive.py`: `--skip OLD_ID` leaves out a pair the user did not recognise. Messages shared
  with the folder a sync already made count as proof. New status `doubtful_match` (LINE serves
  messages that an earlier sync should have saved), which no flag overrides. A folder of a
  chat that was left on the current login is never matched by name, because its chat ID did not change.
- `sync.py --all` and `watch.py` report settings they could not use in `warnings`; a sync says when
  it could not check which account is logged in. `watch.py` asks again every 10 minutes and then
  corrects the affected `messages.md`.
- A rejected token refresh (`authentication_failed`) stops `sync.py --all` and `watch.py` at once.
- The login-warning eval matches the LEGY login (extra Android device) instead of LINE for Chrome.
- Fork housekeeping: CLAUDE.md and CONTRIBUTING give the commit-author rule for the `Sung-tsan` fork, and
  CONTRIBUTING has a new section "Fork notes".

## [0.4.0] - 2026-12-21

Targets line-cli v0.9.0 (was v0.5.0). The installer scripts are byte-identical from v0.4.0 to
v0.9.0, so the pinned SHA-256 hashes did not change; `setup.py` now pins v0.9.0 (and v0.6.0-v0.8.0).

Verified live on line-cli v0.9.0 (Windows, a session saved by an older version, so transport
`chrome`): `line doctor --json`, `lineq.py` chat list and name resolve, `lineq.py` messages read,
`sync.py` of the personal test group into a temporary archive, and one end-to-end encrypted text
`send` to that group through `lineq.py run --yes` (with the default `--require-e2ee`).
Not verified live: `login.py` and `line logout` with the new LEGY transport (a sign-in would end the
saved session), `line read`, `invites`, `contacts block|unblock`, `watch.py` against the real
stream, the `authentication_failed` and `read_only` paths against the real CLI (covered by tests
that use upstream's exact message strings), and sends to a peer with an old Letter Sealing key.

### Changed
- Error classification follows v0.9.0's wording: `ambiguous_name` and `name_not_found` match the new
  `N chats or contacts are named "X"` / `no chat or contact is named "X"; similar: ...` messages
  (the v0.5.0 strings still match); a rejected token refresh is the new non-retryable kind
  `authentication_failed`; `read_only`, `group_member_mismatch`, `e2ee_receiver_key_rejected` and
  v0.8.0's external-media errors (`attachment_external`) are recognised. "did you mean" and
  `unknown option` map to `usage`.
- Every read the skill runs (`lineq.py`, `sync.py`, `thread.py`, `watch.py`, name lookups, media
  downloads) now passes line's global `--read-only` flag, so the CLI itself refuses any change even if
  a command were misclassified. Writes (send, read, react, unsend, invites accept/reject, contacts
  block/unblock, login, logout) never get it. `version` and `help` are exempt so an older binary can
  still report its version; an older binary that rejects `--read-only` gets an "update line" hint.
- `lineq.py run` treats `read`, `invites accept|reject`, `contacts block|unblock` and `logout` as
  state-changing (needs `--yes`); `doctor`, `completion`, `invites` (list) and `contacts --blocked`
  etc. are reads. Leading global options (`--read-only`, `--error-format`) are understood.
- `watch.py` runs `line --read-only watch --json`. The explicit `--json` keeps the NDJSON stream even
  if a terminal is attached (v0.6.0 prints readable lines on a terminal otherwise). The event shapes
  are unchanged.
- Login docs and prompts: v0.9.0 signs in through LEGY, which LINE shows as an extra Android device
  and which may sign out another LINE login of that type; the phone and LINE for Chrome stay signed
  in. LINE ends LINE for Chrome on 2027-01-26; a session saved by v0.8.0 or earlier keeps working
  until then and is switched with `line logout` then `login.py --yes`. The old "signs out the Chrome
  extension" warning (SKILL.md, `login.py`, README and GUIDE in four languages) is replaced.
- `setup.py --doctor` has a `transport` item (from `line doctor --offline --json`): a warning for a
  LINE for Chrome session, ok for LEGY. SKILL.md and the references name `line doctor --json` as the
  first diagnostic step.
- The JSON shapes the scripts parse (`chats`, `messages --page`, `--details`, `send`, `download`,
  `members`, watch events) were compared with v0.5.0 and did not change.

### Added
- `login.py --require-pin` (with `--email`) and `--transport legy|chrome`.
- References and SKILL.md cover `line read`, `line invites`, `line doctor`, `line completion`,
  `chats --unread`, `contacts --userid/--phone/--blocked/block/unblock`, `download --preview`,
  `logout --local-only` and `--read-only`, with the write actions in the confirm-first list.
- Tests for the new error strings, `--read-only` placement, the extended mutation rules, login flags
  and the transport doctor item.

## [0.3.0] - 2026-10-20

Verified live on line-cli v0.5.0 (Windows, a test group): `sync.py` paging, an end-to-end encrypted
send through `lineq.py` with the default `--require-e2ee`, a `--mentions` user span after an emoji,
`@All`, and `--reply-to` an older message. Not verified live: the `encryption_required` path (no
chat without E2EE available) and the old Letter Sealing key failure.

### Changed
- Targets upstream line-cli v0.5.0 (was v0.4.0). `setup.py` pins the new release and its pinned
  installer script hashes (the install scripts are byte-identical to v0.4.0's). The "sending works"
  live check was done on v0.4.0 and is documented as such; the old Letter Sealing key failure
  (error 10051 / 86) has not been re-tested on v0.5.0.
- `sync.py` now reads history with `messages --page --json` in pages of 100 and pages back until
  it reaches the newest archived message, so messages missed between syncs are filled in
  automatically (default at most 10 pages = 1000 messages per sync). A first sync still reads one
  page unless `--backfill` is given. A `gap` is reported only when the sync stopped before reaching
  the archive (`--max-pages` reached, or an older page failed); the fix is to sync again, with a
  higher `--max-pages` if needed. The summary JSON has a new `pages` field.
  `store.merge_window(history_exhausted=...)` replaces `window_limit`.
- Sends require end-to-end encryption by default: `lineq.py run -- send` and `broadcast.py` add
  `--require-e2ee`, so a chat without E2EE fails with the new error kind `encryption_required` and
  nothing is sent (v0.5.0 would otherwise fall back to HTTPS/TLS, where LINE can read the content).
  Claude sends without E2EE only after your explicit yes (`lineq.py run --allow-non-e2ee`,
  `broadcast.py --allow-non-e2ee`; the choice is part of the broadcast plan hash).
- `members` is treated as a read command. Partial results are now also recognised for
  `messages --page` and `--details` JSON objects.
- Docs (README and GUIDE, four languages): @mentions are supported (Claude looks the member up with
  `line members`; plain "@name" text alone still notifies nobody), the "latest 100 only" and
  "cannot page back" claims are removed, reply/react/unsend/download targets are described as
  looked up by line v0.5.0 (up to 10 pages / 1000 messages and 30 seconds), and the troubleshooting
  tables gain an `encryption_required` row and a rewritten "gap" row.

### Added
- `sync.py --max-pages N` (pages read per chat per sync, default 10) and `--backfill` (first sync
  keeps paging back until LINE has no older history, bounded by `--max-pages`).
- `lineq.py run --allow-non-e2ee` and `broadcast.py --allow-non-e2ee` (explicit opt-out of the
  default `--require-e2ee`).
- Error kinds `encryption_required`, `message_not_found` and `lookup_incomplete`.

## [0.2.1] - 2026-10-15

### Fixed
- `login.py`: the login window no longer stays open after "Signed in as ...". On success (exit 0)
  it prints "Login complete" and closes after 3 seconds; on failure or cancel it stays open with
  the error and waits for Enter. Applies to the Windows (PowerShell, no more `-NoExit`), macOS
  Terminal and Linux terminal launchers.

### Changed
- One device at a time is now documented (README known limits, GUIDE troubleshooting row in all four
  languages, `references/setup.md`, `references/errors.md`). The stderr "LINE session was
  invalidated or replaced by another client" is classified as `session_replaced` (not retryable,
  fatal for watch/sync, `setup.py --check` reports `next_step: session_replaced`), and SKILL.md
  tells the agent to explain it plainly and ask before logging in again, since that signs the other
  device out.
- `setup.py --install` returns a `verification` object (`installer_script_sha256`,
  `release_archive`) stating exactly what was checked, and SKILL.md has the agent report it after
  install. Homebrew installs are reported as not pinned or verified by this skill.

## [0.2.0] - 2026-10-15

### Added
- Works in any Agent Skills-compatible agent (Codex, Gemini CLI, Cursor, Copilot, OpenCode, ...),
  installed with `npx skills add timliudev/line-cli-skills`. README and GUIDE (4 languages) get
  "Option C: other agents" (global vs project scope, `npx skills update`, never install the same
  skill both ways on one machine) and two troubleshooting rows (duplicate skills, "scripts not
  found" outside Claude Code). Claude Code plugin install and user-skill install are unchanged.
- `tests/test_skill_portability.py`: `${CLAUDE_SKILL_DIR}` may appear only on the single
  `SKILL_DIR:` line of each SKILL.md; every command uses `<SKILL_DIR>/scripts/...`, each referenced
  script exists, descriptions stay agent-neutral and within 1024 characters.
- `scripts/broadcast.py`: send one message (text via `--text`/`--stdin`, optionally a `--file`) to a
  list of chats (one name or full chat ID per line, `#` comments and blank lines ignored). Dry run by
  default: every entry is resolved (only an exact name from a complete lookup or a full ID counts; partial, ambiguous,
  `incomplete` (a search failed, so a second chat of that name may be hiding: use the full chat ID,
  which always works) and unmatched entries are listed under `unresolved` and the exit code is not 0, nothing is sent) and
  the JSON shows the resolved recipients, the exact text and a `plan` hash (recipient IDs, text and
  the SHA-256 of an attachment's bytes). `--yes` requires `--plan HASH` (exit 2 without it) and is
  refused if the list, text or file changed; it sends sequentially with `--delay` seconds
  between recipients (default 3, at most `--max-recipients`, default 50), stops at the first
  failure, never retries, and reports every recipient as `sent`, `failed` or `not_attempted`
  (a failed one says whether it may still have been delivered). SKILL.md requires a dry run, showing
  the user the full list and text, an explicit yes, and never re-running a failed broadcast.
- `scripts/watch.py`: long-running live archiver. Runs `line watch --json`, appends each `message`
  event of an archived chat to the same archive as `sync.py` (de-duplicated by message ID), then
  syncs that chat (attachments, `messages.md`). Syncs the archived chats at start and on
  `resync_required` (catch-up). **Privacy default:** only chats that already have an archive folder,
  or are listed under `[watch] archive_chats` / passed with `--archive NAME_OR_ID`, are archived;
  events of every other chat are ignored (nothing written, nothing logged, counted as
  `ignored_messages`). `--archive-all` is an explicit opt-in that archives every chat. `--max-restarts` defaults to 10
  consecutive fast failures (a run that lasted a minute resets the count), so a crash loop ends
  while a healthy watcher runs forever.
  **No `line` call for plain text:** a new message is appended from the event and the chat's
  `messages.md` is re-rendered from the local files (names cache, downloaded files, emoji cache), so
  LINE's session lock stays free for `send`. The full sync runs only for an attachment to download,
  an unknown sender or chat name (once each), at start and on `resync_required`, with a 2 s pause
  between chats. Default `--settle` 15 s, at most 2 min while a chat stays busy. The set of archive
  folders is re-read at most every 5 s (a folder deleted while running is not recreated unless the
  chat is on the allowlist), and sender names are remembered in memory. Restarts `line watch` with exponential backoff (2 s up to 2 min) and logs to stderr or
  `--log FILE`; exits with a clear error (exit 3) when another `line watch` already runs, and
  stops on a lost login or missing `line`. Ctrl-C / SIGTERM / `--duration` stop it cleanly with a JSON
  summary. New `linecore.runner.start_line` helper.
- VIP notifications: new config table `[watch]` with `vip_chats` and `archive_chats` (chat names or
  full IDs, no secrets) and `--vip` / `--archive` for `watch.py`. VIP chats notify even when not
  archived, and nothing is written to disk for them then. A fresh incoming message (not sent by you, not older than
  15 minutes) in a VIP chat shows a Windows toast (PowerShell, stdlib only) with chat, sender and a
  short preview; other systems, or a failed toast, get one stderr line with the chat and sender but
  never the message text. The toast PowerShell runs without an execution-policy bypass and with a
  minimal environment (no API keys or tokens from the parent). `--no-notify` disables it. VIP and archive entries must be exact names
  or full IDs (a partial-name match is refused with a warning).
- `references/watch.md`: broadcast and watch in detail, running `watch.py` on Windows with `pythonw`
  or Task Scheduler at logon, a scheduled `sync.py --all` fallback with `schtasks` (commands
  are documented only; no task is created), and the note that a `send` can be refused with `busy`
  while `watch.py` syncs: that proves nothing was sent; tell the user, wait, and send again only
  after they confirm (also in SKILL.md and `references/safety.md`).

### Changed
- Portable script paths: SKILL.md and `references/` no longer use `${CLAUDE_SKILL_DIR}` in commands
  (only Claude Code substitutes it, and only inside SKILL.md). Each SKILL.md has a "Skill folder"
  note with a `SKILL_DIR: ${CLAUDE_SKILL_DIR}` line (Claude Code fills it in; other agents use the
  folder the skill was loaded from) and every command is written `python "<SKILL_DIR>/scripts/x.py"`.
- Agent-neutral wording: "the Read tool" became "your file-viewing tool (Claude Code: Read)",
  the media-digest hand-off names the skill as `media-digest` (Claude Code plugin name
  `media-digest:media-digest`), and the frontmatter descriptions no longer say "Claude".
  The confirmation rules for write actions are unchanged. Python: `python`, else `python3` / `py -3`.
- Plugin versions bumped to 0.2.0.
- Docs: clarify that `/plugin` commands run inside Claude Code; add terminal alternative (`claude plugin ...`).
- Archive folders are matched to a chat by the whole chat-ID segment (`<name>__<id>`, bare `<id>`,
  old `<id>__<name>`), never by prefix or suffix: a chat whose name looks like another chat's ID can
  no longer be mistaken for that chat or merged into its archive.
- `sync.py` summary: new `gap` field (`null`, or `after_id`, `before_id`, `from`, `to` as UTC times)
  next to `gap_possible`. The warning now names the unrecoverable time range and the fix (sync more
  often or run `watch.py`). Additive; `state.json` is unchanged.
- All scripts tolerate missing stdout/stderr (`pythonw`, Task Scheduler): `runner.configure_stdio`
  replaces them with a null device.
- Docs: SKILL.md, `references/archive.md`, `references/safety.md`, README and GUIDE (4 languages;
  new GUIDE section "Broadcast, live archive and notifications").

## [0.1.2] - 2026-10-14

### Added
- `scripts/thread.py`: offline "who replied to / reacted to message X". Finds the target by message ID
  or by text (and sender), and returns its replies (messages whose `reply_to` points at it, optionally
  nested with `--depth`) and reactions, with sender names and reaction labels. Several matches exit 3
  with candidates, no match exits 4. SKILL.md, `references/archive.md`, the guide (4 languages) and
  the README feature list describe it. Only messages that are in the archive can be found.
  Your own messages show as `Me`: sync now records your MID as `self_mid` in `state.json`.
- Shared LINE emoji cache: sync saves each distinct LINE emoji reaction image once under
  `<archive_root>/_line_emoji/<productId>/<emojiId>.png` (stdlib download, safe ids only, 10 s timeout,
  1 MiB cap, PNG check), reused by every chat. Failures are recorded in `_line_emoji/index.json` and
  retried at most every 7 days. New setting `download.line_emoji` (default `true`). The image URL is an
  unofficial pattern; animated sticons are untested.
- `scripts/emoji.py`: `list [--unlabeled]` and `label PRODUCT_ID/EMOJI_ID "text"` keep short labels in
  `index.json`, so Claude looks at an image once. `messages.md` shows a labelled LINE emoji reaction as
  `LINE emoji "<label>"`, linking the local cached file and falling back to the remote URL.

### Changed
- `references/archive.md`: new "Stability for integrations" section. The `sync.py` options and
  summary JSON fields, the chat folder layout, the rule that non-chat directories in `archive_root`
  start with `_`, and reading `messages.jsonl`/`contacts.json` instead of `messages.md` are stable;
  changes are additive unless marked BREAKING here.
- Docs: sticker messages (content type 7) are only shown as unsupported content because line-cli does
  not expose which sticker was sent; built-in reactions map to six emoji.
- Plugin versions bumped to 0.1.2.

## [0.1.1] - 2026-10-13

### Changed
- Docs: sending verified working (a text message to a direct chat was delivered end-to-end encrypted,
  live on Windows with line-cli v0.4.0). The upstream TalkException 86 failure only affects some peers
  with old Letter Sealing keys. Replying (`--reply-to`) shares the send path but was not verified
  separately; reacting and unsending are still untried live.
- SKILL.md: new "Replying to a specific message" flow (sync, find the target in the local archive,
  confirmation shows the quoted original); example prompts added to the guide in all four languages.
  Any message type can be the target (text, photo, video, voice, file, sticker) and a reply can itself
  be a file (`send --file PATH --reply-to ID`). `--reply-to` does not check the latest-100 window (that
  limit applies to react/unsend/download); whether LINE renders a quote for very old targets is not verified.
- Known limit documented: @mentions are not supported (upstream has no MENTION metadata); "@name" is
  sent as plain text, not highlighted, no notification.
- Plugin versions bumped to 0.1.1.

## [0.1.0] - 2026-10-13

First release. This is early software: the list below says exactly what has been tested and how.

### Status
- **Tested live** (a real LINE account, Windows only): guided install, login, chat-name resolution
  (`lineq.py resolve`), sync and archive (`sync.py`), attachment downloads, group names.
- **macOS and Linux:** covered by unit tests only; not tried on a real machine.
- **`send` is blocked by an upstream bug** (line-cli v0.4.0, LINE error 10051 / TalkException 86,
  see Known issues). Sending, reacting and unsending were not verified live; they are covered by
  unit tests only.
- **media-digest:** keyframe extraction was tested on synthetic media generated with ffmpeg. The
  speech-to-text adapters (`faster_whisper`, `whisper_cpp`, `openai_compat`, `command`) have **not**
  been run against a real engine or service yet; their unit tests use fakes.
- **Evals:** the 7 plugin evals were run once each (3 runs per case, 2026-10-12) and all passed.

### Added
- Marketplace manifest, `line-cli` and `media-digest` plugin manifests, manifest tests and CI.
- Plugin evals (M4) in the official layout `plugins/<plugin>/evals/`: skill triggering, no trigger
  for LINE OA questions, confirm-before-send/unsend, no retry after a timeout, login warning.
  How to run and cost guidance: `docs/EVALS.md`.
- `line-cli` plugin:
  - `setup.py` (`--check`, `--install`, `--doctor`): detects `line`, plans and runs a pinned,
    checksum-verified install per OS after user consent, never runs `sudo`, diagnoses problems in
    plain language.
  - `login.py`: opens a terminal window for `line login` (QR or email, password never seen by
    Claude), polls `whoami`, falls back to a manual command when no window is available.
  - `lineq.py`: `resolve NAME` (chat/contact name to full ID, ambiguity returned to the user) and
    `run` (unified JSON result with classified errors; busy retries for reads only; state-changing
    commands need `--yes`; writes are attempted once).
  - `linecore` (config, `line` lookup, error classification), `config.toml` with `line_path` and
    reserved archive keys.
  - `SKILL.md` workflow (first run, reading, attachments, confirmed writes) and `references/`
    (commands, JSON schema, errors, safety, setup) matching line-cli v0.4.0.
  - Sync and local archive (M3): `sync.py CHAT|--all` fetches the latest 100 messages, de-duplicates
    by message ID into `messages.jsonl`, regenerates a readable `messages.md` (sender names via
    cached `contacts --mid` lookups, relative attachment links) and keeps `state.json`. New
    attachments are downloaded right away (`download.types`, `download.max_bytes`, `--types`,
    `--max-bytes`, `--no-download`) with extensions corrected from magic bytes; expired, external
    and too-large ones are marked, not retried forever. Detects possible gaps and possibly unsent
    messages (kept, marked), follows chat renames, warns when the archive is inside a git
    repository. Archive location: `LINE_SKILL_ARCHIVE`, `archive_root` or a per-OS default.
    `SKILL.md` now syncs first and reads `messages.md`; new `references/archive.md`.
- `media-digest` plugin:
  - Core: `digest.py` turns video into scene-based keyframes with timestamps and audio into a
    transcript, merged into `digest.md` and `digest.json`; images and PDFs pass through; results
    are cached; missing ffmpeg or ASR degrades gracefully with install hints.
  - ASR adapters and routing: `faster_whisper`, `whisper_cpp`, `openai_compat` (OpenAI, Groq, vLLM,
    Speaches presets) and `command` adapters; fallback order and per-language routes in
    `config.toml`; API keys by environment variable name only; `python -m mdcore.asr list` probes
    backends; local-first, cloud only when configured.
  - `SKILL.md` and `references/` (`config.md`, `adapters.md` with a task-queue example,
    `install.md`).
- Multilingual documentation (English, zh-TW, ja, th): README and user guide, including the
  disclaimer, with tests for existence, language switchers and equal section structure.
- CI `docs-sync` check: pull requests that change `plugins/**` or `.claude-plugin/**` must also
  change documentation (label `no-docs` to bypass).
- Release notes: `docs/RELEASE_NOTES_v0.1.0.md`.

### Changed
- Archive folders are now named `<chat name>__<chat_id>` (name first, full ID kept intact, name
  part truncated first). Existing `<chat_id>` and `<chat_id>__<name>` folders are found by ID and
  renamed automatically on the next sync, contents untouched.
- `messages.md`: content type 18 reads `[System event (type 18)]`, other unsupported types read
  `[Unsupported content (type N)]`, and a "no messages for X days (from -> to)" line marks silences
  longer than the new `render.quiet_gap_days` setting (default 3, `0` disables).
- `lineq.py resolve`: a single partial-name match (no exact match) now resolves directly
  (`status: resolved`, `matched_by: "substring"`) instead of asking the user to pick from one
  option. Two or more matches still return `candidates`.

### Fixed
- Duplicate archive folders for one chat (`<name>__<id>` plus an old `<id>__<name>` or bare `<id>`,
  e.g. from a concurrent run of older code) no longer make sync keep writing to the old one and warn
  "could not rename ... target exists": sync now merges them losslessly into the canonical folder
  (messages unioned by ID with the more complete copy winning, `state.json` merged, `files/` moved
  with identical files deduplicated and conflicting names kept with a suffix) and removes only
  folders that end up empty; anything unexpected is left in place with a warning.
- Reactions in `messages.md` no longer all read `reaction (Me)`: built-in reactions render as emoji
  plus name with who and when (`❤️ love (Alice, 14:05)`), LINE emoji reactions as
  `LINE emoji <productId>/<emojiId>` with a link to the public sticon image, unknown shapes as
  `reaction (type unknown)`.
- Tests: Windows installer PATH helper uses Windows path rules on every OS, and `setup --check` tests no longer depend on the CI host's keyring (Linux/macOS CI).
- `sync.py <CHAT_ID>` without `--name` no longer leaves the archive folder and the `messages.md`
  title as the bare ID: the name is looked up (contacts for direct chats, one cached
  `chats --limit 0 --show-ids` call for groups and rooms) and an id-only folder is renamed. If the
  lookup fails the folder stays id-only, silently.
- `lineq.py resolve` no longer dies when upstream `chats --search` fails (it names all chats,
  including inactive ones, and one failing batch fails the call): it falls back to the parsed text
  listing `chats --limit 0 --show-ids` (active chats only, new `linecore/chatlist.py`) and warns
  "searched active chats only".
- `sync.py --all` names archive folders of active chats from the same listing.
- Group sender names: when `contacts --mid` cannot resolve a non-friend member, sync reads names
  from `messages CHAT --show-ids` text (new `linecore/msgtext.py`) and caches them in `contacts.json`.
- `lineq.py run` forwards stdin automatically when the `line` arguments contain `--stdin`, instead
  of silently sending empty input ("message must not be empty").
- Windows install under Git Bash: `_windows_installer_env` puts System32 first on PATH so the
  installer's `tar.exe` is Windows' bsdtar, not Git's GNU tar; covered by unit tests.
- Documentation audit against the code: `references/archive.md` no longer says groups synced through
  `--all` stay unlabeled (they are named from the active-chat listing); `SKILL.md` shows the correct
  `lineq.py run -- watch --timeout 30s` form (lineq's own `--timeout` takes plain seconds) and says
  exit code `4` is shared by `resolve` and `sync.py`; `references/install.md` no longer claims the ASR
  engines were tested with a real model; the maintainer's local checkout path was removed from
  `references/commands.md`; `docs/EVALS.md` counts 4 `llm` graders; GUIDE: attachments are read from
  the archive (not a temporary folder), Homebrew installs cannot be pinned, and `--doctor` also
  checks that the archive folder is writable (all four languages).
- CI: `astral-sh/setup-uv@v10` does not exist (no floating major tag), which would have failed every
  test job; tools are now installed with pip. Added a non-blocking job that runs the media tests with
  a real ffmpeg on Linux.

### Known issues
- Upstream line-cli v0.4.0: `send` to some direct chats fails with LINE error 10051 / TalkException
  86 (`sender or receiver not supported e2ee or version mismatch`). The peer key has e2eeVersion 0
  while the CLI always encrypts V2, and the real cause is hidden behind a generic "request failed".
  Nothing is delivered; the skill says so, does not retry and suggests sending from the LINE app.
  Parked; no upstream issue or PR yet.
- Upstream `getContactsV2` rejects the whole batch when LINE returns userStatus-only stubs (deleted
  accounts, non-friend group members), which breaks `chats --search` and `contacts --mid`. Worked
  around in the skill (see Fixed). Details: `references/errors.md`, "Known upstream bugs".
- media-digest: audio above a cloud adapter's upload limit (25 MB) is not split or compressed yet, so
  that adapter fails with `too_large` and the next one in the chain takes over. With `--lang auto`
  the per-language routes in `config.toml` are not applied; pass `--lang`.
