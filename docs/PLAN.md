# autodeploy-agent: build plan

How we get from the current bash script to the AI agent described in
[ARCHITECTURE.md](ARCHITECTURE.md), and from there to the shared local AI
platform in [PLATFORM.md](PLATFORM.md). Each phase ships something that works
on its own. The agent never deploys with less safety than the script does
today.

Two tracks run side by side:

- **Agent track** (phases 1–5): the deploy agent.
- **Platform track** (P1–P3): the model service on the GPU machine, then
  `agentkit` and further agents. The deploy agent is the first user.

## Decisions

| # | Decision | Status | Choice |
| --- | --- | --- | --- |
| D1 | Language | **Decided** | Python 3.12+, `uv`, Pydantic, `httpx`, the `docker` CLI |
| D2 | LLM runtime | Proposed | Ollama (llama.cpp server as the alternative) |
| D3 | What "repository" means | Proposed | Phase 1–3: container registries. Phase 4: git repos (new commit → pull → `compose up`) |
| D4 | Notifications | **Decided** | Email over SMTP (plus the journal) |
| D5 | Host | **Decided** | Runs on a machine with a GPU, so the default model profile is `gpu` |
| D6 | Remote LLM fallback | Proposed | Off. Optional Claude API backend for diagnosis only. |
| D7 | Where the deployed apps run | **Open** | Same machine as the agent, or another host? See ARCHITECTURE §2.11. |
| D8 | Scope | **Decided** | A general local AI platform for many agents and apps; the deploy agent comes first |
| D9 | Gateway | Proposed | LiteLLM proxy in front of Ollama (keys per app, aliases, quotas) |
| D10 | Repository | Proposed | Monorepo (`platform/`, `packages/agentkit/`, `agents/*`); rename the repo when the second agent arrives |

## Phase 0: groundwork (now)

- [x] `CLAUDE.md`, `docs/ARCHITECTURE.md`, `docs/PLATFORM.md`, this plan.
- [x] `git init`, `.gitignore` (`.env`, `*.env` except `*.env.example`,
      `state/`, `.venv/`), remote `origin` on GitHub.
- [x] Move the bash script and its units to `legacy/`.

## Phase 1: deterministic core, no AI (parity with the script)

Goal: a Python service that does exactly what `autodeploy-agent.sh` does, for
many targets, driven by `config.yaml`.

- [x] Monorepo: generic pieces (email, durations, env files, logging) in
      `packages/agentkit`; the rest in `agents/deploy`.
- [x] Config loading and validation; secrets from the env file.
- [x] Registry watcher (token auth, pagination, semver pick, digest).
- [x] Compose and env file editor (only the service's image tag and the
      version var), atomic writes, private backups.
- [x] Executor: pull, up, health wait, rollback, failed versions, image pruning.
- [x] Policy: allowed bumps (major held for approval), deny windows, pause.
- [x] SQLite state; `status`, `check [--dry-run]`, `approve`, `clear-failed`,
      `pause`/`resume`, `validate`.
- [x] Email (SMTP) on rollback, failed rollback, hold, registry outage and
      recovery; rate limit; `notify-test`.
- [x] systemd service (long-running) with hardening.
- [x] Tests: 98 unit tests with fakes, and one end-to-end test against real
      Docker (local registry, deploy, rollback, prune).
- [ ] Run on a test VM, with real GHCR and real email, side by side with
      the old timer stopped.

**Done when:** on a test VM it deploys, rolls back a broken image, and prunes,
with the same logs as the script; `--dry-run` matches the script's output.

## Phase 2: LLM runtime and agent in shadow mode

Goal: the model makes a decision for every event, and **nothing acts on it**.
We compare its decisions with the fallback rules.

- `agentkit.llm`: hardware probe and model profiles; a client for Ollama
  and the gateway (by alias).
- `agentkit.agent`, `agentkit.tools`, `agentkit.evals`: generic from the
  start, so the next agent reuses them.
- Agent loop with the read tools only, the decision schema, validation,
  retries and timeouts.
- Redactor for logs and release notes; prompt templates in `prompts/`.
- `decisions` table; `explain <id>`.
- Evals: about 30 scenario cases (patch, major, breaking notes, migration
  notes, deny window, earlier failure, prompt injection in the notes). Pick
  the model for each profile from the scores.

**Done when:** the eval passes on the chosen GPU model (and the CPU fallback
model), more than 90% of
actions are correct with no unsafe `deploy`, and a shadow week on the real
VM shows sensible decisions in `explain`.

## Phase 3: agent in control (within policy)

- Turn on the write tools (`deploy`, `defer`, `hold`, `rollback`) through
  policy.
- Diagnosis after a failed deploy; the soak monitor and its rollback
  decision.
- Email notifier (SMTP) with diagnosis summaries; the `approve` command for
  holds. A plain email notifier for failures and rollbacks already comes in
  phase 1, without diagnosis.
- Flag `agent.mode: shadow | advise | control`, so we can step back.

**Done when:** a month on the real VM with no deploy the policy should have
refused, and every failure arrives with a useful diagnosis.

## Phase 4: more sources

- Git repo watcher (branch commits → `git pull` → `compose up`), with the same
  policy and health checks.
- Mutable-tag (digest) watching; webhook receiver for instant events.
- Optional Claude API backend for diagnosis.

## Phase 5: hardening

- Cosign signature checks (optional per target).
- Metrics endpoint (Prometheus): deploys, rollbacks, decision latency, LLM
  availability.
- Recovery after a crash mid-deploy, and its test.
- Packaging: one install script, or a `.deb`.

## Platform track

### P1: model service on the GPU machine (can start now, in parallel with phase 1)

- `platform/compose.yaml`: Ollama with the GPU, a LiteLLM proxy, Open WebUI
  (optional).
- Aliases `fast`, `chat`, `vision`, `embed`; an API key per consumer
  (deploy agent, each app); private network only, with TLS.
- VRAM budget and priority classes (`interactive`, `agent`, `batch`).
- GPU and usage metrics.

**Done when:** from another machine on the network, a client with its key gets
answers from each alias. A busy `batch` load doesn't slow the `agent` class
past its timeout.

### P2: agentkit as a package, and a second agent

- Stabilize `agentkit` (agent loop, tools, policy, audit, evals, email,
  triggers) using what the deploy agent needed.
- Build the second agent on it: the **incident agent** (log summaries linked
  to deploys) or the **daily ops digest**. If that needs changes to
  agentkit's core, fix the framework, not the agent.
- REST and MCP serving for agents.

### P3: application features

- Pick one app feature from [PLATFORM.md §2.2](PLATFORM.md). Write its eval
  set from anonymized real data, ship it behind a flag, and record the model
  version on each result.
- Write a short "how to use the AI platform from an app" guide (key request,
  aliases, structured output, evals, data rules).

## Risks

| Risk | Mitigation |
| --- | --- |
| A small model makes poor decisions | Policy limits what it can do; evals; shadow mode first; fallback rules |
| Not enough RAM on the VM for a model | `cpu-small` profile; load on demand; `backend: none` still deploys |
| Prompt injection through release notes | Data blocks, policy layer, eval cases for injection |
| The port to Python changes deploy behavior | Phase 1 parity tests against the script's cases; script kept in `legacy/` |
| Apps and agents compete for one GPU | Priority classes and timeouts at the gateway; agents use fallback rules instead of waiting; batch work at night |
| Building a framework before it is needed | Pull code into agentkit only when the deploy agent uses it; the second agent shows what is truly generic |
| Personal data in app prompts | Redaction, per-app log settings, local-only models for such apps, no remote fallback |
