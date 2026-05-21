<p align="center">
  <img src="banner.png" alt="crof-code" width="600">
</p>

<p align="center">
  An extended coding agent built on crof.ai
</p>

<p align="center">
  <a href="https://pypi.org/project/crof-code/"><img src="https://img.shields.io/pypi/v/crof-code?color=8A2BE2&label=%20" alt="PyPI"></a>
  <a href="https://pypi.org/project/crof-code/"><img src="https://img.shields.io/pypi/pyversions/crof-code?color=8A2BE2&label=%20" alt="Python versions"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-8A2BE2" alt="MIT"></a>
</p>

<p align="center">
  <a href="#features">Features</a> •
  <a href="#installation">Installation</a> •
  <a href="#commands">Commands</a> •
  <a href="#mcp-servers">MCP</a> •
  <a href="#skills">Skills</a> •
  <a href="#license">License</a>
</p>

---

## Features

- **Textual TUI** — a proper terminal app instead of raw stdout. Streaming markdown, slash command autocomplete, the whole deal.
- **MCP support** built in. Plug in any server that speaks the Model Context Protocol — web search, databases, internal APIs, whatever you have.
- **Skills system** — drop a markdown file in `~/.crof/skills/` and the agent loads it as system context on startup.
- **LSP integration** — starts your language servers automatically and checks for errors after every file edit. The agent fixes what it broke before you notice.
- **Session management** — JSONL logs, full-text recall/search, message compaction, and session resume.
- **Plan mode** — the agent can only read files and discuss approaches. No edits, no shell commands.
- **YOLO mode** — skip confirmation prompts when you're feeling dangerous.

## Installation

```bash
pip install crof-code
crof
```

First run walks you through setting an API key and picking a model. After that you're in the TUI and you can start asking for things.

### From source

```bash
git clone https://github.com/cloudwithax/crof-code
cd crof-code
pip install -e .
crof
```

## Commands

Slash commands available inside the session:

| Command | What it does |
|---|---|
| `/model` | Switch models mid-session |
| `/cost` | Check token usage and crof.ai quota |
| `/compact` | Summarize older messages to free context |
| `/recall` | Search past conversation history |
| `/plan` | Toggle read-only planning mode |
| `/yolo` | Skip confirmation prompts on risky commands |
| `/mcp` | Add, remove, list MCP servers |
| `/skill` | List, inspect, scaffold agent skills |
| `/improve` | Rewrite a vague prompt into something sharper |
| `/todos` | Show the agent's todo list |

For the full list, type `/help` in the TUI.

## Configuration

Crof Code looks for config in standard XDG locations (`~/.config/crof/` on Linux, `~/Library/Application Support/crof/` on macOS). You can change most settings from within the session using slash commands.

The agent also reads a `CROF.md` file in your project root if one exists — it injects the contents as system context so you can set project conventions and notes.

## MCP Servers

Add MCP servers from the command line:

```bash
crof mcp add my-server --command npx --arg @my/mcp-server
crof mcp add web-search --url http://localhost:3000/mcp
```

Or from inside the TUI with `/mcp add`. See `/mcp help` for all the flags.

## Skills

Skills are markdown files in `~/.crof/skills/` or `<project>/.crof/skills/` that get loaded as instructions for the agent. Scaffold a new one with:

```bash
crof skill new my-skill --project
```

Or from inside the TUI: `/skill new my-skill --project`

## LSP

If you have language servers installed (Pyright, typescript-language-server, etc.), Crof Code starts them automatically and checks for errors after every file edit. The agent can fix what it broke before you even notice.

## License

MIT — see [LICENSE](LICENSE).
