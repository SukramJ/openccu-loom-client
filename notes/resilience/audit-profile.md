# Resilience profile

Input for the owner's resilience-audit method. Describes structure and
promises, never open findings.

openccu-loom-client is a library. It has no process and no installation of its
own: it runs inside Home Assistant as the openccu-loom backend of
homematicip_local, and between that and the daemon everything it holds is in
memory. "State" is therefore what the host keeps on its behalf, and "events"
are what it has to survive.

## What a user would lose

1. The identity of the entities, with their history, names and automations: it
   hangs on the unique ids this package computes.
2. The truth of what Home Assistant shows: an old value taken for a live one, at
   a lock or a smoke detector first.
3. Commands: lost without an error, or executed twice.
4. The connection itself, until somebody reloads the entry.

## State

| State                                        | Where it is kept                  | Written when            | Can it be recreated                      | Version mark                        | Code                                                   |
| -------------------------------------------- | --------------------------------- | ----------------------- | ---------------------------------------- | ----------------------------------- | ------------------------------------------------------ |
| Unique ids of entities and hub entities      | entity registry of Home Assistant | an entity is created    | no, a changed id is a new entity         | none, golden fixtures hold the form | `canonical.py`, `compat/aiohomematic/model/`           |
| Serial of the CCU, part of some of these ids | config entry of homematicip_local | setup of the entry      | yes, from the daemon                     | version of the entry                | `canonical.py` (`serial_suffix`), `central/adapter.py` |
| Credential and address of the daemon         | config entry of homematicip_local | setup, reauthentication | by a person                              | version of the entry                | `config.py`, `auth.py`                                 |
| Model: devices, values, variables, programs  | memory                            | bootstrap, every event  | yes, one `GET /snapshot`                 | none                                | `store.py` (`LoomStore`)                               |
| Hub entities, schedules, event groups        | memory                            | start, 300 s reconcile  | yes, from the daemon                     | none                                | `compat/aiohomematic/central/`                         |
| Position in the event stream                 | memory                            | every event             | yes, a lost one leads to a new bootstrap | epoch of the daemon's hello         | `transport/ws.py`                                      |
| Announced and declined held devices          | memory                            | inbox event             | yes, from `GET /inbox`                   | none                                | `central/held_devices.py` (`HeldDeviceAnnouncer`)      |

The package writes no file.

## Supported upgrades

| From                                                             | To    | Way back                 | Where it is promised                                                                                                                                                                                                                |
| ---------------------------------------------------------------- | ----- | ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| client 2026.7.1, shipped with homematicip_local 2.8.0, and newer | today | backup of Home Assistant | documentation of homematicip_local; here: not stated                                                                                                                                                                                |
| daemon newer than the wire types                                 | -     | -                        | a changed version number never refuses; missing capabilities do (`transport/http.py`)                                                                                                                                               |
| daemon older than the wire types                                 | -     | -                        | as above; decided on 2027-01-01: no oldest version, a missing optional capability only removes its function. Measured: daemons before 0.68.0 (api 7.23.0) send devices these wire types cannot read and are refused as incompatible |
| daemon replaced while the client is connected                    | -     | -                        | contract read again at a reconnect (`recheck_contract`)                                                                                                                                                                             |

## Dependencies

| Needs                      | If it is gone at start                                                      | If it goes while running                                                                           | Code                                                   |
| -------------------------- | --------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------------ |
| Daemon, REST               | `connect()` raises, the host tries again                                    | each request fails within 30 s; reads and repeatable writes are tried up to three times            | `transport/http.py`                                    |
| Daemon, event stream       | the start goes on, the stream is opened in the background                   | reconnect after 0.5 to 30 s with jitter, without end; degraded after 15 s, long outage after 300 s | `transport/ws.py`, `central/adapter.py`                |
| CCU behind the daemon      | waits for readiness, then starts with what is there; resync when it arrives | the daemon reports devices unavailable; hub entities follow its central state                      | `client.py` (`wait_until_ready`), `central/adapter.py` |
| Valid credential           | `connect()` raises                                                          | the cause is reported for a reauthentication; the stream is tried again every 300 s                | `client.py`, `central/adapter.py` (`_on_auth_failed`)  |
| aiohomematic, openccu-data | import fails                                                                | -                                                                                                  | `requirements.txt`, exact pins                         |

## Promises

| Event                                   | What the documentation promises                                                                                                 | Where                                   |
| --------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------- |
| Connection lost for less than 15 s      | nothing is shown                                                                                                                | `central/adapter.py`                    |
| Connection lost for less than 5 minutes | last values stay, the central is degraded                                                                                       | `notes/reconnect-recovery.md`           |
| Connection lost for 5 minutes or longer | decided on 2027-01-01: every entity is unavailable until the connection returns; only the sensors of the connection itself stay | this page                               |
| Daemon runs, CCU lost                   | decided on 2027-01-01: devices and hub entities unavailable at once; only the sensors of the connection itself stay             | documentation of homematicip_local      |
| Events missed                           | replayed, or the whole model is read again; a failed read is repeated until it succeeds                                         | `changelog.md` 2026.12.21               |
| Button press, ACTION parameter          | sent at most once; an unknown outcome is an error                                                                               | `changelog.md` 2026.12.21               |
| Something deleted during the outage     | removed after it                                                                                                                | `changelog.md` 2026.12.21               |
| Garage door stopped on its way          | the commanded mode ends after 2 minutes                                                                                         | `compat/aiohomematic/model/combined.py` |
| Backup made for Home Assistant          | decided on 2027-01-01: deleted on the daemon after a complete download, otherwise kept                                          | `central/adapter.py`                    |

