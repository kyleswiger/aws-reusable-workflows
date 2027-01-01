#!/usr/bin/env bash
# Prepares a GitHub-hosted runner for a job that runs a model.
#
# CLAUDE_CODE_SUBPROCESS_ENV_SCRUB runs the model's shell commands under bubblewrap, without the
# Claude credential in their environment and without a view of the process that holds it. That needs
# the packages and the kernel setting below; the setting is the one claude-code-action itself uses.
# The same sandbox makes package.json and lock files in the root read-only, hence implement_try.py.
#
# Root would undo all of it, so afterwards this job can no longer get root: no sudo, no Docker.
set -euo pipefail

for attempt in 1 2 3; do
  if sudo apt-get update -qq && sudo apt-get install -y -qq --no-install-recommends bubblewrap socat; then break; fi
  echo "Attempt ${attempt} failed"
  sleep 5
done
if [ -f /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then
  sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0
fi
bwrap --ro-bind / / --unshare-user --unshare-pid --dev /dev --proc /proc true
socat -V > /dev/null

sudo systemctl stop docker.socket docker.service || true
sudo rm -f /run/docker.sock
sudo bash -c 'rm -f /etc/sudoers.d/*; sed -i "/NOPASSWD/d" /etc/sudoers'
if sudo -n true 2> /dev/null; then
  echo "::error::this job can still use sudo"
  exit 1
fi
