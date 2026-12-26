"""Synthetic account-merge rehearsal: distinct local UIDs, stable Telegram IDs."""
from contextlib import closing
import base64
import json
from pathlib import Path
import pytest
from web_stage.account_rehearsal import (Pair,create_pair,dry_run,apply,rollback,
    checksum,integrity,CanonicalAccounts,RehearsalError)

T1=891000000001
T2=891000000002
T3=891000000003
EQ=json.dumps({"enabled":True,"gains":[1,2,3,4,5],"presets":{}})

def album(name,aid):
    return base64.urlsafe_b64encode((name+"\0"+aid).encode()).decode().rstrip("=")

def recording(db,tid,key,version="original",title="Song",fingerprint=None):
    db.execute("INSERT INTO tracks VALUES(?,?,?,180,'approved')",(tid,title,"Artist"))
    db.execute("INSERT INTO web_catalog_recordings VALUES(?,?,?,?,?,?)",
        (tid,key,version,version,key+":"+version,fingerprint or key+":"+version))

@pytest.fixture
def pair(tmp_path):
    directory=tmp_path/"freedom-account-rehearsal-test"
    directory.mkdir(mode=0o700)
    pair=create_pair(directory)
    with closing(pair.open("bot",True)) as db:
        db.executemany("INSERT INTO users VALUES(?,?,?,?,?)",[(11,T1,"Canonical one",1,None),(12,T2,"Canonical two",0,None)])
        db.executemany("INSERT INTO web_access(uid,consent,eq) VALUES(?,?,?)",[(11,1,None),(12,1,EQ)])
        recording(db,101,"a",title="A");recording(db,102,"b",title="B");recording(db,103,"c",title="C")
        recording(db,104,"z",title="Z",fingerprint="canonical-version")
        db.execute("INSERT INTO artist_catalog_bindings VALUES('artist-key','Canonical Artist')")
        db.execute("INSERT INTO artist_catalog_albums VALUES('artist-key','album-key','Album')")
        db.execute("INSERT INTO web_dislikes VALUES(11,101,10)")
        db.execute("INSERT INTO likes VALUES(11,103)")
        db.execute("INSERT INTO user_playlists VALUES(7,11,'Mix',0)")
        db.execute("INSERT INTO playlist_tracks(playlist_id,track_id,position) VALUES(7,103,0)")
        db.execute("INSERT INTO user_playlists VALUES(8,11,'Identical',0)")
        db.execute("INSERT INTO playlist_tracks(playlist_id,track_id,position) VALUES(8,102,0)")
        db.execute("INSERT INTO track_listen_history VALUES(11,102,200)")
        db.commit()
    with closing(pair.open("web",True)) as db:
        db.executemany("INSERT INTO users VALUES(?,?,?,?,?)",
            [(91,T1,"Web one",0,None),(92,T2,"Web tries Premium",1,"2099-01-01"),(93,T3,"Missing user",0,None)])
        db.executemany("INSERT INTO web_access(uid,consent,eq) VALUES(?,?,?)",[(91,0,EQ),(92,0,None),(93,1,None)])
        recording(db,501,"a",title="A");recording(db,502,"b",title="B");recording(db,503,"c",title="C")
        recording(db,504,"unknown",title="Unknown")
        recording(db,505,"z",title="Z",fingerprint="different-version")
        db.execute("INSERT INTO artist_catalog_bindings VALUES('artist-key','Web Artist')")
        db.execute("INSERT INTO artist_catalog_albums VALUES('artist-key','album-key','Album')")
        db.executemany("INSERT INTO likes VALUES(?,?)",[(91,501),(91,502),(91,504),(91,505),(93,502)])
        db.executemany("INSERT INTO web_dislikes VALUES(?,?,?)",[(91,503,10),(92,502,10)])
        db.executemany("INSERT INTO user_playlists VALUES(?,?,?,0)",[(7,91,"Mix"),(8,91,"Identical"),(9,91,"Unmapped"),(10,91,"Other")])
        db.executemany("INSERT INTO playlist_tracks(playlist_id,track_id,position) VALUES(?,?,?)",
                       [(7,501,0),(7,502,1),(8,502,0),(9,504,0),(10,503,0)])
        db.execute("INSERT INTO web_playlist_meta VALUES(7,'web description','synthetic-private-cover',0)")
        db.executemany("INSERT INTO web_saved VALUES(?,?,?,10)",[(91,"artists","Web Artist"),(91,"albums",album("Web Artist","album-key"))])
        db.execute("INSERT INTO web_history_privacy VALUES(92,0)")
        db.executemany("INSERT INTO web_plays VALUES(?,?,?,?,?,?,?,?,?,?)",
            [(91,"local-play",502,100,150,20,180,0,0,"playlist"),(92,"privacy-off",502,110,120,5,180,0,0,"wave")])
        db.executemany("INSERT INTO track_listen_history VALUES(?,?,?)",[(91,502,150),(92,502,120)])
        db.commit()
    return pair


def state(pair,side):
    with closing(pair.open(side)) as db:
        return checksum(db)


