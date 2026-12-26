"""Closed V2 integration boundary. No import of Owner Pilot or live V2 modules."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Protocol,Literal,Sequence,Mapping,Any
@dataclass(frozen=True)
class RecordingVersion:
    recording_id:str
    audio_version_id:str
@dataclass(frozen=True)
class Recommendation:
    identity:RecordingVersion
    impression_id:str
    ordinal:int
    display_card:Mapping[str,Any]
@dataclass(frozen=True)
class WaveEvent:
    event_id:str
    session_id:str
    impression_id:str
    attempt_id:str
    identity:RecordingVersion
    kind:Literal["playback_started","playback_progress","playback_finished","early_skip","late_skip","manual_next","manual_previous","like","unlike","dislike","remove_dislike","playback_error","buffering_error"]
    played_ms:int=0
    reason:str="user"
class FutureWaveV2(Protocol):
    async def recommend(self,account_id:int,session_id:str,mode:str,seed:RecordingVersion|None,limit:int)->Sequence[Recommendation]: ...
    async def events(self,account_id:int,events:Sequence[WaveEvent])->None: ...
    async def profile(self,account_id:int)->Mapping[str,Any]: ...
    async def settings(self,account_id:int,preferences:Mapping[str,Any])->Mapping[str,Any]: ...
    async def consent(self,account_id:int,enabled:bool)->None: ...
    async def reaction(self,account_id:int,recording_id:str,reaction:Literal["like","dislike","neutral"])->None: ...
    async def clear_history(self,account_id:int)->None: ...
def closed_status(rights:Mapping[str,Any])->dict[str,Any]:
    return {"eligible":bool(rights["features"]["wave_v2"]),"available":False,
            "consent":bool(rights["consent"]),"fallback":"v1" if rights["available"]["wave_v1"] else None,
            "mode":"off","reason":"closed_rollout"}
