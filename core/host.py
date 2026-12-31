"""The machine that runs `lmao`, so that runs of different machines compare."""

import os
import platform

HOST_LABEL_ENV = "LMAO_HOST_LABEL"
_MAX_LABEL = 255


def host_label() -> str:
    """`LMAO_HOST_LABEL` when it is set, else the network name of the machine.

    A container has a random network name. Set the variable to keep one label.
    """
    label = os.environ.get(HOST_LABEL_ENV, "").strip() or platform.node().strip()
    return label[:_MAX_LABEL] or "unknown"