def test_dry_run_no_writes_and_stable_uid(pair):
    before=(state(pair,"bot"),state(pair,"web"))
    plan=dry_run(pair)
    assert (plan.target_checksum,plan.source_checksum)==before
    assert (state(pair,"bot"),state(pair,"web"))==before
    assert plan.counts["matched_accounts"]==2
    assert plan.counts["missing_accounts"]==1
    assert plan.counts["premium_conflicts_canonical_wins"]==2
    assert plan.counts["reaction_conflicts"]==2
    assert plan.counts["unmapped_reactions"]==2
    assert plan.counts["playlist_adds"]==2 and plan.counts["playlist_links"]==1
    assert plan.counts["unmapped_playlists"]==1 and plan.counts["playlist_name_conflicts"]==1
    assert plan.counts["saved_adds"]==2 and plan.counts["covers_not_transferred"]==1
    assert plan.counts["history_opt_out"]==1 and plan.counts["history_adds"]==1
    adapter=CanonicalAccounts(pair)
    assert adapter.resolve(T1)["id"]==11
    assert adapter.resolve(91) is None
    assert adapter.resolve(T3) is None
    with pytest.raises(RehearsalError):adapter.resolve(True)
    assert adapter.entitlement(T1)["premium_active"]
    assert not adapter.entitlement(T2)["premium_active"]


def test_apply_conflicts_owner_history_and_repeat(pair):
    plan=dry_run(pair)
    result=apply(pair,plan)
    assert result.before==plan.target_checksum and result.source==state(pair,"web")
    assert result.after==state(pair,"bot") and result.after!=result.before
    with closing(pair.open("bot")) as db:
        assert integrity(db)
        assert [tuple(x) for x in db.execute("SELECT id,telegram_id,is_premium,premium_expires_at FROM users ORDER BY id")]==[(11,T1,1,None),(12,T2,0,None)]
        assert [tuple(x) for x in db.execute("SELECT user_id,track_id FROM likes ORDER BY track_id")]==[(11,102),(11,103)]
        assert [tuple(x) for x in db.execute("SELECT uid,tid FROM web_dislikes ORDER BY uid")]==[(11,101),(12,102)]
        rows=db.execute("SELECT id,user_id,title FROM user_playlists ORDER BY id").fetchall()
        assert [(r["user_id"],r["title"]) for r in rows]==[(11,"Mix"),(11,"Identical"),(11,"Mix (web)"),(11,"Other")]
        pid=rows[2]["id"];assert [x[0] for x in db.execute("SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position",(pid,))]==[101,102]
        meta=db.execute("SELECT description,cover FROM web_playlist_meta WHERE pid=?",(pid,)).fetchone()
        assert tuple(meta)==("web description",None)
        assert db.execute("SELECT count(*) FROM rehearsal_import_map WHERE source_telegram_id=?",(T1,)).fetchone()[0]==3
        assert {tuple(x) for x in db.execute("SELECT uid,kind,entity FROM web_saved")}=={
            (11,"artists","Canonical Artist"),(11,"albums",album("Canonical Artist","album-key"))}
        assert db.execute("SELECT count(*) FROM web_plays WHERE uid=11 AND tid=102").fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM web_plays WHERE uid=12").fetchone()[0]==0
        assert db.execute("SELECT enabled FROM web_history_privacy WHERE uid=12").fetchone()[0]==0
        assert db.execute("SELECT last_listened_at FROM track_listen_history WHERE user_id=11 AND track_id=102").fetchone()[0]==200
        assert db.execute("SELECT consent,eq FROM web_access WHERE uid=11").fetchone()[0]==0
        assert db.execute("SELECT eq FROM web_access WHERE uid=11").fetchone()[0]==EQ
    again=dry_run(pair)
    assert again.counts["operations"]==0 and again.counts["playlist_duplicates"]==3
    assert apply(pair,again).after==result.after


def test_checked_rollback_exact_checksums(pair):
    result=apply(pair,dry_run(pair))
    rollback(pair,result)
    assert state(pair,"bot")==result.before and state(pair,"web")==result.source
    with closing(pair.open("bot")) as db:assert integrity(db)


def test_failure_mid_transaction_no_partial_data(pair):
    plan=dry_run(pair)
    with pytest.raises(RehearsalError,match="injected"):
        apply(pair,plan,fail_after=3)
    assert state(pair,"bot")==plan.target_checksum and state(pair,"web")==plan.source_checksum
    with closing(pair.open("bot")) as db:
        assert db.execute("SELECT count(*) FROM rehearsal_import_map").fetchone()[0]==0 and integrity(db)


@pytest.mark.parametrize("side",["bot","web"])
def test_stale_plan_refuses_changed_database(pair,side):
    plan=dry_run(pair)
    with closing(pair.open(side,True)) as db:
        db.execute("UPDATE users SET username='changed during rehearsal'")
        db.commit()
    now=(state(pair,"bot"),state(pair,"web"))
    with pytest.raises(RehearsalError):apply(pair,plan)
    assert (state(pair,"bot"),state(pair,"web"))==now


def test_rollback_refuses_later_edit(pair):
    result=apply(pair,dry_run(pair))
    with closing(pair.open("bot",True)) as db:
        db.execute("UPDATE users SET username='later canonical edit'");db.commit()
    changed=state(pair,"bot")
    with pytest.raises(RehearsalError,match="checkpoint mismatch"):
        rollback(pair,result)
    assert state(pair,"bot")==changed


def test_unmarked_and_existing_directory_refused(pair,tmp_path):
    with pytest.raises(RehearsalError):create_pair(pair.directory)
    with pytest.raises(RehearsalError):Pair(tmp_path)
    with closing(pair.open("web",True)) as db:
        db.execute("UPDATE rehearsal_marker SET side='unknown'");db.commit()
    with pytest.raises(RehearsalError):dry_run(pair)
