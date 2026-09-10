# ragbits-hub

An optional, standalone Rust CLI for centrally managing independent ragbits servers. Each server
owns one project's processes, configuration, registry, signing keys, accounts, and data. The hub
stores server addresses and its operator credentials; it never opens project registries or runs
project workloads. Projects keep working when the hub is absent or offline.

Install both executables from the `lib/` workspace:

```sh
cargo install --path launcher/ragbits
cargo install --path extensions/ragbits-hub
ragbits-hub register support https://support.example.com
ragbits-hub register sales https://sales.example.com
ragbits-hub login support
ragbits-hub login sales
ragbits-hub status
ragbits-hub start support support-project
ragbits-hub logs support support-project --follow
ragbits-hub stop sales sales-project
ragbits-hub unregister sales
```

`register` records an existing server. `unregister` forgets its address and cached credentials;
it leaves the server and its project running. Duplicate names are refused so replacing an address
cannot silently send existing credentials to a different server. `servers` lists stored addresses
without connecting. `status` queries every registered server and reports failures individually;
`status NAME` queries just one. Start, stop, and logs always require an explicit server and project.

Management uses the installed `ragbits` client's existing remote APIs, permissions, device login,
and token refresh. Configure remote CLI authentication at each server's edge as described in the
[deployment guide](../../infra/helm/ragbits/README.md). The hub does not grant additional permissions.
Use `--ragbits /path/to/ragbits` to select the client executable. HTTP origins require an explicit
`register --insecure` for development or a port-forward.

Hub state defaults to the `ragbits-hub` user configuration directory. `--home` or `RAGBITS_HUB_HOME`
selects another directory; the project's `RAGBITS_HOME` and `RAGBITS_REMOTE` do not select a hub target.
The server registry uses redb, with serialized access. Each server gets a separate client home
under `clients/NAME`, including its own credentials. A long-running log command holds the hub lock;
finish it before registering or managing another server through the same hub home.

This extension currently provides a central CLI, not a hosted web console. Individual deployment
consoles remain available at their own `/ragbits/admin/` URLs.
