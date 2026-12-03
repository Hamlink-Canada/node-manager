!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Networks and peer connections

Network profiles hold the registration, status reporting, and node lookup
details used when generating configuration. Profile management is off by
default. When it is enabled, open **Networks → Network profiles** to see the
profiles available to this installation.

The AllStarLink profile is included in a new database. An administrator can
add other profiles in the app or supply JSON profile files in the configured
profiles folder. Only enter service addresses and values supplied by the
network you intend to use.

Per-node network selection is an optional setting on the Network profiles
page. When it is off, nodes use the configured default network. When it is on,
you can choose a profile for each node from the node list.

## Peer mappings

Peer mappings connect a registration Node ID to an IP address or host name.
They are managed separately from network profiles. Open **Nodes → Peer
mappings** to add, change, or remove a mapping.

For a mapping that uses a host name, the app refreshes the address every five
minutes by default. If a lookup fails, it keeps the last address that worked.
