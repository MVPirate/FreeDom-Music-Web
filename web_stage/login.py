import base64
import hashlib
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit
from dataclasses import dataclass, field

import httpx
import jwt
from fastapi import HTTPException

ISSUER = "https://oauth.telegram.org"
PREFIX = "/api/web/auth"

# Fixed internal categories; never contain provider payload, JWT claims, code,
# state, browser cookie, URL, credentials or identity.
REJECTION_CATEGORIES = frozenset({
    "token_transport","token_http_400","token_http_401","token_http_403",
    "token_http_429","token_http_5xx","token_http_other","token_response",
    "jwt_header","jwks_transport","jwks_response","jwks_key","jwt_signature",
    "jwt_issuer","jwt_audience","jwt_clock","jwt_subject","jwt_claims",
    "jwt_id_missing","jwt_id_type","jwt_id_range","jwt_nonce_missing","jwt_nonce_invalid",
})


class TelegramLoginRejected(HTTPException):
    def __init__(self,reason):
        self.reason=reason if reason in REJECTION_CATEGORIES else "jwt_claims"
        super().__init__(401,"invalid_telegram_login")


def _http_reason(status):
    if status in (400,401,403,429):
        return "token_http_"+str(status)
    return "token_http_5xx" if 500<=status<=599 else "token_http_other"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def challenge(value):
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).decode().rstrip("=")


def random():
    return secrets.token_urlsafe(32)


@dataclass(frozen=True)
class Telegram:
    origin: str
    client: str
    secret: str = field(repr=False)

    @property
    def callback(self):
        return self.origin + PREFIX + "/callback"

    def authorize(self,state,nonce,verifier):
        if not (self.client and self.secret):
            raise HTTPException(503,"telegram_unconfigured")
        return ISSUER + "/auth?" + urlencode(dict(client_id=self.client, response_type="code",
            redirect_uri=self.callback, scope="openid profile", state=state,nonce=nonce,
            code_challenge=challenge(verifier),code_challenge_method="S256"))

    def exchange(self, code, flow, *, profile=False):
        reason="token_transport"
        try:
            with httpx.Client(timeout=7,trust_env=False,follow_redirects=False) as client:
                response = client.post(ISSUER+"/token",auth=(self.client,self.secret),
                    data=dict(grant_type="authorization_code",code=code,
                              redirect_uri=self.callback, client_id=self.client, code_verifier=flow["verifier"]))
                if not response.is_success:
                    raise TelegramLoginRejected(_http_reason(response.status_code))
                reason="token_response"
                token = response.json()["id_token"]
                if not isinstance(token,str) or not 1<=len(token)<=65536:
                    raise ValueError()
                reason="jwt_header"
                header = jwt.get_unverified_header(token)
                alg = header["alg"]
                kty, curve = {"RS256":("RSA",None),"ES256":("EC","P-256"),
                              "ES256K":("EC","secp256k1"),"EdDSA":("OKP","Ed25519")}[alg]
                reason="jwks_transport"
                response=client.get(ISSUER+"/.well-known/jwks.json")
                response.raise_for_status()
                reason="jwks_response"
                keys=response.json()["keys"]
                reason="jwks_key"
                key = next(k for k in keys if k["kid"]==header["kid"] and
                           k.get("use","sig")=="sig" and k["kty"]==kty and
                           k.get("crv")==curve and k.get("alg",alg)==alg)
                verification_key=jwt.PyJWK.from_dict(key,algorithm=alg).key
                reason="jwt_claims"
                try:
                    # Only inspect semantic claim shapes after signature plus
                    # issuer/audience/expiry validation. Missing nonce is reported
                    # separately *after* verifying all other required claims.
                    claims = jwt.decode(token,verification_key,algorithms=[alg],
                        audience=self.client,issuer=ISSUER,options={"strict_aud":True,
                        "require":["iss","sub","aud","iat","exp"]})
                except jwt.InvalidSignatureError:
                    raise TelegramLoginRejected("jwt_signature") from None
                except jwt.InvalidIssuerError:
                    raise TelegramLoginRejected("jwt_issuer") from None
                except jwt.InvalidAudienceError:
                    raise TelegramLoginRejected("jwt_audience") from None
                except (jwt.ExpiredSignatureError,jwt.ImmatureSignatureError,jwt.InvalidIssuedAtError):
                    raise TelegramLoginRejected("jwt_clock") from None
                if not isinstance(claims["sub"],str) or not claims["sub"]:
                    raise TelegramLoginRejected("jwt_subject")
                if (type(claims["iat"]) is not int or type(claims["exp"]) is not int
                        or not 0<=time.time()-claims["iat"]<=300):
                    raise TelegramLoginRejected("jwt_clock")
                if "id" not in claims:
                    raise TelegramLoginRejected("jwt_id_missing")
                tid = claims["id"]
                # Telegram's real signed profile token was observed to encode ID
                # as a non-integer JSON value. Only a canonical positive decimal
                # string has an unambiguous equivalence to the documented integer.
                # Preserve the strict integer-only compatibility contract of the
                # isolated local test/preview provider.
                if profile and type(tid) is str and re.fullmatch(r"[1-9][0-9]{0,18}",tid):
                    tid=int(tid)
                if type(tid) is not int:
                    raise TelegramLoginRejected("jwt_id_type")
                if not 0 < tid < 2**63:
                    raise TelegramLoginRejected("jwt_id_range")
                if "nonce" not in claims:
                    raise TelegramLoginRejected("jwt_nonce_missing")
                if (type(claims["nonce"]) is not str or not claims["nonce"].isascii()
                        or not secrets.compare_digest(claims["nonce"],flow["nonce"])):
                    raise TelegramLoginRejected("jwt_nonce_invalid")
                picture = claims.get("picture","")
                # Optional profile decorations must not prevent a verified login.
                try:
                    url = urlsplit(picture if isinstance(picture,str) else "")
                    picture = picture if (url.scheme=="https" and url.netloc==url.hostname and
                        url.hostname in ("t.me","cdn1.telegram-cdn.org","cdn4.telegram-cdn.org","cdn4.telesco.pe")) else ""
                except ValueError:
                    picture=""
                if profile:
                    name = claims.get("name") or claims.get("preferred_username") or ""
                    name = "".join(c for c in name if c.isprintable()).strip()[:100] if isinstance(name,str) else ""
                    return tid,picture,name
                return tid,picture
        except TelegramLoginRejected:
            raise
        except (ValueError,TypeError,KeyError,AttributeError,StopIteration,jwt.PyJWTError,httpx.HTTPError):
            raise TelegramLoginRejected(reason) from None
