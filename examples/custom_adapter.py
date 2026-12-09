"""Example of a custom engine adapter.

Most engines need no code at all: a [engines.<name>] block in the config with kind
"process", "command", "http" or "external" covers them. Write an adapter only when an
engine needs behaviour the config cannot express.

An adapter is a class with four methods (see secondpass/engines.py):

    start()     begin loading the model; may return before it is ready
    is_ready()  True once the model can take requests
    alive()     True/False if you can tell whether the engine is running, else None
    stop()      unload and free memory; must be safe to call twice

Point an engine at it in the config:

    [engines.myengine]
    kind = "process"
    adapter = "examples.custom_adapter:LogReadyEngine"
    start_cmd = ["my-server", "--port", "{port}"]

The module must be importable, so run secondpass from the repo root or put the
module's folder on PYTHONPATH.
"""
from secondpass.engines import ProcessEngine


class LogReadyEngine(ProcessEngine):
    """A process engine that only counts as ready once a marker line shows up in its log.

    Useful for servers that open their port before the weights have finished loading.
    """

    MARKER = "listening on"

    def is_ready(self) -> bool:
        return self.MARKER in self.log_tail(8000) and super().is_ready()
