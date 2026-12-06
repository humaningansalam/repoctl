# repoctl

repoctl manages Markdown Tasks, searches project source and stores authored Knowledge notes. The separate [agent-handoff-template](https://github.com/humaningansalam/agent-handoff-template) provides optional starting documents.

## Run from Git

This checkout uses the 2.x CLI. The last published 0.x runtime uses a different Task lifecycle with Handoff binding and completion receipts.

Use Python 3.11 or newer. For Tasks, Board, Knowledge and text search, install the core runtime in this checkout:

```sh
uv sync --locked --no-dev
./scripts/repoctl --help
```

The launcher uses the checkout's `.venv` when present, otherwise `python3`. Set `PYTHON` to select an interpreter. For structural source navigation, use `uv sync --locked --no-dev --extra structural` to add tree-sitter parsers. After updating the Git checkout, repeat the sync command for the features you use.

Dart analysis uses a Dart SDK on `PATH` and the locked dependencies in `tools/repoctl/providers/`. Prepare those dependencies from the repoctl checkout:

```sh
(cd tools/repoctl/providers && dart pub get --enforce-lockfile)
```

Graph builds then resolve that locked helper package offline. Dependency preparation failures and helper compilation failures are reported separately.

## Use from a workspace

Call this checkout's executable directly from the project workspace. For a workspace beside the repoctl checkout:

```sh
../repoctl/scripts/repoctl --workspace-root . task list --json
```

The Task examples below use this sibling layout and run from the workspace root. Adjust the relative path for another layout. Updating the repoctl checkout updates the shared runtime.

Without an explicit selection, commands walk upward from the current directory to the nearest `docs/tasks/`, `docs/repoctl.json` or Git boundary. When running from a nested product checkout, select the owning workspace with `--workspace-root` or `REPOCTL_WORKSPACE_ROOT`; its path is relative to the current directory.

## Task documents

Each Task is an editable Markdown file under `docs/tasks/`. Frontmatter contains its ID, title and status. The body holds the intended outcome, current findings, decisions, next action and eventual result.

```sh
../repoctl/scripts/repoctl --workspace-root . task create "Change title" --start --json
../repoctl/scripts/repoctl --workspace-root . task show T-... --json
../repoctl/scripts/repoctl --workspace-root . task finish T-... --json
```

Creation supplies metadata and a title. Add `--body-file <PATH>` to use an existing UTF-8 Markdown body, then edit the document directly as the work changes.

`task list` lists open records. Use `--status done` to find completed work, another `--status` value to select that status, or `--all` to list every Task. These selections read both `docs/tasks/` and `docs/archive/tasks/`. `task resume` reads a selected Task's Handoff, or returns candidates when several Tasks are live. Compact JSON lists the other uniquely named sections for `task show <ID> --section <HEADING>`.

`task start` sets the status to `doing`. Use `task block <ID> --reason <text>` to record what would allow work to resume. While blocked, `task resume` returns that reason alongside the authored Handoff. Starting, finishing or canceling clears the current reason and keeps the historical note. Finishing or canceling records `done` or `canceled` at the same path, preserving relative links. Each command's `--help` lists its text and file inputs.

If a workspace has switched to the 2.x Markdown lifecycle and still has old Board registrations or Task state files, set `"task_lifecycle": "markdown"` in `docs/repoctl.json`. Existing Tasks then use the same commands at their original paths. The old records remain available as history.

`parent` and `depends_on` link related Tasks. Each Task has its own status. Repository, area and owner metadata can describe the work. `docs/BOARD.md` is an optional overview; `backlog` commands edit its deferred-work entries.

## Repositories and source navigation

`repo list` shows registered repositories and detected candidates. `repo adopt` registers a selected Git root. Product repositories may live directly in `repos/` or in a collection under `repos/<name>/`. `repo list` suggests usable IDs even for directory names containing spaces or non-Latin characters. Use `repo adopt <path> --id <id>` to choose a name, or `repo adopt --all` to register all candidates with the suggested IDs.

Use `--repo-id <ID>` to select a repository for source operations:

- `index code` reads syntax and import facts from source files.
- `graph build` refreshes the derived source index and available structural relationships.
- `graph search` returns matching file snippets, with `--limit` controlling the result count.
- `graph query` follows indexed file, symbol and dependency relationships.
- `graph workflow` finds the implementation of a route or symbol.

Graph state lives under `.repoctl-state/`. Query results describe the sources and analysis coverage. See the [Graph contract](docs/contracts/repoctl-graph-contract.md) for selectors and result fields.

## Knowledge

When a Task produces a decision worth reusing, write it under one `## Knowledge` heading in that Task. Finish the Task normally. Its current text then appears in Knowledge under a stable ID linked to the Task file. Starting a later session with `task resume` shows up to five active notes for the Task's product and the workspace, ranked by overlap with the title and Handoff, then by recency. For a Task with no product ID, a single detected product is included when available.

Use `knowledge add --claim …` or `--claim-file …` to save a separate decision during work. It supports a reason, source citations, applicability paths, replacements and an author.

`knowledge query` searches the current workspace and its products. `knowledge show <ID>` opens a result directly. `knowledge status` and `knowledge check` use the same default scope. Use `--workspace` or `--repo-id <ID>` to narrow these reads. A Task's `repo_id` sets the scope of its Knowledge. A separate `knowledge add` takes a registered `--repo-id <ID>` for a product or `--workspace` for the workspace. `--source <PATH>` cites an existing workspace-relative file and records its content hash. `--applies-to <PATH>` records a path relative to the associated repository, or to the workspace for workspace notes.

`knowledge query` searches active notes and reports which terms matched. A negative `--limit` returns all matches; zero returns counts only. `knowledge show` reads one record. Source observations distinguish `unchanged`, `changed`, `missing` and `unavailable`; `unavailable` means the file could not be read. Use `--replaces <ID>` when a new note corrects an earlier one; `query --include-superseded` includes replaced notes.

## JSON and development

Use `--json` for structured command results. The [JSON interface](docs/contracts/repoctl-json-contract.md) describes the response envelope, Task results and Knowledge observations.

```sh
uv run --locked --extra structural pytest -q -ra
git diff --check
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for development guidance.
