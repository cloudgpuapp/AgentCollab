What a real Atlassian Cloud site returned in November 2026 (Free plan, a new Kanban project and a new space),
kept as it came. The stand-ins in `tests/fakes.py` give back what they are given; the real services do not.

| File | What it is |
|---|---|
| `confluence-cloud-page.xml` | `body.storage.value` of a page from `GET /wiki/api/v2/pages/{id}?body-format=storage` |
| `confluence-cloud-page-edited.xml` | the same page after an edit: nested list, task list, panel, quote, status, date, two code blocks |
| `jira-cloud-description.txt` | `fields.description` of an issue from `GET /rest/api/2/issue/{key}` |
