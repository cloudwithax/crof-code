<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://img.shields.io/badge/crof-code-8A2BE2?style=for-the-badge&logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHdpZHRoPSI0MCIgaGVpZ2h0PSI0MCIgdmlld0JveD0iMCAwIDQwIDQwIj48Y2lyY2xlIGN4PSIyMCIgY3k9IjIwIiByPSIxNyIgZmlsbD0ibm9uZSIgc3Ryb2tlPSIjOEEyQkVCIiBzdHJva2Utd2lkdGg9IjMiLz48cGF0aCBkPSJNMTIgMjBsMTYgME0yMCAxMnYxNiIgc3Ryb2tlPSIjOEEyQkVCIiBzdHJva2Utd2lkdGg9IjMiIHN0cm9rZS1saW5lY2FwPSJyb3VuZCIvPjxjaXJjbGUgY3g9IjIwIiBjeT0iMjAiIHI9IjQiIGZpbGw9IiM4QTJCRUIiLz48L3N2Zz4=">
    <img src="https://img.shields.io/badge/crof-code-8A2BE2?style=for-the-badge&logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHdpZHRoPSI0MCIgaGVpZ2h0PSI0MCIgdmlld0JveD0iMCAwIDQwIDQwIj48Y2lyY2xlIGN4PSIyMCIgY3k9IjIwIiByPSIxNyIgZmlsbD0ibm9uZSIgc3Ryb2tlPSIjOEEyQkVCIiBzdHJva2Utd2lkdGg9IjMiLz48cGF0aCBkPSJNMTIgMjBsMTYgME0yMCAxMnYxNiIgc3Ryb2tlPSIjOEEyQkVCIiBzdHJva2Utd2lkdGg9IjMiIHN0cm9rZS1saW5lY2FwPSJyb3VuZCIvPjxjaXJjbGUgY3g9IjIwIiBjeT0iMjAiIHI9IjQiIGZpbGw9IiM4QTJCRUIiLz48L3N2Zz4=" alt="crof-code">
  </picture>
</p>

<p align="center">
  <b>An extended coding agent built on crof.ai</b>
</p>

<p align="center">
  <a href="https://pypi.org/project/crof-code/"><img src="https://img.shields.io/pypi/v/crof-code?color=8A2BE2&label=%20" alt="PyPI"></a>
  <a href="https://pypi.org/project/crof-code/"><img src="https://img.shields.io/pypi/pyversions/crof-code?color=8A2BE2&label=%20" alt="Python versions"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-8A2BE2" alt="MIT"></a>
</p>

---

## What this is

Crof Code is a coding agent that runs in your terminal. Give it a prompt, and it reads files, edits code, runs shell commands, searches the web — the usual developer stuff, minus the context switching.

It started as a fork of [Claude Code](https://github.com/anthropics/claude-code) but it's drifted in its own direction over time:

- A **Textual TUI** instead of raw terminal output. The chat interface, streaming markdown, and slash command autocomplete live inside a proper app.
- **MCP support** built in. You can plug in any server that speaks the Model Context Protocol — web search, databases, internal APIs, whatever you have.
- **Skills** for extending the agent's instructions. Drop a markdown file in `~/.crof/skills/` and the agent loads it as system context on startup.
- **LSP integration** so the agent can check for compile errors after editing files (and fix them before you notice).
- **Session management** with JSONL logs, recall/search, compaction, and session resume.
- A **plan mode** where the agent can only read files and discuss approaches - no edits, no shell commands.

## Quick start

```bash
pip install crof-code
crof
```

First run walks you through setting an API key and picking a model. After that you're in the TUI and can start asking for things.

### From source

```bash
git clone https://github.com/cloudwithax/crof-code
cd crof-code
pip install -e .
crof
```

## Commands

All the slash commands available inside the session:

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

The agent also reads a `CROF.md` file in your project root if one exists - it injects the contents as system context so you can set project conventions and notes.

## MCP servers

You can add MCP servers with:

```bash
crof mcp add my-server --command npx --arg @my/mcp-server
crof mcp add web-search --url http://localhost:3000/mcp
```

Or from inside the TUI with `/mcp add`. See `/mcp help` for all the flags.

## Skills

Skills are markdown files in `~/.crof/skills/` or `<project>/.crof/skills/` that get loaded as instructions for the agent. You can scaffold a new one with:

```bash
crof skill new my-skill --project
# or
/skill new my-skill from inside the TUI
```

## LSP

If you have language servers installed (Pyright, typescript-language-server, etc.), Crof Code starts them automatically and checks for errors after every file edit. The agent can fix what it broke before you even notice.

## License

MIT
