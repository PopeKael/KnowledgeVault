# MCP and Ariadne integration

## Any compatible MCP client

Configure a stdio server with the absolute Python executable and absolute path to `00_System/ariadne_mcp.py`. Set `ARIADNE_VAULT_ROOT` to the private vault in the server environment. Add `KNOWLEDGEVAULT_STANDALONE_CPU=1` and the local Ollama URL if using standalone model-backed tools. Search and document retrieval are read-only. Summarization requires the local chat model.

For Streamable HTTP install `requirements-mcp.txt`, set `ARIADNE_MCP_BEARER_TOKEN` to a randomly generated secret of at least 32 characters and run `python 00_System/ariadne_mcp_http.py`. The default endpoint is `http://127.0.0.1:8790/mcp`. Configure the client to send the bearer token in the Authorization header. Keep the token outside Git. Remote access requires an appropriately secured TLS endpoint and access controls.

## Optional Ariadne integration

Configure Ariadne to resolve workflow scripts and MCP code from the framework's `00_System` and catalogue, indexes and operational state from the private vault's `00_System`. Pass `ARIADNE_VAULT_ROOT` to workers and put the framework system directory first on the Python import path. Clear cached MCP modules when switching roots.

For host-managed model admission set `ARIADNE_CONTROL_PLANE` to the Ariadne control-plane directory. Do not enable standalone CPU mode with host admission. Validate the integration in a separate Ariadne installation and restart it after changing the framework checkout. KnowledgeVault does not modify Ariadne's configuration.

The framework root is configured independently in Ariadne's
`knowledge_vault_mcp.framework_root` setting. The vault root is
`storage.knowledge_vault`. An explicit `ARIADNE_VAULT_FRAMEWORK_ROOT` override
takes precedence. Restart Ariadne after changing the framework checkout or
configuration so managed workers and MCP load the same code. The private
archive is never a code publication destination.
