# Transition and recovery

Back up the private vault, including source files, catalogue, reports and checkpoints. Record the current framework revision, Ariadne configuration and service launch settings. Verify restoration and run acceptance tests against a disposable copy.

After approval, establish the clean framework history as the sole development authority. Freeze the original private repository as a historical archive. Keep private vault data local and outside version control. Configure the production framework path and vault path separately, then restart the integration and verify retrieval and ingestion on approved test data.

If acceptance fails, restore the recorded framework path, configuration and service settings. Restart the integration and verify the original vault. Restore data from the verified backup only if required. Keep the archive private and do not maintain two development repositories.

## Repository authority

The clean KnowledgeVault framework repository is the sole development and publication authority. The private vault remains the data and historical archive. Its archived remote must never receive development pushes. Do not copy private Git history into the framework. Publish reviewed code and synthetic tests through the framework checkout, then configure Ariadne's framework root separately from its vault root. Verify both paths before activation.
