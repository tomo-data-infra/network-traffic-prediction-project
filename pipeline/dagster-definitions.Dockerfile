# dagster-definitions.Dockerfile
# Image for the Dagster user code server (gRPC), containing Dagster definitions and the dbt project

FROM python:3.12-slim
WORKDIR /opt/pipeline

# Copy the local dagster lockfile within the /opt/pipeline/ directory.
# /opt/pipeline/dagster.txt
COPY requirements/dagster.txt dagster.txt

# pip install at /opt/pipeline/ directory
RUN pip install --no-cache-dir --require-hashes -r dagster.txt

# Copy the local pipeline directory within the /opt/pipeline/ directory.
COPY pipeline/dbt/ dbt/
COPY pipeline/dagster/definitions.py dagster/definitions.py

# Build target/manifest.json so dagster-dbt can load the models
# dbt deps: reads packages.yml and installs the packages into dbt_packages/
# dbt parse: reads dbt_project.yml, profiles.yml, models/, dbt_packages/, and writes target/manifest.json (the list of models, data tests, and dependencies)
RUN dbt deps --project-dir dbt && dbt parse --project-dir dbt --profiles-dir dbt

# Configure and designate a listening port of the container
EXPOSE 4000

# Run "dagster api grpc -h 0.0.0.0 -p 4000 -f dagster/definitions.py"
# dagster api grpc: spins up a gRPC server, a backend application server that listens for incoming requests and runs specific code functions in response
# -h 0.0.0.0 -p 4000: accepts requests from any IP addresses on listening port 4000
# -f dagster/definitions.py: loads the definitions code of the assets, job, and sensor to wait on port 4000 for calls from the UI and the daemon

CMD ["dagster", "api", "grpc", "-h", "0.0.0.0", "-p", "4000", "-f", "dagster/definitions.py"]