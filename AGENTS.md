# Working in repoctl

Read [README.md](README.md) for the user-visible behavior and [CONTRIBUTING.md](CONTRIBUTING.md) for the code map and validation commands. Read the relevant interface contract when a command or JSON result changes.

Keep argument parsing and result presentation in `cli.py`; keep Task, repository, Knowledge, search and Graph behavior in the module that owns it. Use `io.py` for atomic writes and locks. The separate `agent-handoff-template` repository owns workspace starter documents.

Preserve authored Markdown and user work unless the requested behavior requires a specific edit. Task status and Handoff stay in the Task document; Knowledge is independently authored; indexes and Graph state are derived. Analysis failures or incomplete coverage must remain visible rather than becoming a definitive not-found result.

Name functions for the operation they perform and variables for the data they contain. Extract shared behavior only when multiple callers need the same contract; do not add compatibility layers, generated state or process gates to preserve retired behavior.

Run the tests relevant to the change, then `uv run --locked --extra structural pytest -q -ra` and `git diff --check`. Report skipped or unavailable analyzer coverage separately from passing checks.
