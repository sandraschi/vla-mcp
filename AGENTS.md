# vla-mcp Agent Context

FastMCP 3.2 VLA bridge (v0.4.0b1): Wall-OSS-0.5, WALL-WM, DMuon, X-VLA (0.9B), SmolVLA (450M), pi0.5-FAST, Isaac GR00T N1.5, HF weights, event joints, and bimanual targets (`saschibot`, `nori_a3`, `isaac_twin`, `raspbot`, `boomy`).

## Quick ref

```powershell
uv sync --extra dev
uv run pytest tests -q
just serve    # :11024
just web      # :11025
.\start.bat
```

GitHub: https://github.com/sandraschi/vla-mcp

## Phase 2 tools

| Tool | New ops |
|------|---------|
| vla_weights | list_models, download, local_status |
| vla_events | segment, vocab |
| vla_dataset | segment_telemetry, export_numpy_shard |
| vla_training | launch_co_train, job_status, stop_job |
| vla_fleet | call_peer |
| vla_pipeline_liveness | stale loops + fleet peer probes (read-only) |
| vla_diary | log (repo_fix/tool_install/blooper/decision/note), list, get, delete (confirm=True), news, status, summary |

## Notebooks (vla_diary)

- SQLite at `{VLA_DATASET_ROOT}/notebooks/notebooks.sqlite3` (WAL, 500/notebook cap)
- **Agents MUST log dev work at session end**: `vla_diary(operation="log", ...)` —
  tags carry `repo:{name}`, `metrics` carries gate evidence (tests_passed, build_ok)
- News digest pulls aiwatcher `/api/items` — needs `VLA_AIWATCHER_BASE_URL`
- REST: `/api/v1/notebooks` (dashboard cards + `/notebooks` page)

DMuon launch requires `confirm=True`. HF download needs valid repo ids + optional HF token.

## Docs

README.md (user) · INSTALL.md · docs/TOOLS.md · docs/CONFIGURATION.md


## Fleet rules: line endings and branches

- Line endings are LF only (UTF-8, no BOM); only `.bat` and `.cmd` keep CRLF. The repo's
  `.gitattributes` (`* text=auto eol=lf`) and `.editorconfig` enforce this; do not remove or
  loosen them. If a tool wrote CRLF, convert your own files back to LF before committing, and
  never commit a whole-file line-ending diff.
- One trunk: work on the default branch. Do not leave `agent/*`, feature or WIP branches behind.
  If a risky change needs isolation, use a short-lived branch or worktree, rebase it onto the
  trunk, merge it and delete it before you finish.
- Before pushing, `git fetch` and rebase onto the remote trunk. Never force-push the trunk.
- Full rules: `mcp-central-docs/templates/agent_kit/AGENTS.md` and
  `mcp-central-docs/standards/GIT_AND_GITHUB.md`.
