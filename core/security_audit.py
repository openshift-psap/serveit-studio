"""Structured security audit events without credentials or request bodies."""

import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger('serveit.security.audit')


def audit(event, actor=None, outcome='success', **metadata):
    record = {'event': event, 'actor': actor or 'anonymous', 'outcome': outcome,
              'timestamp': datetime.now(timezone.utc).isoformat()}
    record.update(metadata)
    logger.info(json.dumps(record, sort_keys=True, default=str))
