# Contributing

Bug reports and pull requests are welcome.

## Set up

```bash
git clone https://github.com/AbuCTF/Hutch.git && cd Hutch
./setup.sh     # a virtual environment in .venv with every extra, and Chrome if there is none
.venv/bin/hutch doctor
.venv/bin/python -m pytest -q
```

Tests launch a real browser (Google Chrome by default) against local servers, so they need Chrome,
and the virtual display tests need Xvfb. Nothing in the suite contacts the internet.

The hCaptcha solver and vision tests need the `vision` extra (numpy, Pillow, onnxruntime); without it
they skip, several at module level (a whole file reported as one skip). Install every runtime extra and
run with `-rs` so skips are visible:

```bash
uv pip install -e ".[all,dev,vision]"
.venv/bin/python -m pytest -q -rs
```

Deploy gate: run the whole non-live suite in a venv that has every extra the shipped code imports, with
`-rs`, and treat any skip whose reason names `numpy`, `PIL` or `onnx` as a failure -- a green run with
silent import-skips is not green (3eba1c4 shipped its solver/vision tests un-exercised this way). Confirm
the live install venv (`~/.local/share/uv/tools/hutch`) carries the same extras the runtime solver needs.

Use a dedicated gate venv that mirrors the live install (never the live tool venv). Build it once from the
worktree and reuse it every deploy:

```bash
uv venv --python 3.12 ~/.cache/hutch-gate-venv
uv pip install --python ~/.cache/hutch-gate-venv/bin/python -e ".[all,vision,dev]"
~/.cache/hutch-gate-venv/bin/python -m pytest tests/ -rs -q      # expect 0 failed, 0 missing-module skips
```

Green means 0 failed and 0 errors, and every skip is either a documented behavior skip or an
`HUTCH_LOCAL_LIVE=1` opt-in live test -- never a skip from a missing module. After the deploy, run the
offline smoke with the live tool python: `HUTCH_VISION_TRIAL=1 ~/.local/share/uv/tools/hutch/bin/python
scripts/smoke_vision_offline.py`.

## Guidelines

- Keep changes small and focused, with a test for behavior you add or fix.
- Match the existing style: no comments that restate code, plain names, standard library first.
- Do not add dependencies without a reason; runtime dependencies stay Apache-2.0 or MIT.
- Never commit credentials, cookies, real account names or details of sites you tested.
  Use `example.com` and local test servers in tests and examples.

## Commits

The subject is the version only (`v0.31.1`) and the body is a list of terse lowercase
`area: change` bullets:

```
v0.31.1

- doctor: a missing bundled chromium is not a failure when chrome is installed
- readme: install, hello world and clear_challenge
```

Versions follow semver: patch for increments, minor for new capability.

Commits carry a person's name. An AI is never the author, committer or coauthor, and no line says that one
wrote the change. `python scripts/check_commits.py origin/master..HEAD` checks your commits before you push.

## Reporting problems

Include `hutch --version`, `hutch doctor` output, your OS, and the smallest script that shows the problem.
Do not post anything that identifies the sites or accounts involved. For a security issue, email the
address on the maintainer's GitHub profile instead of opening a public issue.
