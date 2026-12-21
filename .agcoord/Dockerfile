FROM python:3.12-slim

WORKDIR /workspace

RUN apt-get update \
    && apt-get install -y --no-install-recommends git procps tmux \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml /tmp/pyproject.toml

RUN python -c "import subprocess, sys, tomllib; data = tomllib.load(open('/tmp/pyproject.toml', 'rb')); deps = [d for group in ('test', 'docs') for d in data['project']['optional-dependencies'][group]]; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', '--root-user-action=ignore', *deps])" \
    && rm -f /tmp/pyproject.toml
