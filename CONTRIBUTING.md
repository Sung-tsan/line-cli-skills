# Contributing

## The docs rule

Every change that alters behavior (`plugins/**/scripts`, `SKILL.md`, `references/`, config
format) must update the user documentation **in the same commit/PR**:

- `README.md`, `README.zh-TW.md`, `README.ja.md`, `README.th.md`
- `docs/GUIDE.md`, `docs/GUIDE.zh-TW.md`, `docs/GUIDE.ja.md`, `docs/GUIDE.th.md`
- `CHANGELOG.md` under `Unreleased`

Keep the `##` section structure identical across languages. CI (`docs-sync` job and
`tests/test_docs.py`) enforces this. If a change truly needs no docs, a maintainer can add the
`no-docs` label to the PR.

## Conventions

- Commit with your own name and your GitHub noreply address, never someone else's. `author` in
  `plugin.json` stays Tim Liu, the original author.
- SKILL.md and references are English. Python is stdlib-only, 3.11+.
- Never commit private chat data, archives, `*.digest/` output or secrets.

## About this fork

This repository is a fork of [timliudev/line-cli-skills](https://github.com/timliudev/line-cli-skills).
Changes here are not sent to the original project automatically. If a problem also happens with the
original version, please consider reporting it there as well.

## Sending a change

1. Fork this repository and make your change on a branch.
2. Run the checks below. Set `LINE_CLI_READ_ONLY=1`, so an installed `line` refuses to change anything
   even if a test ever reached it: `LINE_CLI_READ_ONLY=1 python -m pytest -q`.
3. Open a pull request against `main` and say what you tested, and on which system.

To report a problem or suggest an idea without a change of your own, open an [issue](https://github.com/Sung-tsan/line-cli-skills/issues). Say which
system, which `line` version and which plugin version you use.
Never include chat content, account names, chat IDs or login data in an issue or a pull request.

## Definition of done

- [ ] `python -m pytest -q` passes (with `LINE_CLI_READ_ONLY=1`)
- [ ] `ruff check .` passes
- [ ] `claude plugin validate . --strict` passes (and each `plugins/*` dir)
- [ ] README + GUIDE updated in all four languages (en, zh-TW, ja, th)
- [ ] CHANGELOG `Unreleased` entry added
- [ ] `references/commands.md` version note updated if the supported line-cli version changed
- [ ] No private data, secrets or foreign emails in the diff
