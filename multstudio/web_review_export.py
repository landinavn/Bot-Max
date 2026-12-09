"""Export customer-review material from one owned MAX studio episode without writing to MAX."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from accounts.storage import connect
from multstudio import repository as repo

FORMAT = 'max-studio-review-v1'
STAGES = ('script', 'characters', 'scenes', 'preview', 'final')
HEX_ID = re.compile(r'[a-f0-9]{32}')


def manifest_digest(manifest):
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


async def project_review(path, *, administrator, project, episode, stage):
    if not HEX_ID.fullmatch(project) or not HEX_ID.fullmatch(episode) or stage not in STAGES or administrator <= 0:
        raise ValueError('The exact project, episode, stage and administrator are required')
    async with connect(path, 5, readonly=True) as db:
        await db.execute('BEGIN')
        source = await repo.one(db, '''SELECT p.owner_id,e.title FROM cartoon_projects p
            JOIN cartoon_episodes e ON e.project_id=p.id WHERE p.id=? AND e.id=?''', (project, episode))
        if not source or source['owner_id'] != administrator:
            raise ValueError('Episode does not belong to this MAX operator')
        snap = await repo._snapshot(db, 'episode', episode)
        if snap['project_id'] != project:
            raise ValueError('Project changed')
        cast_rows = await repo.rows(db, 'SELECT id,name,spec FROM cartoon_characters WHERE project_id=? ORDER BY name', (project,))
        cast = {item['id']: repo.unpack(item) for item in cast_rows}

    if stage == 'script':
        body = snap['spec'].get('synopsis') or snap['spec'].get('description')
        if not body:
            body = '\n\n'.join(scene['spec'].get('title', '') + '\n' + scene['spec'].get('visual', '')
                               for scene in snap['scenes'])
        content = {'description': body.strip()}
    elif stage == 'characters':
        used = {character['id'] for scene in snap['scenes'] for character in scene['cast']}
        content = {'description': '\n\n'.join(item['name'] + '\n' + item['spec'].get('description', '')
                                               for key, item in cast.items() if key in used)}
    elif stage == 'scenes':
        scenes = []
        for scene in snap['scenes']:
            spec = scene['spec']
            scenes.append({'title': spec.get('title', ''), 'visual': spec.get('visual', ''),
                'characters': [cast[key]['name'] for key in spec.get('characters', [])],
                'dialogue': [{'character_id': cast[item['character_id']]['name'], 'text': item['text']}
                             for item in spec.get('dialogue', [])],
                **({'duration': spec['duration']} if spec.get('duration') is not None else {}),
                **({'camera_direction': spec['camera_direction']} if spec.get('camera_direction') else {})})
        if not 1 <= len(scenes) <= 24:
            raise ValueError('Review one episode with up to 24 scenes')
        content = {'scenes': scenes}
    else:
        asset = snap['assets'].get('assemble')
        if not asset or not re.fullmatch(r'[a-f0-9]{64}', asset['sha256']) or stage == 'final' and not asset['approved']:
            raise ValueError('The current episode has no verified assembled result for this stage')
        content = {'description': source['title'], 'checksum': asset['sha256'],
                   **({'video': True} if stage == 'final' else {})}

    if stage != 'scenes' and not content['description'].strip():
        raise ValueError('Export requires content for this review stage')
    snapshot = {'format': FORMAT, 'project': project, 'episode': episode, 'stage': stage,
                'native_revision': snap['revision'], 'native_context': snap['context_hash'], 'content': content}
    if len(json.dumps(snapshot, ensure_ascii=False).encode()) > 25_000:
        raise ValueError('The selected review is too large')
    return {**snapshot, 'checksum': manifest_digest(snapshot)}


async def local_video(path, manifest, root, target, *, administrator):
    from media_lifecycle_runtime import require_readable

    if manifest['stage'] not in ('preview','final'):
        raise ValueError('This review stage has no video')
    async with connect(path, 5, readonly=True) as db:
        await db.execute('BEGIN')
        ownership = await repo.one(db, 'SELECT owner_id FROM cartoon_projects WHERE id=?', (manifest['project'],))
        if not ownership or ownership['owner_id'] != administrator:
            raise ValueError('Episode does not belong to this MAX operator')
        observed = await repo._snapshot(db, 'episode', manifest['episode'])
    asset = observed['assets'].get('assemble')
    if (observed['project_id'] != manifest['project'] or observed['context_hash'] != manifest['native_context']
            or not asset or asset['sha256'] != manifest['content']['checksum']):
        raise ValueError('The assembled video changed since export')
    if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError('A canonical native studio directory is required')
    relative = Path(asset['path'])
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError('Invalid native studio path')
    source = root / relative
    if source.resolve(strict=True) != source:
        raise ValueError('Refused a symlink in the native studio path')
    require_readable('studio-local:' + relative.as_posix())
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream, tempfile.NamedTemporaryFile(dir=target.parent, prefix='.review-video-') as staged:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 32 * 1024**2:
            raise ValueError('Web review accepts one MP4 up to 32 MiB')
        checksum, total = hashlib.sha256(), 0
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > info.st_size:
                raise ValueError('The assembled video changed during export')
            checksum.update(chunk)
            staged.write(chunk)
        if total != info.st_size or checksum.hexdigest() != asset['sha256']:
            raise ValueError('Native video checksum mismatch')
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, target, follow_symlinks=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--operator', type=int, required=True)
    parser.add_argument('--project', required=True)
    parser.add_argument('--episode', required=True)
    parser.add_argument('--stage', choices=STAGES, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--studio-root', type=Path)
    parser.add_argument('--video-out', type=Path)
    args = parser.parse_args()
    try:
        bundle = asyncio.run(project_review(args.db, administrator=args.operator, project=args.project,
                                            episode=args.episode, stage=args.stage))
        if bool(args.studio_root) != bool(args.video_out):
            raise ValueError('Both studio directory and video destination are required')
        if args.video_out:
            asyncio.run(local_video(args.db, bundle, args.studio_root, args.video_out, administrator=args.operator))
        fd = os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(bundle, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(1, 'Studio review export refused. Check the stage, owner and size.\n')


if __name__ == '__main__':
    main()
