#!/usr/bin/env bash
set -euo pipefail

cp /media/jrising/common/arachne/layer3/home/arachne/autonomy/service/*.py /opt/arachne-foundation/

systemctl stop arachne-kernel.service
systemctl stop arachne-kernel.socket

systemctl daemon-reload
systemctl start arachne-kernel.socket

systemctl is-active --quiet arachne-kernel.socket
echo "Arachne kernel socket is listening; the next client request will activate the service."
sudo chmod 0755 /usr/local/sbin/reload-arachne-kernel
sudo /usr/local/sbin/reload-arachne-kernel
