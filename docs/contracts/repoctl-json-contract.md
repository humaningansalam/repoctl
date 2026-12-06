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

With `"debug_mode": true` in the workspace's `docs/repoctl.json`, commands that reach execution append their name, duration, exit status and diagnostic codes to `docs/tasks/.repoctl-state/debug/events.jsonl`. Task selection and source or Knowledge queries also record their outcome and up to 32 returned paths. Search text, snippets and Task prose stay out of the journal.

`debug summary --json` reads the journal. It reports capture status, retained dates, counts by command and invalid entries. The journal rotates at 8 MiB. A missing or false setting disables writes. The summary is read-only.

## Task results

Task identity includes `id`, `title`, `status`, `path`, `repo_id` and `parent`. Task paths are relative to the workspace. Use a workspace-relative document path such as `docs/tasks/review.md` to select a specific file. Other references can match an authored ID or a bare filename. If they select different documents, the command reports the matching paths so the caller can choose one.

| Command | Result |
| --- | --- |
| `task list` | `data.tasks`; excludes `done` and `canceled` by default |
| `task list --all` | All Tasks, with optional repository filter |
| `task list --status <STATUS>` | Tasks with the selected status, with optional repository filter |
| `task show` | Task identity, parsed `frontmatter` and authored `body` |
| `task show --summary` | Task identity |
| `task show --section <HEADING>` | `task`, `section` and that section's `body` |
| `task resume <ID>` | `task` and authored `handoff`. A blocked Task also returns `blocked_reason`. `--full` includes body and frontmatter |
| `task resume` | The single live Task, or `task: null` and a `candidates` list |
| `task create`, `start`, `block`, `finish`, `cancel` | `task_id`, resulting `path` and `status` |

For a selected Task, compact `task resume --json` lists the uniquely named level-two document sections in document order, omitting the Handoff when its text is already returned. CommonMark identifies block boundaries; headings inside lists, code or HTML are not document sections. Read an entry with `task show <ID> --section <HEADING>`. Section reads omit surrounding blank lines and preserve content indentation and trailing spaces. Use `task resume <ID> --full` to read the whole Markdown document, including frontmatter and repeated sections. With repeated Handoff sections, `--full` returns the complete body, sets `handoff` to `null` and includes a `duplicate_section` warning instead of selecting one section.

Task statuses are `todo`, `doing`, `blocked`, `done` and `canceled`. Finishing and canceling update the selected document in place. Task selection reads `docs/tasks/` and `docs/archive/tasks/`; location does not determine status. Parent and dependency fields describe relationships; each Task changes status independently.

`task create --body-file` reads an authored UTF-8 Markdown body. Lifecycle commands retain the Task path and authored body. Titles, finish summaries and block/cancel reasons are plain text; notes are recorded in Execution Log at a document block boundary. If a trailing code or HTML block would absorb a new section, the section is placed before its containing section, or before an unsectioned body. A supplied block reason is also the current `blocked_reason` in Task frontmatter. Repeating the same block preserves the note. A new reason replaces the current one, and leaving `blocked` clears it. On resume, a blocked Task without an explicit current reason returns `null`.

## Backlog results

`backlog list` returns `items`; `add`, `show` and `remove` return `item`. Each item includes its ID, plain-text `title`, Markdown `raw` and source line range. Lists accept CommonMark `-`, `+` and `*` bullet markers. `--body-file` supplies authored Markdown; its whitespace is retained inside the list item. Addition returns the item at the new insertion position.

Task, Backlog and repository registration edits compare the original contents immediately before publishing. A detected change leaves the current document untouched and returns an error. Replacing an existing document preserves its file permissions.

## Knowledge results

Knowledge records contain an ID, repository association and claim. Optional fields hold a kind, reason, source references, applicability paths, replaced record IDs and author.

Workspace notes use an empty `repo_id`. `--repo-id <ID>` selects records associated with that ID. A cited source is an existing workspace-relative file; its saved reference contains a `content_sha256`.

`knowledge add` returns `record` and `record_path`. Query entries include `exact_match` and `matched_terms` for the match. Queries select active records by default; `--include-superseded` also returns replaced records. A negative `--limit` returns all matches; zero returns counts only.

Record `status` is `active` or `superseded`. `source_statuses` independently observes each cited file as `unchanged`, `changed`, `missing` or `unavailable`. An unavailable source could not be read. The saved source hash identifies the cited content. Applicability in `applies_to.paths` is relative to the associated repository, or to the workspace for workspace records.

## Source navigation

`graph search` returns workspace-relative paths and matching snippets. Graph relationships use repository-relative paths. A repository file returned by search can be passed directly to `graph query --file` or `graph workflow --in-file` for the same repository.

The [Graph contract](repoctl-graph-contract.md) defines the source-search and relationship results. Use each command's `--help` for its selectors and optional fields.
