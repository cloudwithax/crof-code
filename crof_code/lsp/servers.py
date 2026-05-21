"""Built-in LSP server definitions for popular languages.

Each server entry describes:
  - id: unique server name
  - extensions: list of file extensions this server handles
  - root: strategy to find the project root (lookup markers)
  - spawn: how to start the server (command, args, env, initialization options)

Mirrors the coverage of opencode's built-in LSP servers.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class LSPServerDef:
    id: str
    extensions: list[str]
    root_markers: list[str]  # files that indicate project root (walk up)
    root_exclude: list[str] = field(default_factory=list)
    command: list[str] | None = None  # None = computed dynamically
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    initialization: dict = field(default_factory=dict)
    auto_install: bool = True  # can auto-install via npm/dotnet/go etc.
    check_command: str | None = None  # command to check availability


def find_which(name: str) -> str | None:
    """Find an executable in PATH."""
    return shutil.which(name)


def find_which_npm(package: str, binary: str | None = None) -> str | None:
    """Find a binary installed via npm."""
    bin_name = binary or package
    which = find_which(bin_name)
    if which:
        return which
    # Check node_modules/.bin
    return None


def find_root(file_path: str, markers: list[str],
              stop_dir: str | None = None,
              exclude: list[str] | None = None) -> str | None:
    """Walk up from file_path looking for one of the marker files."""
    path = Path(file_path).resolve()
    if not path.is_file():
        path = path / "__init__.py" if path.is_dir() else path

    current = path.parent if path.is_file() else path
    stop = Path(stop_dir).resolve() if stop_dir else None

    while True:
        # Check for exclusion markers
        if exclude:
            for ex in exclude:
                if (current / ex).exists():
                    return None  # excluded, skip this root

        # Check for inclusion markers
        for marker in markers:
            if (current / marker).exists():
                return str(current)

        if stop and current == stop:
            break
        if current.parent == current:
            break
        current = current.parent

    return None


def _npmi(package: str, global_bin_dir: str | None = None) -> str | None:
    """Install an npm package and return the binary path."""
    bin_dir = global_bin_dir or str(Path.home() / ".crof" / "lsp-bin" / "node_modules" / ".bin")
    npm_cmd = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm_cmd:
        return None

    package_name = package.split("/")[-1] if "/" in package else package
    binary = package_name.replace("@", "").replace("/", "-")

    # Check if already installed
    bin_path = os.path.join(bin_dir, binary)
    if os.path.exists(bin_path):
        return bin_path

    try:
        subprocess.run(
            [npm_cmd, "install", "--prefix", str(Path(bin_dir).parent),
             package, "--no-save"],
            capture_output=True, timeout=120,
        )
    except Exception:
        return None

    if os.path.exists(bin_path):
        return bin_path
    return None


def _go_install(pkg: str, bin_dir: str) -> str | None:
    """Install a Go tool."""
    go = find_which("go")
    if not go:
        return None

    binary = pkg.split("/")[-1]
    bin_path = os.path.join(bin_dir, binary)
    if os.path.exists(bin_path):
        return bin_path

    try:
        subprocess.run(
            [go, "install", pkg + "@latest"],
            env={**os.environ, "GOBIN": bin_dir},
            capture_output=True, timeout=120,
        )
    except Exception:
        return None
    return bin_path if os.path.exists(bin_path) else None


def _dotnet_install(tool: str) -> str | None:
    """Install a .NET global tool."""
    dotnet = find_which("dotnet")
    if not dotnet:
        return None

    binary = tool
    which = find_which(binary)
    if which:
        return which

    try:
        subprocess.run(
            ["dotnet", "tool", "install", "--global", tool],
            capture_output=True, timeout=120,
        )
    except Exception:
        return None
    return find_which(binary)


# ---------- Built-in LSP server definitions ----------

BUILTIN_SERVERS: dict[str, LSPServerDef] = {}

# --- TypeScript / JavaScript ---
BUILTIN_SERVERS["typescript"] = LSPServerDef(
    id="typescript",
    extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"],
    root_markers=["package-lock.json", "bun.lockb", "bun.lock", "pnpm-lock.yaml", "yarn.lock"],
    root_exclude=["deno.json", "deno.jsonc"],
    auto_install=True,
    initialization={"tsserver": {}},
)

# --- Deno ---
BUILTIN_SERVERS["deno"] = LSPServerDef(
    id="deno",
    extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs"],
    root_markers=["deno.json", "deno.jsonc"],
    command=["deno", "lsp"],
    check_command="deno",
)

# --- Vue ---
BUILTIN_SERVERS["vue"] = LSPServerDef(
    id="vue",
    extensions=[".vue"],
    root_markers=["package-lock.json", "bun.lockb", "bun.lock", "pnpm-lock.yaml", "yarn.lock"],
    auto_install=True,
)

# --- Svelte ---
BUILTIN_SERVERS["svelte"] = LSPServerDef(
    id="svelte",
    extensions=[".svelte"],
    root_markers=["package-lock.json", "bun.lockb", "bun.lock", "pnpm-lock.yaml", "yarn.lock"],
    auto_install=True,
)

# --- Astro ---
BUILTIN_SERVERS["astro"] = LSPServerDef(
    id="astro",
    extensions=[".astro"],
    root_markers=["package-lock.json", "bun.lockb", "bun.lock", "pnpm-lock.yaml", "yarn.lock"],
    auto_install=True,
)

# --- ESLint ---
BUILTIN_SERVERS["eslint"] = LSPServerDef(
    id="eslint",
    extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue"],
    root_markers=["package-lock.json", "bun.lockb", "bun.lock", "pnpm-lock.yaml", "yarn.lock", "package.json"],
    auto_install=True,
)

# --- Oxlint ---
BUILTIN_SERVERS["oxlint"] = LSPServerDef(
    id="oxlint",
    extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".astro", ".svelte"],
    root_markers=[".oxlintrc.json", "package-lock.json", "bun.lockb", "bun.lock",
                  "pnpm-lock.yaml", "yarn.lock", "package.json"],
    auto_install=True,
)

# --- Biome ---
BUILTIN_SERVERS["biome"] = LSPServerDef(
    id="biome",
    extensions=[".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
                ".json", ".jsonc", ".vue", ".astro", ".svelte", ".css", ".html"],
    root_markers=["biome.json", "biome.jsonc", "package-lock.json", "bun.lockb",
                  "bun.lock", "pnpm-lock.yaml", "yarn.lock"],
    auto_install=True,
)

# --- Python (Pyright) ---
BUILTIN_SERVERS["pyright"] = LSPServerDef(
    id="pyright",
    extensions=[".py", ".pyi"],
    root_markers=["pyproject.toml", "setup.py", "setup.cfg",
                  "requirements.txt", "Pipfile", "pyrightconfig.json"],
    auto_install=True,
)

# --- Python (ty) ---
BUILTIN_SERVERS["ty"] = LSPServerDef(
    id="ty",
    extensions=[".py", ".pyi"],
    root_markers=["pyproject.toml", "ty.toml", "setup.py", "setup.cfg",
                  "requirements.txt", "Pipfile", "pyrightconfig.json"],
    check_command="ty",
    command=["ty", "server"],
)

# --- Go (gopls) ---
BUILTIN_SERVERS["gopls"] = LSPServerDef(
    id="gopls",
    extensions=[".go"],
    root_markers=["go.mod", "go.sum", "go.work"],
    auto_install=True,
    check_command="gopls",
)

# --- Rust (rust-analyzer) ---
BUILTIN_SERVERS["rust-analyzer"] = LSPServerDef(
    id="rust-analyzer",
    extensions=[".rs"],
    root_markers=["Cargo.toml", "Cargo.lock"],
    check_command="rust-analyzer",
    command=["rust-analyzer"],
)

# --- Java (JDTLS) ---
BUILTIN_SERVERS["jdtls"] = LSPServerDef(
    id="jdtls",
    extensions=[".java"],
    root_markers=["pom.xml", "build.gradle", "build.gradle.kts", ".project", ".classpath"],
    check_command="java",
)

# --- Kotlin ---
BUILTIN_SERVERS["kotlin-ls"] = LSPServerDef(
    id="kotlin-ls",
    extensions=[".kt", ".kts"],
    root_markers=["settings.gradle.kts", "settings.gradle", "gradlew", "gradlew.bat",
                  "build.gradle.kts", "build.gradle", "pom.xml"],
    auto_install=True,
)

# --- Swift (sourcekit-lsp) ---
BUILTIN_SERVERS["sourcekit-lsp"] = LSPServerDef(
    id="sourcekit-lsp",
    extensions=[".swift"],
    root_markers=["Package.swift"],
    check_command="sourcekit-lsp",
    command=["sourcekit-lsp"],
)

# --- C# / Roslyn ---
BUILTIN_SERVERS["csharp"] = LSPServerDef(
    id="csharp",
    extensions=[".cs", ".csx"],
    root_markers=[".slnx", ".sln", ".csproj", "global.json"],
    auto_install=True,
)

# --- F# ---
BUILTIN_SERVERS["fsharp"] = LSPServerDef(
    id="fsharp",
    extensions=[".fs", ".fsi", ".fsx", ".fsscript"],
    root_markers=[".slnx", ".sln", ".fsproj", "global.json"],
    auto_install=True,
)

# --- C/C++ (clangd) ---
BUILTIN_SERVERS["clangd"] = LSPServerDef(
    id="clangd",
    extensions=[".c", ".cpp", ".cc", ".cxx", ".c++", ".h", ".hpp", ".hh", ".hxx", ".h++"],
    root_markers=["compile_commands.json", "compile_flags.txt", ".clangd"],
    auto_install=True,
    args=["--background-index", "--clang-tidy"],
    check_command="clangd",
)

# --- Ruby (rubocop / ruby-lsp) ---
BUILTIN_SERVERS["ruby-lsp"] = LSPServerDef(
    id="ruby-lsp",
    extensions=[".rb", ".rake", ".gemspec", ".ru"],
    root_markers=["Gemfile"],
    auto_install=True,
    check_command="rubocop",
)

# --- Elixir ---
BUILTIN_SERVERS["elixir-ls"] = LSPServerDef(
    id="elixir-ls",
    extensions=[".ex", ".exs"],
    root_markers=["mix.exs", "mix.lock"],
    auto_install=True,
)

# --- PHP (intelephense) ---
BUILTIN_SERVERS["php"] = LSPServerDef(
    id="php",
    extensions=[".php"],
    root_markers=["composer.json", "composer.lock"],
    auto_install=True,
)

# --- Lua ---
BUILTIN_SERVERS["lua-ls"] = LSPServerDef(
    id="lua-ls",
    extensions=[".lua"],
    root_markers=[".luarc.json", ".luarc.jsonc", ".luacheckrc",
                  ".stylua.toml", "stylua.toml", "selene.toml", "selene.yml"],
    auto_install=True,
)

# --- Zig (zls) ---
BUILTIN_SERVERS["zls"] = LSPServerDef(
    id="zls",
    extensions=[".zig", ".zon"],
    root_markers=["build.zig"],
    auto_install=True,
)
BUILTIN_SERVERS["zls"].check_command = "zls"

# --- Haskell (HLS) ---
BUILTIN_SERVERS["haskell-language-server"] = LSPServerDef(
    id="haskell-language-server",
    extensions=[".hs", ".lhs"],
    root_markers=["stack.yaml", "cabal.project", "hie.yaml"],
    check_command="haskell-language-server-wrapper",
)

# --- Julia ---
BUILTIN_SERVERS["julia"] = LSPServerDef(
    id="julia",
    extensions=[".jl"],
    root_markers=["Project.toml", "Manifest.toml"],
    check_command="julia",
)

# --- Dart ---
BUILTIN_SERVERS["dart"] = LSPServerDef(
    id="dart",
    extensions=[".dart"],
    root_markers=["pubspec.yaml", "analysis_options.yaml"],
    command=["dart", "language-server", "--lsp"],
    check_command="dart",
)

# --- Ocaml ---
BUILTIN_SERVERS["ocaml-lsp"] = LSPServerDef(
    id="ocaml-lsp",
    extensions=[".ml", ".mli"],
    root_markers=["dune-project", "dune-workspace", ".merlin", "opam"],
    check_command="ocamllsp",
)

# --- Bash ---
BUILTIN_SERVERS["bash"] = LSPServerDef(
    id="bash",
    extensions=[".sh", ".bash", ".zsh", ".ksh"],
    root_markers=[],  # root = cwd
    auto_install=True,
)

# --- Terraform ---
BUILTIN_SERVERS["terraform"] = LSPServerDef(
    id="terraform",
    extensions=[".tf", ".tfvars"],
    root_markers=[".terraform.lock.hcl", "terraform.tfstate"],
    auto_install=True,
)

# --- Dockerfile ---
BUILTIN_SERVERS["dockerfile"] = LSPServerDef(
    id="dockerfile",
    extensions=[".dockerfile", "Dockerfile"],
    root_markers=[],  # root = cwd
    auto_install=True,
)

# --- Prisma ---
BUILTIN_SERVERS["prisma"] = LSPServerDef(
    id="prisma",
    extensions=[".prisma"],
    root_markers=["schema.prisma", "prisma/schema.prisma", "prisma"],
    command=["prisma", "language-server"],
    check_command="prisma",
)

# --- YAML ---
BUILTIN_SERVERS["yaml-ls"] = LSPServerDef(
    id="yaml-ls",
    extensions=[".yaml", ".yml"],
    root_markers=["package-lock.json", "bun.lockb", "bun.lock", "pnpm-lock.yaml", "yarn.lock"],
    auto_install=True,
)

# --- Nix (nixd) ---
BUILTIN_SERVERS["nixd"] = LSPServerDef(
    id="nixd",
    extensions=[".nix"],
    root_markers=["flake.nix"],
    check_command="nixd",
)

# --- LaTeX (texlab) ---
BUILTIN_SERVERS["texlab"] = LSPServerDef(
    id="texlab",
    extensions=[".tex", ".bib"],
    root_markers=[".latexmkrc", "latexmkrc", ".texlabroot", "texlabroot"],
    auto_install=True,
)

# --- Gleam ---
BUILTIN_SERVERS["gleam"] = LSPServerDef(
    id="gleam",
    extensions=[".gleam"],
    root_markers=["gleam.toml"],
    command=["gleam", "lsp"],
    check_command="gleam",
)

# --- Clojure ---
BUILTIN_SERVERS["clojure-lsp"] = LSPServerDef(
    id="clojure-lsp",
    extensions=[".clj", ".cljs", ".cljc", ".edn"],
    root_markers=["deps.edn", "project.clj", "shadow-cljs.edn", "bb.edn", "build.boot"],
    check_command="clojure-lsp",
    command=["clojure-lsp", "listen"],
)

# --- Typst (tinymist) ---
BUILTIN_SERVERS["tinymist"] = LSPServerDef(
    id="tinymist",
    extensions=[".typ", ".typc"],
    root_markers=["typst.toml"],
    auto_install=True,
)


def get_server_for_file(file_path: str, cwd: str | None = None) -> str | None:
    """Return the server id that should handle the given file, or None."""
    ext = os.path.splitext(file_path)[1].lower()
    candidates = [s for s in BUILTIN_SERVERS.values() if ext in s.extensions]
    if not candidates:
        return None

    # For each candidate, try to find a root marker
    for server in candidates:
        if not server.root_markers:
            # No markers needed (bash, dockerfile) — server will figure it out
            return server.id
        root = find_root(file_path, server.root_markers,
                         stop_dir=cwd, exclude=server.root_exclude)
        if root is not None:
            return server.id

    # If no root found but we have a cwd, check if cwd has any marker
    if cwd:
        for server in candidates:
            if server.root_markers:
                # Last resort: check current working directory
                for marker in server.root_markers:
                    # Handle glob-like markers
                    if "*" in marker:
                        continue
                    if (Path(cwd) / marker).exists():
                        return server.id

    # Fallback: return the first candidate if it's a project-agnostic server
    for server in candidates:
        if not server.root_markers:
            return server.id

    return None


def resolve_server_command(server: LSPServerDef, cwd: str) -> tuple[list[str], dict, str | None]:
    """Resolve (command_args, env, error) for a server.

    Returns (command_list, merged_env, error_string).
    If error is non-None, the server cannot be started.
    """
    # For servers with a check_command, verify it exists
    if server.check_command:
        if not find_which(server.check_command):
            return [], {}, f"{server.check_command} not found in PATH"

    # If command is hardcoded, use it
    if server.command:
        cmd = server.command[:]
        if server.args:
            cmd.extend(server.args)
        return cmd, dict(server.env), None

    # Dynamic resolution based on server id
    global_bin = str(Path.home() / ".crof" / "lsp-bin")
    os.makedirs(global_bin, exist_ok=True)

    if server.id == "typescript":
        # First check if typescript-language-server is in PATH
        tss = find_which("typescript-language-server")
        if tss:
            return [tss, "--stdio"], dict(server.env), None

        # Try to resolve via node_modules
        ts_server = _find_in_node_modules(cwd, "typescript-language-server")
        if ts_server:
            return [ts_server, "--stdio"], dict(server.env), None

        # Try to auto-install
        if server.auto_install:
            npmi = _npmi("typescript-language-server", global_bin)
            if npmi:
                return [npmi, "--stdio"], dict(server.env), None

        return [], {}, "typescript-language-server not found (install with: npm i -g typescript-language-server)"

    if server.id in ("vue", "svelte", "astro", "eslint", "biome", "oxlint",
                     "bash", "dockerfile", "yaml-ls", "php"):
        # npm-based servers
        npm_name = _npm_package_for(server.id)
        if not npm_name:
            return [], {}, f"no npm package known for {server.id}"

        # Check PATH first
        binary = _npm_binary_name(server.id)
        which = find_which(binary)
        if which:
            return [which, "--stdio"], dict(server.env), None

        # Check node_modules
        in_mods = _find_in_node_modules(cwd, binary)
        if in_mods:
            return [in_mods, "--stdio"], dict(server.env), None

        # Auto-install
        if server.auto_install:
            installed = _npmi(npm_name, global_bin)
            if installed:
                return [installed, "--stdio"], dict(server.env), None

        return [], {}, f"{binary} not found (install with: npm i -g {npm_name})"

    if server.id == "gopls":
        which = find_which("gopls")
        if which:
            return [which], dict(server.env), None
        # Auto-install via Go
        installed = _go_install("golang.org/x/tools/gopls", global_bin)
        if installed:
            return [installed], dict(server.env), None
        return [], {}, "gopls not found (install with: go install golang.org/x/tools/gopls@latest)"

    if server.id == "csharp":
        which = find_which("roslyn-language-server")
        if which:
            return [which, "--stdio", "--autoLoadProjects"], dict(server.env), None
        installed = _dotnet_install("roslyn-language-server")
        if installed:
            return [installed, "--stdio", "--autoLoadProjects"], dict(server.env), None
        return [], {}, "roslyn-language-server not found (install with: dotnet tool install --global roslyn-language-server)"

    if server.id == "fsharp":
        which = find_which("fsautocomplete")
        if which:
            return [which], dict(server.env), None
        installed = _dotnet_install("fsautocomplete")
        if installed:
            return [installed], dict(server.env), None
        return [], {}, "fsautocomplete not found (install with: dotnet tool install fsautocomplete --tool-path ~/.dotnet/tools)"

    if server.id == "kotlin-ls":
        which = find_which("kotlin-lsp")
        if which:
            return [which, "--stdio"], dict(server.env), None
        return [], {}, "kotlin-lsp not found"

    if server.id == "clangd":
        which = find_which("clangd")
        if which:
            return [which] + list(server.args), dict(server.env), None
        return [], {}, "clangd not found"

    if server.id == "ocaml-lsp":
        which = find_which("ocamllsp")
        if which:
            return [which], dict(server.env), None
        return [], {}, "ocamllsp not found"

    if server.id == "nixd":
        which = find_which("nixd")
        if which:
            return [which], dict(server.env), None
        return [], {}, "nixd not found"

    if server.id == "haskell-language-server":
        which = find_which("haskell-language-server-wrapper")
        if which:
            return [which, "--lsp"], dict(server.env), None
        return [], {}, "haskell-language-server-wrapper not found"

    if server.id == "jdtls":
        java = find_which("java")
        if not java:
            return [], {}, "java not found (required for JDTLS)"
        # JDTLS needs a launcher jar — complex, return error
        return [], {}, "JDTLS requires manual setup (see eclipse.org/jdtls)"

    if server.id == "lua-ls":
        which = find_which("lua-language-server")
        if which:
            return [which], dict(server.env), None
        return [], {}, "lua-language-server not found"

    if server.id == "elixir-ls":
        which = find_which("elixir-ls")
        if which:
            return [which], dict(server.env), None
        return [], {}, "elixir-ls not found"

    if server.id == "ruby-lsp":
        which = find_which("rubocop")
        if which:
            return [which, "--lsp"], dict(server.env), None
        return [], {}, "rubocop not found (install with: gem install rubocop)"

    if server.id == "terraform":
        which = find_which("terraform-ls")
        if which:
            return [which, "serve"], dict(server.env), None
        return [], {}, "terraform-ls not found"

    if server.id == "zls":
        which = find_which("zls")
        if which:
            return [which], dict(server.env), None
        return [], {}, "zls not found"

    if server.id == "tinymist":
        which = find_which("tinymist")
        if which:
            return [which], dict(server.env), None
        return [], {}, "tinymist not found"

    if server.id == "texlab":
        which = find_which("texlab")
        if which:
            return [which], dict(server.env), None
        return [], {}, "texlab not found"

    if server.id == "pyright":
        which = find_which("pyright-langserver")
        args = ["--stdio"]
        if which:
            # Detect venv
            venv = _detect_venv(cwd)
            env = dict(server.env)
            if venv:
                env["PYTHONPATH"] = venv
            return [which] + args, env, None

        # Try npm-based
        npm_installed = _find_in_node_modules(cwd, "pyright-langserver")
        if npm_installed:
            return [npm_installed] + args, dict(server.env), None

        if server.auto_install:
            installed = _npmi("pyright", global_bin)
            if installed:
                return [installed] + args, dict(server.env), None

        return [], {}, "pyright-langserver not found"

    return [], {}, f"no launch command defined for {server.id}"


def _detect_venv(cwd: str) -> str | None:
    """Detect a Python virtual environment."""
    for venv_name in [".venv", "venv", "env", ".env"]:
        python = os.path.join(cwd, venv_name, "bin", "python")
        if os.path.exists(python):
            return os.path.dirname(os.path.dirname(python))
    return None


def _npm_package_for(server_id: str) -> str | None:
    mapping = {
        "typescript": "typescript-language-server",
        "vue": "@vue/language-server",
        "svelte": "svelte-language-server",
        "astro": "@astrojs/language-server",
        "eslint": "vscode-eslint",
        "biome": "biome",
        "oxlint": "oxlint",
        "bash": "bash-language-server",
        "dockerfile": "dockerfile-language-server-nodejs",
        "yaml-ls": "yaml-language-server",
        "pyright": "pyright",
        "php": "intelephense",
    }
    return mapping.get(server_id)


def _npm_binary_name(server_id: str) -> str:
    mapping = {
        "typescript": "typescript-language-server",
        "vue": "vue-language-server",
        "svelte": "svelteserver",
        "astro": "astro-ls",
        "eslint": "eslint",
        "biome": "biome",
        "oxlint": "oxc_language_server",
        "bash": "bash-language-server",
        "dockerfile": "docker-langserver",
        "yaml-ls": "yaml-language-server",
        "pyright": "pyright-langserver",
        "php": "intelephense",
    }
    return mapping.get(server_id, server_id)


def _find_in_node_modules(cwd: str, binary: str) -> str | None:
    """Search up from cwd for binary in node_modules/.bin."""
    current = Path(cwd).resolve()
    while True:
        candidate = current / "node_modules" / ".bin" / binary
        if candidate.exists():
            return str(candidate)
        if current.parent == current:
            break
        current = current.parent
    return None
