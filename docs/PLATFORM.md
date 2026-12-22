# Local AI platform: one model service, many agents and apps

The deploy agent is the first user of a **general local AI platform** on the
GPU machine. The same models, framework and safety rules serve other agents
(operations tasks) and our applications (product features). Data stays on
our hardware, and there is no cost per token.

This document covers the shape of the platform and ideas for using it. The
deploy agent's own design is in [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. Three layers

```mermaid
flowchart TB
  subgraph Consumers
    APP1[App A<br/>e.g. summarize, extract, search]
    APP2[App B]
    HUMAN[People<br/>chat UI, email, CLI]
    CC[Claude Code / other agents<br/>via MCP]
  end

  subgraph Agents["Layer 3: agents (built on agentkit)"]
    DEP[deploy agent]
    INC[incident agent]
    OPS[ops agents:<br/>disk, backup, CVE, digest]
  end

  subgraph Kit["Layer 2: agentkit (shared Python framework)"]
    LOOP[agent loop + tool registry]
    POL[policy engine]
    AUD[audit + redaction]
    EVAL[eval runner]
    NOTI[notifier: email]
    SCHED[watchers / scheduler]
  end

  subgraph Model["Layer 1: model service (GPU machine)"]
    GW[Gateway<br/>OpenAI-compatible API<br/>keys, aliases, quotas, priority, logs]
    RT[Ollama, later vLLM<br/>GPU, CPU fallback]
    REMOTE[optional remote model<br/>opt-in per app]
    GW --> RT
    GW -.-> REMOTE
  end

  APP1 --> GW
  APP2 --> GW
  HUMAN --> GW
  APP1 -->|run an agent| Agents
  CC -->|MCP| Agents
  Agents --> Kit
  Kit --> GW
```

### Layer 1: model service (run it, don't build it)

One endpoint on the GPU machine that every app and agent calls.

- **Runtime: Ollama** to start: easy, runs several models, uses the GPU and
  falls back to the CPU. Move to **vLLM** if many apps send traffic at the
  same time; it has much higher throughput when several requests share the
  GPU.
- **Gateway: [LiteLLM proxy](https://docs.litellm.ai/docs/simple_proxy)** in
  front of the runtime, rather than writing our own. It gives us:
  - one OpenAI-compatible API (`/v1/chat/completions`, `/v1/embeddings`), so
    apps in any language can use standard client libraries;
  - **an API key for each app**, with rate limits, token quotas and a usage
    report for each;
  - **model aliases**, so apps never hard-code a model name;
  - routing and fallback: if the GPU model fails, use a CPU model, or a remote
    model where that app is allowed one;
  - request logs (turned off, or redacted, for apps that send personal data).
- **Optional chat UI for people: Open WebUI**, pointed at the gateway.
- Only on the private network or VPN, with TLS. Never exposed to the internet.

#### Model aliases (the contract apps code against)

| Alias | Use | Model class (pinned after evals) |
| --- | --- | --- |
| `fast` | Classification, routing, short extraction | 3–4B instruct |
| `chat` | Agents, tool calling, reasoning over logs | 7–14B instruct (by VRAM) |
| `vision` | Images, scans, screenshots, OCR | Vision-language model, 7B class |
| `embed` | Search, similarity, RAG | Embedding model |
| `remote-smart` | Hard cases, opt-in only | Claude API (`claude-opus-5-5`) |

To change the model behind an alias: run that alias's evals, compare the
scores, then switch the alias in the gateway config. No app changes.

#### Sharing one GPU

One GPU serves everyone, so the platform must manage contention:

- **VRAM budget:** the models that stay loaded together (for example `chat` +
  `embed`) must fit in VRAM. Other models load when needed and unload after
  idle. Ollama: `OLLAMA_MAX_LOADED_MODELS`, `OLLAMA_NUM_PARALLEL`,
  `OLLAMA_KEEP_ALIVE`.
- **Priority classes** at the gateway:
  1. `interactive`: a person is waiting in an app.
  2. `agent`: deploy and incident decisions. These are short but matter.
  3. `batch`: bulk jobs. Run them at night, or when the queue is empty.
- **Timeouts and queue limits** for each class. An agent whose model call
  times out uses its fallback rules: the deploy agent never waits on a busy
  GPU.

### Layer 2: agentkit (the part we build)

All the generic code from the deploy agent goes into a reusable package.
Each new agent then adds only its own tools, prompts, policy and evals.

| Module | Reused for |
| --- | --- |
| `llm` | Gateway client by alias, JSON-schema output with validation and retry, timeouts, fallback |
| `agent` | Bounded tool-calling loop (step, time and token limits), decision schemas |
| `tools` | `@tool` decorator: schema from type hints, side-effect class (`read`, `safe`, `guarded`) |
| `policy` | Rules engine every `guarded` tool call goes through; the "safer is always allowed" rule |
| `redact` | Secret and personal-data redaction before any prompt, log or email |
| `audit` | SQLite record of every run: inputs, tool calls, output, policy changes; `explain` |
| `evals` | YAML cases → score per alias and model; a gate in CI |
| `notify` | Email (SMTP) with rate limits and digests |
| `triggers` | Polling watchers, cron schedules, webhooks, email-in (later) |
| `serve` | Exposes an agent over REST and as an **MCP server** |

**An agent is a folder:**

```
agents/deploy/
  agent.yaml      # name, model alias, triggers, limits, policy file
  tools.py        # its tools
  policy.py       # its rules
  prompts/        # system prompt, templates
  evals/          # its cases
```

### Layer 3: agents and apps

Apps use the platform in one of two ways:

1. **Call a model directly** through the gateway, for simple features like
   summarizing, extracting or classifying. The app owns the prompt and the
   output handling.
2. **Call an agent** (`POST /agents/<name>/runs`, or MCP) for multi-step work
   that needs tools, policy and an audit trail.

## 2. Ideas

### 2.1 Operations agents (same framework as the deploy agent)

| Agent | What it does | Why the AI helps |
| --- | --- | --- |
| **Incident agent** | Tails container logs, groups errors, links spikes to recent deploys, emails one summary with a likely cause | Turns 500 log lines into "1.5.0 broke DB login, started 14:02" |
| **Disk and resource guard** | Tracks disk, RAM and GPU use, predicts when a disk fills, emails ahead of time | The app's data disk is small and fails with `ENOSPC` when full |
| **Backup agent** | Backs up app data on a schedule, **test-restores** it, reports | Plain code does the backup; the AI reads failures and writes the report |
| **Image security agent** | Scans deployed images (Trivy/Grype), sorts CVEs into "reachable here" vs noise, proposes a base-image bump | A raw CVE list is noisy; a short ranked list gets acted on |
| **Release notes writer** | Writes release notes from commits and PR titles at each tag | Better notes also make the deploy agent's decisions better |
| **Daily ops digest** | One morning email: deploys, rollbacks, incidents, disk, backups | Replaces checking five places |
| **Runbook assistant** | Answers "how do I grow the data disk?" from our docs (RAG over `docs/`, INSTALL files) | Uses the `embed` alias and a small search index |

Build them in roughly this order: incident agent, digest, disk guard, backup
agent. Each reuses tools the deploy agent already has (logs, container
status, email).

### 2.2 Application features

Features where a local model fits well: the data is sensitive, or the volume
would make a paid API expensive.

- **Document and image understanding:** read scanned pages, photos or forms
  with the `vision` alias. OCR, handwriting, layout to JSON.
- **Structured extraction:** free text or documents → validated JSON
  (schema-constrained output). For example forms, invoices, answers.
- **Rubric-based assessment drafts:** the model scores or comments against a
  rubric and **a person approves**. It saves time without handing over the
  decision. Store the model version with each draft, as the app already does
  with `APP_VERSION`.
- **Semantic search** over the app's records with the `embed` alias (pgvector
  or sqlite-vec).
