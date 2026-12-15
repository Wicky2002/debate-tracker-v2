# Debate Tracker v2

FastAPI + SQLModel backend for tracking debate tournaments in two formats: Asian /
Australs / WSDC (two teams) and British Parliamentary (four teams). Backed by Postgres
(`DATABASE_URL` in `.env`); falls back to in-memory SQLite if unset.

Upgrading an existing database to the BP release? Run `make db-bp-format` before deploying
(see [operations](docs/operations.md#upgrading-an-existing-database-for-bp)).

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
createdb debate_tracker_v2   # once, if it doesn't exist yet
echo 'DATABASE_URL=postgresql+psycopg://<user>@localhost:5432/debate_tracker_v2' >> .env
make db-create               # tables + default finance categories
make user EMAIL=chair@example.com NAME="Chair"   # board user, prompts for password
make dev
```

- API docs: http://localhost:8000/docs
- Health check: http://localhost:8000/health (checks the database; 503 when it's unreachable)

For production use `make prod` (or the `Dockerfile`), never `make dev`: see
[docs/deployment.md](docs/deployment.md).

`make dev` runs under gunicorn rather than bare `uvicorn --reload`, so a crashed worker is
respawned instead of leaving the socket open with nothing behind it.

## Test

```bash
make test
```

## Documentation

| Topic | Contents |
|---|---|
| [Configuration](docs/configuration.md) | Every `.env` setting |
| [Authentication](docs/auth.md) | Board / volunteer sign-in, sessions, cookie settings |
| [Management console API](docs/console.md) | Schools, finance, squads and trips, board and tasks, workshops, tournament ops, judge registry |
| [Tabbycat import](docs/tabbycat-import.md) | Importing tournaments, identity matching, preview, response caching |
| [Registration import](docs/registrations.md) | The yearly school registration form import |
| [Database and data maintenance](docs/operations.md) | `make db-*` targets, merging duplicates |
| [Score and history queries](docs/stats-api.md) | Per-debater and per-judge score and debate history |
| [Deploying to production](docs/deployment.md) | Host requirements, production env vars, topologies, checklist |

Contributor and design notes live in [AGENTS.md](AGENTS.md).
