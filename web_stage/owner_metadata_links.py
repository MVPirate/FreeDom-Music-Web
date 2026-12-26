"""Pinned owner-only metadata association. No source acquisition or audio reads."""
import hashlib
import json

from web_stage.metadata_search import HEX, _file, req, validate_row

FIELDS = {"provider","source_id","title","artists","duration_ms","explicit",
          "local_track_id","sha256","asset_identity"}


class OwnerMetadataLinks:
    def __init__(self,path,*,expected_sha,approved=False):
        req(approved is True and isinstance(expected_sha,str) and HEX.fullmatch(expected_sha),"metadata_link_approval")
        p=_file(path,4*1024**2)
        raw=p.read_bytes()
        req(hashlib.sha256(raw).hexdigest()==expected_sha,"metadata_link_digest")
        obj=json.loads(raw)
        req(isinstance(obj,dict) and set(obj)=={"schema","links"} and obj["schema"]=="freedom.owner-metadata-links.v1","metadata_link_schema")
        req(isinstance(obj["links"],list) and len(obj["links"])<=5000,"metadata_link_bounds")
        self.links={};self.records={}
        for link in obj["links"]:
            req(isinstance(link,dict) and set(link)==FIELDS,"metadata_link_schema")
            card=validate_row(link["provider"],link)
            key=card["key"];ident=link["asset_identity"]
            req(key not in self.links and card["duration_ms"] is not None,"metadata_link_identity")
            req(type(link["local_track_id"]) is int and 0<link["local_track_id"]<10**9 and isinstance(link["sha256"],str) and HEX.fullmatch(link["sha256"]),"metadata_link_identity")
            req(isinstance(ident,list) and len(ident)==4 and all(type(x) is int and x>=0 for x in ident) and ident[2]>0,"metadata_link_identity")
            self.links[key]=(card,link["local_track_id"],tuple(ident),link["sha256"]);self.records[key]=dict(link)

    def resolve(self,row):
        found=self.links.get(row["key"])
        if found is None:
            return None
        card,tid,ident,digest=found
        if any(card[k]!=row[k] for k in ("provider","source_id","title","artists","duration_ms","explicit")):
            return None
        return tid,ident,digest
