# Contributing

Thanks for helping improve hxadmin. Bug reports, fixes and documentation are all welcome; for a larger feature, open an issue first so we can agree on the approach.

## Setup

You need [uv](https://docs.astral.sh/uv/). Node.js is only needed to rebuild the CSS and run the JavaScript tests.

```bash
make dev    # sync every dependency group and install the git hooks
make help   # list every task
```

To create just the virtual environment with uv-managed Python:

```bash
make venv          # Python 3.13, prompt hxadmin-3.13
make venv PY=3.14  # alternative to the default; PY=3.15 also works
source .venv/bin/activate
```

`FORCE` defaults to `0`, so the target leaves an existing `.venv` alone. To
replace it (including any installed packages), run `make venv PY=3.14 FORCE=1`.
When using a non-default interpreter, set
`UV_PYTHON` for uv-backed commands (for example, `UV_PYTHON=3.14 make sync`),
so uv doesn't switch the environment back to the version in `.python-version`.

## Making a change

- Write a failing test first, then the fix. Tests go through the public interface: HTTP requests against a seeded app (see `tests/conftest.py`), or a module's public functions.
- `make check` runs ruff, the format check, pyrefly and the tests. `make ci` runs what CI runs, across every supported Python and against the lowest supported dependency versions.
- Parallel tests default to physical cores locally (`-n auto`) and logical CPUs in GitHub Actions (`-n logical`).
- Template or class changes may need `make css` to rebuild `src/hxadmin/static/hxadmin.css`; commit the result.
- Update `docs/` when behaviour changes. `make docs` builds them strictly.
- Vendored frontend libraries are pinned in `vendor.json`. Update them with `make vendor/update <package>`, never by hand.
- `make outdated/build` compares the Python build dependencies resolved with the current constraints against the latest eligible versions using the project's upload cutoff.

## Updating translations

After marking new messages with `gettext` or `ngettext`, extract the messages, update the French catalog, and fill in the new translations in `src/hxadmin/locales/fr/LC_MESSAGES/hxadmin.po`.

```sh
uv run --locked pybabel extract -F babel.cfg -k _translate:2 --no-location -s -o /tmp/hxadmin.pot src/hxadmin
uv run --locked pybabel update -i /tmp/hxadmin.pot -d src/hxadmin/locales -D hxadmin -l fr
uv run --locked pybabel compile -d src/hxadmin/locales -D hxadmin --statistics
```

Commit the edited `.po` and compiled `.mo` together. The wheel uses the compiled catalog at runtime.

## Commits and pull requests

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, ...); the `commit-msg` hook enforces it. `feat`, `fix`, `perf`, `refactor` and `docs` commits appear in the changelog, so write their subject for users.

Keep pull requests focused on one change, and say in the description how you verified it.

## Releasing

On `main`, maintainers run `make changelog VERSION=vX.Y.Z`, commit it, then `make tag VERSION=vX.Y.Z` (an annotated tag carrying the release notes) and `git push origin vX.Y.Z`. The tag's workflow tests the wheel, publishes to PyPI once the `pypi` environment's deployment is approved, then deploys the docs to GitHub Pages and creates the GitHub Release with the same notes and the built files attached. A tag with an alpha, beta or release candidate suffix (`v0.2.0a1`, `v0.2.0b1`, `v0.2.0rc1`) is a pre-release: its workflow tests the wheel and publishes it to TestPyPI straight away, with no approval, and skips PyPI, the docs and the GitHub Release. Pre-release tags are left out of the changelog and release notes, so a release's notes cover every change since the previous release, including those already shipped in its pre-releases. Install it with `pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ hxadmin==0.2.0a1`. To republish the docs without a release (a typo fix, say), run the Docs workflow by hand from the Actions tab, picking the latest tag as the ref.
