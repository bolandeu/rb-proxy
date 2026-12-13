# Proxy Manager

Unified proxy registry, health checker, rotator, and multi-provider API wrapper (Proxy6, MobileProxy.space, manual/VPS)

## Development

```bash
uv sync
uv run proxy --help
uv run pytest --snapshot-update  # after changing a command's help; review tests/snapshots/help/
```

`pytest` fails below the coverage floor in `pyproject.toml`; `ruff` includes
the security (`S`) rules; the gate also scans the git history for committed
secrets when `gitleaks` is installed (`brew install gitleaks`) and `uv.lock`
for known vulnerabilities when `osv-scanner` is installed (`brew install
osv-scanner`), and says it skipped a scan otherwise. The gate is local and it
is the only gate: run the `[publish] gate_command` of
`.agents/antagor/antagor.toml` (`gate check`) before every commit.

## Release

The version is the git tag (`vX.Y.Z`) — `pyproject.toml` has no `version =`.
Work and releases go through Antagor.

## Install

**On this machine, from a local checkout:**

```bash
uv tool install .
```

**On any other machine (any OS), once this repo is pushed to GitHub — no
PyPI publish needed:**

```bash
uv tool install "rb-proxy @ git+https://github.com/<owner>/<repo>.git@vX.Y.Z"
```

Replace `vX.Y.Z` with the latest release tag (never install a branch). This is also how an AI agent
bootstraps this CLI on a fresh machine/sandbox where it isn't installed
yet — see `src/rb_proxy/data/SKILL.md`.

**Private repo?** The command above is unchanged — `uv` runs git under the
hood, so it authenticates the same way `git clone` does. On a machine
where the install is refused with an auth error, do one of these once:

```bash
gh auth login          # interactive login also sets up git's credential helper
gh auth setup-git      # only needed if gh was logged in with --with-token / in CI
```

or use the SSH form instead of HTTPS:

```bash
uv tool install "rb-proxy @ git+ssh://git@github.com/<owner>/<repo>.git@vX.Y.Z"
```

**Update** an installed copy to the latest commit:

```bash
uv tool upgrade rb-proxy
```

After install, the command `proxy` is available globally, on
macOS, Linux and Windows alike (no shelling out, no hardcoded POSIX paths).

To pick up later architecture changes from the `cli-generator` template
itself, run `copier update` in this repo (requires this repo and the
template to both be git repos).

## Architecture

This project follows a fixed CLI architecture:

- `src/rb_proxy/commands/` — argument parsing only, no business logic.
- `src/rb_proxy/core/` — the real logic and the errors.
- `src/rb_proxy/providers/` — external APIs/integrations.
- `src/rb_proxy/credentials/` — secrets via the OS keychain (`keyring`)
  and environment variables. Secrets never live in a project file.
- `src/rb_proxy/output/` — human (`rich`) and `--json` rendering.

Run `proxy doctor` to check what the CLI needs to run, and
`proxy --help` for the full command surface. Every command supports
`--json` for machine/agent consumption; errors are structured (`error.code`,
fixed exit codes, `error.action` telling you what to do next) and go to
stderr in human mode, so stdout is always safe to pipe.

See `src/rb_proxy/data/SKILL.md` for the agent-facing usage guide
bundled with this package — install it into an AI tool with
`proxy skill install`, or get it as plain text with
`proxy --ai` (works even without file access).
