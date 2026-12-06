# Contributing to repoctl

Describe the problem, the behavior that changes and the checks you ran. Issues and pull requests may use English or Korean.

## Development

Work in the repoctl Git checkout:

```sh
uv sync --locked --extra structural
uv run --locked --extra structural pytest -q -ra
git diff --check
```

During development, run the existing tests relevant to the change. A regression case should reproduce the failure and check its observable result. For Dart analysis, prepare the SDK and provider dependencies described in [Run from Git](README.md#run-from-git). CI installs the Dart SDK and resolves the same lockfile before running the suite. Report skipped analyzer coverage alongside local test results.

## Code map

| Responsibility | Code |
| --- | --- |
| Commands and JSON results | `cli.py` |
| Task documents and edits | `tasks.py`, `markdown.py` |
| Board backlog entries | `board.py` |
| Repository selection and Git files | `repositories.py`, `repository_git.py`, `git.py`, `inventory.py` |
| Source search and SQLite index | `source_search.py`, `source_index.py` |
| Source relationships and derived state | `graph.py`, `graph_store.py`, `graph_workflow.py` |
| Language analysis | `code_index.py`, `language_profiles.py`, `graph_*_provider.py`, `providers/` |
| Authored Knowledge notes | `knowledge_records.py` |
| Atomic files and writer locks | `io.py` |

These modules live under `tools/repoctl/`. Task edits belong to the Task module; the CLI handles arguments and presents results. Source indexes are derived data. Knowledge notes remain independently authored. `repository_git.py` observes one already selected checkout and does not resolve workspace configuration, so repository selection and Git inspection stay one-way. `graph.py` assembles source facts through named stages; providers analyze syntax and `graph_store.py` persists the derived snapshot.

The separate [agent-handoff-template](https://github.com/humaningansalam/agent-handoff-template) owns its starting documents. Update CLI help and the relevant [interface documentation](docs/contracts/repoctl-json-contract.md) when behavior changes.

## Pull requests

Keep a PR focused on one logical change, including the code, tests and documentation needed to explain it. Describe the resulting behavior and actual validation. The `verify` check runs the test suite and whitespace check. Squash-merge the reviewed PR after that check passes, using a title that describes the change, then delete its branch.
