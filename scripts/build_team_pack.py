"""Build the optional local avatar archive without changing the GIFs."""
import hashlib
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'castorice_backend'))
from agent.team import ACTORS
from agent.team_profiles import MANIFEST, MAX_PACK, verify_gif


def main():
    source = ROOT / 'castorice_vue/public/avatars/team'
    dest = ROOT / 'desktop-build/CastoriceTeam-v1.zip'
    assets = {key: source / (name + '.gif') for key, name in ACTORS.items()}
    if not all(path.is_file() for path in assets.values()):
        print('Team artwork missing. The hub can run without an avatar pack.')
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_suffix('.tmp')
    hashes = {}
    with zipfile.ZipFile(temp, 'w') as output:
        for key, path in assets.items():
            data = path.read_bytes()
            verify_gif(data)
            hashes[key] = hashlib.sha256(data).hexdigest()
            output.writestr(zipfile.ZipInfo('team/' + key + '.gif'), data)
        output.writestr(zipfile.ZipInfo(MANIFEST), json.dumps(dict(version=1, avatars=hashes), sort_keys=True))
    if temp.stat().st_size > MAX_PACK:
        raise ValueError('Avatar pack exceeds the hub limit')
    temp.replace(dest)
    print(f'{dest.name}: {len(assets)} original GIFs, {dest.stat().st_size} bytes')


if __name__ == '__main__':
    main()