## Growth

| What grows with time or use      | Limit                                             | Code                                       |
| -------------------------------- | ------------------------------------------------- | ------------------------------------------ |
| Waiting events                   | 4096, 64 MiB; then a new bootstrap                | `transport/ws.py`                          |
| Devices, alarm panels            | 20000, 1000                                       | `store.py`                                 |
| Pushes kept during a walk        | 20000 unknown ones; known ones: size of the model | `store.py`                                 |
| Devices waiting to be read       | 256, then one walk                                | `client.py`                                |
| Size of an answer, of a frame    | 256 MiB, 1 MiB                                    | `transport/body.py`, `ws.py`               |
| Repeated lines about bad frames  | one per kind and minute                           | `transport/ws.py`                          |
| Subscriptions on the event buses | not stated                                        | `events/bus.py`, `central/`                |
| Lookups of the compat layer      | not stated                                        | `central/adapter.py`, `hub_coordinator.py` |

## Checks that already run

| Check                                                                                            | Covers                                                                    | Does not cover                            |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------- | ----------------------------------------- |
| `tests/unit/test_ws_transport.py`                                                                | reconnect, cursor, epoch, overflow, missing ping, bad frames              | repeated cycles over a long time          |
| `tests/unit/test_client_resync.py`                                                               | lost events, failed walk, deletion meanwhile, flood of devices, `close()` | the compat layer on top                   |
| `tests/unit/test_compat_outage.py`                                                               | 5 minute rule, rejected credential                                        | a real connection                         |
| `tests/unit/test_resilience_outage.py`                                                           | return of the daemon, CCU lost behind it, credential refused for a while  | a real daemon that is restarted           |
| `tests/unit/test_resilience_update.py`                                                           | another daemon after a reconnect, answers this version cannot read        | every released daemon version             |
| `tests/unit/test_resilience_long_run.py`                                                         | model rebuilds, devices paired at runtime, start that fails, stop         | months of running                         |
| `tests/unit/test_contract_parity.py`, `tests/fixtures/`                                          | unique ids equal those of the daemon                                      | ids of an earlier release of this package |
| `tests/unit/test_write_once.py`, `test_compat_held_devices.py`, `test_compat_central_adapter.py` | lost and late answers, confirmation that fails, backup                    | a CCU that is slow for real               |
| `tests/e2e/` (`e2e.yaml`)                                                                        | a real daemon: handshake, events, devices, hub                            | killing and restarting the daemon         |

## Accepted by decision

| Limit                                                                                                                                    | Where it is recorded                     |
| ---------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| Values stay up to 5 minutes after the connection broke                                                                                   | this page, `notes/reconnect-recovery.md` |
| A readiness wait that runs out is no error, the resync follows                                                                           | `notes/reconnect-recovery.md`            |
| No reconnect loop for REST                                                                                                               | `notes/reconnect-recovery.md`            |
| Accepted on 2027-01-01: a command made of two requests does not say which half an outage let through; the states shown follow the device | this page                                |
| Accepted on 2027-01-01: a plain value is sent up to three times after a 502, an ACTION never                                             | this page                                |
| Accepted on 2027-01-01: one failed poll ends a pairing attempt; the person starts a new one                                              | this page                                |
| Accepted on 2027-01-01: an incompatible daemon met at a reconnect is only logged; the next start of the entry refuses it                 | this page                                |

## Slices

| #   | Slice (event, process)                                                      | Files                                                                                                          | Catalogue topics | Last audit          |
| --- | --------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- | ---------------- | ------------------- |
| 1   | Update of the client or of the daemon; identities stay                      | `canonical.py`, `compat/aiohomematic/model/` (ids), `transport/http.py` (contract), `wire/`, `events/types.py` | A, I             | 2027-01-01, 28964a2 |
| 2   | Outage and return of the daemon, of its CCU, of the credential              | `transport/ws.py`, `client.py`, `bridge.py`, `compat/aiohomematic/central/`                                    | E, I, M          | 2027-01-01, dd4685b |
| 3   | Start that fails halfway, stop, reload; months of running                   | `client.py`, `central/adapter.py`, `held_devices.py`, `events/bus.py`, `store.py`                              | D, F, G, H, M    | 2027-01-01, ba4e5b1 |
| 4   | Commands and long calls during an outage (write, backup, firmware, pairing) | `transport/http.py`, `operations/`, `compat/aiohomematic/model/custom/`, `pairing.py`, `boxpairing.py`         | C, E, M          | 2027-01-01, 741039a |
