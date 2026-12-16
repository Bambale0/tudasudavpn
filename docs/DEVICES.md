# Device guides

The user opens How to connect, then chooses iPhone/iPad, Android, Windows,
macOS, Linux, Android TV/TV Box, or Routers / other TVs. Router guides are
separated into 17 categories: OpenWrt, Keenetic/Netcraze, TP-Link/Deco,
ASUS/Merlin, Xiaomi/Redmi, MikroTik, GL.iNet, Huawei/HONOR, D-Link/Zyxel,
Tenda/Mercusys/Totolink, NETGEAR/Linksys, UniFi/EdgeRouter, pfSense/OPNsense,
ISP/GPON/Mesh, ImmortalWrt, a separate gateway, and unknown models/Smart TV. Every guide
links back to the caller's own subscription and support. No personal key is
embedded in any instruction. A subscription link may be absent in staging;
the individual configuration file remains the fallback.

The existing content editor exposes all device-specific copy. Default copy
comes from one catalog; overriding/resetting uses the same revision checks
and draft-confirm workflow as other texts. No database migration is needed
because content keys are stored in the existing generic table. Guide text
is bounded to 3000 UTF-16 units and rendered without parse mode/link preview.

Upstream references checked 2026-12-15:

- https://hiddify.com/app/How-to-install-Hiddify-app/
- https://hiddify.com/app/How-to-use-Hiddify-app/
- https://hiddify.com/app/Hiddify-on-Android-TV/
- https://github.com/Openwrt-Passwall/openwrt-passwall2
- https://github.com/jameszeroX/XKeen/wiki/Routers-Info
- https://github.com/jameszeroX/XKeen/wiki

Hiddify documents VLESS/REALITY support on the listed platforms, including
Android TV. PassWall2 is an OpenWrt LuCI proxy frontend with Xray support.
XKeen requires a compatible Keenetic/Netcraze model and Entware. Stock
WireGuard/OpenVPN configuration is not compatible with VLESS profiles.
The guide does not imply any model has been tested by this project.
No generic firmware installation script is provided; support needs exact
hardware model, revision and firmware version. Back up router settings,
test one device first, and preserve access to the management interface.

Acceptance before advertising compatibility: test direct VLESS and subscription
import (where applicable) against staging, verify actual traffic, reconnect,
profile refresh after reissue, expiry/revocation, DNS/IPv6 behavior and router
rollback on representative supported hardware. CI checks the Telegram routes,
content override and reset, not physical devices or app stores.

Additional references checked 2026-12-16: OpenWrt hardware table, TP-Link VPN
client FAQ 3135 / Deco FAQ 3642, ASUS VPN Fusion FAQ 1048282, MikroTik Container
reference, GL.iNet VPN Client Profile, UniFi WireGuard client, Netgate VPN
selection. Links are embedded in their respective guides. Brand-specific
pages distinguish native support from conditional firmware and separate
hardware paths; they do not imply that every model can run REALITY. A separate
compatible gateway allows the primary router to retain its current settings.
The guide catalog also generates the callback route alternatives, so adding a
new entry does not require editing a second allowlist.
