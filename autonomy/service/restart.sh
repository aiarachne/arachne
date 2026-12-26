#!/usr/bin/env bash
set -euo pipefail

cp /media/jrising/common/arachne/layer3/home/arachne/autonomy/server-runtime.example.json /etc/arachne-kernel/runtime.json
sudo chown root:arachne-kernel /etc/arachne-kernel/runtime.json
sudo chmod 0640 /etc/arachne-kernel/runtime.json

touch /opt/arachne-foundation/autonomy/__init__.py
cp /media/jrising/common/arachne/layer3/home/arachne/autonomy/service/*.py /opt/arachne-foundation/autonomy/service
cp /media/jrising/common/arachne/layer3/home/arachne/autonomy/service/reload-arachne-kernel /usr/local/sbin/reload-arachne-kernel
sudo chmod 0755 /usr/local/sbin/reload-arachne-kernel

/usr/local/sbin/reload-arachne-kernel
