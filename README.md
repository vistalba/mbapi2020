# Mercedes-Benz Connect

Home Assistant integration for vehicles of Mercedes-Benz. It shows the values of the vehicle, sends commands and keeps
the connection to Mercedes-Benz stable.

This is an unofficial project. It is not connected with Mercedes-Benz Group AG. Mercedes-Benz offers no public
interface for this use, so a change on their side can stop the integration at any time.

It is a new integration based on the knowledge in [mbapi2020](https://github.com/ReneNulschDE/mbapi2020) by Rene Nulsch
and can run next to it.

> **Status:** Test version. So far it has been checked with recorded messages of one GLC EQ and a simulated service.

## What is different from mbapi2020

- One connection that stays open. It is not closed because a parked vehicle is silent.
- Mercedes-Benz blocks a session with HTTP 429 after connections in about 18 different hours. The integration counts
  these hours, also across restarts, and starts a new session before the limit.
- It also blocks an account in the 21st hour with connections of a day (UTC). So the connection rests for 6 hours each
  night. Start and length can be changed. Commands still open it, and so does a drive, as soon as the position in the
  single requests has changed by 200 meters. That can take 10 minutes or more.
- During a pause or a block the values are requested every few minutes instead.
- Commands report whether the vehicle has carried them out.
- The diagnostics contain everything needed to analyze sign-in and connection problems.
- States such as the ignition are readable and translated instead of numbers.

## Requirements

- Home Assistant 2026.10 or newer
- A Mercedes-Benz account with a vehicle, without two-factor authentication
- A vehicle that is available in the current Mercedes-Benz app. In North America these are vehicles from 2019 on

| Region | Sign-in |
|---|---|
| Europe (also for Thailand and India) | Account name and password |
| North America | Account name and password |
| Asia-Pacific | Account name and password |
| China | Phone number, captcha and code by text message |

Only Europe is in use so far. The other regions follow mbapi2020, but nobody has tested them yet.

## Installation

1. Copy the folder `custom_components/mb_connect` of this branch to the folder `custom_components` of your
   Home Assistant configuration.
2. Restart Home Assistant.
3. Open **Settings > Devices & services > Add integration** and search for **Mercedes-Benz Connect**.
4. Select the region and sign in.

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=mb_connect)

HACS installs only from the default branch or a release of a repository, so it cannot install this branch.

### Settings of the sign-in

| Setting | Meaning |
|---|---|
| E-mail address or phone number, password | Account of Mercedes-Benz |
| Store the password | Recommended. Only with the password a new session can start before the limit. Without it, live updates pause regularly for 6 to 9 hours |
| Security PIN | Four digits from the app. Needed to unlock the vehicle, open windows and start the engine. Without it, Home Assistant asks for it when you unlock |

Home Assistant stores the password and the PIN unencrypted in its configuration, like those of other integrations.
Use a second account for the integration if you can: invite it as a user of the vehicle in the app.

### Options

| Option | Meaning |
|---|---|
| Security PIN, Delete the stored PIN | Changes or removes the PIN |
| Excluded vehicles | These vehicles get no device and no entities |
| Start of the daily pause | Hour (local time) from which the connection rests. Default: midnight |
| Length of the daily pause | 5 to 12 hours, 6 are recommended. Without a stored password the pause always takes 7 to 9 hours |
| Skip the capability check | Creates all controls and sends every command, even if Mercedes-Benz does not list it for the vehicle. This can help in North America |
| Convert the position | For China, converts the position from GCJ-02 |
| Report new data of the vehicle | Shows a repair issue if the vehicle sends data the integration does not know. On by default, nothing is sent automatically |
| Record messages | Writes the received messages to the folder `mb_connect`, without VIN and position, for at most 7 days or 20 MB |

**Reconfigure** changes the password. If the sign-in is not valid any more, Home Assistant asks for it.

### Running next to mbapi2020

Both integrations can be active at the same time. Use a different account for each of them, because the limits of
Mercedes-Benz may count per account. The entities have different IDs. Settings are not taken over.

## Entities

Each vehicle is a device, and the account is another one. An entity exists only if the vehicle has the value or the
command. Rarely needed ones are disabled at first.

