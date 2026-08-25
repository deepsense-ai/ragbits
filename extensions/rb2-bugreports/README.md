# rb2-bugreports

User-filed bug reports and feature ideas for the ragbits serving layer. Installing this distribution
turns the feature on — it declares a `rb2.extensions` entry point, so the server discovers it,
applies its `bug_reports` table, mounts `POST /api/bug-reports` (with the per-user hourly flood
guard), and announces itself under `/api/config`'s `features.bugreports`.
