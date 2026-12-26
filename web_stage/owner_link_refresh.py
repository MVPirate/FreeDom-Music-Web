"""Operator-only offline refresh of durable local grant links.

Inputs must be independent, approved metadata projections: (1) prior pinned
binding manifest, (2) newly verified provider-ID -> exact audio SHA/identity
bindings from an authorized library, and (3) the corresponding enrolled owner
grant snapshot from the private local service. A title alone never creates a
binding. This tool cannot enroll files, look up media, mutate the database,
contact a provider, switch live configuration, or overwrite an old manifest.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from web_stage.metadata_search import HEX, _file, _safe, _string, req, MetadataError
from web_stage.owner_metadata_links import OwnerMetadataLinks

GRANT_FIELDS={"local_track_id","title","artist","duration_ms","sha256","asset_identity","approved"}


def stable_source_id(provider,sid):
    if provider=="yandex":
        return bool(re.fullmatch(r"[1-9][0-9]{0,17}",sid))
    if provider=="soundcloud":
        return bool(re.fullmatch(r"(?:sc:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+|(?:(?:urn:)?soundcloud:tracks:)?[1-9][0-9]{0,17})",sid))
    if provider=="hitmo":
        return bool(re.fullmatch(r"hitmo:(?:[0-9]+|/track/[A-Za-z0-9_-]+)",sid))
    return False


def enrolled_grant_projection(db,staging_music):
    """Trusted operator context only: project already admitted grants.

    No endpoint, no enrollment, no audio reads, and no DB writes. Reuse
    OwnerStagingMusic.asset's existing stat revalidation. A revoked or changed
    asset is omitted; the refresh then fails closed on any existing link to it.
    """
    from fastapi import HTTPException
    from web_stage.owner_media import OwnerStagingMusic
    req(isinstance(staging_music,OwnerStagingMusic),"metadata_grant_approval")
    owner=staging_music.owner_uid
    rows=db.execute("""SELECT t.id,t.title,t.artist,t.duration FROM tracks t
        JOIN web_owner_likes_map m ON m.track_id=t.id
        WHERE t.status='approved' AND t.import_source='web_local'
        AND t.uploaded_by=? AND m.audio_available=1 ORDER BY t.id""",(owner,))
    data=[]
    for tid,title,artist,duration in rows:
        if tid not in staging_music.private or tid not in staging_music.asset_sha256:continue
        try:asset=staging_music.asset(tid)
        except HTTPException:continue
        if not duration or abs(asset.duration-duration)>1:continue
        data.append({"local_track_id":tid,"title":title,"artist":artist,"duration_ms":round(asset.duration*1000),
            "sha256":staging_music.asset_sha256[tid],"asset_identity":list(staging_music.identities[tid]),"approved":True})
    return {"schema":"freedom.owner-grants.v1","grants":data}


def grant_snapshot(path,expected_sha):
    req(isinstance(expected_sha,str) and HEX.fullmatch(expected_sha),"metadata_link_digest")
    f=_file(path,4*1024**2)
    raw=f.read_bytes();req(hashlib.sha256(raw).hexdigest()==expected_sha,"metadata_link_digest")
    obj=json.loads(raw)
    req(isinstance(obj,dict) and set(obj)=={"schema","grants"} and obj["schema"]=="freedom.owner-grants.v1","metadata_grant_schema")
    req(isinstance(obj["grants"],list) and len(obj["grants"])<=5000,"metadata_grant_bounds")
    grants={};assets=set()
    for g in obj["grants"]:
        req(isinstance(g,dict) and set(g)==GRANT_FIELDS,"metadata_grant_schema")
        tid=g["local_track_id"];ident=g["asset_identity"];digest=g["sha256"]
        req(type(tid) is int and 0<tid<10**9 and tid not in grants and type(g["approved"]) is bool,"metadata_grant_identity")
        req(_string(g["title"],300) and _string(g["artist"],512) and type(g["duration_ms"]) is int and 0<g["duration_ms"]<=86400000,"metadata_grant_schema")
        req(isinstance(digest,str) and HEX.fullmatch(digest) and isinstance(ident,list) and len(ident)==4 and all(type(x) is int and x>=0 for x in ident) and ident[2]>0,"metadata_grant_identity")
        key=(digest,tuple(ident))
        if g["approved"]:
            req(key not in assets,"metadata_grant_ambiguous")
            assets.add(key)
        grants[tid]=g
    return grants


def check_grant(card,record,grants):
    req(stable_source_id(card["provider"],card["source_id"]),"metadata_source_identity")
    g=grants.get(record["local_track_id"])
    req(g is not None and g["approved"] is True,"metadata_grant_revoked_or_missing")
    req(g["sha256"]==record["sha256"] and g["asset_identity"]==record["asset_identity"],"metadata_grant_asset_mismatch")
    req(g["title"]==card["title"] and g["artist"]==", ".join(card["artists"]) and abs(g["duration_ms"]-card["duration_ms"])<=1000,"metadata_grant_version_mismatch")


def plan_refresh(current,candidates,grants,*,approved=False):
    """Dry-run in memory. Conflict means no replacement/publish."""
    req(approved is True and isinstance(current,OwnerMetadataLinks) and isinstance(candidates,OwnerMetadataLinks),"metadata_link_approval")
    merged=dict(current.records);added=0;reused=0
    # Existing bindings must remain valid in an independently supplied
    # current grant snapshot. Revocation is a deliberate separate review.
    for key,record in current.records.items():
        check_grant(current.links[key][0],record,grants)
    for key in sorted(candidates.records):
        record=candidates.records[key]
        check_grant(candidates.links[key][0],record,grants)
        if key in merged:
            req(merged[key]==record,"metadata_link_conflict")
            reused+=1
        else:
            merged[key]=record;added+=1
    req(len(merged)<=5000,"metadata_link_bounds")
    proposal={"schema":"freedom.owner-metadata-links.v1","links":list(merged.values())}
    raw=json.dumps(proposal,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8")
    info={"existing":len(current.records),"added":added,"reused":reused,"total":len(merged),
          "unique_tracks":len({r["local_track_id"] for r in merged.values()}),"sha256":hashlib.sha256(raw).hexdigest()}
    return raw,info


def publish_new(path,raw):
    """Atomic link-new publication; never overwrite existing manifest."""
    path=_safe(path)
    req(path.parent.is_dir() and path.suffix==".json" and not path.exists(),"metadata_path")
    temp=path.with_name("."+path.name+"."+secrets.token_hex(8)+".tmp")
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    identity=os.fstat(fd)
    try:
        with os.fdopen(fd,"wb") as file:
            file.write(raw);file.flush();os.fsync(file.fileno())
        os.link(temp,path)
    finally:
        if temp.exists():
            st=temp.stat()
            if (st.st_dev,st.st_ino)==(identity.st_dev,identity.st_ino):
                temp.unlink()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("current","candidates","grants"):
        parser.add_argument("--"+name,required=True,type=Path)
        parser.add_argument("--"+name+"-sha",required=True)
    parser.add_argument("--approved-metadata-only",action="store_true",required=True)
    parser.add_argument("--publish-new",type=Path,help="Explicit new local manifest; omit for dry-run")
    args=parser.parse_args()
    prior=OwnerMetadataLinks(args.current,expected_sha=args.current_sha,approved=args.approved_metadata_only)
    candidates=OwnerMetadataLinks(args.candidates,expected_sha=args.candidates_sha,approved=args.approved_metadata_only)
    grants=grant_snapshot(args.grants,args.grants_sha)
    raw,info=plan_refresh(prior,candidates,grants,approved=args.approved_metadata_only)
    if args.publish_new:
        publish_new(args.publish_new,raw)
    print(json.dumps({**info,"published":bool(args.publish_new),"activated":False}))


if __name__=="__main__":
    main()