| Platform | Content |
|---|---|
| Sensor | State of charge, ranges, charging, consumption, trips, tire pressure, ignition, protection and monitoring, blinds, maintenance and more |
| Binary sensor | Doors, windows, locks, charge flap, theft alarm, warnings |
| Lock | Lock and unlock the vehicle |
| Switch | Pre-entry climate control, auxiliary heating |
| Button | Pre-entry climate control, lights, horn, pictures of the monitoring, stop the theft alarm |
| Cover | Single windows, blinds of the sunroof and the rear windows |
| Number | Target state of charge |
| Device tracker | Position |

The device page shows the equipment line, the paint and the upholstery after the model, if Mercedes-Benz provides them.

The account has diagnostic sensors for the connection: state, used hours, last sign-in, start of the session, last
duration and close reason, connections and sign-ins of today, and the last block.

## Actions

Most commands need a vehicle as a device. An action fails with a message if the vehicle does not carry it out.

| Action | What it does |
|---|---|
| `mb_connect.auxheat_configure` | Sets three times of the auxiliary heating and selects the active one. |
| `mb_connect.auxheat_start` | Starts the auxiliary heating. |
| `mb_connect.auxheat_stop` | Stops the auxiliary heating. |
| `mb_connect.battery_max_soc_configure` | Sets the state of charge at which charging ends. |
| `mb_connect.charge_coupler_stop` | Ends charging and unlocks the charge coupler. |
| `mb_connect.charge_program_configure` | Selects the charge program. |
| `mb_connect.charging_break_clocktimer_configure` | Sets the times at which AC charging pauses. |
| `mb_connect.doors_lock` | Locks the vehicle. |
| `mb_connect.doors_unlock` | Unlocks the vehicle. |
| `mb_connect.download_images` | Stores the images of the vehicle as a zip file in the folder mb_connect of the configuration. |
| `mb_connect.engine_start` | Starts the engine. |
| `mb_connect.engine_stop` | Stops the engine. |
| `mb_connect.exterior_monitoring_take_picture` | Takes a picture of the surroundings. |
| `mb_connect.hv_battery_start_conditioning` | Starts the conditioning of the high-voltage battery. |
| `mb_connect.hv_battery_stop_conditioning` | Stops the conditioning of the high-voltage battery. |
| `mb_connect.interior_monitoring_take_picture` | Takes a picture of the interior. |
| `mb_connect.preconditioning_configure` | Sets how the pre-entry climate control follows the departure time. |
| `mb_connect.preconditioning_configure_seats` | Chooses the seats for the pre-entry climate control. |
| `mb_connect.preheat_start` | Starts the pre-entry climate control. |
| `mb_connect.preheat_start_departure_time` | Starts the pre-entry climate control so that it is ready at a time. |
| `mb_connect.preheat_stop` | Stops the pre-entry climate control. |
| `mb_connect.preheat_stop_departure_time` | Switches the pre-entry climate control for departures off. |
| `mb_connect.send_route` | Sends a destination to the navigation system. |
| `mb_connect.refresh_vehicle_status` | Requests the current status from Mercedes-Benz, for troubleshooting. |
| `mb_connect.sigpos_start` | Flashes the lights or sounds the horn. |
| `mb_connect.sunroof_close` | Closes the sunroof. |
| `mb_connect.sunroof_open` | Opens the sunroof. |
| `mb_connect.sunroof_tilt` | Tilts the sunroof. |
| `mb_connect.temperature_configure` | Sets the target temperatures of the climate zones. |
| `mb_connect.theft_alarm_stop` | Stops an active theft alarm. The alarm system stays armed. |
| `mb_connect.week_profile_configure` | Adds, changes or deletes an entry of the weekly departure profile. |
| `mb_connect.windows_close` | Closes all windows. |
| `mb_connect.windows_move` | Moves single windows to a position. |
| `mb_connect.windows_open` | Opens all windows. |
| `mb_connect.windows_ventilate` | Opens all windows a little. |

Pictures need the matching Mercedes me service and are only available in the Mercedes-Benz app. Mercedes-Benz allows one
every five minutes and two per hour, for the interior and the exterior separately. An earlier request is refused with
the next possible time. Pictures requested in the app are not known. The vehicle can refuse a picture, for example when
it is not locked.

