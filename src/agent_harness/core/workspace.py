"""Canonical local workspace identity shared by storage layers."""

import hashlib
import os
from pathlib import Path


def workspace_id(cwd):
    canonical = os.path.normcase(str(Path(cwd).resolve()))
    return hashlib.sha256(canonical.encode()).hexdigest()
