"""Adapter contract for the original Mini App external playback coordinator.

This boundary is intentionally not registered as a browser route in Stage 2.
Only a server-side trusted catalog may supply a recording. The resolver is
explicitly injected by the composition root; no implicit network transport.
"""
from contextlib import contextmanager

class LegacyPlaybackAdapter:
    def __init__(self, resolver):
        # The real resolver is backend.external_playback; injected mock providers
        # stay at its transport/probe layer, not a second selection implementation.
        self.resolver=resolver

    @contextmanager
    def _mode(self,native_hls):
        token=self.resolver.client_native_hls.set(bool(native_hls))
        try:
            yield
        finally:
            self.resolver.client_native_hls.reset(token)

    async def prepare(self,recording,*,native_hls=False):
        with self._mode(native_hls):
            return await self.resolver.prepare(recording,kind="next")

    async def resolve(self,recording,*,user_id,failed=(),native_hls=False):
        with self._mode(native_hls):
            return await self.resolver.resolve(recording,list(failed),user_id=user_id)

    async def refresh(self,recording,*,user_id,previous,failed=(),native_hls=False):
        # The previous generation is held by the trusted server caller, not
        # accepted directly from an unauthenticated browser request.
        if previous.get("status")!="ready" or not previous.get("generation"):
            raise ValueError("Missing server-side playback generation")
        provider=previous.get("provider")
        if provider not in self.resolver.CATALOG_PROVIDERS:
            raise ValueError("Unexpected provider")
        with self._mode(native_hls):
            return await self.resolver.resolve(recording,[*failed,provider],
                rejected=(list(failed),previous["generation"]),refresh=True,user_id=user_id)

# Bound, authenticated browser bridge. Network-capable composition must be
# explicitly enabled by an owner-authorized server configuration; default off.
from collections import OrderedDict
from pydantic import BaseModel, ConfigDict, Field
from fastapi import Request, HTTPException

class ExternalRequest(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    track_id:int=Field(gt=0)
    native_hls:bool=False
    generation:str|None=None

class ExternalIntegration:
    def __init__(self,resolver,catalog_lookup,*,enabled=False,proxy=None,allow_direct=False):
        self.enabled=enabled is True
        self.adapter=LegacyPlaybackAdapter(resolver)
        self.lookup=catalog_lookup
        self.proxy=proxy
        self.allow_direct=allow_direct is True
        self.generations=OrderedDict()

    async def execute(self,action,uid,request):
        if not self.enabled: raise HTTPException(503,"external_integration_disabled")
        from backend.playback_rollout import yandex_audio_disabled
        if not yandex_audio_disabled(): raise HTTPException(503,"metadata_only_source_policy_required")
        # Browser supplies only a catalog ID; a trusted server adapter validates
        # existence and returns metadata. Never trust a client URL or provider.
        if self.proxy is not None and request.track_id not in self.proxy.rules: raise HTTPException(403,"source_not_authorized")
        recording=await self.lookup(request.track_id,uid)
        if not recording: raise HTTPException(404,"external_recording_not_found")
        key=(uid,request.track_id,request.native_hls)
        if action=="prepare":
            if request.generation is not None: raise HTTPException(422,"unexpected_generation")
            gen=await self.adapter.prepare(recording,native_hls=request.native_hls)
            return dict(status="ready" if gen else "unavailable",generation=gen)
        if action=="refresh":
            previous=self.generations.get(key)
            if not previous or not request.generation or previous.get("generation")!=request.generation:
                raise HTTPException(409,"stale_playback_generation")
            result=await self.adapter.refresh(recording,user_id=uid,previous=previous,native_hls=request.native_hls)
        else:
            if request.generation is not None: raise HTTPException(422,"unexpected_generation")
            result=await self.adapter.resolve(recording,user_id=uid,native_hls=request.native_hls)
        if result.get("status")=="ready":
            # Never expose an unapproved provider URL. Staging uses the owner-bound
            # opaque proxy; a direct route is possible only by explicit rights grant.
            original=dict(result)
            if self.proxy is not None:
                if not result.get("generation") or not result.get("url"):
                    raise HTTPException(502,"invalid_resolver_result")
                result={**result,"url":self.proxy.issue(uid,request.track_id,result["generation"],result["url"],allow_direct=self.allow_direct)}
                if action=="refresh":
                    self.proxy.revoke(uid,request.track_id,previous["generation"])
            self.generations[key]=original
            self.generations.move_to_end(key)
            while len(self.generations)>256:self.generations.popitem(last=False)
        return {k:result[k] for k in ("status","url","format","generation","duration","reused") if k in result}

def install(app,user,mode,external):
    prefix="/api/web/music/external"
    async def run(request,body,action):
        u=user(request)
        if mode not in ("external","staging") or external is None or not external.enabled or (mode=="staging" and external.proxy is None):
            raise HTTPException(503,"external_integration_disabled")
        return await external.execute(action,u["id"],body)
    @app.post(prefix+"/prepare")
    async def prepare(request:Request,body:ExternalRequest):
        return await run(request,body,"prepare")
    @app.post(prefix+"/resolve")
    async def resolve(request:Request,body:ExternalRequest):
        return await run(request,body,"resolve")
    @app.post(prefix+"/refresh")
    async def refresh(request:Request,body:ExternalRequest):
        return await run(request,body,"refresh")

    @app.api_route(prefix+"/media/{token}",methods=["GET","HEAD"])
    def media(request:Request,token:str):
        u=user(request)
        if mode not in ("external","staging") or external is None or not external.enabled or external.proxy is None:
            raise HTTPException(503,"external_integration_disabled")
        return external.proxy.deliver(u["id"],token,request.method,request.headers.get("range"))