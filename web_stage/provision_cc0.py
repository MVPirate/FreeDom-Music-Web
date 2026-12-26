"""Explicit operator provision of one verified CC0 recording on an initialized staging DB.

No network, no production data, no existing manifest overwrite. Source files
are copied only after matching the verified original/transcode digest.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
from web_stage.catalog_stage import CatalogManifest,load
from web_stage.staging import StagingConfig,prepare_stage
from web_stage.store import connect

SOURCE_PAGE="https://commons.wikimedia.org/wiki/File:Bach_Cello_Suite_1_Prelude_(BWV_1007)_Played_by_Chris.ogg"
SOURCE_URL="https://upload.wikimedia.org/wikipedia/commons/a/a7/Bach_Cello_Suite_1_Prelude_%28BWV_1007%29_Played_by_Chris.ogg"
LICENSE="https://creativecommons.org/publicdomain/zero/1.0/"
SOURCE_ID="commons:ea9039e3ef2447f427a33e6f14ed0816050d2838"
REFERENCE="CC0 1.0; Bach Cello Suite No.1 Prelude BWV1007; performed by Chris/Fopseh; 21 December 2024; "+SOURCE_PAGE+" ; "+LICENSE
FORMATS={
 "ogg":("rights-cleared-bach.ogg","1e50d9e513c37725e8d8f378787a87330b040505ec679f9e919b01f2f4eae25f",8025732,"original Ogg"),
 "mp3":("rights-cleared-bach-transcoded.mp3","4b6cd54e0824ddc7603419bae9ba4f3e5604adf7c869c9d66a8bc85dba0a329d",3034269,"locally transcoded to MP3; source unchanged"),
 "flac":("rights-cleared-bach-transcoded.flac","44fbf2214ab3cbb6b5080d7e9de8c0f0cbf0306167f03fb0b3978938456f377b",27577507,"locally transcoded to FLAC; source unchanged")
}
CATALOG=dict(schema_version=1,synthetic=False,
 artists=[dict(id="commons-chris-fopseh",name="Chris (Fopseh)")],
 albums=[dict(id="commons-bwv1007-prelude",artist_id="commons-chris-fopseh",title="Bach: Cello Suite No. 1 — Prelude",year=2024,release_type="single")],
 recordings=[dict(recording_id="commons-bwv1007-chris-2024",version_id="recorded-2024",source_id=SOURCE_ID,title="Cello Suite No. 1 in G major, BWV 1007: Prelude",artist_id="commons-chris-fopseh",duration_ms=154713,version_label="2024 CC0 recording")],
 memberships=[dict(album_id="commons-bwv1007-prelude",recording_id="commons-bwv1007-chris-2024",version_id="recorded-2024",disc=1,position=1)])

def digest(file):
    with file.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
def provision(config,source,format="mp3"):
    path=prepare_stage(config)
    name,checksum,size,description=FORMATS[format]
    source=Path(source)
    if not source.is_absolute() or source.resolve()!=source or not source.is_file() or source.stat().st_nlink!=1 or source.stat().st_size!=size or digest(source)!=checksum:
        raise ValueError("CC0 test source digest/size mismatch")
    root=config.data_dir/"authorized_media"
    if root.resolve()!=root:raise ValueError("unsafe media directory")
    folder=root
    folder.mkdir(mode=0o700,exist_ok=True)
    if folder.resolve()!=folder or not folder.is_dir():raise ValueError("unsafe media directory")
    target=folder/name
    if target.resolve()!=target:raise ValueError("unsafe destination")
    if target.exists():
        if target.stat().st_nlink!=1 or target.stat().st_size!=size or digest(target)!=checksum:raise ValueError("existing asset differs")
    else:
        fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        try:
            with os.fdopen(fd,"wb") as out,source.open("rb") as inp:
                shutil.copyfileobj(inp,out)
        except Exception:
            target.unlink(missing_ok=True);raise
    load(path,CatalogManifest.model_validate(CATALOG),approved=True)
    with connect(path) as db:
        row=db.execute("SELECT track_id FROM web_catalog_recordings WHERE source_id=?",(SOURCE_ID,)).fetchone()
        if row is None:raise RuntimeError("approved recording not linked")
        tid=row[0]
    manifest={"assets":[dict(track_id=tid,file=name,sha256=checksum,rights_reference=REFERENCE+"; "+description)]}
    outfile=config.data_dir/"rights-cleared-media.json"
    if outfile.resolve()!=outfile:raise ValueError("unsafe manifest path")
    content=json.dumps(manifest,ensure_ascii=False,indent=2)+"\n"
    if outfile.exists():
        if outfile.stat().st_nlink!=1 or json.loads(outfile.read_text(encoding="utf-8"))!=manifest:raise ValueError("existing manifest differs; do not overwrite")
    else:
        fd=os.open(outfile,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w",encoding="utf-8",newline="\n") as out:out.write(content)
    return dict(track_id=tid,media_manifest=str(outfile),asset=str(target),rights=REFERENCE,encoding=description)

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--source",required=True)
    p.add_argument("--format",choices=list(FORMATS),default="mp3")
    args=p.parse_args()
    print(json.dumps(provision(StagingConfig.from_env(),args.source,args.format),ensure_ascii=False,indent=2))
