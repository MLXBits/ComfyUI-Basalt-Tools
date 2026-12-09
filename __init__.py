"""
@author: plz12345
@title: Basalt Tools
@nickname: BasaltTools
@description: Unload, sleep, and wake Basalt models from inside a ComfyUI workflow.

This module must not define NODE_CLASS_MAPPINGS, not even as an empty dict:
its presence makes ComfyUI's loader take the V1 branch and never reach
comfy_entrypoint.
"""

import logging
import traceback

log = logging.getLogger("BasaltTools")

try:
    from .nodes import BasaltToolsExtension
except Exception:
    log.error("[BasaltTools] failed to load; registering nothing:\n%s",
              traceback.format_exc())
    BasaltToolsExtension = None

if BasaltToolsExtension is not None:
    _extension = BasaltToolsExtension

    async def comfy_entrypoint():
        return _extension()

    __all__ = ["comfy_entrypoint"]