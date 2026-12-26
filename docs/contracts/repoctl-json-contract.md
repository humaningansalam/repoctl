# JSON interface

Pass `--json` to receive a command result as one object:

```json
{
  "ok": true,
  "command": "task.list",
  "data": {"tasks": []},
  "warnings": [],
  "problems": []
}
```

`command` identifies the operation. `data` contains its result. Each diagnostic has a `code` and `message`, with `severity` and a source `path` where relevant. Warnings provide context; problems describe errors and set `ok` to `false`.

Successful commands exit with status 0. A result containing problems exits with status 1. Rejected arguments and command failures exit with status 2.

## Local debugging

With `"debug_mode": true` in the workspace's `docs/repoctl.json`, commands that reach execution append their name, duration, exit status and diagnostic codes to `.repoctl-state/debug/events.jsonl`. Task selection and source or Knowledge queries also record their outcome and up to 32 returned paths. Search text, snippets and Task prose stay out of the journal.

`debug summary --json` reads the journal. It reports capture status, retained dates, counts by command and invalid entries. The journal rotates at 8 MiB. Set `REPOCTL_NO_JOURNAL=1` to suppress capture for an invocation while preserving workspace settings.

## Workspace settings and authority checks

`docs/repoctl.json` is a JSON object. `authority_paths` is an array of workspace-relative file or directory paths. A file contributes itself; a directory contributes its `.md` files recursively. When `authority_paths` is absent, the fallback is `["docs/PRD.md", "docs/specs", "docs/architecture", "docs/adr"]`. Duplicate and overlapping paths are deduplicated by resolved file.

`check` emits `authority_config_invalid` warnings for non-array values, non-string or empty entries, absolute paths, paths escaping the workspace, and missing paths. It emits `authority_task_reference` warnings for Task links or Task IDs in configured authority documents outside fenced code blocks and `## Provenance`. Invalid JSON or a non-object `docs/repoctl.json` reports `invalid_repoctl_settings`. `template sync` migrates authority Task links using the same configured paths and returns the same configuration warnings. `check` also emits `workspace_git_missing`, `workspace_docs_uncommitted` (with change count), `workspace_branch_not_main`, `workspace_extra_branches` and `workspace_state_tracked` warnings; it never commits or changes git state.

## Template sync results

`template sync --from <template>` returns `template` metadata (`path`, `schema`, `version`, `repoctl`), `dry_run`, `changed_count`, `unchanged_count`, `changes` (`path`, `action`, `bytes`) and `migrated` (`active_task_links`, `archived_task_links`). Dry-run is the default; `--apply` writes the listed files.

## Context results

`context` returns the selected active Task identity, `handoff`, `next_action`, relevant `knowledge` (including `stale_records`), `related_tasks`, `graph` (repository, compact `freshness`, materialization and `pointers` with file:line and optional component IDs), `backlog` and `budget`. `graph context` returns the same compact graph block for a Task reference or text query. Pointers omit source snippets.

`task resume`, `task start` and `task create --start` include the same graph freshness/pointer block and Knowledge top records with stale record IDs. Task and Handoff size warnings are reported as warnings only.

## Task results

Task identity includes `id`, `title`, `status`, `path`, `repo_id` and `parent`. Task paths are relative to the workspace. Use a workspace-relative document path such as `docs/tasks/review.md` to select a specific file. Other references can match an authored ID or a bare filename. If they select different documents, the command reports the matching paths so the caller can choose one. Selecting a document without a Task ID reports `missing_task_id` and its path.

| Command | Result |
| --- | --- |
| `task list` | `data.tasks`; excludes `done` and `canceled` by default |
| `task list --all` | All Tasks, with optional repository filter |
| `task list --status <STATUS>` | Tasks with the selected status, with optional repository filter |
| `task show` | Task identity, parsed `frontmatter` and authored `body` |
| `task show --summary` | Task identity |
| `task show --section <HEADING>` | `task`, `section` and that section's `body` |
| `task resume <ID>` | `task`, authored `handoff`, active `knowledge` and scoped `related_tasks`. A blocked Task also returns `blocked_reason`. `--full` includes body and frontmatter |
| `task handoff <ID> --body TEXT` or `--body-file PATH` | Replaces the authored Handoff and returns `task_id`, the same `path` and `status` |
| `task resume` | The single live Task, or `task: null` and a `candidates` list |
| `task create`, `start`, `block`, `finish`, `cancel`, `reopen` | `task_id`, resulting `path` and `status`. Starting, reopening or creating a started Task also returns `knowledge` and `graph`. |

For a selected Task, compact `task resume --json` lists the uniquely named level-two document sections in document order, omitting the Handoff when its text is already returned. CommonMark identifies block boundaries; headings inside lists, code or HTML are not document sections. Read an entry with `task show <ID> --section <HEADING>`. Section reads omit surrounding blank lines and preserve content indentation and trailing spaces. Use `task resume <ID> --full` to read the whole Markdown document, including frontmatter and repeated sections. With repeated Handoff sections, `--full` returns the complete body, sets `handoff` to `null` and includes a `duplicate_section` warning instead of selecting one section.

