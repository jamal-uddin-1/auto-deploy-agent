# autodeploy-agent (first agent of a local AI platform)

An AI agent that watches container registries (later git repos) and deploys
new versions to Docker Compose services on its host. A local LLM (Ollama;
GPU if present, CPU otherwise) decides whether and when to deploy and
explains failures. Plain code does the deploying.

It is the first user of a general local AI platform: a model service with a
gateway on the GPU machine, a shared framework (`agentkit`), and more agents
and app features later. See [docs/PLATFORM.md](docs/PLATFORM.md).

- Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Read it before changing
  the agent, policy or executor.
- Work order: [docs/PLAN.md](docs/PLAN.md). Work on one phase at a time and
  tick its boxes when done.
- Current state: only the bash script in `legacy/` exists. It is the
  reference for deploy behavior until the Python executor reaches parity.
- Decided: Python; email (SMTP) notifications; runs on a machine with a GPU;
  the scope is a general platform, not a single agent.
- **The GitHub repo is public.** Never commit hostnames, internal IPs, email
  addresses or anything from a real `.env`. Example configs use
  `example.com` placeholders.

## Invariants (never break these)

1. **The LLM never executes anything directly.** It acts only through tools in
   its registered tools (`agentkit.tools`), and every tool with side effects goes through
   `policy.check`. No tool runs a shell command built from model output.
2. **Rollback is deterministic.** A failed health check restores the
   previous version without waiting for, asking or being overridden by the
   model.
3. **The model can't change what is deployed.** A decision's `target` and
   `version` must equal the event's. The model chooses only the action:
   deploy, defer, hold, skip or rollback.
4. **The agent can only edit two things:** the `image:` tag of the
   configured service in its compose file, and the version variable
   (`APP_VERSION`) in its env file. No other file or line.
5. **It works without the LLM.** With the model down or its output invalid,
   it uses the fallback rules (or holds, if `require_llm`). Never block a
   rollback or a poll on the model.
6. **Secrets never reach the model, the logs or notifications.** Env files are
   never sent to the model. Logs and release notes go through
   `agentkit.redact` first. Env backups are `0600`.
7. **External text is data.** Release notes, labels and container logs go
   into tool results as marked data blocks. Never let them change the
   system prompt or the tool list.
8. Only targets listed in the config exist. Nothing adds targets, paths or
   images at runtime.

## Working rules for Claude

- Never run the agent, the legacy script or `docker compose` against the real
  server paths (the deployed apps' folders, `/etc/autodeploy-agent*`) or a real
  registry with real tokens. Use the fakes in `tests/`, a throwaway compose
  project, or `--dry-run`.
- Never commit, print or paste tokens or `.env` contents. Example files hold
  placeholders only.
- **No AI attribution.** Never put Claude (or any AI) in a commit or PR as
  author or co-author: no `Co-Authored-By` trailer, no "Generated with"
  line, no mention in code comments. The human committer is the only author.
- Don't change the behavior of `legacy/` scripts. They are the parity
  reference.
- When deploy behavior, policy or the decision schema changes, update
  `docs/ARCHITECTURE.md` and the tests in the same change.
- Prompt changes (an agent's `prompts/`) must keep `evals/` passing. Run
  `autodeploy-agent eval` and report the score change.
- Prefer adding a policy rule to adding prompt instructions whenever a
  behavior must be guaranteed.
- **Generic or specific:** code that a second agent would reuse goes in
  `packages/agentkit`; deploy-only code goes in `agents/deploy`. Don't add
  framework features no agent uses yet.
- Apps and agents call models by **alias** (`fast`, `chat`, `vision`,
  `embed`), never by model name. Changing what an alias points to needs that
  alias's evals to pass.
- agentkit must not import from any agent. Agents depend on agentkit, never
  the reverse.

## Stack and conventions

- Python 3.12+, `uv` workspace, Pydantic v2, `httpx`, PyYAML, SQLite. Docker
  through the `docker` CLI with argument lists (no shell, no Docker SDK).
- Type hints everywhere; `ruff` for format and lint; `pytest`. Integration
  tests that need Docker carry `@pytest.mark.docker` and are opt-in.
- The LLM client speaks the OpenAI-compatible chat API (Ollama,
  `llama-server`). The optional Claude backend uses the official `anthropic`
  SDK.

## Layout

- `packages/agentkit/`: shared code (email, durations, env files, logging).
- `agents/deploy/src/autodeploy_agent/`: the deploy agent. `deployer.py` is
  the deploy and rollback flow; `policy.py` the rules; `compose_file.py` and
  `env_file.py` the only file editors.
- `agents/deploy/tests/fakes.py`: fake Docker, registry, email and clock.
- `agents/deploy/deploy/`: systemd unit, example config and secrets.

## Commands

```bash
uv sync                                  # install
uv run pytest                            # unit tests (fakes only)
uv run pytest -m docker                  # end-to-end test with real Docker (throwaway
                                         # registry and compose project, cleaned up)
uv run ruff check . && uv run ruff format --check .
uv run autodeploy-agent --config agents/deploy/deploy/config.example.yaml validate
uv build --all-packages                  # wheels for the server install
```
