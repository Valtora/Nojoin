#!/bin/sh
# Run by the nginx image's entrypoint before nginx starts (Compose mounts it
# read-only into /docker-entrypoint.d). nginx runs as uid 10001 and cannot
# create its certificate, so this only checks it is there: the api writes a
# self-signed one into data/tls on its first start
# (backend/utils/self_signed_tls.py), and Compose mounts that directory here
# read-only. To use your own certificate, put cert.crt and cert.key there.

CERT_DIR="/etc/nginx/tls"

for file in cert.crt cert.key; do
    if [ ! -r "$CERT_DIR/$file" ]; then
        echo "nojoin: nginx cannot read $CERT_DIR/$file, the bundled proxy's TLS certificate." >&2
        echo "nojoin: The api writes a self-signed one into data/tls when it starts; start it first (nginx waits for it), or put your own cert.crt and cert.key there." >&2
        echo "nojoin: Both must be readable by uid $(id -u):  sudo chown -R 10001:10001 ./data/tls" >&2
        exit 1
    fi
done
echo "nojoin: serving the TLS certificate in $CERT_DIR."
