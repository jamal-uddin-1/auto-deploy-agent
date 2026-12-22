# autodeploy-agent: architecture

autodeploy-agent watches container image registries (later also git
repositories) and deploys new versions to Docker Compose services on the
host where it runs. A local LLM decides **whether and when** to deploy and
explains what went wrong when a deploy fails. Plain code **does** the
deploying.

It runs on the CPU and uses a GPU when the host has one. The first install is
on a machine with a GPU.

It is the first agent on the shared local AI platform described in
[PLATFORM.md](PLATFORM.md). It calls models through the platform gateway by
alias (`chat`), and is built on `agentkit`. Generic parts (agent loop,
policy engine, audit, redaction, evals, email) live in `agentkit`.
Deploy-specific parts live in `agents/deploy/`.

## 1. Design principle: deterministic core, AI judgment layer

Pulling an image, editing a compose file, restarting a container, checking
health and rolling back must work the same way every time, including when the
model is slow, wrong or not running. The model adds judgment where rules
fall short: reading release notes, choosing the timing, and diagnosing
failures from logs.

| Layer | Does | Can it be wrong? | Guarded by |
| --- | --- | --- | --- |
| Watchers | Find new versions | No (plain API calls) | Tests |
| **Agent (LLM)** | Decide: deploy now, defer, hold for a human, roll back; explain | Yes | Policy, fixed tool set, fallback rules |
| Policy | Allow or refuse every action the agent asks for | No | Tests |
| Executor | Edit files, pull, `compose up`, health check, rollback, prune | No | Tests, lock, backups |

**The asymmetry rule:** the model can make things *safer* (defer, hold, roll
back) without anyone's approval. It can only make them *riskier* (deploy) when
policy allows it. Rollback after a failed health check is automatic and never
goes through the model.

## 2. Components

```mermaid
flowchart LR
  subgraph Sources
    REG[(Container registry<br/>GHCR, Docker Hub, ...)]
    GIT[(Git repo<br/>phase 4)]
  end

  subgraph autodeploy-agent
    W[Watchers] -->|NewVersion event| Q[[Event queue]]
    Q --> O[Orchestrator]
    O <--> A[Agent loop]
    A <-->|chat + tool calls| LLM[LLM client]
    A -->|tool call| P{Policy}
    P -->|allowed| X[Executor]
    P -->|refused| A
    X --> H[Health and soak monitor]
    H -->|unhealthy| X
    O --> S[(State: SQLite<br/>deploys, decisions, failures)]
    O --> N[Notifier]
  end

  REG --> W
  GIT --> W
  LLM <--> RT[Local runtime<br/>Ollama / llama.cpp<br/>GPU if present, else CPU]
  X --> D[(Docker Engine<br/>compose files, .env)]
```

### 2.1 Watchers (deterministic)

- **Registry watcher:** polls the OCI distribution API (`/v2/<repo>/tags/list`)
  for each target. It turns tags into versions using the target's tag scheme
  (semver by default) and records the digest. For mutable tags (`latest`,
  `stable`), it reports a new *digest* on the same tag as a change.
- **Git watcher (phase 4):** `git ls-remote` on a branch. A new commit becomes
  a change event (for a repo that holds compose files or config).
- **Webhook receiver (later, optional):** a registry or CI pushes an event, so
  the agent reacts at once instead of on the next poll.
- Watchers only *report*. They never deploy. Each event carries: target, old
  version and digest, new version and digest, metadata (OCI labels, release
  notes URL).

### 2.2 Orchestrator

- Long-running process (`systemd` service, `Type=simple`). Phase 1 is a
  plain loop: every `poll_interval` it checks each target in turn, so there
  is never more than one deploy at a time. An instance lock in `state_dir`
  stops a second copy (`run` or `check`) from running at the same time.
  Moving to asyncio, with parallel deploys across compose projects, waits
  until webhooks and LLM calls need it.
- On SIGTERM it finishes (or rolls back) the deploy in progress, then exits.
- For each event: gathers context, runs the agent loop, enforces the decision
  through policy, records everything.
- Applies deferred decisions when their time comes (`defer_until`).

### 2.3 Agent loop (the AI part)

