# PostgreSQL

This stack targets PostgreSQL. Connection string lives in `DATABASE_URL`
(default `postgresql://meridian:meridian@127.0.0.1:5432/meridian`).

- Start a local database: `docker compose -f docker-compose.db.yml up -d`
- Without Docker, the backend falls back to SQLite (`sqlite:///./data.db`) so the preview
  always runs — switch to real Postgres before deploying.
