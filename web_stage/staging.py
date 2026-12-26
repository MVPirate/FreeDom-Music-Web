"""Explicit, fail-closed composition root for the closed HTTPS beta.

This module never bootstraps a database on service startup and never calls
local preview seeding. Use init-db once in a dedicated data directory.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
from contextlib import closing
import os
import re
import sqlite3
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from web_stage import ROOT, database, artist_catalog_store
from web_stage.login import Telegram
from web_stage.store import connect

VERSION = 1
_MARKER = ".freedom-web-staging"
_MARKER_TEXT = "freedom-web-staging-v1\n"


def _fail(text):
    raise RuntimeError("staging configuration: " + text)


def _path(v):
    path = Path(v)
    if not path.is_absolute() or path.resolve() != path:
        _fail("absolute canonical paths required")
    return path


def _safe_file(path):
    if path.resolve() != path or (path.exists() and
            (not path.is_file() or path.stat().st_nlink != 1)):
        _fail("unsafe database or marker file")
    if os.name != "nt" and path.exists() and path.stat().st_mode & 0o077:
        _fail("private file permissions required")


def _ids(raw):
    if not raw:
        return frozenset()
    try:
        parts=raw.split(",")
        if not all(re.fullmatch(r"[1-9][0-9]{0,18}", x.strip()) for x in parts):
            raise ValueError()
        result=frozenset(int(x.strip()) for x in parts)
        if any(x >= 2**63 for x in result):
            raise ValueError()
        return result
    except (TypeError, ValueError):
        _fail("invalid Telegram identifier list")


@dataclass(frozen=True)
class StagingConfig:
    origin: str
    client_id: str
    client_secret: str = field(repr=False)
    allowed_ids: frozenset
    data_dir: Path
    db_path: Path
    admin_ids: frozenset = field(default_factory=frozenset)
    dist: Path = ROOT / "web" / "dist-staging"
    build_sha: str = "unknown"
    auth_mode: str = "oidc"
    bot_username: str = ""
    bot_token: str = field(default="",repr=False)
    webhook_secret: str = field(default="",repr=False)
    connect_enabled: bool = False
    legal_enabled: bool = False
    terms_revision: str = ""
    privacy_revision: str = ""

    def __post_init__(self):
        try:
            u=urlsplit(self.origin)
            host=u.hostname
            good=(u.scheme=="https" and host and self.origin=="https://"+u.netloc
                and u.netloc==host and "." in host and
                len(host)<=253 and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",p)
                  for p in host.split(".")) and
                not host.endswith((".localhost",".local",".invalid",".example")))
            try:
                ipaddress.ip_address(host)
                good=False
            except ValueError:
                pass
        except (ValueError,TypeError):
            good=False
        if not good:
            _fail("exact public HTTPS domain required")
        if type(self.connect_enabled) is not bool:
            _fail("explicit Connect flag required")
        from web_stage.legal_acceptance import validate_configuration
        validate_configuration(self.legal_enabled,self.terms_revision,self.privacy_revision,self.auth_mode)
        if self.auth_mode not in ("oidc","bot"):
            _fail("explicit supported authentication mode required")
        if self.auth_mode=="oidc":
            if not isinstance(self.client_id,str) or not re.fullmatch(r"[1-9][0-9]{0,18}",self.client_id):
                _fail("official Telegram client ID required")
            if not isinstance(self.client_secret,str) or not 16<=len(self.client_secret)<=512 or any(c.isspace() for c in self.client_secret) or any(
                    s in self.client_secret.lower() for s in ("replace","placeholder","synthetic","disabled","example","dummy")):
                _fail("official Telegram client secret required")
        else:
            if self.bot_username!="freedommusicwebbetabot":
                _fail("dedicated closed beta bot username required")
            if not isinstance(self.bot_token,str) or not re.fullmatch(r"[1-9][0-9]{5,18}:[A-Za-z0-9_-]{20,128}",self.bot_token):
                _fail("dedicated bot API credential required")
            if not isinstance(self.webhook_secret,str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}",self.webhook_secret):
                _fail("strong webhook secret required")
        if not self.allowed_ids or any(type(x) is not int or not 0<x<2**63 for x in self.allowed_ids | self.admin_ids):
            _fail("explicit valid allowlist required")
        if not self.admin_ids <= self.allowed_ids:
            _fail("admin allowlist must be a subset")
        if self.build_sha!="unknown" and not re.fullmatch(r"[a-f0-9]{40}",self.build_sha):
            _fail("invalid immutable build SHA")
        directory=_path(self.data_dir)
        db=_path(self.db_path)
        dist=_path(self.dist)
        if dist!=ROOT/"web"/"dist-staging":
            _fail("only the current release staging frontend is permitted")
        if db.parent!=directory or db.name!="staging.sqlite3":
            _fail("dedicated staging.sqlite3 required")
        if directory==ROOT or ROOT in directory.parents or directory in ROOT.parents:
            _fail("staging data must be outside the application checkout")
        if directory.name not in {"freedom-web", "freedom-web-beta"} and not directory.name.startswith("freedom-web-stage4-"):
            _fail("dedicated staging data directory required")
        if not directory.is_dir():
            _fail("dedicated staging data directory must already exist")
        if os.name!="nt" and (directory.stat().st_mode & 0o077):
            _fail("private data directory permissions required (0700)")
        object.__setattr__(self,"data_dir",directory)
        object.__setattr__(self,"db_path",db)
        object.__setattr__(self,"dist",dist)
        object.__setattr__(self,"allowed_ids",frozenset(self.allowed_ids))
        object.__setattr__(self,"admin_ids",frozenset(self.admin_ids))

    @classmethod
    def from_env(cls):
        def required(name):
            value=os.environ.get(name,"").strip()
            if not value:
                _fail(name+" required")
            return value
        for name in ("FM_STAGING_WAVE_V2_ENABLED","FM_STAGING_TELEGRAM_POLLING",
                     "FM_STAGING_PRODUCTION_QUEUE","FM_STAGING_SYNTHETIC"):
            if os.environ.get(name,"0")!="0":
                _fail(name+" must be 0")
        # Validate all required values first (messages contain names, never values).
        origin=required("FM_STAGING_ORIGIN")
        connect_flag=os.environ.get("FM_STAGING_CONNECT_ENABLED","0")
        if connect_flag not in ("0","1"):
            _fail("FM_STAGING_CONNECT_ENABLED invalid")
        legal_flag=os.environ.get("FM_STAGING_LEGAL_ENABLED","0")
        if legal_flag not in ("0","1"):
            _fail("FM_STAGING_LEGAL_ENABLED invalid")
        terms_revision=os.environ.get("FM_STAGING_TERMS_REVISION","")
        privacy_revision=os.environ.get("FM_STAGING_PRIVACY_REVISION","")
        auth_mode=os.environ.get("FM_STAGING_AUTH_MODE","oidc").strip()
        if auth_mode not in ("oidc","bot"):
            _fail("FM_STAGING_AUTH_MODE invalid")
        client=required("FM_STAGING_CLIENT_ID") if auth_mode=="oidc" else ""
        secret=required("FM_STAGING_CLIENT_SECRET") if auth_mode=="oidc" else ""
        bot_username=required("FM_STAGING_BOT_USERNAME") if auth_mode=="bot" else ""
        bot_token=required("FM_STAGING_BOT_TOKEN") if auth_mode=="bot" else ""
        webhook_secret=required("FM_STAGING_WEBHOOK_SECRET") if auth_mode=="bot" else ""
        allowed=required("FM_STAGING_ALLOWED_IDS")
        directory=required("FM_STAGING_DATA_DIR")
        db=required("FM_STAGING_DB")
        build=os.environ.get("FM_STAGING_BUILD_SHA","").strip()
        if not build:
            version=ROOT/"BUILD_SHA"
            if version.resolve()==version and version.is_file() and version.stat().st_size<=128:
                build=version.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{40}",build):
            _fail("FM_STAGING_BUILD_SHA or immutable BUILD_SHA required")
        return cls(origin=origin,
                   client_id=client,
                   client_secret=secret,
                   auth_mode=auth_mode,bot_username=bot_username,bot_token=bot_token,
                   webhook_secret=webhook_secret,connect_enabled=connect_flag=="1",
                   allowed_ids=_ids(allowed),
                   admin_ids=_ids(os.environ.get("FM_STAGING_ADMIN_IDS","")),
                   data_dir=Path(directory),
                   db_path=Path(db),
                   build_sha=build,
                   dist=Path(os.environ.get("FM_STAGING_DIST",str(ROOT/"web"/"dist-staging"))),
                   legal_enabled=legal_flag=="1",terms_revision=terms_revision,privacy_revision=privacy_revision)

    @property
    def telegram(self):
        return Telegram(self.origin,self.client_id,self.client_secret)

    def verify_files(self):
        for suffix in ("","-wal","-shm","-journal"):
            _safe_file(Path(str(self.db_path)+suffix))
        marker=self.data_dir/_MARKER
        _safe_file(marker)
        if not marker.is_file() or marker.read_text(encoding="utf-8") != _MARKER_TEXT:
            _fail("dedicated staging marker absent")
        if not self.db_path.is_file():
            _fail("staging DB absent; run init-db explicitly")
        try:
            with closing(sqlite3.connect(self.db_path.as_uri()+"?mode=ro",uri=True)) as db:
                if db.execute("SELECT version FROM web_staging").fetchall()!=[(VERSION,)]:
                    _fail("invalid staging database marker")
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_synthetic'").fetchone():
                    _fail("synthetic database forbidden")
        except sqlite3.Error:
            _fail("staging database schema not initialized")
        return self.db_path

    def bind(self):
        path=self.verify_files()
        _bind(path)
        return path


def _bind(path):
    database.DB_PATH=str(path)
    database.CATALOG_DB_PATH=artist_catalog_store.CATALOG_DB_PATH=path


def initialize_stage(config):
    """Provision empty schema once, explicitly. Never touch an existing unmarked DB."""
    marker=config.data_dir/_MARKER
    if marker.exists():
        return config.bind()
    path=config.db_path
    # Prevent targeting any directory with pre-existing or unknown files.
    if any(config.data_dir.iterdir()):
        _fail("new data directory must be empty")
    for suffix in ("","-wal","-shm","-journal"):
        _safe_file(Path(str(path)+suffix))
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    os.close(fd)
    _bind(path)
    # systemd UMask=0077 on Linux; protect SQLite auxiliary files as well.
    previous=os.umask(0o077)
    try:
        asyncio.run(database.init_db())
        with connect(path) as db:
            db.executescript("""
                CREATE TABLE web_staging(version INTEGER NOT NULL CHECK(version=1));
                INSERT INTO web_staging VALUES(1);
                CREATE TABLE web_access(uid INTEGER PRIMARY KEY, blocked INTEGER NOT NULL DEFAULT 0,
                    tester INTEGER NOT NULL DEFAULT 0, admin INTEGER NOT NULL DEFAULT 0,
                    consent INTEGER NOT NULL DEFAULT 0, eq TEXT);
                CREATE TABLE web_login(state TEXT PRIMARY KEY, browser TEXT NOT NULL, nonce TEXT NOT NULL,
                    verifier TEXT NOT NULL, expiry INTEGER NOT NULL);
                CREATE TABLE web_sessions(hash TEXT PRIMARY KEY, sid TEXT UNIQUE NOT NULL, uid INTEGER NOT NULL,
                    expires INTEGER NOT NULL, created INTEGER NOT NULL, photo TEXT);
                CREATE INDEX web_owner ON web_sessions(uid, expires);
                CREATE TABLE IF NOT EXISTS beta_admission(telegram_id INTEGER PRIMARY KEY, requested_at REAL NOT NULL, admitted_at REAL);
            """)
        fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w",encoding="utf-8",newline="\n") as f:
            f.write(_MARKER_TEXT)
    finally:
        os.umask(previous)
    return config.bind()


def prepare_stage(config):
    return config.bind()


def create_staging(config, *, external=None, import_adapter=None, media_manifest=None, owner_media_manifest=None):
    if not isinstance(config,StagingConfig):
        _fail("explicit staging configuration required")
    path=prepare_stage(config)
    from web_stage.legal_acceptance import require_schema
    require_schema(path,config)
    marker=config.dist/"staging-build.json"
    try:
        index=config.dist/"index.html"
        assets=config.dist/"assets"
        if any(f.resolve()!=f for f in (marker,index,assets)) or not index.is_file() or not assets.is_dir() or marker.stat().st_size>256:
            _fail("verified staging frontend build missing")
        if json.loads(marker.read_text(encoding="utf-8"))!={"mode":"staging","version":1}:
            _fail("refusing non-staging frontend build")
    except (OSError,ValueError):
        _fail("verified staging frontend build missing")
    from web_stage.staging_music import StagingMusic
    staging_music=StagingMusic.load(path,media_manifest)
    from web_stage.owner_media import load_owner_media
    staging_music=load_owner_media(config,staging_music,owner_media_manifest)
    from web_stage.app import _compose
    return _compose(path,config.telegram,mode="staging",external=external,
                    staging=config,import_adapter=import_adapter,staging_music=staging_music,connect_enabled=config.connect_enabled)


def create_from_env():
    config=StagingConfig.from_env()
    manifest=os.environ.get("FM_STAGING_MEDIA_MANIFEST","").strip()
    owner_manifest=os.environ.get("FM_STAGING_OWNER_MEDIA_MANIFEST","").strip()
    if os.environ.get("FM_STAGING_EXTERNAL_ENABLED","0")!="0":
        _fail("external source must be wired with an explicitly authorized integration")
    import_manifest=os.environ.get("FM_STAGING_IMPORT_MANIFEST","").strip()
    import_adapter=None
    if import_manifest:
        config.verify_files()
        from web_stage.approved_import import ApprovedPlaylistSource
        import_adapter=ApprovedPlaylistSource.load(config.db_path,Path(import_manifest))
        if not import_adapter.playlists:
            import_adapter=None
    return create_staging(config,media_manifest=Path(manifest) if manifest else None,import_adapter=import_adapter,owner_media_manifest=Path(owner_manifest) if owner_manifest else None)


def set_plan(config,tid,plan,days=None):
    """Local operator command against the verified staging DB only."""
    from datetime import datetime,timedelta,timezone
    if type(tid) is not int or tid not in config.allowed_ids:
        _fail("Telegram identifier must be allowlisted")
    if plan=="premium" and type(days) is int and 1<=days<=365:
        until=(datetime.now(timezone.utc)+timedelta(days=days)).isoformat()
        active=1
    elif plan=="free" and days is None:
        until=None
        active=0
    else:
        _fail("premium requires duration of 1-365 days; free accepts no duration")
    with connect(prepare_stage(config)) as db:
        if db.execute("UPDATE users SET is_premium=?,premium_expires_at=? WHERE telegram_id=?",
                      (active,until,tid)).rowcount!=1:
            _fail("account must complete verified login first")


if __name__=="__main__":
    if sys.argv[1:] == ["init-db"]:
        initialize_stage(StagingConfig.from_env())
        print("Isolated staging database ready.")
    elif sys.argv[1:] == ["init-legal-acceptance"]:
        from web_stage.legal_acceptance import migrate
        # Running as -m defines a distinct __main__ class; use the canonical type.
        from web_stage.staging import StagingConfig as CanonicalStagingConfig
        migrate(CanonicalStagingConfig.from_env())
        print("Isolated staging legal acknowledgment schema ready.")
    elif len(sys.argv) in (4,5) and sys.argv[1]=="set-plan":
        try:
            identifier=int(sys.argv[2])
            days=int(sys.argv[4]) if len(sys.argv)==5 else None
        except ValueError:
            raise SystemExit("Invalid identifier or days.") from None
        set_plan(StagingConfig.from_env(),identifier,sys.argv[3],days)
        print("Isolated staging account plan updated.")
    else:
        raise SystemExit("Usage: python -m web_stage.staging init-db | init-legal-acceptance | set-plan TELEGRAM_ID free | set-plan TELEGRAM_ID premium DAYS")
