# The reference agent image

The working example of `contract/agent-image/v1.md`: one project, its own built frontend, runnable
by any execution provider. Everything here is meant to be copied — `server.py` and
`requirements.txt` are the smallest project that conforms, and the `Dockerfile` is the recipe
for a project that brings no `Dockerfile` of its own.

## The primary path: `ragbits submit`

A project is code plus a dependency declaration; authoring build steps is optional. Against a
remote launcher, `ragbits submit --remote <name>` builds the image on your machine from this
`Dockerfile` (the `ragbits` binary carries it, together with the `rb2`, `rb2-auth` and
`rb2-db` wheels the image installs, at the binary's own version), stamps
`org.opencontainers.image.revision` / `.source` from your git checkout, pushes to the registry the
launcher names, and registers the digest. You need `docker` (buildx) and push
rights on that registry — `docker login` — and nothing else. A project directory with its own
`Dockerfile` is built with that instead.

Against the local launcher the same command registers a path and builds nothing; `--image REF`
registers an image built some other way and skips the build. `ragbits submit --help` is the
reference for the flags.

## What to change when copying

- `requirements.txt` — your adapter and extensions. The ui stage composes the frontend from the
  *installed* set, so a UI-shipping extension added here appears in the bundle with no other step.
  The wheelhouse follows this file: `bin/build_agent_wheelhouse.py` builds a wheel for every
  first-party package named here and everything first-party they depend on, and it is what the
  `image:conform` / `test:pod-boundary` tasks and CI all call.
- `server.py` — your agent behind `rb2.create_app(...)`.
- Nothing else: ports, instance identity and the launcher's key arrive in the environment, from
  the execution provider (`contract/agent-image/v1.md`, "The environment").

## Appendix: bring your own Dockerfile

A project that owns its build — a CI pipeline, a different base, an extra stage — builds and pushes
on its own and submits with `ragbits submit --remote <name> --image <ref>`. Two things then become
yours to get right: the provenance `--build-arg`s (without them the OCI labels default to
`unknown`, which `ragbits-conform` counts as absent), and the wheelhouse, since ragbits's distributions
are not on an index yet. From this repository's root:

```sh
# 1. A wheel per distribution requirements.txt names, plus the first-party packages those depend on
#    (ragbits brings rb2-db, its storage) — the image installs from this directory and nothing else.
#    Worked out from requirements.txt, so adding a package there is the whole change.
uv run python bin/build_agent_wheelhouse.py launcher/ragbits/assets/agent-image/reference/wheels

# 2. The image. The wheelhouse rides its own build context so no wheel byte can reach a pushed
#    layer.
docker buildx build launcher/ragbits/assets/agent-image/reference \
  -f launcher/ragbits/assets/agent-image/Dockerfile \
  --build-context wheelhouse=launcher/ragbits/assets/agent-image/reference/wheels \
  --build-arg GIT_REVISION=$(git rev-parse HEAD) \
  --build-arg GIT_SOURCE=https://github.com/your-org/your-repo \
  -t reference-agent:dev

# 3. The gate — the check that replaces the launcher's on-arrival inspection.
uv run ragbits-conform --image reference-agent:dev
```

Expected: `19 passed, 0 failed, 0 skipped`, exit code 0. `mise r image:conform` runs all three
steps. A `skipped` count above zero means the image is missing the surface a property is checked
against, not that the property does not apply — the eight `launcher.*` ones skip whenever
`/api/auth/admin/users` is absent, which is what `rb2-auth` in `requirements.txt` is there for.

The three `termination.*` checks bind-mount a directory `ragbits-conform` creates under `$TMPDIR`
into the container. Colima shares only your home directory with its VM, so on a Mac
(`/var/folders/…`) they skip there unless `TMPDIR` points inside it, as the mise tasks arrange:
`mkdir -p target/tmp && TMPDIR=$PWD/target/tmp uv run ragbits-conform …`, from a checkout under your
home directory.

`rb2-db` is a native wheel, so step 1 does not build it on the host, which would tag it for macOS
on a Mac and for its own glibc on Linux. It builds it from its sdist in a container
(`core/rb2-db/linux-wheel.Dockerfile`, `manylinux_2_28`) for the Docker daemon's own platform: that
needs Docker with buildx, and `cargo` on the host to write the sdist. For another platform, pass the
same `--platform linux/amd64` (or `linux/arm64`) to steps 1 and 2. The wheel cross-compiles without
emulation, but the image's own build then runs emulated, and so would step 3: treat an emulated
image's `termination.*` results as unreliable (emulation does not reproduce how the kernel treats
PID 1's signals) and leave that platform's verdict to a host of its own CPU.
