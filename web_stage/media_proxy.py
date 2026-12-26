"""Explicitly authorized media delivery, independent from production credentials.

The browser receives only random, owner-bound resource tokens. Every upstream
URL (including each HLS resource) is individually allow-listed by the
server-side rights manifest. No redirects, cookies, user URLs, or LAN targets.
"""
from __future__ import annotations
from collections import OrderedDict
from dataclasses import dataclass
import http.client
import ipaddress
import re
import secrets
import socket
import ssl
import time
from threading import RLock
from urllib.parse import urlsplit,urljoin
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

PREFIX="/api/web/music/external/media/"
MAX_MEDIA=64*1024*1024
MAX_MANIFEST=256*1024
HLS_TYPES={"application/vnd.apple.mpegurl","application/x-mpegurl","audio/mpegurl","audio/x-mpegurl"}
MEDIA_TYPES={"audio/mpeg","audio/mp4","audio/aac","audio/flac","audio/wav","audio/x-wav","audio/ogg","audio/webm","video/mp4","video/mp2t","application/octet-stream","application/ogg"}
RANGE=re.compile(r"bytes=(?:[0-9]{1,14}-[0-9]{0,14}|-[0-9]{1,14})\Z")
CONTENT_RANGE=re.compile(r"bytes (\d{1,14})-(\d{1,14})/(\d{1,14}|\*)\Z")
URI=re.compile(r'URI="([^"\r\n]+)"')

def validated_url(url):
    if not isinstance(url,str) or len(url)>4096 or any(ord(c)<33 or ord(c)>126 for c in url):
        raise ValueError("invalid upstream URL")
    p=urlsplit(url)
    if p.scheme!="https" or not p.hostname or p.username or p.password or p.fragment or p.port not in (None,443):
        raise ValueError("only explicit HTTPS URLs")
    if not re.fullmatch(r"[a-zA-Z0-9.-]+",p.hostname) or p.hostname.endswith("."):
        raise ValueError("invalid upstream hostname")
    try:
        ipaddress.ip_address(p.hostname)
    except ValueError:
        pass
    else:
        raise ValueError("literal IP disallowed")
    if p.hostname in ("localhost",) or "." not in p.hostname:
        raise ValueError("local host disallowed")
    return p

def public_address(host):
    addresses={item[4][0] for item in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(addr).is_global for addr in addresses):
        raise ValueError("non-public upstream DNS")
    return sorted(addresses)[0]

class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self,host,ip):
        super().__init__(host,443,timeout=12,context=ssl.create_default_context())
        self.ip=ip
    def connect(self):
        raw=socket.create_connection((self.ip,443),self.timeout)
        try:
            self.sock=self._context.wrap_socket(raw,server_hostname=self.host)
        except Exception:
            raw.close()
            raise

@dataclass
class SourceResponse:
    status:int
    headers:dict
    chunks:object
    close:object

def safe_fetch(url,method,byte_range):
    """Only invoked after approved exact URL validation. Never follows redirects."""
    p=validated_url(url)
    conn=PinnedHTTPS(p.hostname,public_address(p.hostname))
    target=(p.path or "/")+("?" + p.query if p.query else "")
    headers={"Accept":"audio/*, application/vnd.apple.mpegurl, application/x-mpegurl, video/mp4, video/mp2t",
             "Accept-Encoding":"identity","User-Agent":"FreeDom-Authorized-Staging/1"}
    if byte_range:headers["Range"]=byte_range
    try:
        conn.request(method,target,headers=headers)
        response=conn.getresponse()
    except Exception:
        conn.close()
        raise
    def close():
        response.close();conn.close()
    def chunks():
        while True:
            chunk=response.read(65536)
            if not chunk:return
            yield chunk
    return SourceResponse(response.status,{k.lower():v for k,v in response.getheaders()},chunks(),close)

@dataclass(frozen=True)
class Authorization:
    """Explicit rights record: one track, exact playable URL set, documented rights."""
    track_id:int
    urls:frozenset[str]
    rights_reference:str
    direct:bool=False
    def __post_init__(self):
        if self.track_id<=0 or not self.rights_reference.strip() or not self.urls or len(self.urls)>1024:
            raise ValueError("explicit bounded media authorization required")
        for url in self.urls:validated_url(url)

