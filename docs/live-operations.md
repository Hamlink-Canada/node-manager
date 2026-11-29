# Live Asterisk operations API

Live operations are available to authenticated users in the writer allowlist.
They run from the Flask worker thread; the root helper continues to publish
generated configuration files.

`GET /api/live-operations` returns the supported drivers, operations and
tuning settings. `POST /api/live-operations` accepts a JSON object:

```json
{"driver":"simpleusb","operation":"list_devices"}
```

Supported operations are `list_devices`, `discover_device`, `discover_inventory`,
`read_settings`, `read_signal`, `set_value`, and `reload_driver`. `list_devices` returns only the
devices known to that loaded channel driver; it does not scan host USB devices.
`discover_device` reads identity details for a driver-reported Node Number, even
if the node is not configured in this manager. `read_settings`, `read_signal`,
and `set_value` require a configured `node_number`, and the driver must match
that node's `rxchannel`. `discover_inventory` returns device identities reported
by the loaded driver. Set requests include `setting`, integer `value`, and the
`expected_devstr` and `expected_serial` values from a current `read_settings`
result. Use an empty string for `expected_serial` when the driver reports no
serial. For example, after reading Node 1000's settings:

```json
{"driver":"simpleusb","operation":"set_value","node_number":1000,"setting":"rx","value":501,"expected_devstr":"hw:2,0","expected_serial":"SN-12345"}
```

USBRadio
`txvoice` and `txtone` requests must also include `"confirm_transmit": true`:
those driver commands key the transmitter and send a 1 kHz test tone for about
five seconds. The response is `202 Accepted` with a task ID. Poll
`GET /api/live-operations/{task_id}` for `queued`, `running`, `succeeded`,
`failed`, or `outcome_unknown` status. The last status means Asterisk received
the command but the service could not confirm its result; read current settings
before retrying. Only the writer who submitted the task can poll it. Queue-full
requests return `503` with `Retry-After: 2`. Task records expire after one hour
or when evicted from the 500-record LRU; they are lost on service restart.
`reload_driver` reloads only the selected channel-driver module. The result
warns that unsaved live values can be replaced by saved configuration. Demo
mode resets simulated live values to the initial demonstration baseline when
this operation is requested.

The fixed tuning allowlist is:

| Driver | Setting | Accepted values |
| --- | --- | --- |
| SimpleUSB | `rx`, `txa`, `txb` | Integer 0–999 |
| USBRadio | `rxsquelch`, `txvoice`, `txtone`, `auxvoice` | Integer 0–999 |
| USBRadio | `txslimsp` | Integer 5000–13000 |

Every successful `set_value` task returns `persisted: false` and a warning.
Live changes are not saved. The current web configuration has these matching
persistent fields:

| Live tuning value | Saved field in node configuration |
| --- | --- |
| SimpleUSB `rx` | `simpleusb.conf` `rxmixerset` |
| SimpleUSB `txa` | `simpleusb.conf` `txmixaset` |
| SimpleUSB `txb` | `simpleusb.conf` `txmixbset` |
| USBRadio `rxsquelch` | `usbradio.conf` `rxsquelchadj` |
| USBRadio `txvoice` | `usbradio.conf` `txmixaset` or `txmixbset`, depending on the configured output |
| USBRadio `txtone` | `usbradio.conf` `txctcssadj` |
| USBRadio `auxvoice` | `usbradio.conf` `txmixaset` or `txmixbset`, depending on the configured output |

Save those corresponding fields in the web app to persist their values.
USBRadio `txslimsp` has no matching persistent field in the current web app,
so saving node configuration does not persist that live value. All unsaved
changes remain live until a driver reload is requested, which reapplies saved
configuration. The manager does not reload automatically.

The node setup and configuration pages use `discover_inventory` to build a
selector from devices assigned by the loaded driver. Each device is read
independently, so a device that disappears during discovery does not hide other
readable devices. The selector displays the driver-reported device identifier
and serial when available. A unique serial identifies the physical device
across a changed identifier; otherwise the identifier is used. Missing
discovery results leave the saved assignment intact and marked unavailable.
Device choices come from the constrained channel-driver operations only; host
USB enumeration and background monitoring are not used.

Each active device can be assigned to one active node. Selecting an occupied
device requires an explicit Move or Swap choice, which is saved as one
configuration transaction. A node configured for another interface releases
its dormant USB assignment from active ownership while retaining its per-driver
settings. The UI offers an explicit channel-driver reload after a confirmation;
the reload applies saved configuration, can discard unsaved tuning, and refreshes
discovery on success. It does not reload all of Asterisk.

This work adds no database table or column and requires no database migration.
It stores assignments in the existing typed `devstr` and `serial` fields. The
implementation is net-new behavior on top of the existing constrained live
operations API.

Live operations require a running Asterisk instance with the selected radio
driver available. Demo mode returns mock output in the same format as the
driver CLI and marks task results as `simulated: true`; it never connects to
Asterisk. Device listing and settings mock strings follow the channel-driver
output format. See the AllStarLink `chan_simpleusb` and `chan_usbradio` sources
for the command output formats and tuning behavior.
