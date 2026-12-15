#!/usr/bin/env bash
set -euo pipefail

app=$(systemctl show tudasudavpn-stage-fulfillment.service -p WorkingDirectory --value)
[[ "$app" =~ ^/opt/tudasudavpn-stage/releases/[0-9a-f]{40}/app$ ]]
exec "${app%/app}/venv/bin/python" -m tudasudavpn.fulfillment --check-config
