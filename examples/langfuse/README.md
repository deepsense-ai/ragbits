# Self-hosted Langfuse

A development-only Langfuse stack to point `rb2-otel` at: its own Postgres, ClickHouse, Redis and
MinIO, with throwaway secrets. Not an agent — any example served with `rb2-otel` installed and
`OTEL_ENABLED=1` exports its turn spans here.

```bash
mise run langfuse:up     # UI on http://localhost:3000
mise run langfuse:down
```

Create an account and a project in the UI, then copy its key pair into the repo-root `.env`
(`LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`). The stack's own secrets
(`LANGFUSE_SALT`, `LANGFUSE_ENCRYPTION_KEY`, `LANGFUSE_NEXTAUTH_SECRET`) are read from the same
file; `.env.example` carries development defaults.
