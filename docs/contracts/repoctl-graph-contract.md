# Source navigation

The source Graph records files, declarations, symbols, and relationships found by language analyzers. Source search retrieves matching text. Task documents and saved Knowledge have their own commands.

## Commands

- `graph build` analyzes the selected repository and updates its derived Graph and text index. `--rebuild` regenerates them from current inputs.
- `graph search QUERY` searches current source and authored documents. Use `--repo-id ID` to select a repository or `--workspace` for workspace documents. `--limit` controls returned files (default 20; -1 returns all matches). `--format text|markdown` selects a readable rendering; `--json` returns structured results.
- `graph query` reads the stored Graph using a file, import, symbol, caller, callee, or impact selector. It returns the matching nodes, edges, paths, and diagnostics. Impact traversal uses the requested depth.
- `graph workflow` locates a route or symbol implementation and its observed relationships and tests. When a route matches several handlers, select a returned handler with `--symbol NAME --in-file PATH`. Python route discovery recognizes literal positional paths and the `path=` and `rule=` keyword forms. Verb-specific decorators identify the HTTP method for matching test requests. Other indexed source languages report incomplete route coverage.

Within a selected file, an exact qualified or top-level name takes precedence over the short name of a nested declaration. For a Dart class `GameApp`, select `GameApp.GameApp` to look up its constructor. When distinct files match, select the file or use a unique qualified name.

Use each command's `--help` for selectors. Select the repository explicitly when the workspace contains several.

## Text search

Each result identifies the file, source kind, line range, snippet and SHA-256 of its bytes. Snippet lines show up to 240 characters, with an ellipsis where text was omitted. Line numbers refer to the original file. Exact paths, filenames and stems rank first. For an identifier query, a whole, case-sensitive occurrence ranks ahead of split-word matches and anchors the snippet. Among equally exact matches, current files rank before workspace evidence and archive copies. For identifier searches, source lines containing a declaration keyword followed by the exact name get priority among such matches. This text-ranking hint also selects the snippet line. BM25 orders the remaining ties.

Search reports total matches, returned count, truncation, files searched, and skipped files. Non-UTF-8 and binary files are outside the text corpus. Unreadable sources or files that change during a read produce partial coverage.

The corpus consists of included repository files and workspace documentation. Search includes versioned text under the repository's `bin/` and skips untracked output there. Workspace Tasks, including Task copies in evidence snapshots, the Task board, Knowledge records and derived runtime state stay outside source ranking. Use `knowledge query/show` for authored Knowledge and `task list/show/resume` for Task documents.

Search is read-only. It can scan current files without a saved index. When an index exists, unchanged files use cached text and changed or new files are read directly; deleted files are excluded. Both paths use the same corpus statistics and scoring. A missing or unreadable text index does not prevent live search or reading stored Graph relations.

## Relationship meaning

A missing symbol or import with partial provider coverage returns `query_status: partial`. A symbol lookup scoped to a successfully analyzed file can return `not_found`.

A resolved edge has supporting syntax or analyzer evidence. Unresolved and ambiguous relations retain the analyzer's candidates and reasons. When the Kotlin parser accepts a top-level class or object header but encounters a syntax error elsewhere, that name and its source location remain available; the file retains partial coverage and contributes no resolved calls. Dynamic calls do not establish a target unless the provider resolves it. Each provider reports the files it analyzed, failed to analyze, or does not support.

Client RPC ownership follows SQL FUNCTION definitions and explicit catalog changes in source-path and statement order. Transaction and savepoint rollback restore the preceding source state. Names use the namespace and type evidence available at that statement; later declarations do not change earlier bindings. Incomplete identity or dynamic catalog effects retain uncertainty. A stored routine's body contributes references; defining that routine does not execute its body or change another function's ownership. Relationships between SQL migration files use definitions in preceding files.

Graph queries report snapshot freshness, including changes to the selected analyzers and their dependencies. A stale snapshot still describes the earlier inputs; refresh it explicitly to analyze current source. A normal build retries failed or incomplete provider analysis and reuses completed results whose inputs still match. Read failures are reported as unavailable inputs and never converted into a content hash.

Workflow results report files and bytes actually read. Unreadable, malformed, or concurrently changed sources appear in `completeness.skipped_sources` with their reasons. Symbol queries include the selected files' failed or unsupported provider analysis in this coverage. Partial analysis cannot establish that a requested implementation is absent.

Saved Knowledge may declare applicability to a path and may cite source files. These are different relationships: `KNOWLEDGE_APPLIES_TO` uses authored applicability paths; `KNOWLEDGE_SOURCED_FROM` records citations and their recorded hashes. Citing a file does not declare applicability or turn a work record into Knowledge.

## Derived storage and providers

Snapshots and indexes can be rebuilt. They do not determine Task status or completion. Language analyzers inspect source; they do not run the product's build or tests.

The TypeScript provider can use a project compiler or the bundled compiler. The bundled compiler's Apache 2.0 license accompanies it.
