FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git procps tmux \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --user-group --create-home --shell /bin/bash runner \
    && install -d -o runner -g runner /workspace

COPY pyproject.toml /tmp/pyproject.toml

RUN python -c "import subprocess, sys, tomllib; data = tomllib.load(open('/tmp/pyproject.toml', 'rb')); deps = [*data['project']['dependencies'], *(d for group in ('test', 'docs') for d in data['project']['optional-dependencies'][group])]; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', '--root-user-action=ignore', *deps])" \
    && rm -f /tmp/pyproject.toml

USER runner
WORKDIR /workspace