A bounded tool-calling loop over an OpenAI-compatible chat API (Ollama and
llama.cpp `llama-server` both serve one).

- **Input:** a structured event brief. It includes the target, the versions,
  the semver bump kind, release notes and OCI labels (truncated, marked as
  untrusted data), recent deploy history for the target, the current time,
  maintenance windows and the policy summary.
- **Tools:** only those in the registry below. The model never gets a shell.
- **Output:** a final decision as validated JSON (schema in section 4). If the
  output fails validation twice, the agent uses the fallback rules.
- **Limits:** at most 8 tool calls per decision, a 120 s timeout per model
  call, and a 5 min wall clock per decision. Past any limit, the agent uses
  the fallback rules.

#### Tool registry

| Tool | Kind | What it does |
| --- | --- | --- |
| `get_target_status(target)` | read | Running version, container state, health, uptime, restart count |
| `list_versions(target, limit)` | read | Recent tags with dates and digests |
| `get_release_notes(target, version)` | read | Release body or OCI labels, truncated and redacted |
| `get_deploy_history(target, n)` | read | Last n deploys, decisions, failures |
| `get_logs(target, since, lines)` | read | Container logs, **secrets redacted**, line-capped |
| `compare_compose(target, version)` | read | The exact file diff the executor would apply (image tag and version var only) |
| `deploy(target, version)` | **guarded write** | Asks for a deploy; policy must allow it |
| `defer(target, version, until, reason)` | safe | Retry the decision later |
| `hold(target, version, reason)` | safe | Stop and notify a human; needs `approve` to go on |
| `rollback(target, reason)` | safe | Return to the previous healthy version |
| `notify(message, severity)` | safe | Send a message through the notifier |