- **Summaries and feedback text** for end users, with tone and length rules
  checked by evals.
- **Classification and routing:** tag, prioritize or send items to a queue.
- **Internal assistant:** staff ask questions over internal docs, with
  answers that cite sources.

For each feature: define the output schema, write 20–50 eval cases from real
(anonymized) data, pick the alias that passes, and log the model version on
every result.

### 2.3 Ways to reach the platform

- **Apps:** the gateway's HTTP API with any OpenAI-compatible client.
- **Agents' API:** REST, to start a run, read its result and approve holds.
- **MCP server:** lets Claude Code, Claude Desktop or other agents call our
  agents' tools (`deploy_status`, `approve`, `explain`, `search_runbooks`).
- **Email:** notifications out. Later, replies in, for example "approve" to
  a held deploy, with a signed one-time link rather than parsing free text.
- **Chat:** Open WebUI for staff.

## 3. Rules that apply to every agent and app

1. Code acts; models decide or draft. Any action with side effects goes
   through policy.
2. Personal and secret data is redacted before prompts and logs, unless a
   feature explicitly needs it and runs only locally.
3. Apps call **aliases**, never model names. Alias changes are gated by evals.
4. Every model output that is stored or acted on records the alias, the model
   and the prompt version.
5. Everything works, perhaps in a reduced form, when the model service is
   down.
6. No remote model unless the app's config allows it, per app.

## 4. What we build and what we adopt

| Need | Adopt | Build |
| --- | --- | --- |
| Model runtime | Ollama → vLLM | — |
| Gateway, keys, quotas | LiteLLM proxy | Config only |
| Chat UI | Open WebUI | — |
| Vector search | pgvector / sqlite-vec | Thin wrapper in agentkit |
| Agent loop, policy, audit, evals | — | **agentkit** |
| Agents | — | **agents/** |
| GPU metrics | NVIDIA DCGM exporter + Prometheus | Dashboards |

## 5. Repository layout (monorepo)

```
platform/            # docker compose: ollama, litellm, open-webui; GPU config; alias map
packages/agentkit/   # shared framework (layer 2)
agents/deploy/       # the autodeploy agent
agents/<next>/
evals/               # shared eval runner config, per-alias suites
docs/
legacy/
```

The repository's name (`auto-deploy-agent`) no longer covers this scope.
Rename it (for example `local-ai-platform`) once the second agent exists.
