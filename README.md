# GridWorks SCADA

[![Tests](https://github.com/thegridelectric/gridworks-scada/actions/workflows/ci.yaml/badge.svg)][tests]
[![Codecov](https://codecov.io/gh/thegridelectric/gridworks-scada/branch/main/graph/badge.svg)][codecov]

[tests]: https://github.com/thegridelectric/gridworks-scada/actions/workflows/ci.yaml
[codecov]: https://app.codecov.io/gh/thegridelectric/gridworks-scada
========


This repository is for GridWorks contributors developing SCADA software for transactive heat pump thermal storage systems.

The software runs residential heat-pump-based space-heating systems with thermal storage and coordinates operation with electric grid conditions. In practice, that means shifting energy use toward lower-cost or grid-favorable times while maintaining occupant comfort.

This repository is part of a larger GridWorks framework. It typically operates alongside a cloud-based actor called the **LeafTransactiveNode**, which provides higher-level dispatch and coordination. Internally, the code follows an actor-based architecture: many focused components communicate through messages, with each actor responsible for a limited operational domain.

This project is funded by Efficiency Maine.


## Quick Start


For most contributors:

1. **Start with the Testing section.** For many small changes, running tests locally is enough.
2. **Run SCADA locally with `.env` if needed.** This is useful when debugging runtime behavior or configuration issues.
3. **Use RabbitMQ only for integration scenarios.** This is typically needed when simulating upstream GridWorks/cloud behavior or multi-process local environments.

## Testing


  1. **Start the local test mosquitto broker** Run from the repo root:

    mosquitto -c tests/config/local_mosquitto.conf -v &

> Do not use `brew services start mosquitto` to provide this broker. `brew services` always launches Mosquitto with Homebrew's own config (`$(brew --prefix)/etc/mosquitto/mosquitto.conf`), a single listener on 1883 — the tests also need the 18831 listener from `tests/config/local_mosquitto.conf`, and `brew services` cannot be pointed at a different config file. If you already run Mosquitto as a Homebrew service, stop it first so the ports are free.
>
> To keep the test broker running across reboots, register a user LaunchAgent (macOS) or systemd user unit (Linux) that runs `mosquitto -c <repo-root>/tests/config/local_mosquitto.conf` directly.

 2. **Create venv**: Install [uv](https://docs.astral.sh/uv/), then run `./tools/mkenv.sh`.  This runs `uv sync --locked`, which creates `.venv/` from `uv.lock`, and links the `gws` CLI into it.
    - (On a Raspberry Pi use `./tools/mkenv-pi.sh`.)
 3.  **Activate venv**:  `source .venv/bin/activate`
 4.  **Export pythonpath**: include gw_spaceheat in the pythonpath
     - Linux/mac: `export PYTHONPATH=[PATH TO]/gridworks-scada/gw_spaceheat:$PYTHONPATH`
     - Windows in powershell: $env:PYTHONPATH="C:\Users\Joe\Coding\gridworks-scada\gw_spaceheat;$env:PYTHONPATH"
 5. **Run tests:** `pytest -v`
 6. **Before committing:** `./ci.sh` runs what CI runs (`uv sync --locked`, `ruff check`, the tests under coverage).

### Test Environment Notes

Although the larger GridWorks ecosystem uses message-passing through a RabbitMQ broker, **SCADA-only development and pytest runs do not require RabbitMQ**.

The SCADA process conceptually talks to two MQTT brokers:

- **upstream / gridworks_mqtt** — normally the cloud-side GridWorks broker
- **local / local_mqtt** — the LAN-side broker used for local actors such as SCADA2

For local testing, both are replaced with a simple cleartext Mosquitto setup.

Tests assume a local MQTT broker with an **upstream broker** at `localhost:1883`
and a **local/downstream broker** at `localhost:18831`.

### Optional Shell Alias

```
    alias gw="source $HOME/Coding/gridworks-scada/.venv/bin/activate \
    && cd $HOME/Coding/gridworks-scada \
    && export PYTHONPATH=$HOME/Coding/gridworks-scada/gw_spaceheat:$PYTHONPATH"
```
### Test Bootstrap Behavior

`pytest` automatically uses repo-owned local defaults from:

- `tests/config/.env-local`
- `tests/config/hardware-layout.json`

Your normal `.env` file is **not** used during pytest unless a specific test explicitly opts into it.

### CI Testing

The CI workflow uses a different broker/certificate setup in
[`.github/workflows/ci.yaml`](.github/workflows/ci.yaml). It uses a separate broker/certificate setup and exercises TLS paths.

If you need to understand or regenerate the test CA, broker certs, or client certs,
look at the [`gridworks-cert`](https://github.com/thegridelectric/gridworks-cert/README.md) repo first. This
repository relies on `gwcert` conventions and test CA paths from that toolchain.


## CLI

SCADA includes a lightweight command-line tool called `gws` that is useful for both development and production tasks.

### Install the CLI


    ./tools/install-gws.sh

### Common Commands

Show the current resolved configuration:

    gws config

This is often the fastest way to verify paths, environment variables, and active settings. For example:

    hardware_layout=PosixPath('[HOME]/.config/gridworks/scada/hardware-layout.json')

Preview what SCADA would do without starting it:

    gws run --dry-run

Start SCADA locally:

    gws run



### Practical Use

During development, `gws config` and `gws run --dry-run` are especially useful for confirming that your hardware layout, `.env`, and local broker settings are being picked up correctly.

## Running SCADA Locally with `.env`

Scada is designed to operate with a `.env` variable and a hardware layout.  You
may choose to use these while running locally. Be aware that they are NOT used in tests.


For development purposes I recommend updating the hardware layout location in your local `.env` file. To do this for the first time , **copy the existing `.env-template` over to `.env`. Then rerun `gws config` and confirm that the  layout is now `tests/config/hardware-layout.json`.


### Creating your own dev hardware layout
  
In a sibling directory clone the [tlayouts](https://github.com/thegridelectric/tlayouts) directory. Then: 

 - While in the virtual env for this repository, navigate to `tlayouts`.
 - Run `gen_orange.py`

This will generate a simulated hardware layout in `outputs/orange.generated.json` 
 - Update your `.env` to include:

```
SCADA_PATHS__HARDWARE_LAYOUT="../tlayouts/output/orange.generated.json"
LTN_PATHS__HARDWARE_LAYOUT="../tlayouts/output/orange.generated.json"
```

### A simulated layout's devices

A device actor asks `services.plant` (`gw_spaceheat/plant.py`) for its own
device by node name, and what answers is chosen once where the app is built
(`gw_spaceheat/plant_routes.py`). A device on a board that is not simulated is
the hardware itself: a relay is driven on the board
(`gw_spaceheat/relay_drives.py`), a GPIO input is read on its pin
(`gw_spaceheat/pin_inputs.py`), a 0-10 V output is set on the board's DAC
(`gw_spaceheat/dac_drives.py`), a thermistor is read on the board's ADC
(`gw_spaceheat/thermistor_inputs.py`) and the power meter reads its eGauge
(`gw_spaceheat/drivers/power_meter/`). A tank module or BTU meter with a real
pico has no device there: the pico posts to its actor over HTTP.

For a simulated device what answers is the plant link
(`gw_spaceheat/plant_link.py`), which a layout with a simulated device gets.
Channel values arrive as `sim.plant.flux` on the `gridworks_mqtt` broker,
addressed from the layout's TerminalAsset GNode to its Scada GNode:

- a `SimSensorActor` node reports its channels as they arrive, and reports
  nothing while nothing publishes them;
- a tank module or BTU meter whose component is a `sim.pico.*` word does the
  same, and takes each flux that carries one of its channels as a pico's post.
  When no flux has carried one for 2.5 capture periods it reports the pico
  missing, and the pico cycler power-cycles the 5 V bus as it does for a real
  pico. The actor does not read the word's `SimLifeS` and `SimRebootS`;
- a GPIO sensor or a thermistor reader on a simulated board, and a simulated
  power meter, read each of their channels in the plant's latest flux. A flux
  is all the plant shows: a channel it leaves out has no value, and neither has
  any channel before the first flux. The read fails once the plant has been
  silent for 15 s. A thermistor reader reports the plant's temperature, and its
  microvolts where the plant sends them;
- a relay on a simulated board sends its position to the plant as
  `sim.plant.actuation` when it is commanded and again on each verify pass;
- a 0-10 V output on a simulated board keeps the level it is set and reports
  it. No level goes to the plant.

`SCADA_PLANT_LINK` picks where those values come from:

- `Broker`, the default, is a terminal asset on the `gridworks_mqtt` broker.
  With none running the scada has no sensors: its meter, GPIO and thermistor
  reads fail after 15 s and its other channels flatline.
- `Standing` puts a plant inside the scada (`gw_spaceheat/standing_plant.py`),
  so the scada runs with nothing beside it. Every channel holds one value: 0 W
  on a metered channel, a plausible figure for its telemetry on a
  `SimSensorActor` channel every 5 s, a tank at rest at 55, 50 and 45 °C, a
  BTU-metered loop at 4 gpm and 50 °C with no lift, a GPIO input at 1 and a
  board thermistor at 0.2 V. No relay moves any of them. A pico posts once a
  capture period, goes quiet `SimLifeS` after its boot and boots again
  `SimRebootS` after the vdc relay closes following an open.
- `InProcess` builds the link with no broker and no plant. The tests use it:
  they show the devices their values directly and read the relay positions
  back. A live test's primary scada has a plant the test plays
  (`tests/utils/played_plant.py`), showing 0 W on every metered channel, every
  tank at rest and every BTU-metered loop with standing flow until the test
  shows something else.

### Dependencies

Dependencies live in `pyproject.toml` and are locked in `uv.lock`:

- `[project] dependencies` — all environments
- the `drivers` dependency group — Raspberry Pi only
- the `dev` dependency group — development / CI

Add one with, for example:

    uv add httpx                   # all environments
    uv add --group drivers board   # Raspberry Pi only
    uv add --dev pytest            # development / CI

`uv lock --upgrade-package <name>` moves one locked package; commit `uv.lock`
with the change.

## Advanced: Using RabbitMQ for Multi-Repo Integration

If you want to do cross-repo tests you may want to use the dev rabbit broker  at   [https://github.com/thegridelectric/gridworks-base?tab=readme-ov-file#dev-rabbit-broker](https://github.com/thegridelectric/gridworks-base?tab=readme-ov-file#dev-rabbit-broker).  Follow instructions there. 

RabbitMQ must expose its MQTT plugin so SCADA can connect using MQTT. Three steps for getting the docker rabbit instance to enable mqtt:
```
docker exec -it gw-dev-rabbit rabbitmq-plugins enable rabbitmq_mqtt
docker exec -it gw-dev-rabbit rabbitmqctl restart_app
docker exec -it gw-dev-rabbit rabbitmq-plugins list
```

And confirm:
 [E*] rabbitmq_mqtt                     3.9.13

(Troubleshooting how to get this into the docker yaml file over in gridworks-base)

Test mqtt access via mqtt_sub:

```
mosquitto_sub -h localhost -p 1885 -u smqPublic -P smqPublic -t "#" -v
```

Should see an `mqtt-subscription-XXX` show up on the rabbit admin panel http://localhost:15672/#/queues.


### Linting

Run:

```shell
ruff check
```

CI fails the workflow when `ruff check` does not pass. The version is the one pinned in `gw_spaceheat/requirements/test.txt`.

### Sema conformance

The gwsproto message types are hand-written twins of [sema](https://github.com/thegridelectric/sema)
vocabulary words. A sweep in the protocol package checks every named type
against a sibling sema checkout — run it after changing types on either side,
and with `--release-gate` before any non-dev deploy:

    cd packages/gridworks-scada-protocol && uv run python gwsproto_sema_conformance.py

Details in the [gridworks-scada-protocol README](./packages/gridworks-scada-protocol/README.md).




## Admin

Install:

    uv tool install gridworks-admin

Update: 

    uv tool update gridworks-admin

Run locally:

    gwa watch


See the [packages directory README.md](./packages/README.md) for more information.



## Raspberry Pi Service

Install:

    ./service/install

Status:

    gwstatus

Start:

    gwstart

Pause:

    gwpause

Stop:

    gwstop


## The image

Every push that changes `gw_spaceheat/`, `packages/`, the lock or the
Dockerfile builds one image for linux/amd64 and linux/arm64, each
platform on its own runner, and pushes it to
`ghcr.io/thegridelectric/scada`, tagged `<YYYYMMDD>__<short sha>` (the
commit's UTC date and its first seven hex); a push to `main` also moves
`latest`. A branch's image is what an experiment pins before the branch
merges. Pin the dated tag; the form is

```
docker pull ghcr.io/thegridelectric/scada:20261202__4f2ea9f
```

The full commit sha is inside the image as the label
`org.opencontainers.image.revision`.

The image runs `gws`, and its command picks the process: `run` (the
scada) by default, or `ltn run` (the MQTT-side LTN). Each reads its
layout pair by their deployed names from its config home
(`~/.config/gridworks/scada` or `~/.config/gridworks/ltn`, the home is
`/home/scada`) and its settings from `SCADA_` or `LTN_` environment
variables; there is no `.env`. The Raspberry Pi driver group is not
installed: the image runs a simulated plant, and a deployed scada runs
from a checkout on its Pi ("Raspberry Pi Service").

```
docker run --env-file scada.env -v scada-home:/home/scada ghcr.io/thegridelectric/scada:<tag>
docker run --env-file ltn.env -v ltn-home:/home/scada ghcr.io/thegridelectric/scada:<tag> ltn run
```

To build it locally, with the same tag grammar and a `__dirty` suffix so
it cannot be mistaken for a published image:

```
docker build -t scada:$(TZ=UTC git show -s --format=%cd --date=format-local:%Y%m%d)__$(git rev-parse --short=7 HEAD)__dirty .
```

## Additional Documentation

For deployment, TLS, and editor setup details, see:

- `docs/tls.md`
- `docs/provisioning.md`
- `docs/editor-setup.md`

## License

Distributed under the terms of the [MIT license](./LICENSE),
this repository is free and open source software.
