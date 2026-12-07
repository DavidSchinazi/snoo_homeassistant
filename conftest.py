"""Pytest path setup.

Puts the repo root on ``sys.path`` so ``custom_components.snoo_local`` imports,
and the integration directory too so the vendored client can be imported bare
(``import snoo_local``) in tests that must stay free of any Home Assistant
dependency.
"""

import os
import sys

_HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(_HERE, "custom_components", "snoo_local"))
sys.path.insert(0, _HERE)
