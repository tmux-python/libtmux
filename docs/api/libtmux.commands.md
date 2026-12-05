(commands-api)=

# Command Descriptors (`libtmux.commands`)

{mod}`libtmux.commands` attaches typed {class}`~libtmux.commands.CommandSpec`
metadata to wrapper methods so normal calls keep their behavior and signatures
while `.as_command(...)` builds structured
{class}`~libtmux.commands.CommandCall` vectors for
{class}`~libtmux.commands.CommandChain`.

```{eval-rst}
.. automodule:: libtmux.commands
   :members:
```
