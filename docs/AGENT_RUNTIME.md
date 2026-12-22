# Agent runtime

Apsara's runtime is deliberately local-first. The model proposes actions, but
the CLI owns permissions, execution, recovery, and durable state.

```mermaid
flowchart LR
  UI[CLI / TUI] --> EX[Agent executor]
  EX --> LLM[LiteLLM model router]
  EX --> TOOLS[Typed tool adapter]
  TOOLS --> FS[Workspace tools]
  TOOLS --> PROC[Process manager]
  TOOLS --> MCP[MCP governance]
  TOOLS --> VERIFY[Verification engine]
  VERIFY --> ISO[Disposable worktree]
  EX --> CRITIC[Read-only critic]
  EX --> HOOKS[Trusted lifecycle hooks]
  EX --> RUN[Run journal]
  FS --> CP[Checkpoints]
  FS --> TURN[Turn transactions]
  RUN --> REPORT[Reports and evals]
  MEM[Project memory] --> EX
  MAP[Repository intelligence] --> TOOLS
```

## Run lifecycle

Every user turn receives an `AgentRun` with `planning`, `executing`,
`verifying`, and terminal states. Its current snapshot is written to
`.apsara/runs/<run-id>/state.json`; append-only events go to `events.jsonl`.
The JSON event interface now distinguishes `completed_verified` (passing current
checks and required review), `completed_unverified` (no usable verifier), and
`completed` (no workspace changes). Event consumers should handle these states.
One-shot commands return 0 for verified/no-change completion, 2 for unverified
completion, and 1 for blocked or failed turns. Run reports include structured
command evidence, critic findings, and the reason for completion or refusal.

Tool strings are adapted into `ToolResult` at the runtime boundary. This keeps
existing local plugins compatible while giving the executor a typed success,
error, and metadata contract.

## Safety and recovery

- All built-in paths resolve beneath the selected workspace.
- Writes remain approval-gated and create a checkpoint before mutation.
- `/undo` restores the latest snapshot, including removing a newly created file.
- `/undo-turn` restores all captured mutations from a completed or interrupted
  agent turn whose current contents match the recorded final state. Later user
  edits, recreated/deleted files, and unrelated new files are preserved. Legacy
  or active manifests without a recorded final state require forced restoration.
  `/undo-turn [id] --force` overwrites conflicts only after explicit approval;
  blanket approval does not cover it. Non-empty directories remain conflicts.
- `/diff` shows the repository's staged, unstaged, and untracked state without
  mutating Git.
- Shell and background commands share the same allowlist validation.
- Background output is bounded and processes are terminated when Apsara exits.
- MCP `readOnlyHint` annotations are honored. Without an annotation, conservative
  name classification is used; external mutation-like calls need approval and
  are blocked by `--read-only`.
- Workspace plugin code and its optional manifest share a trust digest, so
  changing either invalidates prior approval.

## Reliability

Before the first file mutation or command tool, the executor requires a baseline
`verify_project` attempt. Only a passing full structured verification satisfies
the completion gate; unrelated successful shell commands do not. Multi-file
changes and destructive or indirectly observed mutations require an approved
read-only critic review after verification. Critic findings block completion,
including findings from optional single-file reviews. An unavailable or empty
required review blocks completion. Content fingerprints invalidate verification
and approval after any later workspace edit. Checks that change source files or
completion hooks that modify the workspace cannot produce verified completion.
Dependency, build, Git, and Apsara state directories are excluded from these
fingerprints; checks still determine whether the configured project tests pass.
Repeated
identical actions and failed calls
are detected and redirected before the step budget is exhausted. Set
`APSARA_FALLBACK_MODELS` to a comma-separated model chain for failures that
occur before response output begins.

An empty provider response is retried twice with explicit continuation context.
If all three attempts are empty, the run ends as `failed`; empty output is never
reported as a completed turn.

Each streaming model request has a 180-second total deadline and is retried once
when it times out before producing visible output. Auxiliary non-streaming calls
use the same deadline and return an explicit timeout error. Advanced users may
set `APSARA_LLM_CALL_TIMEOUT` in the shell; values are clamped to 30–600 seconds.

