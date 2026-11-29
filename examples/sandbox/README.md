# A sandbox for your project

`compose.sandbox.yml` is a starting point: your app, PostgreSQL, Redis and a mock of an external API.

```bash
cp -r examples/sandbox/compose.sandbox.yml examples/sandbox/sandbox  <your repo>/
agentcollab sandbox <workspace> --test "pytest -q tests/integration" --required on
agentcollab sandbox <workspace> --run <task id> --repo <your repo>     # one run by hand
```

Tests reach the services through `SANDBOX_<SERVICE>_PORT` (for example `SANDBOX_DB_PORT`,
`SANDBOX_APP_PORT`), which point at `127.0.0.1`. With `--service app` the test command runs inside that
container instead and uses the service names (`db:5432`).
