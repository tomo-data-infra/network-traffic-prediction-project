# dagster-web-daemon.Dockerfile
# Image for the web UI and the daemon: Dagster plus the instance settings

FROM python:3.12-slim

# Dagster reads $DAGSTER_HOME/dagster.yaml when it starts
# DAGSTER_HOME: an environment variable that tells Dagster where to find its instance configuration (dagster.yaml) and where to store persistent instance state—like run history, event logs, and local storage—instead of using a temporary directory that gets wiped when the process exits.

ENV DAGSTER_HOME=/opt/dagster/dagster_home
WORKDIR $DAGSTER_HOME

# Copy the local dagster lockfile to /opt/dagster/, outside DAGSTER_HOME
COPY requirements/dagster.txt /opt/dagster/dagster.txt

# Install from the lockfile by its absolute path
RUN pip install --no-cache-dir --require-hashes -r /opt/dagster/dagster.txt

# Copy the local dagster-web-daemon/dagster.yaml to the /opt/dagster/dagster_home/ directory.
COPY pipeline/dagster-web-daemon/dagster.yaml dagster.yaml

# Copy the local dagster-web-daemon/workspace.yaml to the /opt/dagster/dagster_home/ directory.
COPY pipeline/dagster-web-daemon/workspace.yaml workspace.yaml