Cancellation terminates foreground command, verifier, and hook process groups
before finalizing the `cancelled` checkpoint. On POSIX, timeout cleanup also
handles a child holding output pipes after its parent exits. Long-running work should use
the managed background-process tools so output can be inspected and the process
can be stopped independently. In the TUI, `Ctrl+C` cancels the active agent turn
and preserves the application, current request, observed tool results, and
automatic checkpoints. Resume removes unresolved tool dispatches while keeping
completed exchanges and observed results as context.

## Model compatibility

`apsara doctor` reports registry or LiteLLM metadata for tools, streaming,
context, and output limits. `apsara doctor --live` sends a bounded streamed tool
call probe and validates its arguments without executing any tool. Unknown
capabilities remain unconfirmed; known unsupported capabilities fail before a
provider request. Provider mismatch and context errors receive explicit guidance.

Trusted overrides live in `~/.apsara/models.json`, keyed by the canonical model
ID. `APSARA_MODEL_CAPABILITIES` may point to another user-owned file; project
configuration cannot change it. Example:

```json
{
  "openai/my-compatible-model": {
    "tools": true,
    "streaming": true,
    "context_window": 32768,
    "max_output_tokens": 4096
  }
}
```

Context budgets reserve output space even for small models. Invalid profiles are
rejected, and output requests are capped by the actual configured model limits.

A present key and registry metadata do not guarantee provider access. The live
OpenCode Big Pickle probe on 2026-10-03 returned a restriction requiring the
OpenCode client for its free tier. Apsara blocks that model before running a turn
and reports the restriction explicitly; changing keys alone may not resolve it.
The default is now `opencode/space-bunny-free`, a temporarily free Zen
chat-completions model that passed the live probe. It requires a valid
`OPENCODE_API_KEY`. Explicit model settings remain authoritative, including old
Big Pickle settings: no automatic migration to paid access occurs.
OpenCode chat-completions IDs route through the
Zen endpoint with the OpenCode key; this route does not support Zen models that
require the Responses, Anthropic, Google, or System One endpoints.
Use `apsara doctor --live` to check actual account access, streaming, and tool
calling. The live probe makes a small API request, billable for paid selections. Automatic fallback from
free models remains limited to other known free or local models.

Free access is model-specific: `opencode/space-bunny-free` passed the streamed
tool-call probe on 2026-10-03 with the same key that hit Big Pickle's restriction.
Use `--model bunny` for free testing. Its free pricing is promotional and may
change; current provider pricing applies. `models.dev` currently reports a
1,048,576-token context window, while Apsara retains its 128,000-token input
ceiling. The probe is not evidence of coding quality. The paid MiniMax M2.5
entry is marked deprecated according to OpenCode's current documentation.

On 2026-12-22 `space-bunny-free` was missing from OpenCode's published model list,
and OpenCode's documentation said free chat models require its own client. The
default is unchanged, but it may stop working; check with `apsara doctor --live`.

### Model levels

`/models` and `models/list` group models as frontier, balanced, fast and low cost,
local, and older. The level describes capability; `tier` (free, paid, local) still
describes billing and still limits automatic fallback. "Free quota" models are
billed at the provider's rates when the key belongs to a paid account.

GPT-6 models go through OpenAI's Responses API, which their tool calling requires,
with response storage turned off. DeepSeek runs with thinking disabled, because its
thinking mode rejects tool conversations that omit earlier reasoning.

### Local models

Apsara finds models installed in Ollama and needs no key for them. Only models that
support tool calling can be selected. Apsara asks Ollama for a 65,536-token context,
or the model's maximum if smaller, because Ollama's default can be as low as 4,096.
Set `APSARA_OLLAMA_CONTEXT` to a smaller number if the computer runs out of memory,
and `OLLAMA_API_BASE` if Ollama is not at `http://127.0.0.1:11434`. Models that
Ollama runs in its cloud are not listed, since prompts would leave the computer.

## Extensibility and evaluation

Repository maps and symbol search cover common Python, JavaScript/TypeScript,
Go, Rust, Java, Ruby, PHP, C#, and C/C++ definitions without a heavyweight
index. Persistent user-maintained context lives in `.apsara/memory.md`.

Installed language servers add an on-demand type-aware tier for definitions and
references. The existing AST, Tree-sitter, and text contracts remain the
dependency-free fallback.

`apsara eval` scores recorded traces deterministically. This separates runtime
regression checks from paid, nondeterministic model calls and makes tool-use
expectations suitable for CI.
