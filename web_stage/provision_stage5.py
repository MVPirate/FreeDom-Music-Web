"""Operator-only provisioning for reviewed, rights-cleared staging audio inventory.
No network, no production reading, no implicit directory scanning. User explicitly
approves exact inventory and hashes. Validate all assets before catalog transaction.
"""
from __future__ import annotations
import argparse, hashlib, json, os, re, shutil
from pathlib import Path
from mutagen import File as MediaFile
from web_stage.catalog_stage import CatalogManifest, dry_run, load
from web_stage.staging import StagingConfig, prepare_stage
from web_stage.staging_music import StagingMusic
from web_stage.store import connect

MAX=64*1024*1024
def sha(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def stable(prefix,s):
    return prefix+':'+hashlib.sha256(s.encode('utf-8')).hexdigest()[:24]
def text(value,name,maxlen=240):
    if not isinstance(value,str) or not value.strip() or len(value)>maxlen or any(ord(c)<32 for c in value) or '://' in value:raise ValueError('invalid '+name)
    return value.strip()
def resolve_input(p):
    p=Path(p)
    if not p.is_absolute() or p.resolve()!=p or not p.exists():raise ValueError('explicit canonical input path required')
    return p
def read_inventory(inventory,source):
    inputfile=resolve_input(inventory);source=resolve_input(source)
    if not source.is_dir() or not inputfile.is_file() or inputfile.stat().st_nlink!=1 or inputfile.stat().st_size>256000:
        raise ValueError('bounded inventory file and source folder required')
    d=json.loads(inputfile.read_text(encoding='utf-8'))
    if set(d)!={'tracks'} or not isinstance(d['tracks'],list) or not 1<=len(d['tracks'])<=60:raise ValueError('bounded inventory required')
    artists={};albums={};records=[];members=[];assets=[];seen=set();positions={}
    total=0
    for item in d['tracks']:
        if not isinstance(item,dict) or not {'title','artist','source_id','license','file','sha256','size','duration_ms'}<=set(item):
            raise ValueError('incomplete reviewed asset')
        title=text(item['title'],'title');artist=text(item['artist'],'artist')
        sid=text(item['source_id'],'source identity',96)
        if not re.fullmatch(r'[A-Za-z0-9._:-]+',sid) or sid in seen:raise ValueError('duplicate/invalid identity')
        seen.add(sid)
        name=item['file'];digest=item['sha256']
        if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,160}',name) or Path(name).suffix.lower() not in ('.wav','.mp3','.flac','.ogg','.m4a','.aac') or not re.fullmatch(r'[a-f0-9]{64}',digest):raise ValueError('unsafe asset')
        p=source/name
        if p.resolve()!=p or not p.is_file() or p.stat().st_nlink!=1 or type(item['size']) is not int or p.stat().st_size!=item['size'] or not 0<p.stat().st_size<=MAX or sha(p)!=digest:raise ValueError('asset digest/size mismatch')
        mf=MediaFile(p);actual=round(mf.info.length*1000)
        if type(item['duration_ms']) is not int or abs(actual-item['duration_ms'])>1000:raise ValueError('asset duration mismatch')
        total+=p.stat().st_size
        if total>250*1024*1024:raise ValueError('bounded inventory exceeds 250MiB')
        license=text(item['license'],'license/rights',500)
        public_ref=item.get('source_page') or ''
        if not isinstance(public_ref,str) or len(public_ref)>450 or any(ord(c)<32 for c in public_ref):raise ValueError('invalid rights reference')
        # Public references are reviewed by the operator. Reject arbitrary URL
        # schemes/credentials; staging_music additionally strips non-allowlisted URLs.
        if '://' in public_ref:
            from urllib.parse import urlsplit
            url=urlsplit(public_ref)
            if url.scheme!='https' or url.username or url.password or url.hostname not in ('commons.wikimedia.org','incompetech.com','www.incompetech.com','freemusicarchive.org','creativecommons.org'):
                raise ValueError('reviewed public rights source required')
        if '://' not in public_ref and public_ref.startswith('Local FreeDom Music'):
            public_ref='Original procedural test composition by FreeDom Test Studio (Stage 5)'
        ref=f"{title}; {artist}; {license}; {public_ref}; "+('derived MP3; source preserved' if item.get('transcoded') else 'original supplied media')
        if len(ref)>1000:raise ValueError('rights reference too long')
        aid=stable('test-artist',artist);artists[aid]={'id':aid,'name':artist}
        album=text(item.get('album') or title,'album');alid=stable('test-album',artist+'\0'+album)
        albums[alid]={'id':alid,'artist_id':aid,'title':album,'release_type':'album' if item.get('album') else 'single'}
        rid=stable('test-recording',sid);vid='original-v1'
        records.append(dict(recording_id=rid,version_id=vid,source_id=sid,title=title,artist_id=aid,duration_ms=actual,
                            version_label='reviewed test asset'))
        positions[alid]=positions.get(alid,0)+1
        members.append(dict(album_id=alid,recording_id=rid,version_id=vid,disc=1,position=positions[alid]))
        assets.append(dict(source=p,name=name,digest=digest,source_id=sid,rights_reference=ref))
    return CatalogManifest.model_validate(dict(schema_version=1,synthetic=False,artists=list(artists.values()),albums=list(albums.values()),recordings=records,memberships=members)),assets

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--inventory',required=True);parser.add_argument('--source-dir',required=True)
    parser.add_argument('--prior-manifest',required=True)
    parser.add_argument('--out-name',default='stage5-media.json')
    mode=parser.add_mutually_exclusive_group(required=True);mode.add_argument('--dry-run',action='store_true');mode.add_argument('--apply-reviewed',action='store_true')
    a=parser.parse_args()
    cfg=StagingConfig.from_env();path=prepare_stage(cfg)
    previous=resolve_input(a.prior_manifest)
    if previous.parent!=cfg.data_dir or previous.stat().st_nlink!=1:raise ValueError('prior isolated manifest required')
    prior_media=StagingMusic.load(path,previous)
    old=json.loads(previous.read_text(encoding='utf-8'))['assets']
    spec,assets=read_inventory(a.inventory,a.source_dir)
    report=dry_run(path,spec,authorized_ids=prior_media.available_ids())
    print('DRY_RUN',json.dumps(report,ensure_ascii=False))
    if report['conflicts'] or not report['conflicts_complete']:raise SystemExit('catalog preflight conflict')
    if a.dry_run:return
    if not re.fullmatch(r'stage5-[A-Za-z0-9_-]+\.json',a.out_name):
        raise SystemExit('new stage5 manifest basename required')
    target=cfg.data_dir/a.out_name
    if target.resolve()!=target or target.exists():raise SystemExit('new manifest must not exist')
    root=cfg.data_dir/'authorized_media'
    if root.resolve()!=root:raise SystemExit('unsafe media directory')
    root.mkdir(mode=0o700,exist_ok=True)
    for x in assets:
        dest=root/x['name']
        if dest.resolve()!=dest:raise ValueError('unsafe media destination')
        if dest.exists():
            if not dest.is_file() or dest.stat().st_nlink!=1 or sha(dest)!=x['digest']:raise ValueError('cannot replace existing media')
            continue
        fd=os.open(dest,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        try:
            with os.fdopen(fd,'wb') as out,x['source'].open('rb') as inp:shutil.copyfileobj(inp,out)
            if sha(dest)!=x['digest']:raise ValueError('copied file digest mismatch')
        except Exception:
            dest.unlink(missing_ok=True);raise
    result=load(path,spec,approved=True)
    final=list(old);ids={i['track_id'] for i in final}
    with connect(path) as db:
        for x in assets:
            row=db.execute('SELECT track_id FROM web_catalog_recordings WHERE source_id=?',(x['source_id'],)).fetchone()
            if row is None or row[0] in ids:raise ValueError('catalogue mapping conflict, use backup rollback')
            ids.add(row[0]);final.append(dict(track_id=row[0],file=x['name'],sha256=x['digest'],rights_reference=x['rights_reference']))
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w',encoding='utf-8') as fp:json.dump({'assets':final},fp,ensure_ascii=False,indent=2);fp.write('\n')
    verified=StagingMusic.load(path,target)
    if len(verified.available_ids())!=len(final):raise ValueError('authorized playback inventory verification failed')
    print('APPLIED',json.dumps(result,ensure_ascii=False),'PLAYABLE',len(final),'MANIFEST',a.out_name)
if __name__=='__main__':main()
