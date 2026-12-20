# KnowledgeVault

**Your knowledge. Your files. Your choice of AI.**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue)](docs/INSTALL.md)
[![MCP](https://img.shields.io/badge/MCP-read--only%20retrieval-teal)](docs/INTEGRATION.md)

KnowledgeVault is an open-source, local-first personal knowledge management framework for building a portable second brain that different AI systems can access through the Model Context Protocol (MCP).

Markdown is the source of truth. Your private notes, identity configuration, catalogue, indexes and operational reports live separately from the public framework. Use it as a standalone tool or integrate it with [Ariadne](https://github.com/PopeKael/Ariadne).

## What it does

- **Local-first knowledge management:** keep your source documents on storage you control. Markdown works with editors such as Obsidian.
- **Document ingestion and cataloguing:** track sources, revisions, and resumable ingestion state.
- **Retrieval-augmented generation (RAG):** retrieve relevant Markdown passages using lexical search, optional semantic embeddings and graph signals.
- **Provider-independent access:** expose read-only search and document retrieval to compatible MCP clients, with citations and paged document reads.
- **Local inference:** use Ollama for model-backed ingestion, embeddings and summarisation. Catalogue and lexical retrieval can operate without local models.
- **Optional Ariadne integration:** connect to its browser interface and host-managed model admission.

Provider-independent access does not mean that every model or runtime is supported for local inference. The current documented model-backed workflows use Ollama.

## How it fits together

| Layer | Responsibility |
| --- | --- |
| Private Vault | Markdown source documents, catalogue, identity, derived indexes and checkpoints |
| KnowledgeVault framework | Initialisation, ingestion, indexing, search and MCP server |
| MCP client | Requests evidence and presents or reasons over retrieved knowledge |
| Optional Ariadne host | Local interface and controlled model admission |

Keep the private Vault outside the framework checkout. The framework does not require publishing your personal documents to GitHub.

## Quick start

Install Python 3.12 and Git. Clone this repository, then run the following from the framework checkout in PowerShell. The destination must not exist yet.

```powershell
python 00_System/init_vault.py ../my-private-vault
$env:ARIADNE_VAULT_ROOT = (Resolve-Path ../my-private-vault).Path
python 00_System/ariadne_mcp.py
```

The last command starts the stdio MCP server. Configure your MCP client to launch it with the same Vault environment. For a disposable example, use `init_example.py` instead of `init_vault.py`.

[Installation](docs/INSTALL.md) covers standalone operation, local models and optional host integration. [MCP integration](docs/INTEGRATION.md) covers client configuration and authenticated HTTP.

## Documentation

| Guide | Contents |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Framework and private data boundaries |
| [Installation](docs/INSTALL.md) | Requirements and setup |
| [Integration](docs/INTEGRATION.md) | MCP clients and optional Ariadne integration |
| [Validation](docs/VALIDATION.md) | Regression tests and publication checks |
| [Transition and recovery](docs/TRANSITION.md) | Migration and recovery guidance |

This is an actively developed framework. Check the installation and validation guides before using it with irreplaceable data. Back up your Vault and test restore procedures on a separate copy.

## Contributing and feedback

[Open an issue](https://github.com/PopeKael/KnowledgeVault/issues) for reproducible bugs, compatibility reports or improvement ideas. Include the affected component, environment and reproduction steps. Use synthetic examples rather than sharing private notes, credentials, tokens or personal file paths.

Contributions that improve portability, retrieval quality, architectural isolation or documentation are welcome. Follow the [validation guide](docs/VALIDATION.md) before submitting changes.

## License and support

The framework code is distributed under the [Apache License 2.0](LICENSE). Your Vault content remains subject to its own rights.

Part of [Garage Alchemy](https://garage.dia.net.au/) — practical AI experiments, automation and useful tools.

**Support is optional:** [Buy Me a Coffee](https://buymeacoffee.com/warrengerdes) · [Join the Tribe on Patreon](https://www.patreon.com/c/chanyawazza). No payment is required to use or contribute to this project under its licence.
