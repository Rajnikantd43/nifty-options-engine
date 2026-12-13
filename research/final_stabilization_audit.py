"""Independent release inventory; copies sources/fixtures for isolated testing only."""
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAND = Path('C:/NiftyData/worktrees/p0-position-safety')
OUT = ROOT / 'data/research/engine_stabilization_codex_final_audit_2026-10-22'
GIT = 'C:/Program Files/Git/cmd/git.exe'

def git(*args):
    return subprocess.check_output([GIT, '-c', f'safe.directory={CAND.as_posix()}', '-C', str(CAND), *args])

def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None

def capture(label):
    OUT.mkdir(parents=True, exist_ok=True)
    prior = json.loads((ROOT / 'data/research/p0_remediation_2026-10-22/protected-before.json').read_text())['files']
    paths = {Path(p) for p in prior}
    paths.update(p for p in (ROOT / 'data/research/engine_stabilization_2026-10-22').rglob('*') if p.is_file())
    paths.update(p for p in (ROOT / 'app').rglob('*.py'))
    paths.update(p for p in (ROOT / 'intel').rglob('*.py'))
    paths.update(p for p in (ROOT / 'scripts').glob('*') if p.is_file())
    hashes = {str(p): sha(p) for p in sorted(paths)}
    dest = OUT / f'protected-{label}.json'
    if dest.exists():
        raise RuntimeError('Do not overwrite audit captures')
    dest.write_text(json.dumps({'files': hashes}, indent=1))
    if label != 'before':
        before = json.loads((OUT / 'protected-before.json').read_text())['files']
        print(json.dumps({'files': len(hashes), 'changed': [p for p,h in before.items() if hashes.get(p) != h]}))
        return
    tracked = git('ls-files', '-z').decode().split('\0')
    inventory, changes = {}, []
    sandbox = OUT / 'candidate'
    if sandbox.exists():
        raise RuntimeError('Do not overwrite audit sandbox')
    for rel in filter(None, tracked):
        p = CAND / rel
        if not p.is_file():
            changes.append({'path':rel, 'kind':'missing'})
            continue
        blob = git('show', 'HEAD:' + rel)
        data = p.read_bytes()
        inventory[rel] = {'worktree_sha256':sha(p), 'git_blob_sha256':hashlib.sha256(blob).hexdigest()}
        if data != blob:
            changes.append({'path':rel,'kind':'line_endings_only' if data.replace(b'\r\n',b'\n') == blob.replace(b'\r\n',b'\n') else 'CONTENT_CHANGE'})
        target = sandbox / rel
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(p,target)
    # Correct missing recorded-session fixture, copied, never linked/written in place.
    source = ROOT / 'data/2026-10-16'
    shutil.copytree(source, sandbox / 'data/2026-10-16')
    manifest = json.loads((ROOT / 'data/research/vx1_forward/manifest.json').read_text())
    frozen = {p:{'registered':h,'root':sha(ROOT/p),'candidate':sha(CAND/p)} for p,h in manifest['body']['dependencies'].items()}
    declared = json.loads((ROOT / 'data/research/engine_stabilization_2026-10-22/deploy-manifest.json').read_text())
    release = {'head':git('rev-parse','HEAD').decode().strip(),
               'parents':git('log','-4','--format=%H %P %s').decode(),
               'raw_worktree_changes':changes, 'files':inventory, 'vx1':frozen,
               'manifest_mismatches':[p for p,h in declared['files'].items() if sha(CAND/p)!=h['candidate']],
               'changed_from_base':git('diff','--name-status','0feb695','HEAD').decode(),
               'untracked':git('ls-files','--others','--exclude-standard').decode()}
    (OUT / 'release-inventory.json').write_text(json.dumps(release,indent=1))
    print(json.dumps({'files':len(inventory), 'differences':len(changes), 'content_changes':[r for r in changes if r['kind']!='line_endings_only'], 'manifest_mismatches':release['manifest_mismatches'], 'frozen_match':all(v['registered']==v['root']==v['candidate'] for v in frozen.values())}))

if __name__ == '__main__':
    capture(sys.argv[1])
