#!/usr/bin/env bash
set -euo pipefail

cp /media/jrising/common/arachne/layer3/home/arachne/autonomy/service/server-runtime.example.json /etc/arachne-kernel/runtime.json
sudo chown root:arachne-kernel /etc/arachne-kernel/runtime.json
sudo chmod 0640 /etc/arachne-kernel/runtime.json

cp /media/jrising/common/arachne/layer3/home/arachne/autonomy/service/*.py /opt/arachne-foundation/
cp /media/jrising/common/arachne/layer3/home/arachne/autonomy/service/reload-arachne-kernel /usr/local/sbin/reload-arachne-kernel
sudo chmod 0755 /usr/local/sbin/reload-arachne-kernel

/usr/local/sbin/reload-arachne-kernel