If some Task files cannot be read or parsed, `check`, `task list`, and `task resume` without an ID return exit status 2 with the affected paths alongside the readable results. The check count includes readable Task documents. Implicit resume returns candidates for explicit selection when the scan is incomplete.

Task statuses are `todo`, `doing`, `blocked`, `done` and `canceled`. Finishing and canceling update the selected document in place. `task reopen <ID> --reason <text>` sets a closed Task to `doing` and records the reason in `## Execution Log`. Repeating `start` while `doing` or `finish` with the same summary is a no-op. Task selection reads `docs/tasks/`, legacy `docs/archive/tasks/`, and the single-file archive index `docs/archive/index.jsonl`; location does not determine status. Archived entries have `status: "archived"` and fields `id`, `title`, `finished_at`, `result_summary` and `deleted_path`. `task archive <ID>` appends a closed Task to the index and deletes its body; `archive build [--delete]` rebuilds the index from archived bodies and optionally deletes them. Archived `task resume` returns the index entry and a `restore_command` using `git show <commit>:<deleted_path>`. Broken JSONL lines warn with `archive_index_invalid` and do not block other entries. Parent and dependency fields describe relationships; each Task changes status independently.

`task create --body-file` reads an authored UTF-8 Markdown body. Lifecycle commands retain the Task path and authored body. Titles, finish summaries and block/cancel reasons are plain text. Finishing with `--summary` or `--summary-file` records the text under `## Result`. Block and cancel reasons go in `## Execution Log`. If a trailing code or HTML block would absorb a new section, the section is placed before its containing section, or before an unsectioned body. A supplied block reason is also the current `blocked_reason` in Task frontmatter. Repeating the same block preserves the note. A new reason replaces the current one, and leaving `blocked` clears it. On resume, a blocked Task without an explicit current reason returns `null`.

## Backlog results

`backlog list` returns `items`; `add`, `show` and `remove` return `item`. Each item includes its ID, plain-text `title`, Markdown `raw` and source line range. Lists accept CommonMark `-`, `+` and `*` bullet markers. `--body-file` supplies authored Markdown; its whitespace is retained inside the list item. Addition returns the item at the new insertion position. Adding an identical item reports `duplicate_backlog_id` and preserves the existing entry.

Task, Backlog and repository registration edits compare the original contents immediately before publishing. A detected change leaves the current document untouched and returns an error. Replacing an existing document preserves its file permissions.

## Knowledge results

Knowledge records contain an ID, repository association and claim. Optional fields hold a kind, reason, source references, applicability paths, replaced record IDs and author.

Workspace notes use an empty `repo_id`. With no selector, `knowledge query`, `show`, `status` and `check` read across all scopes in the selected workspace. `--workspace` selects workspace notes and `--repo-id <ID>` selects that product. `task create` and `knowledge add` validate an explicit product ID against the workspace's repositories, including configured checkouts that are currently offline. A cited source is an existing workspace-relative file; its saved reference contains a `content_sha256`.

The outcome of a completed Task stays in its Markdown. Finish and resume offer a nonempty authored `## Knowledge` section as `promotion` with `task_id`, `path` and `section`. `knowledge add --from-task <ID>` publishes that section as the claim. The resulting record retains its origin in `from_task` with `id`, `path` and `section`. Use `--section` to choose another section. Repeating the same promotion returns the existing record.

`task create --start`, `task start` and `task resume` return up to five relevant active records in `knowledge.records`. On resume, `related_tasks.records` contains up to five completed Tasks in the selected Task's scope. Each entry includes `id`, `title`, `path`, `repo_id`, `status` and previews of `decisions` and `result`. Explicit Task links rank first. Repoctl keeps a rebuildable index under `.repoctl-state/task-index/`. In text mode `task resume --full` prints the original Markdown.

`knowledge add` returns `record` and `record_path`. Query entries include `exact_match` and `matched_terms` for the match. Queries select active records by default; `--include-superseded` also returns replaced records. Queries made entirely of symbols match their literal text. A blank query lists records. A negative `--limit` returns all matches; zero returns counts only.

Authored Markdown immediately under `docs/knowledge/` contributes a workspace note, or a product note when its frontmatter contains `repo_id`. The directory README is a guide.

Record `status` is `active`, `superseded` or `deprecated`. `source_statuses` observes each citation as `unchanged`, `changed`, `missing` or `unavailable`. A regular file citation hashes the entire file. A promoted Task citation includes its `section` and hashes that section's Markdown. Repoctl also checks the originating Task's ID and scope. Editing a Handoff or completing the Task preserves a citation to an unchanged Knowledge section. Applicability in `applies_to.paths` is relative to the associated repository, or to the workspace for workspace records.

`knowledge stale` lists active records with stale citations. `knowledge verify` sets `verified_at`; `--accept` refreshes changed hashes. `knowledge replace` creates a new active record and records `superseded_by` on the old record. `knowledge deprecate` sets `status: deprecated`. `knowledge add --from-task --dry-run` previews without writing.

## Source navigation

`graph search` returns workspace-relative paths and matching snippets. Graph relationships use repository-relative paths. A repository file returned by search can be passed directly to `graph query --file` or `graph workflow --in-file` for the same repository.

The [Graph contract](repoctl-graph-contract.md) defines the source-search and relationship results. Use each command's `--help` for its selectors and optional fields.
