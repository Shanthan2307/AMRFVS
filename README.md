# AMRFVS

**Automated Mathematical Research and Formal Verification System**

Give AMRFVS your papers. It turns their definitions and theorems into Lean 4, writes the
proofs, fixes them when Lean or GitHub CI finds errors, and tells you when it is done. If a
proof can't be finished, you get a report that says exactly what is missing and why.

You can use it two ways:

- **From a terminal (CLI):** `amrfvs verify ~/papers`
- **From a chat assistant (MCP):** in ChatGPT, Claude, Cursor and similar apps, say *"verify the
  paper I just shared"*. The assistant calls AMRFVS for you.

```mermaid
flowchart LR
  P[Paper<br/>.tex .pdf .md] --> E[Extract<br/>definitions & results]
  E --> F[Formalize statements<br/>Lean checks them]
  F --> B[Back-translation<br/>fidelity check]
  B --> A{{You approve<br/>statements → locked}}
  A --> PR[Prove each result]
  PR -->|Lean error| R[Reflect + repair]
  R --> PR
  PR --> AS[Assemble + axiom audit]
  AS --> GH[Push to GitHub]
  GH --> CI[GitHub CI<br/>build + guard]
  CI -->|errors| R
  CI --> N[Report + notification]
```

---

## What "verified" means here

A result counts as ✅ **verified** only when all of the following hold:

1. **You approved its Lean statement.** After approval the statement is *locked*. The AI can
   change proofs but never the statements, and CI checks this against `amrfvs.lock.json`.
2. **The Lean kernel accepted the proof.**
3. **`#print axioms` shows only Lean's three standard axioms** (`propext`,
   `Classical.choice`, `Quot.sound`). Any `sorry`, new `axiom`, `native_decide` or similar
   escape hatch is rejected, both before compiling and again in CI.
4. **GitHub CI built the repository and the guard passed.** CI makes the final call.

An AI referee also checks each statement before you approve it. It translates the Lean
statement back into plain English, compares it with the paper, and flags any mismatch as
⚠️ *suspect*. Still read the statements yourself. A correct proof of the wrong statement
proves nothing.

---

## Install

