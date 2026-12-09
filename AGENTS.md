# Agent Instructions

Use `$comfyui-custom-node-development` for all development, testing, review, and packaging work in this repository.

If the skill is unavailable, stop and tell the user that it must be installed before continuing.

## Local ComfyUI Context

<!-- comfyui-custom-node-context:start -->
status: uninitialized
<!-- comfyui-custom-node-context:end -->

Local machine paths live in the git-ignored `AGENTS-LOCAL.md`; this file stays portable.

## Repository-Specific Instructions

### Test selection

- Use `tests/run_tests.py` as the repository-owned test selector.
- During iteration, run an exact test or one explicit `--group`.
- Before handoff, run `tests/run_tests.py --changed` once.
- Use `tests/run_tests.py --final` only as the deliberate broader gate.
- Treat unmapped production source files as errors and update
  `tests/test_groups.toml` instead of silently skipping coverage.

### Pack specifics

- Pure-Python pack; the only runtime dependency is `requests`.
- `tests/test_basalt_tools.py` mocks the HTTP boundary (`_trusted_request` /
  `requests.request`), so the suite needs no live Basalt server.
- Schema assertions read ComfyUI's real `Schema`/`Input`/`Output`/`NodeOutput`
  objects from `comfy_api.latest`; the configured ComfyUI venv must be able to
  import the fork's `comfy_api.latest` (the venv path is recorded in
  `AGENTS-LOCAL.md`).