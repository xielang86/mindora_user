"""Read externally published rankings. Redis is initialized only when requested."""
import copy
import json
import logging
import os
import time
from pathlib import Path
from content_tags import canonical_cmd, catalog_by_command

DEFAULT_FILE = Path(__file__).parent / 'data/recommendations/trending.default.json'

def validate(payload):
    if not isinstance(payload, dict) or payload.get('schema_version') != 1 or payload.get('scope') != 'global':
        raise ValueError('invalid trending schema/scope')
    if type(payload.get('revision')) is not int or payload['revision'] < 0:
        raise ValueError('invalid revision')
    if not isinstance(payload.get('items'), list) or len(payload['items']) > 100:
        raise ValueError('invalid items')
    if not all(type(payload.get(k)) is int for k in ('generated_at', 'valid_until')) or payload['valid_until'] <= payload['generated_at']:
        raise ValueError('invalid validity period')
    result, seen = copy.deepcopy(payload), set()
    result['items'] = []
    catalog = catalog_by_command()
    for item in payload['items']:
        if not isinstance(item, dict) or not isinstance(item.get('cmd'), str):
            raise ValueError('invalid item')
        cmd = canonical_cmd(item['cmd'])
        if cmd not in catalog:
            raise ValueError('unknown content command')
        if cmd not in seen:
            result['items'].append({'cmd': cmd})
            seen.add(cmd)
    return result

class TrendingRepository:
    def __init__(self):
        self.cached = None
        self.checked_at = 0

    def get(self):
        now = int(time.time())
        if self.cached and now - self.checked_at < int(os.getenv('TRENDING_CACHE_SECONDS', '60')):
            return copy.deepcopy(self.cached)
        mode = os.getenv('TRENDING_SOURCE_MODE', 'redis_then_file')
        if mode not in {'redis_then_file', 'redis_only', 'file_only'}:
            raise ValueError('invalid TRENDING_SOURCE_MODE')
        sources = []
        if mode != 'file_only':
            sources.append(('redis', self._redis))
        if mode != 'redis_only':
            path = os.getenv('TRENDING_FILE_PATH')
            if path:
                sources.append(('file', lambda: json.loads(Path(path).read_text())))
            sources.append(('builtin', lambda: json.loads(DEFAULT_FILE.read_text())))
        for source, load in sources:
            try:
                result = validate(load())
                if result['generated_at'] > now or (source != 'builtin' and result['valid_until'] <= now):
                    continue
                result.update(source=source, stale=False, status='available')
                self.cached, self.checked_at = result, now
                return copy.deepcopy(result)
            except Exception as exc:
                logging.warning('trending source %s unavailable: %s', source, type(exc).__name__)
        self.checked_at = now
        if self.cached and now - self.cached['valid_until'] <= int(os.getenv('TRENDING_MAX_STALE_SECONDS', '86400')):
            result = copy.deepcopy(self.cached)
            result.update(stale=True, status='stale')
            return result
        return {'revision': 0, 'generated_at': now, 'items': [], 'source': None, 'stale': False, 'status': 'unavailable'}

    @staticmethod
    def _redis():
        import redis
        client = redis.Redis(host=os.getenv('REDIS_HOST', 'localhost'), port=int(os.getenv('REDIS_PORT', '6379')),
                             db=int(os.getenv('REDIS_DB', '0')), password=os.getenv('REDIS_PASSWORD') or None,
                             socket_connect_timeout=.3, socket_timeout=.3)
        return json.loads(client.get(os.getenv('TRENDING_REDIS_KEY', 'mindora:recommendations:trending:v1:global')) or 'null')