"Safe" means the action only lowers risk. Policy still logs it, and still
limits how often it can run (so the model can't spam rollbacks).

### 2.4 Policy engine (deterministic)

Every tool call with side effects goes through `policy.check(action, target,
context)`, which returns allow, refuse (with a reason) or downgrade (for
example deploy becomes hold). Rules, per target:

- `allow_bumps: [patch, minor]`. A `major` version bump is held for a human.
- `deny_windows`, for example exam periods and office hours. A deploy inside a
  window becomes a `defer` until the window ends.
- `failed_versions`: a version that failed its health check is never retried
  unless a human clears it.
- `max_deploys_per_day` and `max_rollbacks_per_hour` (protection against
  flapping).
- `require_llm`: if `true` and the model is down, hold. If `false` (the
  default), use the fallback rules.
- Only targets in the config exist. The model cannot name a new target, path
  or image.

**Fallback rules** (no LLM, or LLM output invalid): deploy patch and minor
bumps outside deny windows, hold major bumps, never retry failed versions.
This matches the current bash script, with windows added.

### 2.5 Executor (deterministic)

A port of today's [autodeploy-agent.sh](../legacy/autodeploy-agent.sh), extended to
many targets:

1. Take the target lock. Back up the compose file and env file (env backup
   `0600`).
2. Edit **only** the `image:` tag of the target's service and the version
   variable (`APP_VERSION`) in the env file.
3. `docker login` (if needed), `compose pull <service>`, `compose up -d
   <service>`.
4. Wait for `healthy` (timeout per target). The compose file must define a
   healthcheck, or the target is refused at startup.
5. On failure: restore both files, `compose up -d`, mark the version failed,
   collect logs, **then** call the agent for a diagnosis (the rollback never
   waits on the model).
6. On success: record the digest, start the soak monitor, prune old images
   (keep `keep_images`).

The executor runs the `docker` and `docker compose` CLI as subprocesses with
fixed argument lists, never through a shell (`executor` in this document is
`deployer.py` plus `docker.py` in the code). It never interpolates model
output into a command. Its arguments come from config and from validated
version strings (`^\d+\.\d+\.\d+$`, and Docker's tag grammar before any write).

Built in phase 1, beyond the bash script:

- The `image:` line is found inside the configured service's block, and the
  edited file is parsed as YAML to check the result. Variables (`${...}`),
  digest-pinned images and a second `image:` line are refused rather than
  guessed at.
- Files are replaced atomically (temp file and rename), keeping owner and mode.
- Old images are also pruned after a rollback, and when the newest version
  is a known failure. The script only pruned when fully up to date, so a
  failed image stayed on disk.
- `failed-versions` from the bash script is imported into SQLite on first
  start (single-target configs).

### 2.6 Health and soak monitor

- A health check gates the deploy, as above.
- **Soak period** (default 10 min) after a successful deploy. The monitor
  watches the restart count, the health flaps and the rate of error log lines.
  If a threshold is crossed, it asks the agent "roll back or keep?". The agent
  may roll back (a safe action). If the agent is unavailable, a hard threshold
  rolls back by itself.

### 2.7 LLM runtime and hardware

- **Runtime:** [Ollama](https://ollama.com) by default. It detects NVIDIA
  (CUDA) and AMD (ROCm) GPUs by itself and falls back to the CPU. It serves an
  OpenAI-compatible API with tool calling on `127.0.0.1:11434`. llama.cpp's
  `llama-server` is the alternative (same API, lighter, more manual).
- **Hardware probe** at startup (`llm/hardware.py`): finds an NVIDIA GPU
  (`nvidia-smi`), an AMD GPU (`/dev/kfd`, `rocm-smi`), the free VRAM, the CPU
  cores and the RAM. The result picks a **model profile** and is logged:

  | Profile | When | Model class (pick the exact one by eval in phase 2) | Memory |
  | --- | --- | --- | --- |
  | `cpu-small` | No GPU, < 8 GB free RAM | ~1.5–3B instruct, Q4, with tool calling | ~2–3 GB RAM |
  | `cpu` | No GPU, ≥ 8 GB free RAM | ~7–8B instruct, Q4 | ~5–6 GB RAM |
  | `gpu` | GPU with ≥ 6 GB free VRAM | ~7–8B instruct, Q4/Q5, fully offloaded | ~5–6 GB VRAM |
  | `gpu-large` | GPU with ≥ 16 GB free VRAM | ~14B instruct | ~10 GB VRAM |

  `llm.model: auto` uses this table. Setting a model name pins it.
- **With the platform gateway** ([PLATFORM.md](PLATFORM.md)): the agent sets
  `llm.endpoint` to the gateway and `llm.model: chat` (an alias), and the
  gateway owns model choice and GPU sharing. The local probe and profiles
  above are then used only for the agent's own CPU fallback, when the gateway
  is unreachable.
- **Priority:** the agent's calls use the gateway's `agent` priority class,
  with a short timeout. A busy GPU makes the agent use its fallback rules; it
  never delays a deploy decision or a rollback.
- **Load on demand:** decisions are rare (a few per day), so the model is
  loaded when an event comes in and unloaded after `keep_alive` (default
  5 min). When idle, the agent costs almost no RAM.
- **Model is missing at startup:** the agent pulls it once (`ollama pull`).
  If that fails, it runs in fallback mode and says so in the logs and in
  `status`.
- **Optional remote backend:** `llm.backend: anthropic` sends diagnosis calls
  to the Claude API (default model `claude-opus-5-5`, through the official
  `anthropic` SDK). This is **off by default**: it sends redacted logs off the
  machine, so it must be turned on deliberately in config.

### 2.8 State and audit

SQLite at `/var/lib/autodeploy-agent/state.db`:

- `deploys`: target, from/to version and digest, start, end, result, rollback.
- `decisions`: event, prompt hash, model name and profile, tool calls,
  final JSON, which policy check changed it, latency.
- `failed_versions`, `holds` (waiting for approval), `deferred` (with
  `until`).
- File backups as now, under `state_dir/backups/<target>/`.

Every decision can be replayed later. The prompt, the tool results and the
output are stored, after redaction.

### 2.9 Notifier (email)

Everything goes to the journal. Email goes out over SMTP (STARTTLS on 587, or
TLS on 465) to the recipients in config. The SMTP password lives in
`secrets.env`.

| Event | Email? |
| --- | --- |
| Rollback, failed deploy, failed rollback | Always, at once. Includes the agent's diagnosis and the last log lines, redacted. |
| Hold waiting for approval | Always. Includes the `approve` command to run. |
| Registry or LLM unreachable for more than N polls | Once per outage, and again when it recovers |
| Successful deploy, defer | Off by default (`notify.on_success: true` turns it on) |
| Daily digest | Optional (`notify.digest: "08:00"`) |

- Subject: `[autodeploy-agent] <host> <target>: <event> <version>`, so mail
  filters can sort it.
- The body is plain text: what happened, the decision and its reasons, what
  to do next.
- Rate limit: at most one email per target and event type per 15 min. The
  rest are folded into the next email.
- If sending fails, the agent logs it and retries with backoff. A mail outage
  never blocks a deploy or a rollback.
- `autodeploy-agent notify-test` sends a test email.

### 2.10 Operator CLI

`autodeploy-agent status | check [--dry-run] | approve <target> <version> |
clear-failed <target> <version> | pause <target> | resume <target> | explain
<deploy-id> | notify-test | eval`

`explain` prints the stored decision trail.

### 2.11 Where it runs (open: decision D7)

The agent runs on the GPU machine. Where are the apps it deploys?

- **A. Same machine** (the simplest): the agent, Ollama and the compose
  projects are all on the GPU machine. Everything in this document applies
  as written.
- **B. Apps on another host** (for example the current API VM): the agent
  runs on that host and calls Ollama on the GPU machine over the private
  network (`llm.endpoint: http://<gpu-host>:11434/v1`, firewalled to that
  host only). Only model calls cross the network. If the GPU machine is
  down, the agent uses the fallback rules.
- **C. The agent deploys to remote hosts** (over SSH, or a Docker context):
  possible later, but the executor and health checks then depend on the
  network. Not planned.

## 3. Event flow

```mermaid
sequenceDiagram
  participant W as Watcher
  participant O as Orchestrator
  participant A as Agent (LLM)
  participant P as Policy
  participant X as Executor
  W->>O: NewVersion(api, 1.4.0 -> 1.5.0)
  O->>A: brief (versions, notes, history, windows)
  A->>A: tool calls (release notes, history, diff)
  A->>P: deploy(api, 1.5.0)
  alt allowed
    P->>X: deploy
    X->>X: edit files, pull, up, wait healthy
    alt healthy
      X->>O: deployed, start soak
    else unhealthy
      X->>X: restore files, up old version
      X->>A: diagnose(logs)
      A->>O: diagnosis
      O->>O: notify with diagnosis
    end
  else refused or downgraded
    P->>A: refused: inside deny window until 18:00
    A->>O: defer(until 18:00)
  end
```

## 4. Decision output schema

```json
{
  "action": "deploy | defer | hold | skip",
  "target": "my-api",
  "version": "1.5.0",
  "defer_until": "2026-12-22T18:00:00Z",
  "risk": "low | medium | high",
  "reasons": ["patch release", "notes mention a DB migration"],
  "summary": "One or two sentences a human can read in a notification."
}
```

The code validates the JSON with Pydantic. Unknown fields are rejected. The
`target` and `version` must equal the event's: the model cannot change what
is deployed, only whether and when.

## 5. Configuration

`/etc/autodeploy-agent/config.yaml` (no secrets) plus
`/etc/autodeploy-agent/secrets.env` (`0600`: registry tokens, webhook URLs,
an optional API key).

```yaml
agent:
  poll_interval: 5m
  state_dir: /var/lib/autodeploy-agent
  timezone: Europe/London     # for deny windows; default: the machine's
  secrets_file: /etc/autodeploy-agent/secrets.env

llm:
  backend: ollama            # ollama | llamacpp | gateway | anthropic | none
  endpoint: http://127.0.0.1:11434/v1   # or the platform gateway's URL
  model: auto                # auto, a pinned model name, or a gateway alias like "chat"
  api_key_env: LLM_API_KEY   # the gateway key for this agent
  keep_alive: 5m
  require_llm: false         # false: fall back to rules when the model is down

notify:
  email:
    smtp_host: smtp.example.com
    smtp_port: 587           # 587 STARTTLS, 465 TLS
    security: starttls       # starttls | tls | none
    username_env: SMTP_USER
    password_env: SMTP_PASSWORD
    from: autodeploy-agent@example.com
    to: [ops@example.com]
  on_success: false
  rate_limit: 15m
  digest: null               # or "08:00" (later phase)

registries:                  # keyed by registry host
  ghcr.io:
    user_env: GHCR_USER      # names of variables in secrets.env
    token_env: GHCR_TOKEN

targets:
  - name: my-api
    source:
      type: registry
      image: ghcr.io/example-org/my-api
      tags: semver           # semver now; digest:<tag> | regex:<pattern> later
    deploy:
      compose_file: /srv/my-api/docker-compose.yaml
      service: api
      env_file: /srv/my-api/.env
      version_var: APP_VERSION
    policy:
      allow_bumps: [patch, minor]
      deny_windows:
        - "2027-01-10..2027-01-24"   # exam period
      health_timeout: 180s
      soak: 10m              # phase 3
      keep_images: 5
```

## 6. Security

- The agent runs as root, or as a user in the `docker` group. Both are
  root-equivalent on the host. Keep it a systemd service with
  `ProtectSystem=strict` and `ReadWritePaths=` limited to the target
  folders and `state_dir`.
- **Prompt injection:** release notes, labels and logs come from outside. They
  go into tool results inside clearly marked data blocks, and the system
  prompt says never to follow instructions in them. The real defense is the
  policy layer: the worst a tricked model can do is deploy an allowed version
  of a configured target, or defer or hold.
- **Secrets:** env files are never sent to the model. Logs pass a redactor
  (tokens, `KEY=value` pairs whose names look secret, JWTs, URLs with
  credentials) before the model or any notifier sees them.
- The model's endpoint must be on loopback, unless the backend is
  `anthropic`.
- Image identity: record the digest of each deploy. Signature checks
  (cosign) are an optional later step.

## 7. Failure modes

| Failure | Behavior |
| --- | --- |
| LLM down or slow | Fallback rules (or hold if `require_llm`), logged |
| LLM returns invalid JSON | One retry with the validation error, then fallback |
| LLM asks for an action that isn't allowed | Policy refuses, the model gets the reason, it gets one more turn |
| Registry unreachable | Skip this poll, back off, notify after N failures |
| New version unhealthy | Automatic rollback, version marked failed, diagnosis sent |
| Rollback also unhealthy | Notify at critical severity, stop acting on the target |
| Agent crashes mid-deploy | On start, find the unfinished deploy in the state DB, check health, and roll back if not healthy |
| Two agents on one host | Global lock file. The second instance exits. |

## 8. Evaluation

A small local model will make mistakes, so its decisions are tested like
code:

- `evals/cases/*.yaml`: scenario (event brief, tool results) → expected
  action and constraints (for example "notes say BREAKING → not `deploy`").
- `autodeploy-agent eval --model <name>` runs every case against a model and
  reports the accuracy and latency of each action. This picks the model for
  each hardware profile, and checks a prompt change before it ships.
- Failure diagnosis is scored against labeled log samples (did the cause
  match?).

## 9. Code layout (target)

Monorepo, as in [PLATFORM.md §5](PLATFORM.md). Generic code goes in
`agentkit`. Only deploy-specific code goes in `agents/deploy`.

```
packages/agentkit/src/agentkit/
  llm/               # hardware.py (probe, profiles), client.py (gateway/OpenAI-compatible, anthropic)
  agent.py           # bounded tool loop, decision validation
  tools.py           # @tool registry, side-effect classes
  policy.py          # rules engine, "safer is always allowed"
  redact.py
  audit.py           # SQLite runs/decisions, explain
  evals.py           # case runner
  notify/email.py    # SMTP, rate limits, digest
  triggers/          # polling, cron, webhook
agents/deploy/src/autodeploy_agent/
  main.py            # CLI entry point, service runner
  config.py          # YAML + env loading, validation (Pydantic)
  orchestrator.py
  watchers/          # registry.py, git.py
  policy_rules.py    # deploy rules (bumps, windows, failed versions)
  executor/          # compose_file.py (edits), docker.py, health.py, prune.py
  tools.py           # deploy tools (section 2.3)
  prompts/
  state.py           # deploys, failed versions, holds
agents/deploy/deploy/   # systemd units, example config
agents/deploy/evals/
agents/deploy/tests/
platform/            # model service compose (phase P)
legacy/              # the original bash script, kept for reference until parity
```
