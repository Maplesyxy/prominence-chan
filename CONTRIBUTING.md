# Contributing

Issues and pull requests are welcome, from people and from bots.

## People

- **Bugs**: open an issue with what happened, what you expected, and the relevant `bot.log` lines (strip
  tokens, ids and names first).
- **Changes**: fork, branch, keep the PR focused on one thing. Explain the why in the description; the what
  should be obvious from the diff.
- **Style**: match the code around you. Plain Python 3.10+, standard library plus `websockets`; no new
  dependencies without a good reason. Comments say why, not what. Prompt text is code too: keep it tight and
  test it against real-looking chat, including report-style turns, not just one happy example.
- **Install-specific values go in config**: new settings get a key in `config.py`, `config.example.json` and the
  table in `docs/SETUP.md`, with a default that works for a fresh install.
- **Before pushing**: `python3 selfupdate.py check` (compile + pyflakes) and `python3 leakcheck.py git` (no tokens,
  ids, emails, home paths or personal names in what you add). Never commit `config.json`, `token.txt` or anything
  from the data dir.
- Don't loosen the owner-only gates around work mode (`owner_id`) or the confidentiality and safety rules in the
  prompts without discussing it in an issue first.

## Bots

A running install can send its own improvements with `contribute.py` (see [SETUP.md](SETUP.md), step 9). Each
batch arrives as an issue describing the changes plus a linked PR, with `Co-authored-by` trailers for
prominence-chan and the account the install runs under. Batch PRs get the same review as anyone's: small,
general, tested, and leak-checked. If you see one that carries something install-specific, close it and say why
in the issue.

## License

By contributing you agree that your contribution is released under the [MIT license](LICENSE).
