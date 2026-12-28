# CLAUDE.md

Home Assistant custom integration `mb_connect` (Mercedes-Benz Connect). This branch contains only this integration.
The reference is mbapi2020 on `master`. Take knowledge from it, not its structure.

## Commands

```bash
pip install homeassistant -r requirements_test.txt
ruff format custom_components tests && ruff check custom_components tests
mypy
pytest
```

## Structure

`api/` knows the service and must not import Home Assistant. Everything else connects it to Home Assistant.

| File | Purpose |
|---|---|
| `api/supervisor.py` | The only place that opens connections. One task decides, connects, waits and renews |
| `api/budget.py` | Used hours of a session, blocks, planned pause. Pure logic with an injected clock |
| `api/records.py` | Records for the analysis of sign-in, connections and HTTP 429 |
| `api/auth.py`, `api/rest.py`, `api/socket.py` | Sign-in, requests, websocket |
| `api/app_version.py`, `api/regions.py` | Identity of the app per region |
| `api/messages.py`, `api/normalize.py`, `api/rules.py`, `api/model.py` | From a message to the values of a vehicle |
| `api/commands.py` | Commands as messages |
| `api/proto/` | Generated. It uses its own descriptor pool, so that it does not collide with mbapi2020 |
| `account.py` | One config entry: owns all parts, vehicles and timers |
| `coordinator.py`, `entity.py` | Updates per vehicle, base of the entities |
| `storage.py` | Session, records and their history on disk |

New values or models: add a description to the platform and, if the form is new, a rule to `api/rules.py`. Do not add
conditions for single models.

## Rules

- Never open a connection or sign in outside of the supervisor. Every attempt has to be counted
- A handshake, sign-in or refusal needs a record
- No credentials, VIN or position in the log, the records or the diagnostics
- Never commit recordings of real vehicles or values from them
- Line length 120, docstrings for everything, strict typing, American English
- Log messages without a final period, lazy formatting
- Texts for users belong into `strings.json` and all `translations/`
