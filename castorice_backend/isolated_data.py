"""Keeps the tests away from the data of the app on this computer.

main.py keeps its settings, uploads, upload index and database (castorice.db) in CASTORICE_DATA_DIR,
or next to itself when that is not set, which is where the dev backend keeps them. A test module that
imports main.py imports this module first: the test run then gets an empty temporary folder of its
own, removed when the run ends.
"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

if 'main' in sys.modules:
    raise RuntimeError('main.py was imported before isolated_data, so it uses the real data folder')

DATA_DIR = Path(tempfile.mkdtemp(prefix='castorice-test-data-')).resolve()
os.environ['CASTORICE_DATA_DIR'] = str(DATA_DIR)
# Registered before main.py's own exit hooks, so it runs after them, once the database is closed.
atexit.register(shutil.rmtree, DATA_DIR, True)
