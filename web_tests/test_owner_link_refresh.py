"""Pure local refresh tests; no audio, source network or live DB."""
import hashlib,json
from pathlib import Path
import pytest
from web_stage.metadata_search import MetadataError
from web_stage.owner_metadata_links import OwnerMetadataLinks
from web_stage.owner_link_refresh import grant_snapshot,plan_refresh,publish_new

def record(provider,sid,tid,**extra):
    return {"provider":provider,"source_id":sid,"title":"Opaque track","artists":["Opaque artist"],"duration_ms":24000,"explicit":None,
            "local_track_id":tid,"sha256":str(tid%10)*64,"asset_identity":[1,tid,100,200],**extra}

def write(path,obj):
    raw=json.dumps(obj,ensure_ascii=False,separators=(",",":")).encode()
    path.write_bytes(raw);return hashlib.sha256(raw).hexdigest()

def links(tmp_path,name,rows):
    p=tmp_path/(name+".json");h=write(p,{"schema":"freedom.owner-metadata-links.v1","links":rows})
    return OwnerMetadataLinks(p,expected_sha=h,approved=True),p

def grant(r,**extra):
    return {"local_track_id":r["local_track_id"],"title":r["title"],"artist":", ".join(r["artists"]),
            "duration_ms":r["duration_ms"],"sha256":r["sha256"],"asset_identity":r["asset_identity"],"approved":True,**extra}

def grants(tmp_path,rows):
    p=tmp_path/"grants.json";h=write(p,{"schema":"freedom.owner-grants.v1","grants":rows})
    return grant_snapshot(p,h)

def test_durable_refresh_repeat_and_atomic_publication(tmp_path,monkeypatch):
    prior_r=record("yandex","123",10)
    new_r=record("soundcloud","sc:artist/track",11)
    prior,p=links(tmp_path,"prior",[prior_r]);candidate,c=links(tmp_path,"cand",[new_r,prior_r])
    g=grants(tmp_path,[grant(prior_r),grant(new_r)])
    before=(p.read_bytes(),c.read_bytes())
    raw,info=plan_refresh(prior,candidate,g,approved=True)
    assert info=={"existing":1,"added":1,"reused":1,"total":2,"unique_tracks":2,"sha256":hashlib.sha256(raw).hexdigest()}
    assert (p.read_bytes(),c.read_bytes())==before
    out=tmp_path/"new.json";publish_new(out,raw)
    persisted=OwnerMetadataLinks(out,expected_sha=info["sha256"],approved=True)
    assert persisted.records["yandex:123"]==prior_r
    row={"key":"soundcloud:sc:artist/track",**new_r}
    # Repeated request performs in-memory exact lookup; never reopens source or file.
    monkeypatch.setattr(Path,"open",lambda *a,**k:pytest.fail("unexpected file access"))
    assert persisted.resolve(row)==persisted.resolve(row)==(11,(1,11,100,200),"1"*64)
    monkeypatch.undo()
    with pytest.raises(MetadataError):publish_new(out,b"unwanted overwrite")
    assert out.read_bytes()==raw and (p.read_bytes(),c.read_bytes())==before
    assert not list(tmp_path.glob(".*.tmp"))

@pytest.mark.parametrize("reason",["revoked","missing","wrong_sha","wrong_identity","wrong_title","wrong_duration","wrong_artist","conflict","bad_source","approval"])
def test_refresh_rejects_unverified_or_revoked(tmp_path,reason):
    old=record("hitmo","hitmo:12",10)
    new=record("soundcloud","sc:artist/track",11)
    if reason=="bad_source":new["source_id"]="sc:stream"
    if reason=="conflict":new=record("hitmo","hitmo:12",11)
    prior,p=links(tmp_path,"prior",[old]);candidate,c=links(tmp_path,"candidate",[new])
    gs=[grant(old),grant(new)]
    if reason=="revoked":gs[1]["approved"]=False
    if reason=="missing":gs.pop()
    if reason=="wrong_sha":gs[1]["sha256"]="f"*64
    if reason=="wrong_identity":gs[1]["asset_identity"]=[1,11,101,200]
    if reason=="wrong_title":gs[1]["title"]="Opaque track Live"
    if reason=="wrong_duration":gs[1]["duration_ms"]+=1001
    if reason=="wrong_artist":gs[1]["artist"]="Another Artist"
    g=grants(tmp_path,gs);prev=p.read_bytes()
    with pytest.raises(MetadataError):plan_refresh(prior,candidate,g,approved=reason!="approval")
    assert p.read_bytes()==prev and not (tmp_path/"published.json").exists()

def test_duplicate_approved_asset_rejected(tmp_path):
    a=record("yandex","123",10);b=record("yandex","456",11,sha256=a["sha256"],asset_identity=a["asset_identity"])
    with pytest.raises(MetadataError):grants(tmp_path,[grant(a),grant(b)])
def test_cli_dry_run_and_publish(tmp_path):
    import subprocess,sys
    r=record("yandex","123",10);new=record("hitmo","hitmo:12",11)
    prior,p=links(tmp_path,"prior",[r]);candidate,c=links(tmp_path,"candidate",[new])
    g=tmp_path/"grant-index.json";gh=write(g,{"schema":"freedom.owner-grants.v1","grants":[grant(r),grant(new)]})
    args=[sys.executable,"-m","web_stage.owner_link_refresh","--current",str(p),"--current-sha",hashlib.sha256(p.read_bytes()).hexdigest(),"--candidates",str(c),"--candidates-sha",hashlib.sha256(c.read_bytes()).hexdigest(),"--grants",str(g),"--grants-sha",gh,"--approved-metadata-only"]
    dry=json.loads(subprocess.check_output(args))
    assert dry["published"] is False and dry["activated"] is False and dry["added"]==1
    out=tmp_path/"new.json";assert not out.exists()
    live=json.loads(subprocess.check_output([*args,"--publish-new",str(out)]))
    assert live["published"] is True and live["activated"] is False and live["sha256"]==dry["sha256"]
    assert hashlib.sha256(out.read_bytes()).hexdigest()==live["sha256"]
