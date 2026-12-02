!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Set up your first node

Before you start, have the Asterisk Node Number and call sign ready. Choose the
starting setup that matches the repeater:

- **Simplex node without telemetry** uses a half-duplex radio without telemetry
  tones or hang time.
- **Simplex hotspot** uses a half-duplex radio with telemetry and hang time; it
  does not repeat audio.
- **Full-duplex repeater** uses a full-duplex radio, telemetry, hang time, and
  repeated audio.
- **Hub with no radio** uses a local pseudo channel and does not need a radio
  interface.

## Create the node

1. In the Nodes menu, choose **Guided node setup**.
2. Enter the Node Number, a name that will help you recognize the node, and
   its call sign.
3. Choose the starting setup. For a radio node, select the radio interface
   already used by Asterisk: SimpleUSB, USBRadio, or Voter / RTCM.
4. Review the summary and choose **Create node and regenerate configuration**.

The wizard saves the node and creates the matching Asterisk configuration. You
can adjust the detailed settings afterward. The selected Asterisk channel
driver must be installed and enabled for the interface you chose.

## After setup

Return to the node list and open **Settings** for the new node. Leave
recommended values in place unless you know you need to change them. The
settings page includes short explanations and shows which values are required.

If the app reports that changes are waiting to be applied, review the message
and use its **Reload** or **Restart** action when appropriate. A restart may
interrupt active calls.
