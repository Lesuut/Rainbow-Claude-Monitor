#!/bin/zsh
# Signs Rainbow Relay.app with a local self-signed certificate.
#
# macOS ties the Accessibility permission to the app's code signature. With an
# ad-hoc signature (codesign --sign -), every rebuild is a new app to macOS and
# the permission silently stops working. A certificate that stays the same
# keeps the signature's identity stable, so the permission granted once survives
# rebuilds and ./install.sh.
#
# The certificate "Rainbow Relay Local" is created once in the login keychain.
# It is not trusted system-wide and signs nothing else.
#
# Usage: ./sign.sh [path/to/Rainbow Relay.app]
set -euo pipefail

APP=${1:-"$HOME/Applications/Rainbow Relay.app"}
NAME="Rainbow Relay Local"
KEYCHAIN="$HOME/Library/Keychains/login.keychain-db"

identity() {
  /usr/bin/security find-certificate -c "$NAME" -Z "$KEYCHAIN" 2>/dev/null | awk '/SHA-1 hash:/ {print $3; exit}'
}

if [[ -z "$(identity)" ]]; then
  print "    creating the signing certificate \"$NAME\" in the login keychain"
  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT
  /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout "$TMP/key.pem" -out "$TMP/cert.pem" -subj "/CN=$NAME" \
    -addext "keyUsage=critical,digitalSignature" \
    -addext "extendedKeyUsage=critical,codeSigning" \
    -addext "basicConstraints=critical,CA:false" >/dev/null 2>&1
  /usr/bin/openssl pkcs12 -export -out "$TMP/id.p12" -inkey "$TMP/key.pem" -in "$TMP/cert.pem" \
    -name "$NAME" -passout pass:rainbow >/dev/null 2>&1
  /usr/bin/security import "$TMP/id.p12" -k "$KEYCHAIN" -P rainbow -T /usr/bin/codesign >/dev/null
fi

HASH=$(identity)
if [[ -n "$HASH" ]] && /usr/bin/codesign --force --sign "$HASH" --identifier com.rainbowrelay.window "$APP" 2>/dev/null; then
  print "    signed with \"$NAME\""
else
  print "    could not sign with \"$NAME\"; using an ad-hoc signature (Accessibility must be re-granted after each rebuild)"
  /usr/bin/codesign --force --sign - "$APP" >/dev/null 2>&1 || true
fi
