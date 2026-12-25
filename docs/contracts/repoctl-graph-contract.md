# Source navigation

The source Graph records files, declarations, symbols, and relationships found by language analyzers. Source search retrieves matching text. Task documents and saved Knowledge have their own commands.

## Commands

- `graph context QUERY` returns compact component and file:line pointers for a Task reference or text query. `--budget` defaults to 800 approximate tokens; source snippets are omitted.
- `graph build` analyzes the selected repository and updates its derived Graph and text index. `--rebuild` regenerates them from current inputs.
- `graph search QUERY` searches current source and authored documents. Use `--repo-id ID` to select a repository or `--workspace` for workspace documents. `--limit` controls returned files (default 20; -1 returns all matches). `--format text|markdown` selects a readable rendering; `--json` returns structured results.
- `graph query` reads the stored Graph using a file, import, symbol, caller, callee, or impact selector. It returns the matching nodes, edges, paths, and diagnostics. Impact traversal uses the requested depth.
- `graph workflow` locates a route or symbol implementation and its observed relationships and tests. When a route matches several handlers, select a returned handler with `--symbol NAME --in-file PATH`. Python route discovery recognizes literal positional paths and the `path=` and `rule=` keyword forms. Verb-specific decorators identify the HTTP method for matching test requests. Other indexed source languages report incomplete route coverage.

Within a selected file, an exact qualified or top-level name takes precedence over the short name of a nested declaration. For a Dart class `GameApp`, select `GameApp.GameApp` to look up its constructor. When distinct files match, select the file or use a unique qualified name.

Use each command's `--help` for selectors. Select the repository explicitly when the workspace contains several.

## Reading a snapshot

`graph query` and `graph workflow` read and validate the selected repository's saved snapshot and provider artifacts. Run `graph build` to create or refresh them. When the relation snapshot is missing, corrupt, or incompatible, the result reports its materialization status and a runnable `materialization.refresh_command`. A corrupt or incomplete provider cache produces a `materialized_degraded` result with the saved relations and a rebuild warning.

Both commands report freshness for source, analyzer, and Knowledge inputs. The stale warning includes `freshness.refresh_command`. A query over a stale snapshot describes the earlier inputs. Workflow can inspect current sources and omits saved relationships affected by changed source or analyzer inputs.

In a workspace with debug capture enabled, set `REPOCTL_NO_JOURNAL=1` to run an inspection without appending a CLI event.

## Text search

Each result identifies the file, source kind, line range, snippet and SHA-256 of its bytes. Snippet lines show up to 240 characters, with an ellipsis where text was omitted. Line numbers refer to the original file. Exact paths, filenames and stems rank first. For an identifier query, a whole, case-sensitive occurrence ranks ahead of split-word matches and anchors the snippet. Among equally exact matches, current files rank before workspace evidence and archive copies. For identifier searches, source lines containing a declaration keyword followed by the exact name get priority among such matches. This text-ranking hint also selects the snippet line. BM25 orders the remaining ties.

Search reports total matches, returned count, truncation, files searched, and skipped files. `coverage.files_scanned` and `coverage.source_bytes_scanned` measure reads from the working tree. `index.body_files_read` and `index.body_bytes_read` measure bodies fetched from the index. Binary and non-UTF-8 files are outside the text corpus. Text files larger than 4 MiB are skipped without opening them. Size skips, unreadable sources, and files that change during a read produce partial coverage.

The corpus consists of included repository files and workspace documentation. Source search, the Code Index, and Graph share the repository inventory. It excludes local caches and generated build output, including untracked output in root `bin/`, `cache/`, and `staging/`. Tracked launchers and source files remain eligible, including those in runtime directories outside capture and report subdirectories. Generated runtime state, copied checkout trees, raw capture output and artifact manifests under `docs/evidence/` are excluded. Authored evidence summaries outside those output locations and first-class product fixtures remain eligible. Workspace Tasks, the Task board and Knowledge records have their own commands.

Search is read-only. When an index exists, search ranks unchanged files using cached terms and identifier occurrences. It reads changed or new files directly and excludes deleted files. `--limit` bounds ordinary indexed body reads to the returned snippets. Queries for identifiers with combining marks may read bodies to verify exact occurrences. A live scan reads the full eligible corpus for any limit so it can report accurate counts and scores. Missing, unreadable, and older text indexes use the same live search until `graph build` can refresh the index.

## Relationship meaning

A missing symbol or import with partial provider coverage returns `query_status: partial`. A symbol lookup scoped to a successfully analyzed file can return `not_found`.

A resolved edge has supporting syntax or analyzer evidence. Unresolved and ambiguous relations retain the analyzer's candidates and reasons. When the Kotlin parser accepts a top-level class or object header but encounters a syntax error elsewhere, that name and its source location remain available; the file retains partial coverage and contributes no resolved calls. Dynamic calls do not establish a target unless the provider resolves it. Each provider reports the files it analyzed, failed to analyze, or does not support.

`TESTS_FILE` combines a source reference with test-role evidence. A test directory or a test-named callable supports the test-source role. A filename pattern on its own yields a candidate. The underlying import or call keeps its own evidence. These relations describe references from test sources and do not verify test collection or execution.

Client RPC ownership follows SQL FUNCTION definitions and explicit catalog changes in source-path and statement order. Transaction and savepoint rollback restore the preceding source state. Names use the namespace and type evidence available at that statement; later declarations do not change earlier bindings. Incomplete identity or dynamic catalog effects retain uncertainty. A stored routine's body contributes references; defining that routine does not execute its body or change another function's ownership. Relationships between SQL migration files use definitions in preceding files.

A normal build retries failed or incomplete provider analysis and reuses completed results whose inputs still match. Read failures are reported as unavailable inputs.

Workflow results report files and bytes actually read. Unreadable, malformed, or concurrently changed sources appear in `completeness.skipped_sources` with their reasons. Symbol queries include the selected files' failed or unsupported provider analysis in this coverage. Partial analysis cannot establish that a requested implementation is absent.

Graph tracks active Markdown notes and JSON Knowledge records by their workspace-relative `record_path` and content digest. `KNOWLEDGE_APPLIES_TO` uses authored applicability paths. `KNOWLEDGE_SOURCED_FROM` uses authored citations and their recorded hashes. When a query returns Knowledge, it also reports the current observations for those citations.

## Derived storage and providers

Snapshots and indexes can be rebuilt. They do not determine Task status or completion. Language analyzers inspect source; they do not run the product's build or tests.

The TypeScript provider can use a project compiler or the bundled compiler. The bundled compiler's Apache 2.0 license accompanies it.
