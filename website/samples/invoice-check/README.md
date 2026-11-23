# Sample: invoice check

Three short fictional documents for trying an app built from a description, and a walk-through.
Measured on a machine with uv's cache warm: under ten seconds from the command to the first
question, about a minute and a half to build, and under half a minute for each answer.

| File | What it says |
| --- | --- |
| `contract.txt` | Service Agreement No. SA-2026/014 of 2026-03-02. §4.1: PLN 1,200.00 net per day. §4.3: the rate changes only by a signed written amendment. |
| `invoice.txt` | Invoice No. FV/2026/09/031 of 2026-10-01, service period 2026-09-01 to 2026-09-30. Line 1: 10 days at PLN 1,350.00 net = PLN 13,500.00 net. |
| `amendment.txt` | Amendment No. 1 to SA-2026/014, signed 2026-08-25. §1.1 replaces §4.1 with PLN 1,350.00 net per day; §2.1: for services from 2026-09-01. |

## Before you start

- **Claude Code is signed in**: `claude auth status` says `"loggedIn": true`. If not, run `claude`
  once and sign in. The app's own agent answers through the same sign-in (Claude Agent SDK), so
  there is no API key to type. Check that the account can use the model the app calls,
  `claude-haiku-4-5` by default: `claude -p "say ok" --model claude-haiku-4-5`.
- **Nothing shows a key.** The script prints no credential and copies none. If you use an OpenAI key
  instead (`OPENAI_API_KEY` exported before the command), put it in the project's `.env` in an
  editor that is not on screen, and do not `cat .env`.
- **Port 8000 is free** (`ragbits down` in an earlier project's directory), and the three files
  are somewhere your browser's file picker reaches: `curl -O <site>/samples/invoice-check/contract.txt`
  and the same for `invoice.txt` and `amendment.txt`.

## Walk-through

1. In an empty directory outside any checkout:

   ```sh
   mkdir invoice-check && cd invoice-check
   curl -fsSL <site>/init | bash
   ```

   It shows its steps beside the rabbit and first asks where the project should go: press Enter
   for *This directory*. Then it asks which model the app should call: press Enter for *Claude
   Agent SDK*. (With Codex or pi installed too, it first asks which coding agent to
   open: Enter for Claude Code.) It installs the CLI and the chat UI, creates the project with the
   skills and opens Claude Code, which asks whether you trust the new folder: press Down, then Enter, for *Yes, I trust
   this folder*.

2. Claude Code asks **What do you want to build?** Answer in your own words, for example:

   > Build a tool for accounting. I want to upload an invoice and a contract, then see whether the
   > rates match and where any difference comes from.

   That answer says what goes in, what to work out and what to show, so it builds without another
   question. A vaguer one ("something for accounting") gets one question at a time first.

3. When it says the app is running, open `http://localhost:8000/`. It also gives a one-time link
   that creates your admin account for the console at `/admin/`: open it, enter an email address
   and a password of at least 12 characters. The link works once, for 30 minutes, and a restart
   replaces it; the chat works without it. On a recording, type the password off screen.

4. Attach `contract.txt` and `invoice.txt` and ask **Does this invoice match the contract?**
   Expected: PLN 13,500.00 on the invoice (line 1), PLN 12,000.00 under the contract (§4.1), a
   difference of PLN 1,500.00, with the tool calls that computed them shown in the chat.

5. Attach `amendment.txt` in the same conversation and ask **And now?**
   Expected: the amended rate of PLN 1,350.00 applies from 2026-09-01, which covers the whole
   invoice period, so the difference is PLN 0.00, and the answer names Amendment No. 1 as the
   reason.

To see that the figures are computed and not remembered, change the rate in a copy of
`invoice.txt` (1,350.00 to 1,400.00 and the totals with it) and ask again in a new conversation.
