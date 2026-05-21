"""LSP (Language Server Protocol) integration for crof-code.

Provides auto-diagnostics after file edits, go-to-definition, hover info,
and workspace symbol search through language servers for popular languages.
"""

from crof_code.lsp.protocol import LSPTransport, LSPError
from crof_code.lsp.client import LSPClient, Diagnostic, DiagnosticSeverity
from crof_code.lsp.servers import BUILTIN_SERVERS, get_server_for_file
from crof_code.lsp.manager import LSPManager, LSPConfig

__all__ = [
    "LSPTransport",
    "LSPError",
    "LSPClient",
    "Diagnostic",
    "DiagnosticSeverity",
    "LSPManager",
    "LSPConfig",
    "BUILTIN_SERVERS",
    "get_server_for_file",
]
