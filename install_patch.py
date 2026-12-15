"""Apply narrow AUDIT1 patch, with exact source checks and local backups."""
from pathlib import Path
import argparse, ast, datetime, hashlib, json, shutil

def sha(b): return hashlib.sha256(b).hexdigest()

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('root',type=Path); args=ap.parse_args()
    root=args.root.resolve(); here=Path(__file__).resolve().parent
    manifest=json.loads((here/'patch_manifest.json').read_text(encoding='utf-8'))
    plan={}
    for name,m in manifest.items():
        target=root/name
        if not target.is_file(): raise SystemExit(f'Missing {name}; no changes made.')
        raw=target.read_bytes()
        if 'replacement' in m: new=(here/m['replacement']).read_bytes()
        else:
            s=raw.decode('utf-8').replace('\r\n','\n')
            if s.count(m['new'])==1 and m['old'] not in s: continue
            if s.count(m['old'])!=1: raise SystemExit(f'Source mismatch: {name}; no changes made.')
            updated=s.replace(m['old'],m['new']); ast.parse(updated)
            new=updated.replace('\n','\r\n').encode() if b'\r\n' in raw else updated.encode()
        if raw==new: continue
        # Allow newline-only changes, not different source revisions.
        if sha(raw)!=m['sha256'] and sha(raw.replace(b'\r\n',b'\n'))!=m['sha256']:
            raise SystemExit(f'Hash mismatch: {name}; no changes made.')
        plan[target]=new
    for name in ('cdp_preflight.py','diagnose_local.py'):
        dest=root/name; new=(here/name).read_bytes(); ast.parse(new.decode())
        if dest.exists() and dest.read_bytes()!=new: raise SystemExit(f'{name} already exists with different contents; no changes made.')
        if not dest.exists(): plan[dest]=new
    if not plan: print('Already installed.'); return
    backup=root/('backup_audit2_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')); backup.mkdir()
    done=[]
    try:
        for dest in plan:
            if dest.exists(): shutil.copy2(dest,backup/dest.name)
        for dest,new in plan.items():
            tmp=dest.with_name(dest.name+'.audit2tmp'); tmp.write_bytes(new); tmp.replace(dest); done.append(dest)
    except Exception:
        for dest in reversed(done):
            if (backup/dest.name).exists(): shutil.copy2(backup/dest.name,dest)
            else: dest.unlink(missing_ok=True)
        raise
    print('PATCH_OK:',len(done),'files. Backup:',backup)

if __name__=='__main__': main()
