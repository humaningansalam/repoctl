# repoctl

repoctl manages Markdown Tasks, searches project source and stores authored Knowledge notes. The separate [agent-handoff-template](https://github.com/humaningansalam/agent-handoff-template) provides optional starting documents.

## Run from Git

Install the 2.3 wheel with `pip install ./repoctl-2.3.0-py3-none-any.whl` to use the `repoctl` executable. The installed command and the Git launcher provide the same operations. Dart analysis requires the SDK and the locked analyzer packages described below.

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

Inside a registered product checkout or a workspace's direct `repos/` checkout, commands discover its owning workspace and can select the current product. From a multi-product workspace root, pass `--repo-id` for product navigation. `--workspace-root` or `REPOCTL_WORKSPACE_ROOT` explicitly selects a workspace.

## Task documents

Each Task is an editable Markdown file under `docs/tasks/`. Frontmatter contains its ID, title and status. The body holds the intended outcome, current findings, decisions, next action and eventual result.

```sh
../repoctl/scripts/repoctl --workspace-root . task create "Change title" --start --json
../repoctl/scripts/repoctl --workspace-root . task show T-... --json
../repoctl/scripts/repoctl --workspace-root . task handoff T-... --body "Compare the result with src/reader.py" --json
../repoctl/scripts/repoctl --workspace-root . task finish T-... --json
```

Creation supplies metadata and a title. Add `--body-file <PATH>` to use an existing UTF-8 Markdown body, then edit the document directly as the work changes.

`task list` lists open records. Use `--status done` to find completed work, another `--status` value to select that status, `--status archived` for the archive index, or `--all` to list every Task. These selections read `docs/tasks/`, legacy `docs/archive/tasks/` files, and `docs/archive/index.jsonl`. `task search <query>` searches active Tasks and archived index entries by id, title and result summary. `task resume` reads a selected Task's Handoff, or returns candidates when several Tasks are live. For an archived Task it returns the index entry and a `git show <commit>:<deleted_path>` restore command. Compact JSON lists the other uniquely named sections for `task show <ID> --section <HEADING>`.

`task start` sets the status to `doing`. Use `task block <ID> --reason <text>` to record what would allow work to resume. While blocked, `task resume` returns that reason alongside the authored Handoff. Starting, finishing or canceling clears the current reason and keeps the historical note. Finishing or canceling records `done` or `canceled` at the same path, preserving relative links. Each command's `--help` lists its text and file inputs.

`parent` and `depends_on` link related Tasks. Each Task has its own status. Repository, area and owner metadata can describe the work. `docs/BOARD.md` is an optional overview; `backlog` commands edit its deferred-work entries.

`template sync --from <template> [--dry-run | --apply]` force-updates template-owned workspace documents from a template checkout whose `docs/template-contract.json` lists `owned_paths`. It previews by default and is idempotent. Task files, Knowledge records, and PRD body content are preserved. Task links and Task IDs in the workspace `docs/repoctl.json` `authority_paths` are removed; active Task links are added to `docs/BOARD.md` and archived Task links move under non-normative `## Provenance`. `docs/BOARD.md` keeps its project content under the template header.

`docs/repoctl.json` may set `authority_paths` to an array of workspace-relative files or directories whose `.md` documents are durable authority. Directories are scanned recursively. When the key is absent, repoctl falls back to `docs/PRD.md`, `docs/specs`, `docs/architecture`, and `docs/adr`. Invalid entries (non-string, absolute, escaping the workspace, or missing) are reported as `authority_config_invalid` warnings; overlapping paths are deduplicated. `check` reports `authority_task_reference` warnings for Task links or IDs in those documents outside code fences and `## Provenance`, and `template sync` uses the same configured scope for authority-link migration.

`task reopen <ID> --reason <text>` reopens a done or canceled Task as `doing`. Repeating `task start` while already doing is a no-op; repeating `task finish` with the same summary is a no-op. An unknown Task reference reports fuzzy candidates in the error message. `task archive <ID>` appends a closed Task to `docs/archive/index.jsonl` and deletes its body; `archive build [--delete]` builds the single JSONL index from legacy archived Task bodies and optionally removes them. `check` reports oversized Task documents and Handoffs as warnings without changing files. It also warns when the workspace root has no git repository, has uncommitted workspace documents, is not on `main`, has extra local branches, or tracks `.repoctl-state/`. Repoctl never auto-commits. Handoff subheadings use `###`; a `##` heading in `--body` reports its line and suggests `###` or `--body-file`.

## Repositories and source navigation

`repo list` shows registered repositories and detected candidates. `repo adopt` registers a selected Git root. Product repositories may live directly in `repos/` or in a collection under `repos/<name>/`. `repo list` suggests usable IDs even for directory names containing spaces or non-Latin characters. Use `repo adopt <path> --id <id>` to choose a name, or `repo adopt --all` to register all candidates with the suggested IDs.

Use `--repo-id <ID>` to select a repository for source operations:

- `context` combines the active Task, next action, relevant Knowledge, graph freshness, file pointers and Backlog in one compact result.
- `index code` reads syntax and import facts from source files.
- `graph build` refreshes the derived source index and available structural relationships.
- `graph search` returns matching file snippets, with `--limit` controlling the result count.
- `graph query` follows indexed file, symbol and dependency relationships.
- `graph workflow` finds the implementation of a route or symbol.
- `graph context <task-or-query> --budget 800` returns compact component and file:line pointers without source dumps.

Graph state lives under `.repoctl-state/`. Query, workflow and context read the saved snapshot and report freshness and provider coverage. Run the returned build command to refresh or recover the snapshot. See the [Graph contract](docs/contracts/repoctl-graph-contract.md) for selectors and result fields.

## Knowledge

`task finish <ID> --summary "..."` records the outcome under `## Result` in the same Task. On resume, `related_tasks` lists relevant completed work in the same scope. The separate `knowledge` collection contains active notes. To publish a nonempty `## Knowledge` section with its Task provenance, run `knowledge add --from-task <ID>`. Use `--section Decisions` or `--section Result` to choose another authored section, and `--source <PATH>` to cite supporting evidence.

For work without a Task, save a decision and its supporting source path in a Markdown file under `docs/knowledge/`. It becomes searchable directly. An optional `repo_id` in its YAML frontmatter scopes a note to a product.

Use `knowledge add --claim …` or `--claim-file …` to save a separate decision during work. It supports a reason, source citations, applicability paths, replacements and an author.

`knowledge query` searches the current workspace and its products. `knowledge show <ID>` opens a result directly. `knowledge status` and `knowledge check` use the same default scope. Use `--workspace` or `--repo-id <ID>` to narrow these reads. A Task's `repo_id` sets the scope of its Knowledge. A separate `knowledge add` takes a registered `--repo-id <ID>` for a product or `--workspace` for the workspace. `--source <PATH>` cites an existing workspace-relative file and records its content hash. `--applies-to <PATH>` records a path relative to the associated repository, or to the workspace for workspace notes.

`knowledge query` searches active notes and reports which terms matched. A negative `--limit` returns all matches; zero returns counts only. `knowledge show` reads one record. Source observations distinguish `unchanged`, `changed`, `missing` and `unavailable`; `unavailable` means the file could not be read. Use `--replaces <ID>` when a new note corrects an earlier one; `query --include-superseded` includes replaced and deprecated notes.

Knowledge has an explicit lifecycle:

- `knowledge stale` lists active records whose citations changed, disappeared or are unavailable.
- `knowledge verify <ID>` records `verified_at`; use `--accept` to refresh changed source hashes after confirming the claim still holds.
- `knowledge replace <ID> --claim ... --source ...` creates a new active record and records `superseded_by` on the old record.
- `knowledge deprecate <ID> --reason ...` marks a record `deprecated`; default queries and Task context omit it.
- `knowledge add --from-task <ID> --dry-run` previews a Task promotion without writing.

Task `resume`, `start` and `create --start` include the relevant active Knowledge top records, stale record IDs, graph freshness and related file pointers. `task finish` and `task resume` offer a `## Knowledge` promotion cue.

## JSON and development

Use `--json` for structured command results. The [JSON interface](docs/contracts/repoctl-json-contract.md) describes the response envelope, Task results and Knowledge observations.

With `debug_mode` enabled, journal events record `session_id`, `trigger`, `variant`, `opportunity`, `output_bytes` and `returned_count` in addition to command, duration, outcome, target and references. Set them per invocation with `--session-id`, `--trigger`, `--variant` or the `REPOCTL_SESSION_ID`, `REPOCTL_TRIGGER`, `REPOCTL_VARIANT` environment variables.

```sh
uv run --locked --extra structural pytest -q -ra
git diff --check
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for development guidance.
