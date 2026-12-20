# Architecture

The framework checkout contains code, default vocabulary, synthetic examples and documentation. The private vault contains Markdown, identity configuration, catalogue, indexes, reports and checkpoints. Set `ARIADNE_VAULT_ROOT` to separate these locations. The legacy co-located layout remains supported when it is unset.

Markdown is the canonical source. The catalogue at `00_System/library.json` records accepted documents and paths. Derived embedding data lives in `00_System/Data`. The v2 ingestion workers track source identity, revisions, segment outcomes and resumable state. Writers use the vault ingestion lock. Full rebuilds retain checkpoints.

The read-only MCP server searches catalogue records and Markdown passages using lexical, optional semantic and graph signals. It returns citations and supports paged document reads. Authenticated HTTP exposes the same retrieval tools. Local Ollama supplies model-backed ingestion, embeddings and summarization. Standalone CPU mode requests local CPU inference. Optional Ariadne integration supplies Rust Host admission and its control interface.

Back up source Markdown, catalogue, operational checkpoints and reports. Test restoration in a separate directory before rebuilding indexes or retrying ingestion.