class MediaProxy:
    def __init__(self,authorizations,*,fetch=safe_fetch,clock=time.time):
        rules=list(authorizations)
        self.rules={a.track_id:a for a in rules}
        if len(self.rules)!=len(rules):raise ValueError("duplicate track authorization")
        self.fetch=fetch;self.clock=clock;self.tokens=OrderedDict();self._lock=RLock()
    def authorized(self,track_id,url):
        a=self.rules.get(track_id)
        if not a or url not in a.urls:raise HTTPException(403,"source_not_authorized")
        return a
    def issue(self,uid,track_id,generation,url,*,ttl=300,allow_direct=False):
        a=self.authorized(track_id,url)
        if allow_direct and a.direct:
            return url
        token=secrets.token_urlsafe(24)
        with self._lock:
            self.tokens[token]=(uid,track_id,generation,url,self.clock()+max(0,min(ttl,300)))
            while len(self.tokens)>8192:self.tokens.popitem(last=False)
        return PREFIX+token
    def get(self,uid,token):
        with self._lock:
            value=self.tokens.get(token)
            if not value or value[0]!=uid:raise HTTPException(404,"media_token_not_found")
            if value[-1]<=self.clock():
                self.tokens.pop(token,None)
                raise HTTPException(410,"media_token_expired")
            self.authorized(value[1],value[3])
            return value
    def revoke(self,uid,track_id,generation):
        with self._lock:
            for token,row in list(self.tokens.items()):
                if row[:3]==(uid,track_id,generation):self.tokens.pop(token,None)
    def rewrite_hls(self,body,grant):
        uid,tid,generation,url,expires=grant
        try:text=body.decode("utf-8-sig")
        except UnicodeError:raise HTTPException(502,"invalid_hls_manifest") from None
        if not text.startswith("#EXTM3U"):raise HTTPException(502,"invalid_hls_manifest")
        if len(text.splitlines())>4096:raise HTTPException(502,"hls_manifest_too_large")
        rewritten=[];count=0
        def resource(raw):
            nonlocal count
            count+=1
            if count>512:raise HTTPException(502,"too_many_hls_resources")
            target=urljoin(url,raw)
            self.authorized(tid,target)
            return self.issue(uid,tid,generation,target,ttl=max(0,expires-self.clock()))
        for line in text.splitlines():
            if line.startswith(("#EXT-X-KEY:","#EXT-X-SESSION-KEY:")):
                if line!="#EXT-X-KEY:METHOD=NONE":raise HTTPException(403,"encrypted_hls_not_supported")
            if line.startswith("#"):
                if "URI=" in line:
                    if not line.startswith(("#EXT-X-MAP:","#EXT-X-MEDIA:","#EXT-X-I-FRAME-STREAM-INF:")):
                        raise HTTPException(403,"unsupported_hls_uri_tag")
                    if not URI.search(line):raise HTTPException(502,"invalid_hls_uri")
                    line=URI.sub(lambda m:'URI="'+resource(m[1])+'"',line)
                    if "URI=" in URI.sub("",line):raise HTTPException(502,"ambiguous_hls_uri")
            elif line.strip():
                line=resource(line.strip())
            rewritten.append(line)
        return ("\n".join(rewritten)+"\n").encode()

    def deliver(self,uid,token,method,byte_range):
        grant=self.get(uid,token)
        _,_,_,url,_=grant
        if method not in ("GET","HEAD"):raise HTTPException(405)
        if byte_range and not RANGE.fullmatch(byte_range):raise HTTPException(416,"invalid_range")
        try:res=self.fetch(url,method,byte_range)
        except Exception:raise HTTPException(502,"authorized_media_unavailable") from None
        try:
            h={k.lower():str(v) for k,v in res.headers.items()}
            if res.status==416:
                size=h.get("content-range","")
                return Response(status_code=416,headers={"Content-Range":size} if re.fullmatch(r"bytes \*/\d{1,14}",size) else {})
            if res.status not in (200,206):raise HTTPException(502,"upstream_media_status")
            typ=h.get("content-type","").split(";")[0].strip().lower()
            hls=typ in HLS_TYPES
            if not hls and typ not in MEDIA_TYPES:raise HTTPException(502,"upstream_not_audio")
            if h.get("content-encoding","identity").lower() not in ("","identity"):raise HTTPException(502,"unsupported_media_encoding")
            length=h.get("content-length")
            if length and (not length.isdecimal() or int(length)>MAX_MEDIA):raise HTTPException(502,"oversized_media")
            headers={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"}
            expected=None
            if not hls:
                headers["Accept-Ranges"]="bytes"
                if res.status==206:
                    cr=h.get("content-range","")
                    m=CONTENT_RANGE.fullmatch(cr)
                    if not byte_range or not m or int(m[1])>int(m[2]) or (m[3]!="*" and int(m[2])>=int(m[3])):
                        raise HTTPException(502,"invalid_upstream_range")
                    start,end=int(m[1]),int(m[2])
                    first,last=byte_range.removeprefix("bytes=").split("-",1)
                    total=int(m[3]) if m[3]!="*" else None
                    if first:
                        correct=start==int(first) and (not last or end==min(int(last),total-1) if total is not None else not last or end<=int(last))
                    else:
                        correct=total is not None and int(last)>0 and start==max(0,total-int(last)) and end==total-1
                    if not correct:raise HTTPException(502,"unexpected_upstream_range")
                    expected=end-start+1
                    if expected>MAX_MEDIA or length and int(length)!=expected:raise HTTPException(502,"invalid_upstream_length")
                    headers["Content-Range"]=cr
                    headers["Content-Length"]=str(expected)
                elif byte_range:raise HTTPException(502,"upstream_range_unavailable")
                if length:headers["Content-Length"]=length
                if expected is None and length:expected=int(length)
            if method=="HEAD":
                return Response(status_code=res.status,media_type=typ,headers=headers)
            if hls:
                if byte_range or res.status!=200:raise HTTPException(502,"unsupported_manifest_range")
                body=bytearray()
                for chunk in res.chunks:
                    if len(body)+len(chunk)>MAX_MANIFEST:raise HTTPException(502,"oversized_manifest")
                    body.extend(chunk)
                # A manifest fetched during refresh must not mint new tokens
                # after its parent generation has been revoked.
                with self._lock:
                    self.get(uid,token)
                    rewritten=self.rewrite_hls(bytes(body),grant)
                return Response(rewritten,media_type="application/vnd.apple.mpegurl",headers=headers)
            upstream=res
            def stream():
                total=0
                try:
                    for part in upstream.chunks:
                        total+=len(part)
                        if total>MAX_MEDIA or expected is not None and total>expected:raise RuntimeError("media exceeded configured bound")
                        yield part
                finally:upstream.close()
            out=StreamingResponse(stream(),status_code=res.status,media_type=typ,headers=headers)
            res=None
            return out
        finally:
            if res is not None:res.close()
