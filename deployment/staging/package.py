"""Build the allowlisted immutable runtime bundle after a verified local commit.
No .git, database, caches, audio, production/env files or external deployments.
Usage python deployment/staging/package.py
"""
from pathlib import Path
import hashlib
import io
import re
import subprocess
import tarfile
import time

ROOT=Path(__file__).resolve().parents[2]
def git(*args):
    return subprocess.check_output(["git",*args],cwd=ROOT).decode().strip()
def main():
    if git("status","--porcelain","--","backend","web_stage","web","deployment/staging"):
        raise SystemExit("commit and review the local release before packaging")
    commit=git("rev-parse","HEAD")
    branch=git("branch","--show-current")
    if branch not in {"codex/freedom-web-stage4","codex/freedom-web-stage5","codex/freedom-web-stage6"} or not re.fullmatch(r"[a-f0-9]{40}",commit):
        raise SystemExit("unexpected release branch")
    dist=ROOT/"web"/"dist-staging"
    if not (dist/"index.html").is_file() or not (dist/"assets").is_dir():
        raise SystemExit("build verified frontend first")
    source=git("ls-files","backend","web_stage","deployment/staging").splitlines()
    source=[p for p in source if re.fullmatch(r"(?:backend|web_stage)/[A-Za-z0-9_./-]+\.(?:py|json|txt)|deployment/staging/[A-Za-z0-9_./-]+\.(?:py|example)",p)]
    # Local-only Wave V2 core and synthetic rehearsal are never shipped.
    source=[p for p in source if not p.startswith("web_stage/wave_v2_local") and p not in {"web_stage/account_rehearsal.py","deployment/staging/original_test_music.py"}]
    # A release archive may never include hidden paths, secret files, media or symlinks.
    files={p:ROOT/p for p in source}
    for path in dist.rglob("*"):
        if path.is_file():
            rel=path.relative_to(ROOT).as_posix()
            if path.suffix not in {".html",".js",".css",".png",".jpg",".webp",".svg",".webmanifest",".ico",".woff2",".json",".txt"}:
                raise SystemExit("unexpected frontend file: "+rel)
            files[rel]=path
    outdir=ROOT/("."+branch.rsplit("/",1)[1].replace("freedom-web-","")+"-release")
    outdir.mkdir(exist_ok=True)
    target=outdir/(commit+".tar.gz")
    with tarfile.open(target,"w:gz",compresslevel=6) as archive:
        for rel,path in sorted(files.items()):
            if path.resolve()!=path or not path.is_file() or any(x.startswith(".") for x in Path(rel).parts):
                raise SystemExit("unsafe source: "+rel)
            if path.stat().st_size>30_000_000:
                raise SystemExit("unexpected file size: "+rel)
            if path.suffix in {".py",".js",".html",".json",".txt",".example"}:
                raw=path.read_bytes()
                if re.search(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|[0-9]{7,12}:[A-Za-z0-9_-]{30,}",raw):
                    raise SystemExit("possible embedded credential: "+rel)
            info=archive.gettarinfo(str(path),rel)
            info.uid=info.gid=0;info.uname=info.gname="root";info.mode=0o644
            with path.open("rb") as f:archive.addfile(info,f)
        raw=(commit+"\n").encode()
        info=tarfile.TarInfo("BUILD_SHA");info.size=len(raw);info.mode=0o644;info.mtime=int(time.time())
        archive.addfile(info,io.BytesIO(raw))
    with target.open("rb") as f:digest=hashlib.file_digest(f,"sha256").hexdigest()
    print(target,digest,len(files)+1)
if __name__=="__main__":
    main()