### Example: warm car on workdays

```yaml
triggers:
  - trigger: time
    at: "06:30:00"
conditions:
  - condition: time
    weekday: [mon, tue, wed, thu, fri]
actions:
  - action: mb_connect.preheat_start
    data:
      device_id: 0123456789abcdef
```

### Example: message when a window is open and the vehicle is locked

```yaml
triggers:
  - trigger: state
    entity_id: lock.my_car_lock
    to: locked
conditions:
  - condition: state
    entity_id: binary_sensor.my_car_windows
    state: "on"
actions:
  - action: notify.notify
    data:
      message: A window is still open
```

## How values are updated

Mercedes-Benz pushes changes over a websocket. A parked vehicle can be silent for hours. When the connection cannot be
used, the values are requested every few minutes. Charging sessions are updated every hour, geofencing events every
five minutes. The entities stay available for 30 minutes without a contact.

## Repair issues

Two messages under **Settings > System > Repairs** wait for a decision:

- **A vehicle does not belong to the account any more.** Two checks did not find it. Its entities are unavailable, but
  nothing is deleted. Delete the device in the dialog, or ignore the message and keep it. If the vehicle comes back, the
  message disappears and the same entities go on.
- **The vehicle sends new data.** Mercedes-Benz adds fields and values without notice. The dialog shows a report and a
  link to a prepared issue on GitHub. VIN, plate, position, times and long numbers are hidden as far as they can be
  recognized. The issue is public, so check it before you submit it. Ignored data is not reported again.

## Known limits

- No accounts with two-factor authentication
- No commands during a block, because they need the connection. In the daily pause a command opens the connection while
  hours of the day are left. Without a stored password it does not
- After a restart the integration shows the values of the last 24 hours until new ones arrive. Without stored values, such
  as after the first setup, some are **Unknown** until the first connection. In the daily pause it is made nevertheless,
  but not during a block
- The limits of about 18 hours per session and 20 hours per day are observations, not documented rules. The records of
  the integration will show them
- For the captcha of the sign-in in China, the page in `docs/captcha` has to be published with GitHub Pages
- The vehicle reports for a blind only whether it is open, closed or in between, which is shown as 50 %. It switches off
  the interior protection of the theft alarm while a blind is moving
- `refresh_vehicle_status` is possible once per minute. Do not call it regularly, it is not known whether it wakes up the
  vehicle. The response contains the times of some values before and after
- Not included: climate entity, cover for the sunroof, stopping a charge, vehicle keys, installing updates

## Problems

| Problem | What to do |
|---|---|
| HTTP 429 at the sign-in | Wait a few hours. More attempts can extend the block |
| Connection state is **Blocked** | The integration goes on by itself. Check whether other software uses the same account, and store the password |
| Wrong password, although it works in the app | Accept new legal terms in the app or on the website |
| A command is missing | The vehicle or the account does not offer it. In North America try **Skip the capability check** |
| Unlocking fails | Check the PIN. Several wrong PINs block it, reset it in the app |

For a report, download the diagnostics from the page of the integration and attach them to an
[issue](https://github.com/vistalba/mbapi2020/issues). They contain no credentials, VIN or position. Add what else uses
the same account, such as the app or a second Home Assistant: the integration cannot see that.

During the first 10 drives the integration also requests the values every 2 minutes, to find out how fast they show a
drive. The diagnostics contain the result under `drives`: names of values and times, but no positions.

The diagnostics also list the Mercedes me services of a vehicle with their status. An inactive or expired one can be the
reason why a value or a command is missing.

## Removal

Delete the entry in **Settings > Devices & services**. This also deletes the stored session and the recordings of the
account. Then remove the folder `custom_components/mb_connect` and restart Home Assistant.

## Development

```bash
pip install -r requirements_test.txt
ruff check custom_components tests
mypy
pytest
```

The tests use a simulated service and made-up vehicles. Home Assistant comes from its test package
`pytest-homeassistant`. It exists since 2026.11, so the oldest supported version is tested with
`requirements_test_minimum.txt` and a small replacement in `tests/conftest.py`.

## License

MIT License. Parts come from mbapi2020, Copyright (c) 2026 Rene Nulsch.
