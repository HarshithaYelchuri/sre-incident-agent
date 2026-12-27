import json
import os
import sys

from slack_cli_hooks.hooks.get_hooks import hooks_payload
from slack_cli_hooks.protocol import build_protocol

if os.name == "nt":
    for hook_name, command in hooks_payload["hooks"].items():
        hooks_payload["hooks"][hook_name] = f"& {command}"

protocol = build_protocol(argv=sys.argv)
protocol.respond(json.dumps(hooks_payload))
