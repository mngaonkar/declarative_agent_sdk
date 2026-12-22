#!/bin/sh
# --host is both where the board listens and the address agents on other
# machines call back on (send_to_agent, list_agents, file links): this Mac's
# Tailscale address. Anything but 127.0.0.1 needs AGENT_BOARD_TOKEN in the
# environment.
declarative-agent board --host 100.100.133.22 --port 8900
