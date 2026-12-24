# Documentation

The [root README](../README.md) covers agent-board: what it is and how to
install it. Everything else is here; the SDK itself starts at [sdk.md](sdk.md).

## Design spec

[design/README.md](design/README.md) is the main design document: how the
SDK and agent-board fit together, the key flows and the rules that cut
across them. It links to a sub-spec per area that says what every source
file does, as numbered rules. Start there before changing code; edit the
spec with the code, and paste its sections into prompts for code changes.

## Guides

| Page | Contents |
|---|---|
| [sdk.md](sdk.md) | The SDK: install as a library, quick start, agent YAML, tools, Discord, A2A, development |
| [sdk-api.md](sdk-api.md) | SDK API reference: every exported class and function |
| [agent-board.md](agent-board.md) | agent-board: machines, the board, peer chat, kill switch |
| [deployment.md](deployment.md) | Installing agents by hand: the self-contained installer and supervisord (`install.sh`) |
| [a2ui.md](a2ui.md) | The A2UI web client: setup, custom components, test pages |

## Examples

Each page goes with a folder under [`examples/`](../examples/).

| Page | Example |
|---|---|
| [examples/simple_agent.md](examples/simple_agent.md) | The smallest agent |
| [examples/lean_agent.md](examples/lean_agent.md) | Lean runtime with a skill |
| [examples/adk_agent.md](examples/adk_agent.md) | Google ADK runtime |
| [examples/deepagent_agent.md](examples/deepagent_agent.md) | Deepagents runtime |
| [examples/a2a_lean.md](examples/a2a_lean.md) | A lean agent served over A2A |
| [examples/discord_bot.md](examples/discord_bot.md) | A Discord bot |
| [examples/llm_wiki.md](examples/llm_wiki.md) | A wiki kept by an agent |
| [examples/workflow.md](examples/workflow.md) | A multi-agent workflow |
