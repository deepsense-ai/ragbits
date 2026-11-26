# Business administration browser check

Build the console, serve it with `npm run preview -- --port 4174`, then run:

```sh
PLAYWRIGHT_MODULE=/path/to/playwright node scripts/verify-business-admin.cjs
```

The runner uses mocked launcher/project responses and never executes a real
workflow. `CONSOLE_URL` overrides the preview origin; `UI_SMOKE_OUTPUT` selects the
screenshot and result directory (default `/tmp/console-smoke`). It covers desktop
and mobile navigation, failed configuration saves, a single manual run, immediate
panel rename/save, and unified Analytics using one Perspective engine. It also checks a saved
panel on an application dataset, generating a query panel, saving the layout, paging history records, and opening the legacy
business-analytics URL.
