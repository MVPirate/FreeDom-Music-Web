"""In-process Telegram transport for tests. No login route or identity override in the service."""
import json
import time
from urllib.parse import parse_qs,urlsplit,urlencode
from unittest.mock import patch
import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from web_stage.login import ISSUER,Telegram,challenge,PREFIX

ORIGIN="http://127.0.0.1:8783"
BOT="synthetic-only"
service=Telegram(ORIGIN,"12345","synthetic-client")
real_client=httpx.Client

class Provider:
    def __init__(self):
        self.key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        self.overrides={}
        self.bad_signature=False

    def callback(self,location,uid,client=service):
        query=parse_qs(urlsplit(location).query)
        assert location.startswith(ISSUER+"/auth?")
        assert query["redirect_uri"]==[client.callback] and query["code_challenge_method"]==["S256"]
        self.expected=query["code_challenge"][0]
        now=int(time.time())
        self.claims=dict(iss=ISSUER,sub="subject",aud=service.client,nonce=query["nonce"][0],
                         id=890000000000+uid,iat=now,exp=now+300)
        self.claims.update(self.overrides)
        return client.callback+"?"+urlencode(dict(state=query["state"][0],code="single"))

    def transport(self,r):
        assert str(r.url).startswith(ISSUER+"/")
        if r.url.path=="/token":
            args=parse_qs(r.content.decode())
            assert args["code"]==["single"] and challenge(args["code_verifier"][0])==self.expected
            key=rsa.generate_private_key(public_exponent=65537,key_size=2048) if self.bad_signature else self.key
            return httpx.Response(200,json={"id_token":jwt.encode(self.claims,key,algorithm="RS256",headers={"kid":"unit"})})
        assert r.url.path=="/.well-known/jwks.json"
        jwk=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return httpx.Response(200,json={"keys":[dict(jwk,kid="unit")]})

    def mock(self):
        return patch("web_stage.login.httpx.Client",lambda **kw:real_client(transport=httpx.MockTransport(self.transport),**kw))
