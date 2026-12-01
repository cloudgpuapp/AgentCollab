# Contributing to AgentCollab

Thanks for helping. Bug reports, small fixes and docs fixes are all welcome.

## Reporting a problem

Open an issue with what you ran, what you expected and what happened. For a pilot run, attach `pilot-report.md`: it holds the versions, the timeline and the last lines of each log, and no tokens.

Found a security problem? Please don't open a public issue. Use GitHub's private vulnerability reporting on this repository instead.

## Making a change

1. Fork, then branch from `main`.
2. Keep the change small and focused; one pull request per fix or feature.
3. Add a test that fails without your change.
4. Run the tests and the checks below; CI runs the same on Linux, macOS and Windows, Python 3.10 to 3.14, and PostgreSQL.
5. Open a pull request saying what changed and why.

## Running the tests

```bash
pip install -e ".[dev,postgres]" && pytest     # 305 tests on SQLite: stand-ins for GitHub, Jira, Confluence and docker; real git
AGENTCOLLAB_TEST_DATABASE_URL=postgresql://user:pw@127.0.0.1:5432/agentcollab_test pytest   # the same suite + 7 more on PostgreSQL
AGENTCOLLAB_TEST_DOCKER=1 pytest tests/test_sandbox.py                                      # + 12 on real Docker
```

The `sandboxes` workflow starts every starter, the Azure example (Function, Data Factory pipeline, Container App definition) and two all-in-one candidates on real Docker (weekly, and whenever they change).

```bash
ruff check agentcollab tests && pylint agentcollab && bandit -c pyproject.toml -r agentcollab
```

API docs at `/docs`.

## Style

- Less code is better: prefer the smallest change that does the job.
- Write user-facing text (UI, CLI output, docs) in plain words and short sentences.
- No new dependency without a reason in the pull request.
