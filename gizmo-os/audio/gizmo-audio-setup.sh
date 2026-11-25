#!/bin/sh
# Audio defaults for a Gizmo OS unit (as root, in this directory). Idempotent, no reboot:
#  - /etc/asound.conf: gizmo-speaker, gizmo-mic, default = speaker out + mic in
#  - mixer: ALC298 Master unmuted at 60 %, Speaker 100 %; CX20921 mic at full level
#  - saved and restored at every boot by Alpine's alsa service (also saves at shutdown)
set -eu
cd "$(dirname "$0")"
apk add -q alsa-utils alsa-utils-openrc
install -m644 asound.conf /etc/asound.conf
amixer -q -c PCH sset Speaker 100% unmute
amixer -q -c PCH sset Master 60% unmute
amixer -q -c CX20921 sset Mic 100% cap 2>/dev/null || true
alsactl store
rc-update add alsa default >/dev/null
aplay -L | grep -E "^gizmo-"
amixer -c PCH sget Master | tail -1
