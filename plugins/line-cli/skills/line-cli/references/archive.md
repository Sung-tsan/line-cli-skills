# Local archive and sync.py

Matches line-cli v0.9.2 (checked 2026-12-31 against the v0.9.2 docs and source)

`line` keeps no message history; it serves the chat's available history in pages of at most 100
(`messages --page --json`). `sync.py` builds the history on the user's machine: it pages back from
the newest message until it reaches the archive, appends what is new, and downloads attachments
immediately because LINE expires them.

`watch.py` (see [watch.md](watch.md)) writes to the same archive live, from `line watch` events, and
runs this same sync logic for the chats that received messages.

## Contents

- Command line
- Archive layout
- When IDs change
- Moving old folders to new chat IDs: migrate_archive.py
- Replies, reactions and thread.py
- LINE emoji cache and emoji.py
- Stability for integrations
- Configuration
- What a sync does
- Attachments without a file
- Summary JSON
- Limits and heuristics
- Privacy

## Command line

```
sync.py CHAT [--name LABEL] [--types image,video,audio,file] [--max-bytes N] [--no-download]
             [--max-pages N] [--backfill] [--json]
sync.py --all [same options]
```

- `CHAT` is a chat name (resolved like `lineq.py resolve`) or a full ID (`id:` prefix allowed).
  An ambiguous name, or a lookup that was incomplete (a search failed), exits `3` with the
  candidates and syncs nothing; no match exits `4`.
- `--types` and `--max-bytes` override `download.types` and `download.max_bytes` for this run.
  `--no-download` archives text only. Do not use it just to save time: attachments then show as
  "not downloaded yet" and are lost unless a sync with downloads runs while LINE still has them
  (files about 7 days, photos and videos about 14), see "Attachments without a file".
- `--max-pages N` (default 10): history pages of 100 one run reads at most, per chat.
- `--backfill`: keep paging back past the archive until LINE reports no older history
  (`exhausted`) or `--max-pages` is reached. Without it a first sync reads one page and a later
  sync stops as soon as it reaches the newest archived message.
- `--name` labels the folder when `CHAT` is an ID. A name found by resolving, or a contact name for
  a direct chat, is used automatically. Without any name the folder is just the chat ID, or keeps
  its existing name. Group names are not in `line chats --json`, so `--all` takes them from the
  text listing of active chats (`chats --limit 0 --show-ids`); a group missing from that listing
  stays unlabeled until it is synced once by name (or with `--name`).
- `--all` reads `chats --json` and syncs each chat one after another. A chat that fails is
  reported under `failed` and the rest continue; the exit code is `1` if any chat failed.
  Output: `{"all": true, "total": N, "chats": [summary, ...], "failed": [{chat_id, error}]}`.
- Output is always one JSON document on stdout. `--json` is accepted and changes nothing.
- Exit codes: `0` ok, `1` line failed or archive not writable (`error.kind`), `2` usage, `3`
  ambiguous chat or incomplete lookup, `4` no such chat.

## Archive layout

