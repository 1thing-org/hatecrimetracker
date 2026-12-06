"""Test setup: keep imports offline.

firestore/cachemanager.py connects to the Firebase Realtime Database at
import time. Replace it with an in-memory stand-in before anything imports
it, so tests run without credentials or network access.
"""
import os
import sys
import types

from unittest.mock import MagicMock

import google.cloud.translate
from cachetools import TTLCache

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

google.cloud.translate.TranslationServiceClient = MagicMock()

_cachemanager = types.ModuleType("firestore.cachemanager")
_cachemanager.ADMIN_CACHE = TTLCache(maxsize=128, ttl=60)
_cachemanager.INCIDENT_CACHE = TTLCache(maxsize=128, ttl=60)
_cachemanager.INCIDENT_STATS_CACHE = TTLCache(maxsize=128, ttl=60)
_cachemanager.flush_cache = lambda *args, **kwargs: None
sys.modules["firestore.cachemanager"] = _cachemanager
