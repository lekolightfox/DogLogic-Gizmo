#!/bin/sh
# Install the kiosk layer on a Gizmo OS unit: graphics stack, seatd, the unprivileged "kiosk"
# user, the settings menu and the app; then enable gizmo-kiosk. Idempotent. Run as root:
#   gizmo-kiosk-setup [customapp|browser|none]
# Run by provision.sh on first boot; also brings an existing unit up to date. Expects the
# gizmo-kiosk / gizmo-rotate files to be installed already (provision.sh does that).
#   customapp  builds /opt/customapp/src into /opt/customapp/build unless the binary exists
#   browser  shows the URL in /etc/gizmo-kiosk.conf
#   none     base only: the kiosk is not enabled
# chromium is installed for every app: the settings menu (gizmo-kiosk-menu) uses it.
set -eu
APP="${1:-none}"

apk add cage wlr-randr seatd mesa-dri-gallium mesa-egl libinput font-dejavu chromium
# seatd's init script is new: rebuild OpenRC's dependency cache now, or (with a clock that
# went back, see provision.sh) gizmo-kiosk fails with "needs service(s) seatd" while seatd runs.
rc-update -u >/dev/null 2>&1 || true
rc-update add seatd default
addgroup -S seat 2>/dev/null || true
addgroup -S kiosk 2>/dev/null || true
id kiosk >/dev/null 2>&1 || adduser -S -D -H -h /var/lib/kiosk -s /sbin/nologin -G kiosk kiosk
# seat: seatd's socket; video/render: GPU; input: touch; audio: Custom App's alert tones.
for g in seat video input render audio; do addgroup kiosk "$g" 2>/dev/null || true; done
install -d -o kiosk -g kiosk -m 0750 /var/lib/kiosk
# Apps installed with gizmo-app: files root-owned under /opt, each app's data owned by kiosk.
install -d -o root -g root -m 0755 /opt/gizmo-apps
install -d -o kiosk -g kiosk -m 0750 /var/lib/kiosk/apps
# Chromium policy: no sign-in/sync prompts, promos or translate bars (shown in windowed mode).
install -d -m 0755 /etc/chromium/policies/managed
cat > /etc/chromium/policies/managed/gizmo-kiosk.json <<'EOF'
{
  "BrowserSignin": 0,
  "SyncDisabled": true,
  "PromotionalTabsEnabled": false,
  "DefaultBrowserSettingEnabled": false,
  "MetricsReportingEnabled": false,
  "TranslateEnabled": false
}
EOF
chmod 0644 /etc/chromium/policies/managed/gizmo-kiosk.json

case "$APP" in
customapp)
	apk add qt6-qtwayland
	if [ ! -x /opt/customapp/build/customapp ]; then
		apk add build-base cmake samurai qt6-qtbase-dev qt6-qtdeclarative-dev qt6-qtserialport-dev \
			qt6-qtbase-private-dev python3
		cmake -S /opt/customapp/src -B /opt/customapp/build -G Ninja -DCMAKE_BUILD_TYPE=Release
		cmake --build /opt/customapp/build
	fi
	sed -i 's/^KIOSK_APP=.*/KIOSK_APP=customapp/' /etc/gizmo-kiosk.conf
	;;
browser)
	sed -i 's/^KIOSK_APP=.*/KIOSK_APP=browser/' /etc/gizmo-kiosk.conf
	;;
none) ;;
*) echo "unknown app '$APP' (customapp, browser or none)" >&2; exit 1 ;;
esac

rc-update add gizmo-rotate default
rc-update add gizmo-kiosk-menu default
rc-service seatd start
rc-service gizmo-kiosk-menu restart
if [ "$APP" != none ]; then
	rc-update add gizmo-kiosk default
	rc-service gizmo-kiosk restart
fi
echo "kiosk layer installed (app: $APP)"
