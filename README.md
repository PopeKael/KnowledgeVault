# KnowledgeVault

KnowledgeVault is an open-source, provider-independent personal knowledge management framework. Markdown is the portable source of truth. Local tools ingest, catalogue and retrieve knowledge, and MCP exposes read-only retrieval to compatible AI clients.

Use it on its own or connect it to Ariadne. Your notes, identity configuration, indexes and operational reports belong in a private vault outside the framework checkout.

## Quick start

Install Python 3.12 and Git. From the framework checkout, create a new vault in a separate directory.

```powershell
python 00_System/init_vault.py ../my-private-vault
$env:ARIADNE_VAULT_ROOT = (Resolve-Path ../my-private-vault).Path
python 00_System/ariadne_mcp.py
```

The last command starts the stdio MCP server. Configure your client to launch it with the same vault environment. For a disposable example, use `init_example.py` instead of `init_vault.py`.

Model-backed ingestion and summarization require local Ollama models. [Installation](docs/INSTALL.md) covers standalone operation and optional host integration. [MCP integration](docs/INTEGRATION.md) covers client configuration and authenticated HTTP.

## Project guide

- [Architecture](docs/ARCHITECTURE.md)
- [Installation](docs/INSTALL.md)
- [Integration](docs/INTEGRATION.md)
- [Validation](docs/VALIDATION.md)
- [Transition and recovery](docs/TRANSITION.md)

Framework code is licensed under Apache 2.0. Vault content remains subject to its own rights.

Suggested repository description: Markdown-based, provider-independent personal knowledge management with local ingestion and read-only MCP retrieval.
