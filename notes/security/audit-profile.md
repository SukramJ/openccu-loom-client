# Security audit profile

What a security audit of this package starts from. It is the input of the
owner's `security-audit` method, which several repositories share and which is
kept outside this one. The page describes structure, assumptions and decisions.
It never names an open finding.

openccu-loom-client talks to an openccu-loom daemon over REST and WebSocket. It
runs inside Home Assistant, as a backend of homematicip_local. It listens on no
port and writes no files of its own.

## What it holds

- the credential for the daemon: user name and password, API token, session
  cookie, or the API token of an openccu-lite box;
- through the daemon: every device of the CCU, among them door locks, garage
  doors and alarm panels.

## Attackers

| Attacker                              | Has                                              | In scope                    |
| ------------------------------------- | ------------------------------------------------ | --------------------------- |
| Device on the network                 | mDNS announcements, an address that answers HTTP | yes                         |
| Someone on the path                   | can read and change plain HTTP                   | yes, where TLS is turned on |
| Compromised or imitated daemon or box | every answer and every WebSocket frame           | yes                         |
| Author of a name or value on the CCU  | texts in answers and events                      | yes                         |
| User of Home Assistant without admin  | calls through homematicip_local                  | homematicip_local decides   |
| Someone who changes a build tool      | the release on PyPI, the regeneration            | yes                         |

## Entry points

| Entry point                        | Protection to verify                                       | Code                                           |
| ---------------------------------- | ---------------------------------------------------------- | ---------------------------------------------- |
| TXT record of the daemon           | a hint only, never a reason to send a credential           | `discovery.py`                                 |
| Probe of an unknown address        | sends no credential, limits the answer                     | `probe.py`, `daemon_info.py`                   |
| Pairing with the daemon or a box   | code compared by a person, token kept out of logs          | `pairing.py`, `boxpairing.py`, `boxgate.py`    |
| REST answers                       | TLS check, no redirect with credential, size limit         | `transport/http.py`                            |
| WebSocket frames                   | TLS check, size limit, a bad frame does not stop it        | `transport/ws.py`, `events/`                   |
| Snapshot and events into the model | types are checked, growth is bounded                       | `client.py`, `store.py`, `model/`, `bridge.py` |
| Path and query of a request        | every value from outside is encoded                        | `operations/`                                  |
| Commands of a user                 | sent once where a repeat acts twice, failures are reported | `operations/`, `model/`, `compat/`             |
| The aiohomematic surface           | states of locks and alarms are never shown wrong           | `compat/aiohomematic/`                         |
| Regeneration from a daemon release | contents of a tag do not reach a shell                     | `.github/workflows/`, `script/gen/`, `wire/`   |
| Release                            | tag on `main`, equals `VERSION`, pinned tools              | `.github/workflows/`                           |

## Expected from others

| Module            | Expectation                                                                              |
| ----------------- | ---------------------------------------------------------------------------------------- |
| openccu-loom      | authenticates, authorises and validates every request; this package is no second barrier |
| homematicip_local | checks the rights of a user before it calls, asks before it sends a credential anywhere  |
| aiohttp           | checks certificates by default                                                           |

## Accepted by decision

- Only the device editor names the Home Assistant user to the daemon. For every
  other command the daemon's audit log shows the account of the integration;
  Home Assistant's own logbook has the user. No right depends on it.
- An outage of the connection of up to 5 minutes keeps the last states. After
  that locks, garage doors, alarm panels and smoke, water and gas detectors are
  not available; everything else keeps its last state.
- With plain HTTP a pairing code cannot show that somebody is on the path.

## Checks that already run

CodeQL, zizmor, bandit, ruff, pylint and mypy through pre-commit, the tests, and the
check that `wire/` can be reproduced.

## Slices

| #   | Slice      | Files                                                                                                                                                               | Last audit           |
| --- | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------- |
| 1   | Connection | `transport/`, `auth.py`, `config.py`, `pairing.py`, `boxpairing.py`, `boxgate.py`, `probe.py`, `discovery.py`, `daemon_info.py`, `capabilities.py`, `exceptions.py` | 2026-12-31, 960f72a1 |
| 2   | Model      | `client.py`, `store.py`, `bridge.py`, `events/`, `model/`, `operations/`, `canonical.py`, `on_behalf_of.py`                                                         | 2026-12-31, 960f72a1 |
| 3   | Compat     | `compat/aiohomematic/`                                                                                                                                              | 2026-12-31, 960f72a1 |
| 4   | Delivery   | `.github/`, `script/`, `requirements*.txt`, `pyproject.toml`, `Makefile`, `wire/`                                                                                   | 2026-12-31, 960f72a1 |
