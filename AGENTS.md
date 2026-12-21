# KnowledgeVault framework development

This repository is the sole development authority for the KnowledgeVault framework. Preserve the private vault, its historical Git archive, and runtime data separately. Never stage private documents, indexes, credentials, local configuration or generated state.

Inspect the working tree, branch and remote before changes. Run the privacy check and relevant regression tests. Commit intended framework changes, push to the configured writable framework destination, fetch, and verify exact remote parity and a clean index and working tree. Investigate displayed status discrepancies. Report any verified blocker before claiming completion.

Use disposable vaults for tests. Never initiate a production rebuild as a verification step. Configure the framework checkout and private vault independently.
