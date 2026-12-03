!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Radio devices and tuning

The app can show radio devices reported by the loaded SimpleUSB or USBRadio
channel driver. Device discovery depends on Asterisk and the selected driver
being available; it does not discover hardware independently of Asterisk.

## Assign a device

Open **Settings** for a node and find **USB radio device and live tuning**.
Select the device that belongs to the node. If the device is assigned to
another node, the app asks whether to move it or swap the two assignments.
Review that choice before saving.

If no devices appear, confirm the radio is connected and the matching Asterisk
driver is loaded. Existing saved assignments are kept if discovery is
unavailable.

## Tune a device

Use **Read current settings** before changing a level. Adjust the controls and
choose **Apply live changes** to send them to the running driver. These live
changes are temporary. Save the desired value in the node settings to keep it
in the generated configuration. The USBRadio **Transmit limiter setpoint**
(`txslimsp`) has no saved setting, so changing it live will not make it
persistent.

Reloading the channel driver reapplies saved settings and may replace live
changes that have not been saved. Use that action only when needed.
