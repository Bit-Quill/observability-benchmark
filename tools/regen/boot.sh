#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Builder host bootstrap for tools/regen/regen.sh: OS packages, AWS CLI, a venv with the generator's versions.
set -euo pipefail
sudo apt-get update -qq >/dev/null 2>&1
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv unzip zstd >/dev/null 2>&1
if ! command -v aws >/dev/null; then
  curl -s https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip -o /tmp/a.zip && unzip -q -o /tmp/a.zip -d /tmp
  sudo /tmp/aws/install >/dev/null
fi
aws configure set default.s3.max_concurrent_requests 64
aws configure set default.s3.multipart_chunksize 64MB
python3 -m venv ~/venv
~/venv/bin/pip -q install pyarrow==26.0.1 numpy==2.5.4 boto3 requests PyYAML
cd ~/obench/generator && ~/venv/bin/pip -q install -e .
~/venv/bin/python -c "import pyarrow, numpy, obgen, sys; print(sys.version.split()[0], pyarrow.__version__, numpy.__version__, obgen.__version__)"
echo BOOT_EXIT=0