Requires Python 3.10+ and git. Lean is optional but strongly recommended: install it with
[elan](https://lean-lang.org/install/). Without Lean on your computer, GitHub CI does all the
checking, which is much slower.

```bash
uv tool install git+https://github.com/Shanthan2307/AMRFVS     # or: pipx install git+https://github.com/Shanthan2307/AMRFVS
```

From a local checkout:

```bash
uv tool install .
```

## Set up (once)

```bash
amrfvs init
```

The setup asks for:

1. **An AI provider and key.** Supported providers: Anthropic (Claude), OpenAI, Google Gemini,
   OpenRouter, DeepSeek, Featherless, Mistral, Groq, Ollama (local, no key), or any OpenAI-compatible
   endpoint. The key is stored in your OS keychain. Without a keychain it goes to
   `~/.config/amrfvs/credentials.json` with owner-only permissions. Environment variables
   (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, ... or `AMRFVS_AI_API_KEY`) take priority.
2. **GitHub.** AMRFVS uses your `gh` login if you have one. Otherwise paste a token:
   - **Classic token:** scopes `repo` and `workflow`.
   - **Fine-grained token:** Contents, Workflows, Issues = read/write; Actions = read;
     Administration = read/write (only needed to create the repo).

   AMRFVS creates a **private** repo for the proofs, for example `you/amrfvs-proofs`.
3. **Folders.** Where the Lean project lives, and where your papers are.
4. **Mathlib.** Downloads Mathlib and its prebuilt cache, about 5 GB.
5. **Notifications.** Desktop notifications on macOS, a Slack/Discord/Teams webhook, and/or a
   GitHub issue per finished paper. GitHub emails you when the issue opens.

Check the setup any time:

```bash
amrfvs doctor --ping
```

## Use it from the terminal

```bash
amrfvs verify ~/papers                 # every .tex/.pdf/.md/.txt in the folder
amrfvs verify ~/papers/my-paper.tex    # one paper
```

For each paper:

1. AMRFVS extracts the results and writes Lean statements.
2. It shows them to you next to the paper's statements and asks you to **approve all**,
   **review one by one**, or **decide later**.
3. It proves each result. Every attempt is compiled; on failure the AI reads the Lean errors,
   writes a short lesson, and tries again.
4. It pushes to GitHub and waits for CI. If CI finds errors, they go back to the AI for
   another repair round.
5. It writes `reports/<paper>.md` and notifies you.

Other commands:

| Command | What it does |
|---|---|
| `amrfvs status [paper]` | Show all jobs, or one paper's progress |
| `amrfvs approve <paper> --all` | Approve statements later (`--item <id>`, `--reject <id>`) |
| `amrfvs resume <paper>` | Continue a job that stopped (for example after fixing a key) |
| `amrfvs report <paper>` | Print the report |
| `amrfvs config show` / `config set <key> <value>` | View or change settings, e.g. `max_proof_attempts 10` |
| `amrfvs config set-key ai` / `set-key github` | Replace a key or token |
| `amrfvs setup-lean` | (Re)create the Lean project and download Mathlib |
| `amrfvs connect` | Print the chat-assistant setup below |

`--yes` skips statement review. The report then says the statements were *auto-approved*.
`--no-push` checks on your computer only.

---

## Use it from ChatGPT, Claude or Cursor (MCP)

AMRFVS is also an MCP server, so a chat assistant can use it as a tool. The assistant sends
the paper text from the conversation, you review the statements in the chat, and the results
end up in your GitHub repo.

Run `amrfvs init` first. The server uses the same settings, keys and repo as the CLI.

### Claude Desktop

Open **Settings → Developer → Edit Config** and add the following to
`claude_desktop_config.json`, then restart Claude:

```json
{
  "mcpServers": {
    "amrfvs": { "command": "amrfvs", "args": ["mcp"] }
  }
}
```

If Claude can't find `amrfvs`, use the full path. `amrfvs connect claude` prints it.

### Claude Code

```bash
claude mcp add amrfvs -- amrfvs mcp
```

### Cursor

Add the same JSON as for Claude Desktop to `~/.cursor/mcp.json`.

### ChatGPT

ChatGPT only connects to MCP servers over HTTPS, so run the HTTP server and expose it through
a tunnel.

1. Start the server and keep it running. It prints an access token.

   ```bash
   amrfvs mcp --http
   ```

2. Open a tunnel. This prints a URL like `https://xyz.trycloudflare.com`.

   ```bash
   cloudflared tunnel --url http://localhost:8765
   ```

3. In ChatGPT, go to **Settings → Apps & Connectors → Advanced**, turn on **Developer mode**,
   then **Create** a connector with:
   - URL: `https://<your-tunnel>/mcp?token=<token>`
   - Authentication: none (the token is in the URL)

   Menu names may differ slightly between ChatGPT versions.

Keep the URL secret: anyone who has it can start jobs on your computer.

### Then paste this into the chat

```text
Use the AMRFVS tools to formally verify the paper(s) I shared in this chat.
For each paper:
1. Call verify_paper with the paper's full text (paper_text) and its title.
2. Poll job_status every minute or so. When it says the statements are ready, call
   review_statements and show me each Lean statement next to the paper's statement,
   pointing out anything marked "suspect". Wait for my approval, then call
   approve_statements with exactly the ids I approve.
3. Keep polling until the job is done, then call get_report and summarise: what was
   fully verified, what was not, and why. Link the GitHub CI run.
```

To verify one specific paper, ask something like *"Run 'On Sums of Squares' through AMRFVS
and put the results in my GitHub"*.

### MCP tools

| Tool | Purpose |
|---|---|
| `setup_status` | Is AMRFVS configured? (no secrets) |
| `list_papers` | Papers in your papers folder |
| `verify_paper` | Start a job from `paper_text` (from the chat) or `paper_path` (inside your papers folder) |
| `job_status` / `list_jobs` | Progress, per-result status, CI link |
| `review_statements` | Lean statements awaiting approval, with back-translations and fidelity flags |
| `approve_statements` | Lock the approved statements and continue |
| `resume_job` | Retry after an error |
| `get_report` | The full markdown report |
| `check_lean` | Compile a Lean snippet in your Mathlib project |

---

## How it works

| Stage | AI/ML technique |
|---|---|
| Extract | LLM structured extraction into a dependency list (a "blueprint") |
| Formalize | Autoformalization, with a compile-and-repair loop on Lean errors |
| Fidelity | Back-translation plus an LLM referee that flags meaning changes |
| Approve | Human-in-the-loop; statements are hash-locked afterwards |
| Prove | Verifier-in-the-loop generation with Reflexion-style lessons carried between attempts |
| Repair | Lean errors (local) and GitHub CI errors are mapped back to the exact result and fed to the prover |
| Report | An LLM classifies each failure: missing Mathlib concept, statement problem, **possible gap in the paper**, proof search exhausted, or tooling |

The Lean workspace is the GitHub repository:

```
AMRFVS/Papers/<Paper>.lean     one file per paper
amrfvs.lock.json               locked statements (CI checks them)
reports/<Paper>.md             reports
scripts/amrfvs_guard.py        the guard CI runs (same code as local checks)
.github/workflows/verify.yml   lean-action build + guard
```

Job state lives in `<workspace>/.amrfvs/`, which git ignores. Your paper text is never
pushed. Only the Lean files and reports are.

## Security notes

- Keys stay on your computer: in the keychain or a `0600` file, never in the repo. The GitHub
  token goes to git as a per-command header and is never written to `.git/config`.
- Generated Lean code may not contain metaprogramming (`elab`, `macro`, `syntax`,
  `simproc`, `initialize`, ...), `#eval`/`run_cmd`, or `IO`. A malicious paper therefore
  can't get AMRFVS to run code on your machine through Lean.
- Through MCP, `paper_path` can only read files inside your papers folder. The HTTP server
  requires the access token.

## Limitations

- Expect routine and mid-level lemmas to be proved. Deep central theorems often end up as a
  precise "here is what is missing" report rather than a full proof.
- PDF text extraction loses some math. LaTeX sources (`.tex`) give much better results.
- Concepts that Mathlib doesn't have yet must be defined in the formalization, which makes
  the statement review even more important.

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest            # uses a scripted AI + the real Lean compiler (no Mathlib needed)
```
