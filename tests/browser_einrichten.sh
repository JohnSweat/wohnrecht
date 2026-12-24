#!/bin/sh
# Playwright und den passenden Browser für die Browsertests einrichten (GitHub Actions)
set -e
python -m pip install --quiet --disable-pip-version-check playwright==1.66.1
python -m playwright install --with-deps chromium-headless-shell
