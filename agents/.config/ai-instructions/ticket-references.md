### Ticket References

An ID or number alone does not tell the reader what a ticket is or where to
find it, so name it and link it.

- **Give the title with the ID.** Whenever you list or mention a ticket or
  change request (a Jira issue, Problem Report, SCR or task; a GitHub issue or
  pull request; a GitLab issue or merge request), put its summary or title next
  to the identifier. A long title may be shortened to a faithful summary. Jira
  calls it the summary, GitHub and GitLab the title.
- **Link it in full, qualified by its project.** Write the identifier as a
  Markdown link to its full URL, with the project in the link text, for example
  `[PROJ-1234](https://jira.example.com/browse/PROJ-1234) (Login page times out
  under load)` or `[upload-service!12](https://gitlab.example.com/team/upload-service/-/merge_requests/12)
  (Add retry to the upload job)`. Never write a bare `!12` or `#35`: renderers
  auto-link it to whatever repository is checked out, which is often the wrong
  one, and the reader cannot tell which project it belongs to.
- **Look it up, never guess.** If you do not have the summary, title or URL,
  fetch it before writing (Jira tools for Jira keys, `gh issue view` /
  `gh pr view` for GitHub, the GitLab tools or `glab mr view` for GitLab).
- **Every mention, not only the first.** This applies to messages, reports,
  lists and tables alike. Identifiers inside code, branch names, commit-message
  prefixes and issue-closing keywords stay as the project requires.
- **Use the platform's own words.** Say "pull request" for GitHub, "merge
  request" for GitLab and "issue" for both; do not carry one platform's terms
  over to the other.
