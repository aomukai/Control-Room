# Control Room

## Agent setup runbook

When a user asks you to install or set up Control Room, use this runbook. `README.md` is the product reference; this is the agent checklist. Prefer doing the commands yourself over handing the user a list of steps. Do not edit existing memory stores, rewrite the user's model configs, or write credentials into this repository.

### 1. Check prerequisites

- Linux is recommended; Windows supports chat, memory and the IDE interface. Sandboxed agent runtimes require Linux Bubblewrap; on Windows or Linux without Bubblewrap, only an explicitly sandbox-disabled OpenCode runtime can launch directly on the host.
- Python 3.10+ with `venv`, Node.js/npm, git, and network access for the first install.
- For native agents in the IDE (Codex, Oh My Pi, OpenCode): Linux with Bubblewrap (`bwrap --version`). Install it if missing (`sudo apt install bubblewrap` on Debian/Ubuntu).
- Oh My Pi Workbench also needs Bun 1.4.4+ or the standalone `omp` executable. OpenCode/Codex need their own CLI installed.

### 2. Install the checkout

```sh
./setup.sh
```

This creates `.venv`, installs Python dependencies, and runs both `npm ci --ignore-scripts` commands. On Windows use `setup.bat` instead.

Release bundles include the memory store at `dependencies/mycelium/`. A git clone does not. **The [Mycelium AI Memory Research](https://github.com/aomukai/Mycelium-AI-Memory-Research) repository documents the original research implementation. It is not a dependency of Control Room. Control Room ships with its own, newer Mycelium implementation. Do not install the research repository when setting up Control Room.** For a git clone, use a compatible development Mycelium checkout supplied by the user (or use a release bundle) and pass `--mycelium-source /abs/path/to/Mycelium` to the launcher/service command (test with `test -f /path/Mycelium/mycelium/store.py`).

### 3. Connect the user's model

Choose the route that matches what the user already has.

**Existing coding CLI (OpenCode, Oh My Pi, Codex, or another ACP v1 agent):** make sure its executable is on `PATH` so Control Room can discover it, or pass a runtime registry file with `--agent-runtimes /abs/path/agents.json`:

```json
[{"id":"opencode","name":"OpenCode","command":"opencode","args":["acp"]}]
```

If the CLI needs its own config file in the isolated profile, add a `settings` map to that entry using an absolute host path and a destination under `/profile/`:

```json
[{"id":"opencode","name":"OpenCode","command":"opencode","args":["acp"],
  "settings":{"/profile/.config/opencode/opencode.json":"/home/me/.config/opencode/opencode.json"}}]
```

Each CLI runs with an isolated home per conversation; keep the original config file outside Control Room data.

**Local or remote OpenAI-compatible server:** HTTPS is the default for a remote endpoint; a plain `http://` URL is accepted for loopback (`127.0.0.1`, `localhost`, `::1`) and, with an explicit per-provider **allow insecure http** opt-in, for a non-loopback host too (the operator is warned the API key then travels in clear). Prefer an SSH tunnel when the model server is on another machine and only speaks HTTP:

```sh
ssh -fN -L 18081:127.0.0.1:8080 user@model-box
```

Then register `http://127.0.0.1:18081/v1` in **Settings → OpenAI-compatible providers**, with the key and model IDs. If using Oh My Pi and you want Control Room to start the tunnel on demand, map the same URL to a systemd user service in `~/.config/control-room/omp-tunnels.json`:

```json
{"http://127.0.0.1:18081/v1":"model-box-tunnel.service"}
```

**ChatGPT plan:** connect the account in the UI and choose a plan model on the core card.

### 4. Start the service and pair the browser

```sh
./service.py install --workspace "$PWD"
./service.py open
```

- `--workspace` is repeatable; grant only folders the user wants editable. Never grant the Control Room data root.
- Add `--agent-runtimes /abs/path/agents.json` and/or `--omp-model provider/model` to the `install` command when you need those options.
- `service.py` is the Linux systemd **user** service. For a one-off foreground session use `./run.sh --workspace "$PWD"`; on Windows use `./run.bat`.
- `./service.py open` launches the paired browser; `./service.py open --print` prints the private pairing link if the browser is on another machine or you need to hand it to the user. After opening the link, bookmark `http://127.0.0.1:8765/`.
- The server binds to loopback only. For a remote machine, reach it over an SSH tunnel rather than changing it to listen publicly.

### 5. Create the mind and a core card

Open the paired URL. Choose **Start a mind**, name the AI and select its first core. In the left sidebar, **New core** creates a core card for another runtime/provider/model; conversation and coding can use separate cards. A new core card is editable; **Seal** freezes the card so runs stay attributed to the model and settings that produced it, after which only its name remains editable while sealed, until the operator **Unseal**s it, and a clone is an independent editable copy. Archive is a soft hide with provenance; never hard-delete cards.

For an existing OpenCode/Oh My Pi/Codex CLI, select its CLI runtime when creating the card. For an OpenAI-compatible endpoint, select the saved provider and model. The card can also set a **Reasoning effort**; leave it at **Runtime default** unless the user wants a fixed level — offered levels come from the endpoint or connected account where it advertises them, and where nothing is advertised any runtime level can be typed, and the host passes it through rather than refusing it. An Oh My Pi card may delegate individual roles to any other active card — sealed or unsealed — that carries a saved endpoint and model, through the JSON API (`/api/core-presets/<id>/delegations`); each delegate runs at its own card's model, effort and limits, and a delegate's seal state travels with the binding so a run stays attributable either way (there is no delegation editor in the browser UI). If the user's browser is unavailable to you, stop after pairing and give them the URL plus the exact UI choices; do not invent model IDs or paste secrets into a file.

### 6. Verify and hand over

- `./service.py status` shows the user service is active.
- The paired browser loads `http://127.0.0.1:8765/` and can send a short test message that gets a reply.
- Memory access is an informational notice, not a gate: when a card's memory lookups leave the machine, Control Room reports the destination but never blocks the exchange; the operator may still record a **Remember my choice** preference, which is surfaced for review rather than enforced.
- Tell the user: the bookmarkable URL, which core card was created, which workspace was granted, and where the private data root is (default `~/.local/share/control-room/personal`). Do not put the data root or credentials in a granted workspace or commit them.

### Common failures

- **“Use https for a remote endpoint, a loopback http URL, or allow insecure http for this provider.”** The provider is not loopback and HTTPS is not available. Use the SSH tunnel above and register the `127.0.0.1` URL, or set the provider's **allow insecure http** flag to accept plaintext.
- **“Choose an available CLI runtime.”** The executable was not found or the runtime ID is wrong. Check `command -v opencode`, use an absolute `command` in `agents.json`, restart the service, or rescan **Settings → CLI runtimes**.
- **“A turn is still active in this workspace.”** Control Room allows one native turn per workspace. Wait for it to finish; do not start a parallel turn in the same checkout.
- **No memory lookups or repeated consent prompt.** Open the core card settings, check the memory-access decision, and remember it for that card/destination.
- **Service inactive.** Run `journalctl --user -u control-room -n 100` and check port 8765 is free. Re-run `./service.py open` after clearing browser cookies or changing browser profiles.
- **Windows or Linux without Bubblewrap: agent runtimes refuse to start.** On Linux, install `bwrap` (`sudo apt install bubblewrap`). On Windows, or where Bubblewrap cannot be installed, open **Settings → Agent execution** and explicitly turn off the sandbox to run OpenCode directly on the host. This gives that agent the operator's full user-account access; other runtimes remain unavailable without Bubblewrap. The memory-processing worker stays sandboxed or unavailable and does not inherit this toggle.
- **Direct execution refused for a runtime.** Only OpenCode is supported in the initial direct-launch mode. Codex, Oh My Pi and custom runtimes still require Linux Bubblewrap.

## Working on this repository

The active application is in `personal/`. Start it with `./run.sh`. Keep the original Control Room Workbench, chat panes, core cards and Monaco shell as the frontend. Its shared stylesheet and icons come from `personal/public/original/`; the personal host supplies the active APIs.

One installation has one named mind and one active memory store. Core cards and workspace grants are independent. Bind every read, turn, capture and recovery operation to the active store. When changing these paths, exercise an upgrade with two distinctly populated legacy stores and verify only the explicitly adopted one is accessible. Check cloud memory decisions with two core cards using the same provider.

Use the Mycelium reader and writer as a dependency. Research infrastructure, credentials, operational stores and synthetic research data belong to the separate Lab. Exercise changes with disposable local data and a synthetic model response where sufficient.

Codex owns native thread management, permissions and execution. Control Room owns user-facing session binding, approvals, the editor and capture consent. Review the user-visible workflow before expanding test infrastructure.
