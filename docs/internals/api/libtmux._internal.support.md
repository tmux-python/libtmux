# Internal Support

The {mod}`libtmux._internal.support` package holds the tmux version check that
every command runs against the connected daemon.

:::{warning}
These APIs are private and are **not** covered by version policies. They can
break or be removed between minor versions.
:::

```{eval-rst}
.. automodule:: libtmux._internal.support
   :exclude-members: VersionTooLow
   :members:

.. automodule:: libtmux._internal.support.versions
   :members:
```
