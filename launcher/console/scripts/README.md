# Business administration browser check

Build the console, serve it with `npm run preview -- --port 4174`, then run:

```sh
PLAYWRIGHT_MODULE=/path/to/playwright node scripts/verify-business-admin.cjs
```

The runner uses mocked launcher/project responses and never executes a real
workflow. `CONSOLE_URL` overrides the preview origin; `UI_SMOKE_OUTPUT` selects the
screenshot and result directory (default `/tmp/console-smoke`). It covers desktop
and mobile navigation, recovery from a failed workflow configuration save, and a
single manual run. In Analytics it opens a saved application dataset panel,
generates a query panel, saves the personal layout, and pages through history records.