```
<archive_root>/
|- contacts.json                      sender name cache (mid -> display name)
`- <chat name>__<chat_id>/            keyed by ID; a rename only changes the part before "__"
   |- messages.jsonl                  source of truth: one raw `line messages --json` item per line
   |- messages.md                     generated for reading; times are local to the machine
   |- state.json                      last sync time, newest message, gaps, attachments without a file
   |                                  (`failed_files`), self_mid,
   |                                  former_self_mids (only after the user's own ID changed),
   |                                  id_migrations (only after migrate_archive.py)
   `- files/                          <YYYYMMDD-HHMMSS>_<message_id>.<ext>
```

- Folder names are made safe for Windows: reserved characters and names are replaced, and the chat
  name part is capped at 60 characters (the chat ID is never shortened). When the name is unknown
  the folder is just `<chat_id>`.
- Folders are found by chat ID, matched as one whole segment (never a prefix or suffix, so a chat
  whose name looks like another chat's ID cannot be mistaken for it): the current
  `<name>__<chat_id>`, a bare `<chat_id>`, and the older `<chat_id>__<name>` layout all match, and the next sync renames them to the current layout
  (contents untouched). When no name is given and none is stored, a sync looks the name up
  (direct chats via contacts, groups and rooms via `chats --limit 0 --show-ids`, one call per
  run); if that fails the folder stays id-only, silently.
- If more than one folder matches the same chat ID (for example `<name>__<id>` plus an old
  `<id>__<name>` left by a concurrent run of older code), the next sync merges them into the
  canonical one before doing anything else: `messages.jsonl` is unioned by message ID (a decrypted
  copy beats `decryption_failed`, reactions and `possibly_unsent_at` are unioned, otherwise the
  copy from the newer sync wins), `state.json` is merged (`failed_files` unioned, a real
  attempt beating a "not tried" note, latest sync
  time, newest message recomputed, own IDs unioned), and `files/` entries are moved (same name and identical
  content keeps one, same name with different content keeps both with a `-1` suffix). The emptied
  folders are removed; a folder that still holds anything unexpected is left alone and reported
  as a warning. Idempotent.
- `messages.jsonl` holds the CLI's items unchanged plus one archive-only field,
  `possibly_unsent_at` (ISO UTC time). Deleting `messages.md` is harmless; the next sync rebuilds it.
- Reactions and decryption results of the fetched messages are refreshed. A
  readable copy is never replaced by a failed decryption.
- `messages.md`: one `## YYYY-MM-DD` section per day, one line per message
  (`- 14:03 **Sender**: text`), continuation lines indented, `Me` for the user's own messages
  (sent under the current or a former ID, see "When IDs change").
  Attachments are relative links (`[Image](files/...)`); failures read `[Image] expired ...`,
  `[Video] over 20 MiB, not downloaded`, `[File: x.zip] external link, cannot be downloaded`,
  `[Image] not downloaded yet (...)`, `[Image] not saved in time (...)`.
  Other content types read `[System event (type 18)]` or `[Unsupported content (type N)]`
  (stickers, contact cards and rich messages have their own labels); no meaning is guessed.
  Between two messages more than `render.quiet_gap_days` days apart (default 3, `0` disables) a line
  `— no messages for X days (YYYY-MM-DD → YYYY-MM-DD) —` is added; it is only a fact about the
  archive and unrelated to the possible-gap marker below.
  Reactions read `_(reactions: ❤️ love (Alice, 14:05), ...)_`: the built-in six (like, love, laugh,
  surprise, sad, angry) as emoji plus name; a LINE emoji reaction as
  `[LINE emoji <productId>/<emojiId>](https://stickershop.line-scdn.net/sticonshop/v1/sticon/<productId>/android/<emojiId>.png)`
  (link only for a 3-digit `emojiId`; pattern from a community API spec, not official LINE docs);
  anything else as `reaction (type unknown)`. The time is local, from `atMillis`. Cached images and
  labels change the LINE emoji form: see "LINE emoji cache and emoji.py".
  Markers: `(possibly unsent)` after a message, and a `> ⚠ Possible gap ...` quote between messages.
- File extensions: content type 1 `.jpg`, 2 `.mp4`, 3 `.m4a`, 14 the sanitized extension of
  `file_name` (`.bin` if none, and for `.part`, which marks a download in progress). The first bytes of the file then correct the extension for jpg,
  png, gif, webp, mp4, m4a and pdf. An existing file is never overwritten (a `-1` suffix is added).

## When IDs change

A different login channel (LINE for Chrome to LEGY) gives every chat and every sender, the user
included, a new ID; message IDs stay the same. Archived messages keep the sender IDs they were saved
with.

Archives are keyed by chat ID, so a sync under the new chat ID starts a new, separate folder. The
folder under the old ID is not continued and gets no new messages until it is re-bound to the new ID
(the ID in the folder name and `chat_id` in `state.json`), which `migrate_archive.py` does (next
section). Until then neither folder is the whole history: look for a second folder with the same chat
name and say so when reporting.

A re-bound archive holds both kinds of sender ID. Two rules keep it readable:

- A known name in `contacts.json` is never replaced by an empty one. When LINE no longer resolves an
  ID, the last name stays, the entry is marked `"stale": true`, and the ID is asked again after a week.
  If that sender wrote in the pages a sync just fetched, the name is also re-read from the chat text.
  A stale name never replaces the name a direct chat's archive already has.
- When sync or `watch.py` sees that the live `self_mid` differs from the one in `state.json`, the
  stored one moves to `former_self_mids`. `messages.md` and `thread.py` show both as `Me`. The key is
  absent when the ID never changed. It cannot be filled in afterwards if `self_mid` was already
  overwritten by an older version of this skill. Signing in with another LINE account counts as a
  change too: that account's earlier messages also read `Me`.

## Moving old folders to new chat IDs: migrate_archive.py

```
migrate_archive.py [--map OLD_ID=NEW_ID ...] [--skip OLD_ID ...] [--accept-name-only]     # dry run
migrate_archive.py --yes --plan HASH [--accept-name-only]             # apply exactly that plan
both: [--max-pages N] [--delay SECONDS] [--json]
```

**Tested against a fake `line` only, never on a real account.** Keep the backups until the user has
looked at the result.

Run it after the new login and, if possible, before the first sync of the affected chats. It only
reads from LINE (`doctor`, `whoami`, `chats`, `contacts`, `messages`) and never sends anything. It
refuses to run while `line watch` runs (exit `3`): stop `watch.py` first, also when it is only waiting
to restart, and do not run `sync.py` at the same moment. It also refuses (`config_invalid`, exit `2`)
when `config.toml` cannot be read or seems to misspell `archive_root`: it would work on the default
folder instead of the user's archive. Other settings it could not use are listed in `warnings`.

**Dry run.** Every folder whose chat ID is missing from LINE's complete chat list is an orphan. Only
`_line_emoji` and `_id_migration` are skipped; other names that start with `_` can be chats. The chat's
stored name is looked up (exact, unique, both searches complete, same chat type), then the history LINE
serves for the chat found is compared with the archive. No chat folder is changed; the plan is saved
in `_id_migration/`. The output lists each orphan once:

| Group | Meaning |
|---|---|
| `ready` | Will be applied with this `plan`. `evidence` is `proven`, or `name_only` with `--accept-name-only` |
| `name_only` | Name and type match, but no shared message was possible. `reason`: `no_history_served`, `served_history_starts_after_archive`, `archive_has_no_dated_message` or `shares_messages_with_a_name_only_archive`. Not applied without the flag |
| `needs_user` | `ambiguous`, `inexact`, `incomplete` (try again later), `no_name`, `type_mismatch`, `duplicate_source`, `duplicate_target`, `target_taken`, `contradiction`, `doubtful_match`, `not_reached` (raise `--max-pages`), `unproven_map`, `unreadable_lines` |
| `not_found` | A complete lookup found no such chat, or no ID changed since the folder was saved: its stored account ID is the one signed in now, it has no `former_self_mids`, and its chat ID has the format of the chat found. A same-named chat is then another one. Probably left; the folder stays readable as it is |
| `skipped` | Left out with `--skip` |
| `failed` | LINE or the folder could not be read (`lookup_error`, `read_failed`, `unreadable`) |

- `proven`: at least one archived message ID with the same `created_time` is in the served history, or
  in the folder a sync already made for the new ID (unless that folder was itself bound by name only). A
  sync that ends with `gap_possible: false` is **not** such proof.
- `contradiction`, never applied, whatever flags are given: a message ID that is in the archive with
  another `created_time`, or with another readable text (SHA-256 of content type and text; senders and
  copies that could not be decrypted are ignored); or served history that reaches back into the
  archived period without one shared message.
- `doubtful_match`, not covered by `--accept-name-only`: LINE serves messages from more than 10
  minutes before the last sync that this archive lacks, though that sync should have saved them.
  Closer to the sync it is only a warning, because this computer's clock may differ from LINE's.
- A folder that was synced once more under its **old** chat ID after the new login (the first sync of
  `watch.py` does that) already carries the new account ID. It is judged like any other, with a warning
  that this can no longer be told apart from a chat the user left: ask the user about it. That sync
  could not save the chat's new messages, so `doubtful_match` ignores its time and `unknown_history`
  starts at the newest archived message, when the two chat IDs differ in format.
- A new channel may serve only the last days of a chat, or nothing for a quiet one, so `name_only` is
  common. A same-named different chat cannot be excluded then: the user has to recognise the pair. `--skip OLD_ID` (dry run only, repeatable) leaves out the pairs the
  user did not recognise, so that `--accept-name-only` covers only the others.
- `--map OLD_ID=NEW_ID` (dry run only, repeatable) gives the chat when the name is missing, changed or
  ambiguous, or picks one of several folders with the same name (`duplicate_target`; the others stay
  blocked). It replaces the name lookup only: such a row must still be `proven`.
- When `state.json` has no name, the folder name is used (`name_from: "folder"`). If it contains `_` or
  is cut at 60 characters it may not be the real name: such a row is `proven` or `no_name`, never
  `name_only`.
- `unknown_history` `{from, to}` (UTC): messages written between the last sync and the oldest message
  LINE still serves are in neither place; `to: null` means that LINE serves none at all. **No later
  sync reports this hole** (exhausted history is not a gap for `sync.py`), so tell the user.
- Also listed: `unrecognized` folders (no chat ID in the name), `unfinished_plans`, and
  `config_references` (old IDs in `watch.vip_chats` / `watch.archive_chats`; the user has to change
  them, `config.toml` is never edited).

**Apply.** First everything is compared with the plan: if a folder changed, nothing is applied (exit
`3`). Then, folder by folder, the evidence is read again (a `name_only` folder whose `reason` or warnings
changed since the dry run is `unproven`: the user accepted another situation), a backup is made, the
folders are compared with the plan once more, and the folder is renamed
to `<name>__<new id>`, or merged into the folder a sync already created for the new ID (same lossless
merge as above). `state.json` gets the new `chat_id`, the current `self_mid` (the old one moves to
`former_self_mids`), the name (not one taken from the folder name), the hole as an entry in `gaps`, and `id_migrations` (`old_id`, `evidence`,
`unknown_history`, `plan`, `migrated_at`). Messages keep their old sender IDs. `messages.md` shows the
hole as a gap marker once the message at `to` is archived; a hole with `to: null` is never shown
there, so telling the user now is the only notice. The evidence is read with at least the
`--max-pages` of the dry run. Results per folder: `migrated`, `already_done`, `unproven`,
`changed_since_plan`, `failed` (not migrated, or the journal could not be written), `rolled_back`,
`rollback_failed`, `not_attempted`.

- Afterwards sync every ID in `sync_next` by ID, with `--backfill` where `needs_backfill` is true (a
  merge left a hole that LINE can still fill). Do not use `--all`: it also archives other chats.
- A local failure puts that folder back. After a crash, run the same `--yes --plan` command again: it
  finishes the folder from its current content, messages synced since then included. Rolling back only
  moves folders (`moved_aside`); it never overwrites or deletes one, and messages, gaps and failed
  downloads recorded since the backup are put into the live folder too (attachments downloaded since
  then are only in `moved_aside`). Do not delete the backup of an unfinished run: without its list of
  message IDs the folder cannot be checked and stays `rollback_failed`.
- Running a finished plan again changes nothing (exit `0`).

`_id_migration/` (mode 0700, JSON files 0600; private like the archive) holds `plan-<HASH>.json`, the
journal `run-<HASH>.json`, `id_map.json` (old to new chat IDs with their evidence) and
`backup-<HASH>/` (`state.json` for a rename, plus `messages.jsonl` when it has unreadable lines, because the next
sync drops those; both complete folders for a merge). Nothing there is
deleted automatically; the user may delete the backups once satisfied. There is no undo command.

Exit codes: `0` dry run: only `ready` or `not_found` folders, or none; apply: all done. `1` LINE or
the archive could not be read (an unreadable `archive_root` is an error, never "no orphans"), or a
folder failed. `2` usage or invalid `config.toml`. `3` needs the user.

## Replies, reactions and thread.py

- A reply is a message whose `reply_to` field holds the ID of the message it answers
  (`messages.md` shows `in reply to Name: "..."`). Reactions are stored on the message that was
  reacted to, in its `reactions` array (`fromUserMid`, `reactionType`, `atMillis`), and are refreshed
  while that message is inside the range a later sync fetches (at least the latest 100 messages).
- "Who replied to / reacted to message X" therefore means: find X, then collect the messages whose
  `reply_to` equals X's ID and read X's `reactions`. Only messages in the archive can be found.
- `thread.py` does exactly that, offline:

```
thread.py CHAT_DIR_OR_ID --message ID [--depth N]
thread.py CHAT_DIR_OR_ID --text SUBSTRING [--from NAME] [--depth N]
```

  `CHAT_DIR_OR_ID` is an archive folder or a full chat ID (looked up under `archive_root`). `--text`
  is a case-insensitive substring of the message text; `--from` narrows it by sender name. Output:
  `{target: {id, time, sender, first_line}, replies: [{id, time, sender, text_first_line}],
  reactions: [{type_label, sender, time}]}`; with `--depth N` greater than 1 each reply also has a
  `replies` list. Times are local `YYYY-MM-DD HH:MM`; sender names come from `contacts.json`
  (a short ID when unknown). Exit codes: `0` ok, `1` archive unreadable, `2` usage, `3` several
  messages match (`candidates` lists them), `4` no archive or no match.

## LINE emoji cache and emoji.py

Built-in reactions (like, love, laugh, surprise, sad, angry) are six fixed emoji. Other reactions are
LINE emoji (`reactionType.paidReactionType`: `productId` + `emojiId`). Sync caches their images once,
shared by all chats:

```
<archive_root>/_line_emoji/
|- index.json                 per emoji "<productId>/<emojiId>": file, label, last_attempt, error
`- <productId>/<emojiId>.png
```

- The image comes from `https://stickershop.line-scdn.net/sticonshop/v1/sticon/<productId>/android/<emojiId>.png`,
  an **unofficial** pattern from a community API spec. It is fetched only for a safe `productId`
  (letters, digits, `_`, `-`) and a 3-digit `emojiId`, with a 10 s timeout, at most 1 MiB, and the
  PNG signature is checked. Animated sticons are untested.
- An emoji already cached is never downloaded again, so the archive grows only by unique emoji, not
  per use. A failed download is recorded in `index.json` (`last_attempt`, `error`) and not retried for
  7 days. `download.line_emoji = false` (or `--no-download`) switches downloading off.
- `messages.md` writes a LINE emoji reaction as a link to the **local** file
  (`../_line_emoji/<productId>/<emojiId>.png`); with a label it reads `LINE emoji "OK hand"`. When the
  image is not cached it falls back to the remote URL, and an unlabelled cached one reads
  `LINE emoji <productId>/<emojiId>`.
- Labels are short text kept in `index.json`: `emoji.py list [--unlabeled]` shows cached emoji with
  their absolute image path, `emoji.py label PRODUCT_ID/EMOJI_ID "OK hand"` saves one (an empty text
  removes it; at most 40 characters, brackets and quotes are dropped). Exit `4`: unknown emoji. A new
  label shows in `messages.md` after the next sync of a chat that uses it.
- Sticker **messages** (content type 7) are shown as unsupported content: line-cli does not say which
  sticker was sent.

## Stability for integrations

Other tools may build on the archive. These parts are stable:

1. **`sync.py` command line and summary JSON.** The options and the fields `chat_id`, `archive_dir`,
   `messages_md`, `new_messages`, `new_messages_from_line`, `new_files`, `failed_files`,
   `missing_files`, `gap_possible` and `warnings` (and the other fields listed under "Summary JSON", including `gap`) are not renamed or
   removed. Changes are additive only; anything else is marked **BREAKING** in `CHANGELOG.md`.
2. **Chat folders** are `<name>__<chat_id>` (or just `<chat_id>` when the name is unknown) and hold
   `messages.jsonl`; attachments are `files/<YYYYMMDD-HHMMSS>_<message_id>.<ext>`.
3. **Other entries in `archive_root` are not chats.** The directories that are not chats are
   `_line_emoji/` and `_id_migration/`; any later one will also start with `_` and never end with
   `__<chat_id>`. Files live at the root (for
   example `contacts.json`, the name cache: `{"schema": 1, "names": {"<mid>": {"name": "...", "ts": ms}}}`).
   Skip a directory unless its name is a chat ID or ends with `__<chat_id>`. Do not skip every name
   that starts with `_`: a chat's own name can start that way (`_Family__<chat_id>`).
4. **Read `messages.jsonl`, not `messages.md`.** `messages.md` is for people and its line format may
   change. Integrations should use `messages.jsonl` (`reply_to`, `reactions`, `created_time`, ...) and
   `contacts.json` for names.

## Configuration

Precedence for the archive location, highest first:

1. Environment variable `LINE_SKILL_ARCHIVE`.
2. `archive_root` in `config.toml` (a relative path is relative to the config file).
3. Default: Windows `%LOCALAPPDATA%\line-skill\archive`, macOS
   `~/Library/Application Support/line-skill/archive`, Linux `$XDG_DATA_HOME/line-skill/archive`
   (`~/.local/share/line-skill/archive`).

`config.toml` lives in `%APPDATA%\line-skill\` on Windows and `$XDG_CONFIG_HOME/line-skill/`
(`~/.config/line-skill/`) elsewhere:

```toml
line_path = "/opt/fork/line"                  # optional: use this `line` (a file, or a folder holding it)
archive_root = "D:/somewhere/line-personal"
[download]
types = ["image", "video", "audio", "file"]   # attachment types downloaded automatically
max_bytes = 20971520                          # larger attachments are only marked in messages.md
line_emoji = true                             # cache LINE emoji reaction images once (see above)
[render]
quiet_gap_days = 3                            # messages.md notes silences longer than this; 0 = off
[watch]
vip_chats = ["Alice", "Project Team"]         # watch.py shows a toast for new incoming messages here
archive_chats = ["Family"]                    # watch.py may also archive these (besides archived chats)
[attachments]
allowed_dirs = ["D:/outbox"]                  # optional: files are only sent from here
```

`attachments.allowed_dirs` is described in [safety.md](safety.md) ("Local files as attachments").

`watch.vip_chats` and `watch.archive_chats` hold chat names or full chat IDs (never secrets); see
[watch.md](watch.md). Without `archive_chats`, `watch.py` stores only chats that already have an
archive folder.

`max_bytes` cannot raise the CLI's default 20 MiB limit (the archive never passes `--max-size`);
it can only lower it. A file over the limit is
removed again after download and recorded as `too_large`; raising the limit later retries it while
LINE still has it.

## What a sync does

1. `messages CHAT --page --json --limit 100`, then the next older page with `--cursor` until a
   page reaches the newest archived message (by ID or time), LINE reports `exhausted`, or
   `--max-pages` pages were read (with `--backfill`: until exhausted or `--max-pages`). An older
   page that fails stops paging with a warning and keeps what was read. Then `contacts --mid ...`
   for unknown senders (cached for a week) and `whoami` to recognise the user's own messages.
   If `contacts --mid` cannot name a sender (typical for non-friend group members), one extra
   `messages CHAT --limit 100 --show-ids` (text) call maps message IDs to display names; they are
   stored in `contacts.json` like any other name. `--all` also names folders of active chats from
   `chats --limit 0 --show-ids`.
2. Merge by message ID: new IDs are appended, known IDs refreshed. Nothing is ever deleted. From
   just before that until the run is finished, `unreported` in `state.json` holds the IDs of the new
   messages: if the process is killed, the next sync counts them in `new_messages`.
   A sync or `watch.py` step that did not add them leaves them there.
3. Rewrite `messages.md` and `state.json` (atomically: temp file, then rename) if there is anything to
   download, because downloads can take minutes.
4. Download the attachments of the new messages whose type is allowed, then catch up on those that
   earlier syncs left out (next section).
   Permanent failures (`expired`, `external`, `too_large`) are recorded in `state.json` and not
   retried; transient ones (for example `processing`, network) are tried again by later syncs. A login
   or storage problem stops the downloads; what is left is noted as `stopped`, not as failed. So does
   a file that cannot be written (`archive_unwritable`: disk full, no permission); the summary still
   comes, with a warning.
5. Rewrite both files again, from what is on disk then. A chat folder that the user deleted during the
   downloads is not created again.

Video and audio are not transcribed during sync; use `media-digest` on a single file when needed.

## Attachments without a file

LINE serves about the last 14 days of a chat, and `line download` finds a message only there, and only
within the newest 1000 messages. Generic files (content type 14: PDF, ZIP, documents) expire sooner,
after about 7 days, although the message is still served (`expired`); photos and videos last about as
long as the message; for audio this is assumed. All of this is observed, not promised by LINE. After
that an attachment cannot be saved any more, so sync a busy chat with documents at least every few
days.

- Every sync leaves a record in `failed_files` of `state.json` for each archived attachment that has
  no file, whether or not it was in the fetched pages. Besides the failures of real attempts, `reason`
  can be: `no_download`, `type_excluded` (`download.types`, or `--types`: then with `this_run_only`),
  `stopped` (a login, storage or disk problem ended the downloads), `queued` (over the limit below, or an
  outage) or `aged_out` (never saved, more than 15 days old: 14 plus a day of margin). `was` keeps
  the reason of an earlier real attempt or, once it is too late, why it had not been tried. `tries`
  counts the failed attempts. Archives written by older versions, which kept no such record, are
  covered: the missing file is what counts.
- **Catch-up**: an ordinary sync also downloads attachments that earlier syncs left out, while they
  are at most 15 days old, whether or not they are in the pages it just read: at most 20 older ones
  (archived by an earlier sync) per chat; those of new messages always come first and are not limited.
  With `--all` it runs once, after all chats, for at most 100 attachments. The first to expire comes
  first (7 days for files, 14 for the rest), whichever chat it is in; then the ones that failed before;
  last those that LINE has probably dropped (files over 7 days old, and the day of margin). They get
  their one attempt all the same. No new download starts after 60 seconds per chat or 300 per run.
  `--no-download`, the types and the size limit apply as usual. Nothing is asked for when LINE
  returned no message at all for the chat, or when the message is marked possibly unsent.
- A failure of one attachment does not end the catch-up. A login, storage or disk problem, a network
  error, `busy`, or three unexplained errors or timeouts in a row do. When that happens to the
  attachments of new messages, there is no catch-up either, unless `--all` synced another chat after it.
- An attachment that keeps failing (`processing`, `error`, `timeout`, ...) is tried again by the next
  sync, then after 6, 12, 24 and 48 hours. Network errors and `busy` do not count. `interrupted` does:
  it is noted before each download and stays when the process is killed during it, so the next sync
  tries the others first.
- `undecryptable` (this login has no key for it, or the data is damaged) is final after two such
  answers (`undecryptable_tries`; interrupted downloads and other errors do not count),
  `message_not_found` and `lookup_incomplete` (more than 1000 newer messages) after one, unless the
  message is in the pages just read. A lookup that only ran out of time is tried again.
- `watch.py` keeps the records when it re-renders a chat, adds missing ones at its next full sync, and
  does the catch-up in small steps (watch.md).

## Summary JSON

`chat`, `chat_id`, `archive_dir`, `messages_md`, `new_messages`, `new_messages_from_line` (first
`messages.md` line of the new messages, `null` if none), `total_messages`, `pages` (history pages
read), `new_files[]`
(`message_id`, `type`, `path`, `file`, `bytes`), `failed_files[]` (`message_id`, `type`, `reason`,
`kind`, `message`; only attempts made in this run, catch-up included), `missing_files` (see below),
`possibly_unsent[]` (`message_id`,
`created_time`, `from`, `excerpt`; newly detected in this run), `gap_possible`, `gap` (`null`, or
`{after_id, before_id, from, to}` with the missing range as UTC ISO times; detected in this run),
`warnings[]`.
`archive_dir` is `null` for a chat with no messages (nothing is created for it).

`new_messages` includes those of an earlier sync that was killed before it could report them.
`new_files[]` also holds older attachments fetched by the catch-up, so it can be non-empty with
`new_messages: 0`. `missing_files` is about the whole chat, not only this run:

- `count`: attachments without a file that a later sync can still fetch; `reasons`: the same split by
  reason (`{"no_download": 3, "queued": 2}`, or the reason of a failed attempt that will be repeated);
  `oldest`: the time of the oldest one (UTC), or `null`. A newer file can be lost before an older photo.
- `lost`: attachments that were never saved and can no longer be fetched. Only a number, never a
  warning. `external` ones, and `too_large` ones while the size limit is not raised above the recorded
  one, are in neither number. Nor are those of a type that `config.toml` switches off, once they are
  too old.
- A warning says how many attachments this run did not even try although the settings in
  `config.toml` want them (`--no-download`, `--types`, an error, or the limit), when the oldest of
  them was sent, and what to do. Those that only wait for their next attempt are not in it.

## Limits and heuristics

- A first sync reads only the latest 100 messages unless `--backfill` is given. LINE serves only
  the history still available to this client: neither full history nor a fixed retention period
  is guaranteed, and some old encrypted messages may be unreadable.
- Attachments: 20 MiB each (the CLI's default; the archive never uses `--max-size`); expired ones
  and encrypted ones stored behind external URLs cannot be downloaded.
- **Gap**: paging stopped before it reached the archive (`--max-pages` was reached, or an older
  page failed) while LINE still had older history, so messages in between were not fetched:
  `gap_possible: true`, a gap marker in `messages.md`, an entry in `state.json`, and `gap` in the
  summary with the time range (`from` = the newest archived message, `to` = the oldest one
  returned). The warning says which cause. Sync again, with a higher `--max-pages` if it was the
  page limit; the fetched messages fill the hole, but the marker already written stays in
  `messages.md`. When LINE reports `exhausted` no gap is flagged (there is nothing older to fetch).
- **Possibly unsent** (a guess): an archived message whose time lies inside the fetched range but
  which is missing from it. It may also be a message LINE could not return. The message is kept
  and marked, and the mark disappears if it shows up again. Only messages archived before the
  unsend can be detected, and exact unsend events are not available from the CLI.
- Only chats the personal account has joined are visible; this is not the OA chat list.
- Two syncs of the same chat at the same moment are not supported, and neither is `sync.py` for
  a chat while `watch.py` is writing to the archive (`watch.py` appends to `messages.jsonl` too).

## Privacy

The archive contains private conversations. It lives outside the plugin directory, by default in
the user's profile. Never put it in a git repository or share it; `sync.py` warns (in `warnings`)
when `archive_root` is inside one. Never send archive content to third-party services, and do not
paste it into places the user did not ask for. `contacts.json` also holds the names of contacts.
