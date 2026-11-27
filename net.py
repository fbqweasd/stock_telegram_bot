"""Shared SSL helper for all outbound HTTPS calls."""
import ssl
from functools import lru_cache

import config


@lru_cache(maxsize=1)
def build_ssl_context():
    ctx = ssl.create_default_context()
    if config.ALLOW_INSECURE_TLS:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx
