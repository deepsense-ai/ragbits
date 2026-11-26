# Security policy

## Reporting a vulnerability

Please report a suspected vulnerability privately, through GitHub's
[private vulnerability reporting](https://github.com/deepsense-ai/ragbits/security/advisories/new)
for this repository. Do not open a public issue or pull request for it.

Include what you can of:

- the affected package and version (or commit),
- what an attacker can do, and what they need in order to do it,
- steps or a minimal example that reproduces it.

We will acknowledge the report, keep you informed while we investigate, and credit you in the
advisory unless you ask us not to.

## Supported versions

| Version | Supported |
| --- | --- |
| 2.x (`rb2*` packages) | Yes |
| 1.x (`ragbits*` packages) | See the `v1` branch |

## Scope

Ragbits serves agents to end users and runs an operator console, so reports about authentication,
session handling, tenant isolation, credential handling, and the launcher's deployment and signing
paths are especially welcome. A vulnerability in a third-party dependency should go to that
project first; tell us too if Ragbits makes it exploitable.
