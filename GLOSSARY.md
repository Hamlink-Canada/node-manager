# Asterisk Node Manager glossary

Terms specific to the Asterisk Node Manager.

## Terms

### Node

A configured Asterisk node managed by this installation.

_Avoid_: repeater, unless referring specifically to the physical radio system.

### Node Number

The numeric configuration value identifying a managed node in Asterisk
configuration. It is not the registration identity term **Node ID**.

_Avoid_: network-specific node number.

### Radio Device

A USB radio interface recognized by the SimpleUSB or USBRadio Asterisk channel
driver.

_Avoid_: host USB device, when referring to driver-known radio interfaces.

### Device ID

The identifier reported by an Asterisk channel driver for a Radio Device. It
may be absent or change when the device's connection path changes.

### Device Serial Number

A serial value reported for a Radio Device, when available. It may be absent or
duplicated.

### Radio Device Assignment

The association between a Node and the Radio Device used by its active USB
radio interface. A Radio Device can be assigned to at most one active Node.

### Peer Mapping

An administrator-managed association between a registration **Node ID** and the
network endpoint used to reach that peer.

_Avoid_: Node Number mapping.

### Live tuning

A temporary change to an Asterisk USB radio driver's runtime tuning values.
Live tuning is not saved to the configuration database and is lost when
Asterisk reloads; save the desired value in the web app to make it persistent.

### Pending configuration

Generated Asterisk configuration that has been published by the manager but
has not yet been applied by a reload or restart. A pending change may require a
configuration reload or a full service restart.

### Network Profile

A named set of network-specific settings used to generate node configuration.

### Built-in Network Profile

A Network Profile supplied with the standard application configuration.

### Manually Added Network Profile

A Network Profile entered and managed directly by an administrator in the
application.

### Imported Network Profile

A Network Profile supplied through a profile file and managed through that
file rather than edited in the application.

### Default Network

The installation-wide network profile used by nodes without a per-node
selection, and by every node when advanced per-node selection is disabled.

### Per-node network selection

The optional advanced setting that lets an individual node use a network
profile other than the installation's Default Network.
