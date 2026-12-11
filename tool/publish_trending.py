"""Validate and atomically publish an externally computed global ranking."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from trending_repository import validate

def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('input', type=Path)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--file', type=Path)
    target.add_argument('--redis', action='store_true')
    args = parser.parse_args()
    payload = validate(json.loads(args.input.read_text()))
    encoded = json.dumps(payload, ensure_ascii=False)
    if args.file:
        args.file.parent.mkdir(parents=True, exist_ok=True)
        if args.file.exists() and validate(json.loads(args.file.read_text()))['revision'] >= payload['revision']:
            raise ValueError('revision must increase (file publishing requires one writer)')
        fd, tmp = tempfile.mkstemp(dir=args.file.parent)
        try:
            with os.fdopen(fd, 'w') as out:
                out.write(encoded)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, args.file)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    else:
        import redis
        client = redis.Redis(host=os.getenv('REDIS_HOST', 'localhost'), port=int(os.getenv('REDIS_PORT', '6379')),
                             db=int(os.getenv('REDIS_DB', '0')), password=os.getenv('REDIS_PASSWORD') or None,
                             socket_timeout=5, socket_connect_timeout=5)
        script = """local old = redis.call('GET', KEYS[1])
        if old and cjson.decode(old).revision >= tonumber(ARGV[1]) then return 0 end
        redis.call('SET', KEYS[1], ARGV[2]); return 1"""
        if not client.eval(script, 1, os.getenv('TRENDING_REDIS_KEY', 'mindora:recommendations:trending:v1:global'), payload['revision'], encoded):
            raise ValueError('revision must increase')
    print('published revision', payload['revision'])

if __name__ == '__main__':
    main()
