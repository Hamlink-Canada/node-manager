!!! warning "In active development"

    Screenshots and details may change as the app develops.

# Review and apply changes

When you save a node or application setting, Node Manager stores the change
and regenerates the Asterisk files it manages. Use **Configuration files** to
inspect the generated files, or **Recent changes** to see a record of saved
updates.

Saving a change does not always apply it to the running Asterisk process. If
the app shows a pending-change notice, it explains whether to reload the
configuration or restart Asterisk. Use the offered action after checking its
effect. A restart can interrupt calls.

The app does not automatically reload Asterisk after every save. Some changes,
including module loading and the IAX bind port, require a restart; other
configuration changes can be applied with a reload.
