# syntax=docker/dockerfile:1
# Reference agent image: one project, its own frontend, runnable by any execution provider.
#
# This is the shape `contract/agent-image/v1.md` describes. It ships inside the `ragbits` binary:
# `ragbits submit --remote` writes it (and the wheelhouse it expects) to a temporary build context
# and runs it against the project root, unless the project carries a `Dockerfile` of its own,
# which then wins. A team building their own has this to copy rather
# than a document to interpret. By hand, from the PROJECT root — the minimal one lives in
# `launcher/ragbits/assets/agent-image/reference` (server.py, requirements.txt; see its README for the wheelhouse):
#
#   docker buildx build -f launcher/ragbits/assets/agent-image/Dockerfile \
#     --build-context wheelhouse=./wheels \
#     --build-arg GIT_REVISION=$(git rev-parse HEAD) \
#     --build-arg GIT_SOURCE=https://github.com/you/your-agent \
#     -t travel-agent:dev .
#
# Omitting the build args is not cosmetic: the labels then default to "unknown", which
# `ragbits-conform` deliberately counts as absent, and the image fails its provenance checks.
# Keep a `.dockerignore` in the project root — `COPY . /app/` below copies the whole context, and
# without one that includes `.git`, a virtualenv, or an `.env` of secrets. `ragbits submit` warns
# when there is none and applies the reference one (`dockerignore`, beside this file) instead.
#
# The project supplies `server.py` (or whatever `CMD` names) and a dependency declaration. The only
# ragbits-specific lines are the `ragbits-ui build` in the ui stage and `RAGBITS_FRONTEND_DIST` below.
#
# ragbits's own distributions are not published to an index yet, so the image installs them from
# a wheelhouse passed as its own build context (`--build-context wheelhouse=<dir>`) and
# bind-mounted per RUN: never COPYed, so no wheel byte can end up in a pushed layer, and never
# part of the main context, so `COPY . /app/` cannot re-add it. `ragbits submit` fills that context
# with the wheels embedded in the binary, at the binary's own version. Replace with `--index-url`
# once they are published.
#
# Bases are digest-pinned, as the contract's Provenance section asks: a floating tag defeats
# reproducibility from inside. The tag stays in the reference for the human reading it.
ARG PYTHON=3.13

# ------------------------------------------------------------------------------------ the frontend
# Node and Python in one stage, because the bundle is composed from the *installed* extension set:
# `ragbits-ui build` reads the entry points of this venv and compiles each extension's UI source
# out of site-packages. Install a different set here and the bundle differs — which is the point:
# an image carrying a prebuilt bundle would ship the JavaScript of extensions it does not have.
FROM node:22-bookworm-slim@sha256:d649c27dae7ba0137b3cef5dd75baa422c08dc3d9e3fc0c23dfb172dc3cc6436 AS ui
COPY --from=ghcr.io/astral-sh/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 \
     /uv /uvx /usr/local/bin/
ARG PYTHON
ENV UV_NO_CACHE=1
WORKDIR /build
COPY requirements.txt ./
RUN --mount=type=bind,from=wheelhouse,target=/wheels \
    uv venv --python ${PYTHON} \
 && uv pip install --find-links /wheels -r requirements.txt
# The one line an agent image owes its frontend. Needs network for the public npm dependencies
# (react, tailwind, fonts); the ragbits-side sources come from the wheel.
RUN /build/.venv/bin/ragbits-ui build --out /ui

# ---------------------------------------------------------------------------------------- runtime
# The digest is what pins the interpreter, so the tag is written out rather than taken from
# ${PYTHON} — an overridden ARG would otherwise relabel an image the digest still decides.
FROM python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a
COPY --from=ghcr.io/astral-sh/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 \
     /uv /uvx /usr/local/bin/
ENV UV_NO_CACHE=1
WORKDIR /app
COPY requirements.txt ./
# The same requirements as the ui stage, so the bundle matches the extensions this container runs.
# `--python` names the base image's interpreter so uv cannot download a second CPython of its own.
RUN --mount=type=bind,from=wheelhouse,target=/wheels \
    uv venv --python /usr/local/bin/python3 \
 && uv pip install --find-links /wheels -r requirements.txt
COPY --from=ui /ui /app/ui
COPY . /app/

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin agent \
 && mkdir -p /var/lib/agent && chown agent:agent /var/lib/agent

# The frontend this image built, at a path inside this image. The contract makes it the image's
# duty to ship and serve its own bundle (contract/agent-image/v1.md, "The frontend") — this ENV is
# how the project's main file finds it: the serve layer reads nothing on its own, so `server.py`
# passes it to `WebChannel.set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))`, as the
# scaffold does. It is a default like any image ENV: a runtime that sets the variable on the
# container overrides it.
ENV RAGBITS_FRONTEND_DIST=/app/ui \
    RAGBITS_STATE_DIR=/var/lib/agent \
    PATH=/app/.venv/bin:$PATH

# Provenance the contract asks for. A digest answers "what ran"; these answer "from what".
ARG GIT_REVISION=unknown
ARG GIT_SOURCE=unknown
LABEL org.opencontainers.image.revision=${GIT_REVISION} \
      org.opencontainers.image.source=${GIT_SOURCE}

USER 1000
# No EXPOSE, deliberately: which port to listen on arrives in the environment, from the execution
# provider, along with everything else about which instance this is (contract/agent-image/v1.md).
# A number baked in here would be a second answer to a question the provider already answers.
# No VOLUME either: it would leak one anonymous volume per `docker run` (each conformance run
# included), Kubernetes ignores it, and a provider that wants persistence mounts /var/lib/agent.
CMD ["python", "server.py"]
