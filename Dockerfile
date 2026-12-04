# syntax=docker/dockerfile:1
#
# A scada as one image. CI publishes it as
# ghcr.io/thegridelectric/scada:<YYYYMMDD>__<short sha> (image.yml); a
# local build takes the same tag with a __dirty suffix (README "The
# image").
#
# The image holds gw_spaceheat with its locked dependencies and the
# protocol packages it points at, and runs `gws`. Its command picks the
# process: `run` (the scada, the default) or `ltn run` (the MQTT-side
# LTN). Each finds its layout pair by their deployed names in its config
# home ($HOME/.config/gridworks/scada or .../ltn) and reads its settings
# from SCADA_ or LTN_ environment variables; no .env is baked in. The
# Raspberry Pi driver group is not installed: this image is for a
# simulated plant.
#
#     docker run --env-file scada.env -v scada-home:/home/scada <image>
#     docker run --env-file ltn.env -v ltn-home:/home/scada <image> ltn run

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.23 /uv /usr/local/bin/uv
# gridworks-proactor is a git source in uv.lock.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages/ packages/
RUN uv sync --locked --no-dev && rm -rf /root/.cache/uv

FROM python:3.12-slim-bookworm
WORKDIR /app
# The venv holds the two protocol packages as editable installs, so they
# travel with it.
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/packages /app/packages
COPY gw_spaceheat/ gw_spaceheat/
RUN groupadd --gid 1000 scada \
    && useradd --uid 1000 --gid 1000 --create-home scada
USER scada
ENV PATH="/app/.venv/bin:$PATH"
ENTRYPOINT ["python", "gw_spaceheat/gws"]
CMD ["run", "--message-summary"]
