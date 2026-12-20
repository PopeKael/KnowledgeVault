# Installation

## Requirements

- Python 3.12 and Git for the checkout and command-line tools.
- PowerShell for the Windows workflow wrappers and control menu.
- Local Ollama with `gpt-oss:20b` and `nomic-embed-text` for model-backed ingestion and semantic retrieval. These models need substantial memory. Catalogue and lexical retrieval work without them.
- The optional HTTP MCP server needs a virtual environment with `python -m pip install -r requirements-mcp.txt`. Stdio uses the Python standard library.
- Ariadne and its Rust Host are optional. They provide host-managed model admission when configured.

## Create a private vault

From the framework checkout, run `python 00_System/init_vault.py ../my-private-vault`. The destination must not exist. The initializer creates an empty catalogue, default domain vocabulary and neutral identity configuration. Edit the private copies in the vault's `00_System` directory.

Set `ARIADNE_VAULT_ROOT` to the absolute vault path in each process. In PowerShell use `$env:ARIADNE_VAULT_ROOT = (Resolve-Path ../my-private-vault).Path`. Keep the vault outside the framework checkout.

For synthetic examples, use `python 00_System/init_example.py ../example-vault`. Run `python 00_System/evaluate_retrieval.py` with the example vault selected.

## Standalone model operation

Install and start Ollama locally and pull the two models with `ollama pull gpt-oss:20b` and `ollama pull nomic-embed-text`. Set `KNOWLEDGEVAULT_STANDALONE_CPU=1` and set `ARIADNE_OLLAMA_URL` and `VAULT_ENRICHMENT_OLLAMA_URL` to the local Ollama base URL, normally `http://127.0.0.1:11434`. Standalone mode requests CPU inference and requires no Ariadne host. It can be slow. Do not set `ARIADNE_CONTROL_PLANE` or `ARIADNE_VAULT_HOST_STAGED_EMBED` in this mode.

Place Markdown in the private Inbox. On Windows inspect `00_System/Daily-Ingest.ps1 -DryRun` before running ingestion. Use `00_System/Build-Embeddings.ps1 -Status` to inspect embedding state. Full rebuilds and ingestion write vault data and reports. Back up the vault first. See the scripts' help for additional options.

## Existing vaults

Back up the catalogue, source folders, reports and operational state together. Test on a disposable copy first. Set `ARIADNE_VAULT_ROOT` to the copy and retain its existing vocabulary and identity configuration. `ARIADNE_IDENTITY_KERNEL` can explicitly select a file relative to the vault or an absolute path. A missing explicit file is an error.
