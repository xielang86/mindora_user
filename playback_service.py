"""Bounded, idempotent playback evidence. All durations are seconds."""
import hashlib
import json
import math
import time
from content_tags import canonical_cmd, catalog_by_command

WINDOW = 30 * 86400

def finite(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else 0
    except (TypeError, ValueError):
        return 0

def update(state, plays=(), now=None):
    now = int(time.time()) if now is None else now
    sessions = {k: dict(v) for k, v in state.get('sessions', {}).items()
                if now - WINDOW <= v['started_at'] <= now}
    catalog = catalog_by_command()
    for item in plays:
        if not isinstance(item, (list, tuple)) or len(item) < 2 or not isinstance(item[1], dict):
            continue
        ts, event = item[:2]
        if event.get('event') not in {'sop_start', 'playback_progress', 'playback_end'}:
            continue
        if not isinstance(event.get('cmd'), str):
            continue
        cmd = canonical_cmd(event['cmd'])
        started = finite(event.get('started_at', ts))
        if cmd not in catalog or not now - WINDOW <= started <= now:
            continue
        played = finite(event.get('played_seconds', event.get('duration')))
        target = finite(event.get('target_seconds'))
        if not 0 <= played <= 16 * 3600 or not 0 <= target <= 16 * 3600:
            continue
        # New completion evidence requires a stable session and device identity.
        sid, device = event.get('session_id'), event.get('device_id')
        identity = [device, sid] if isinstance(sid, str) and sid and isinstance(device, str) and device else [cmd, started]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        old = sessions.get(key, {})
        if old and (old['cmd'] != cmd or old['started_at'] != started):
            continue
        complete = bool(sid and device and target > 0 and played >= target * .95
                        and event.get('state') == 'ended' and event.get('end_reason') == 'natural_end')
        sessions[key] = {'cmd': cmd, 'started_at': started,
                         'played_seconds': max(played, old.get('played_seconds', 0)),
                         'completed': complete or old.get('completed', False)}
    counts = {}
    for row in sessions.values():
        c = counts.setdefault(row['cmd'], {'valid_count': 0, 'completed_count': 0, 'last_completed_at': 0})
        c['valid_count'] += row['played_seconds'] >= 300
        c['completed_count'] += row['completed']
        if row['completed']:
            c['last_completed_at'] = max(c['last_completed_at'], row['started_at'])
    fingerprint = hashlib.sha256(json.dumps(counts, sort_keys=True).encode()).hexdigest()
    changed = fingerprint != state.get('fingerprint')
    return {'sessions': sessions, 'counts': counts, 'fingerprint': fingerprint,
            'revision': state.get('revision', 0) + int(changed),
            'generated_at': now if changed else state.get('generated_at', now)}

def preference(state):
    return [{'cmd': cmd, **c} for cmd, c in sorted(state.get('counts', {}).items(),
            key=lambda p: (-p[1]['completed_count'], -p[1]['last_completed_at'], p[0])) if c['completed_count']]


def from_records(records, now=None):
    """Transient counters only; mindora_record is the sole persisted history."""
    sessions = {}
    for cmd, rows in (records or {}).items():
        for row in rows:
            if not isinstance(row, (tuple, list)) or len(row) < 2:
                continue
            meta = row[2] if len(row) > 2 and isinstance(row[2], dict) else {}
            key = meta.get('key') or hashlib.sha256(json.dumps([canonical_cmd(cmd), finite(row[0])]).encode()).hexdigest()
            sessions[key] = {'cmd': canonical_cmd(cmd), 'started_at': finite(row[0]),
                             'played_seconds': finite(row[1]), 'completed': bool(meta.get('completed'))}
    return update({'sessions': sessions}, now=now)


def merge_records(records, plays=(), now=None):
    """Keep legacy pairs; extend recent sessions with optional third-slot metadata.

    Preserve all legacy rows and all recent sessions; do not truncate the active
    30-day window to MAX_BEHAVIOR_LEN. Old enriched sessions expire by time.
    """
    now = int(time.time()) if now is None else now
    old_state = from_records(records, now)
    state = update(old_state, plays, now)
    result = {}
    for cmd, rows in records.items():
        legacy = [tuple(row) for row in rows if len(row) == 2]
        if legacy:
            result[canonical_cmd(cmd)] = legacy
    session_starts = {
        (row['cmd'], row['started_at'])
        for key, row in state['sessions'].items()
        if key != hashlib.sha256(json.dumps([row['cmd'], row['started_at']]).encode()).hexdigest()
    }
    for key, row in state['sessions'].items():
        start = (row['cmd'], row['started_at'])
        legacy_key = hashlib.sha256(json.dumps(list(start)).encode()).hexdigest()
        if key == legacy_key and start in session_starts:
            continue
        rows = result.setdefault(row['cmd'], [])
        # Upgrade a legacy session matched by content/start rather than duplicate it.
        rows[:] = [old for old in rows if len(old) > 2 or finite(old[0]) != row['started_at']]
        previous = next((old[2] for old in records.get(row['cmd'], [])
                         if len(old) > 2 and old[2].get('key') == key), {})
        rows.append((row['started_at'], row['played_seconds'],
                     {**previous, 'key': key, 'completed': row['completed']}))
    for rows in result.values():
        rows.sort(key=lambda row: row[0])
    return result


def records_fingerprint(records):
    """Detect real history changes, including completion of an existing session."""
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def recommendation_refresh_due(profile, now):
    state = profile.playback_recommendations
    return bool(state.get("dirty") and state.get("day") != recommendation_day(now))


def recommendation_day(now):
    """Use a fixed business-day boundary across requests and service restarts."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromtimestamp(now, ZoneInfo("Asia/Shanghai")).date().isoformat()


def build_preference_snapshot(records, now):
    return {"day": recommendation_day(now), "generated_at": now,
            "items": preference(from_records(records, now=now)), "dirty": False}
