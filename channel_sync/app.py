"""One-way channel relay. All externally visible sends require run --live."""
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import random
import re
import shutil
import signal
import sys
import threading
import time

LOG = logging.getLogger("channel-sync")
SOURCE_HANDLE = re.compile(r"[A-Za-z0-9_]{5,32}")
SUFFIX = re.compile(r"\.[a-zA-Z0-9]{1,8}")
MAX_VIDEO_BYTES = 250 * 1024**2
MEDIA_LIMIT = {"image":50*1024**2,"video":MAX_VIDEO_BYTES,"audio":256*1024**2,"file":4*1024**3}
DEFAULT_SUFFIX = {"image":".jpg","video":".mp4","audio":".ogg","file":".bin"}

class Skip(ValueError):
    """This content is not intended for the target."""

def known_source(update: dict, channel_id: int) -> bool:
    msg = update.get("channel_post") or update.get("edited_channel_post") or {}
    chat = msg.get("chat") or {}
    return chat.get("type") == "channel" and chat.get("id") == channel_id

def extract(messages: list[dict]) -> tuple[list[tuple[str,list[dict]]],list[tuple[str,str,str,int]]]:
    parts = []
    media = []
    for msg in sorted(messages, key=lambda x:x["message_id"]):
        if (msg.get("has_protected_content") or msg.get("forward_origin") or
                msg.get("has_media_spoiler") or "paid_media" in msg):
            raise ValueError("protected, paid or forwarded content")
        text = msg.get("text") or msg.get("caption")
        if text:
            parts.append((text, msg.get("entities") or msg.get("caption_entities") or []))
        unsupported = {"animation","video_note","sticker","poll","live_photo","contact","location","venue","dice","story","game","checklist","rich_message"}
        if unsupported.intersection(msg):
            raise ValueError("unsupported Telegram post type")
        if msg.get("photo"):
            kind = "image"
            item = max(msg["photo"], key=lambda p:(p.get("width",0)*p.get("height",0),p.get("file_size",0)))
        else:
            fields = (("video","video"),("audio","audio"),("voice","audio"),("document","file"))
            match = next(((k,msg[f]) for f,k in fields if msg.get(f)),None)
            if match is None:
                if text:
                    continue
                raise Skip("post has no supported content")
            kind,item = match
        if not item.get("file_id"):
            raise ValueError("attachment has no file ID")
        suffix = Path(item.get("file_name") or "").suffix
        suffix = suffix.lower() if SUFFIX.fullmatch(suffix) else DEFAULT_SUFFIX[kind]
        media.append((kind,item["file_id"],suffix,item.get("file_size") or 0))
    return parts,media

def source_link(messages: list[dict]) -> str | None:
    first = min(messages,key=lambda x:x["message_id"])
    name = (first.get("chat") or {}).get("username") or ""
    if SOURCE_HANDLE.fullmatch(name) and first["message_id"] > 0:
        return f"https://t.me/{name}/{first['message_id']}"
    return None

def rendered(messages: list[dict], target: str) -> tuple[str,list[tuple[str,str,str,int]]]:
    import html
    from .formatting import render
    parts,media = extract(messages)
    fmt = "max" if target=="max" else "plain"
    text = "\n\n".join(render(s,entities,fmt) for s,entities in parts)
    source = source_link(messages)
    if source and source not in text:
        link = f'<a href="{html.escape(source, quote=True)}">Оригинал в Telegram</a>' if target=="max" else f"Оригинал в Telegram: {source}"
        text = (text+"\n\n" if text else "")+link
    if target=="max":
        visible = html.unescape(re.sub(r"<[^>]*>","",text))
        if len(visible.encode("utf-16-le"))//2 > 4000 or len(text.encode("utf-16-le"))//2 > 4000:
            raise ValueError("MAX text exceeds conservative 4000 UTF-16-unit limit")
        if len(media)>12 or (any(m[0] in {"file","audio"} for m in media) and len(media)>1):
            raise ValueError("MAX attachment combination or count exceeds supported delivery")
    if target=="rutube":
        media = [m for m in media if m[0]=="video" or (m[0]=="file" and m[2] in {".mp4",".mov",".mkv",".webm",".avi"})]
        if not media:
            raise Skip("no video suitable for RUTUBE")
    return text,media

def handle(store, job, tg, max_api, data: Path, retries: int) -> None:
    from .maxapi import DeliveryError
    from .spool import export
    from .telegram import TelegramError
    jid,target = job["id"],job["target"]
    revision = job["revision"]
    # Re-download files after crash if needed; staged upload tokens survive a known retry.
    job_dir = data / "staging" / f"{jid}-{revision}"
    try:
        try:
            text,media = rendered(job["messages"],target)
        except Skip:
            store.finish(jid,"skipped",error="no applicable content")
            return
        except ValueError:
            store.finish(jid,"failed",error="post type, formatting or size requires editorial review")
            return
        if target == "max":
            max_api.check_channel()
            if job.get("remote_id"):
                max_api.check_post(job["remote_id"])
        job_dir.mkdir(parents=True,exist_ok=True)
        paths = []
        for i,(kind,file_id,suffix,known_size) in enumerate(media,1):
            cap = min(tg.max_bytes, MEDIA_LIMIT[kind]) if target=="max" else tg.max_bytes
            if known_size and known_size>cap:
                store.finish(jid,"failed",error="attachment exceeds target size limit")
                return
            path = job_dir / f"{i:03d}{suffix}"
            if not path.is_file():
                tg.download(file_id,path)
            if path.stat().st_size>cap:
                store.finish(jid,"failed",error="downloaded attachment exceeds target size limit")
                return
            paths.append(path)
        if target != "max":
            export(data/"export",target,f"{job['key']}:{jid}:{revision}",text,paths,source_url=source_link(job["messages"]))
            store.finish(jid,"manual")
        else:
            attachments = []
            for i,((kind,*_),path) in enumerate(zip(media,paths),1):
                cache = job_dir / f"{i:03d}.attachment.json"
                if cache.is_file():
                    attachment = json.loads(cache.read_text())
                else:
                    attachment = max_api.upload(kind,path)
                    partial = cache.with_suffix(".tmp")
                    partial.write_text(json.dumps(attachment))
                    os.replace(partial,cache)
                attachments.append(attachment)
            remote = job.get("remote_id")
            try:
                if remote:
                    mid = max_api.edit(remote,text,attachments)
                else:
                    mid = max_api.publish(text,attachments)
            finally:
                # Single dispatcher; MAX documents at most two post operations/s.
                time.sleep(0.55)
            store.finish(jid,"published",remote_id=mid)
        shutil.rmtree(job_dir,ignore_errors=True)
    except DeliveryError as exc:
        _delivery_failure(store,job,retries,exc.kind,exc.retry_after,"MAX delivery error")
    except TelegramError as exc:
        code = getattr(exc,"code",None)
        kind = "blocked" if code in {401,403} else "failed" if code in {400,413} else "retry"
        _delivery_failure(store,job,retries,kind,getattr(exc,"retry_after",None),str(exc))
    except OSError:
        # The job might already be visible externally. Never infer that it is safe to retry.
        store.finish(jid,"unknown",error="local I/O error; verify destination before retry")
    except Exception:
        store.finish(jid,"unknown",error="unexpected delivery error; verify destination before retry")
        LOG.error("delivery processing failed job=%s target=%s",jid,target)

def _delivery_failure(store,job,limit,kind,delay,message):
    if kind=="retry":
        if job["attempts"]>=limit:
            store.finish(job["id"],"failed",error=message+"; retry budget exhausted")
            return
        wait = max(delay or 0,min(900,2**min(10,job["attempts"])+random.random()))
        store.finish(job["id"],"pending",retry_at=time.time()+wait,error=message)
    else:
        store.finish(job["id"],kind if kind in {"failed","blocked","unknown"} else "unknown",error=message)

def secret(name: str) -> str:
    path = os.environ.get(name+"_FILE")
    value = Path(path).read_text().strip() if path else os.environ.get(name,"").strip()
    if not value:
        raise ValueError(f"{name}_FILE or {name} is required")
    return value

def targets_from_env() -> list[str]:
    val = list(dict.fromkeys(x.strip() for x in os.environ.get("SYNC_TARGETS","max,vk,rutube").split(",") if x.strip()))
    if not val or set(val)-{"max","vk","rutube"}:
        raise ValueError("SYNC_TARGETS must contain only max,vk,rutube; Dzen is external")
    return val

def run(data: Path) -> int:
    from .maxapi import MaxAPI
    from .store import Store
    from .telegram import Telegram, TelegramError
    targets = targets_from_env()
    source = int(os.environ.get("TG_CHANNEL_ID","0"))
    if source >= 0:
        raise ValueError("TG_CHANNEL_ID must be the configured negative numeric channel ID")
    local = os.environ.get("TG_LOCAL_ROOT")
    cap = int(os.environ.get("MEDIA_MAX_BYTES",str(512*1024**2)))
    if cap<=0:
        raise ValueError("MEDIA_MAX_BYTES must be positive")
    token = secret("TG_BOT_TOKEN")
    tg = Telegram(token,api_base=os.environ.get("TG_API_BASE","https://api.telegram.org"),local_root=Path(local) if local else None,max_bytes=cap)
    # Tie a cursor and delivery history to one source/bot and MAX destination.
    import hashlib
    max_id = int(os.environ.get("MAX_CHAT_ID","0")) if "max" in targets else 0
    if "max" in targets and not max_id:
        raise ValueError("MAX_CHAT_ID is required when max is enabled")
    max_api = MaxAPI(secret("MAX_BOT_TOKEN"),max_id) if "max" in targets else None
    data.mkdir(mode=0o700,parents=True,exist_ok=True)
    stop = threading.Event()
    with (data/".relay.lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another relay owns this data directory") from exc
        identity = data/"identity.json"
        current = {"source":source,"bot":hashlib.sha256(token.split(":")[0].encode()).hexdigest(),"max_id":max_id,"targets":sorted(targets)}
        if not identity.is_file() and (data/"sync.sqlite3").exists():
            raise ValueError("existing database lacks its identity file; restore the entire state volume")
        if identity.is_file() and json.loads(identity.read_text())!=current:
            raise ValueError("source, bot or target changed: use a separate data directory or explicit migration")
        try:
            tg.check_no_webhook()
        except TelegramError as exc:
            raise ValueError(f"Telegram preflight: {exc}") from None
        if not identity.is_file():
            tmp = identity.with_suffix(".tmp")
            tmp.write_text(json.dumps(current))
            os.replace(tmp,identity)
        store = Store(data/"sync.sqlite3")
        recovered = store.recover()
        if recovered:
            LOG.warning("interrupted jobs parked for operator review: %s",recovered)
        for sig in (signal.SIGTERM,signal.SIGINT):
            signal.signal(sig,lambda *_:stop.set())

        def ingest():
            try:
                inbox = Store(data/"sync.sqlite3")
                consecutive = 0
                while not stop.is_set():
                    try:
                        updates = tg.updates(inbox.offset(now=time.time()))
                        inbox.ingest(updates,source,targets,now=time.time())
                        last_poll = data/"last-poll"
                        last_poll.touch()
                        consecutive=0
                    except TelegramError as err:
                        code = getattr(err,"code",None)
                        if code in {401,403,409}:
                            LOG.error("Telegram polling stopped: authorization error or competing poller/webhook")
                            stop.set()
                            return
                        consecutive+=1
                        delay = max(getattr(err,"retry_after",None) or 0,min(60,2**min(6,consecutive)))
                        LOG.warning("Telegram poll failed; retry in %ss",delay)
                        stop.wait(delay)
            except Exception:
                LOG.error("ingest stopped; cursor remains durable")
                stop.set()

        thread = threading.Thread(target=ingest,name="telegram-poll",daemon=True)
        thread.start()
        LOG.info("relay started")
        while not stop.is_set():
            job=store.claim(now=time.time())
            if not job:
                stop.wait(0.5)
            else:
                handle(store,job,tg,max_api,data,limit_from_env())
        thread.join(timeout=40)
        return 0

def limit_from_env() -> int:
    n=int(os.environ.get("SYNC_RETRY_LIMIT","8"))
    if not 1<=n<=30:
        raise ValueError("SYNC_RETRY_LIMIT must be 1..30")
    return n

def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser=argparse.ArgumentParser(prog="channel-sync")
    parser.add_argument("--data",type=Path,default=Path(os.environ.get("SYNC_DATA","data")))
    subs=parser.add_subparsers(dest="action",required=True)
    live=subs.add_parser("run")
    live.add_argument("--live",action="store_true",required=True,help="enable network delivery")
    preview=subs.add_parser("preview")
    preview.add_argument("fixture",type=Path)
    preview.add_argument("--target",choices=("max","vk","rutube"),required=True)
    status=subs.add_parser("status")
    status.add_argument("--jobs",choices=("pending","running","published","manual","skipped","failed","blocked","unknown"))
    resolve=subs.add_parser("resolve")
    resolve.add_argument("job_id",type=int)
    resolve.add_argument("outcome",choices=("retry","published","skipped"))
    resolve.add_argument("--remote-id")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    args=parser.parse_args(argv)
    try:
        if args.action=="run":
            limit_from_env()
            return run(args.data)
        if args.action=="preview":
            raw=json.loads(args.fixture.read_text())
            src=raw if isinstance(raw,list) else [raw]
            msgs=[x.get("channel_post") or x.get("edited_channel_post") or x for x in src]
            text,media=rendered(msgs,args.target)
            print(json.dumps({"text":text,"media":[{"kind":m[0],"ext":m[2],"bytes":m[3]} for m in media]},ensure_ascii=False,indent=2))
            return 0
        from .store import Store
        path=args.data/"sync.sqlite3"
        if not path.is_file():
            raise ValueError("database not initialized")
        store=Store(path)
        if args.action=="resolve":
            if args.outcome == "published":
                from .maxapi import MaxAPI, DeliveryError
                identity=json.loads((args.data/"identity.json").read_text())
                job=next((j for j in store.jobs() if j["id"]==args.job_id),None)
                if job is None or job["target"]!="max" or not args.remote_id or not identity["max_id"]:
                    raise ValueError("published resolution requires a MAX job and its real post ID")
                try:
                    api=MaxAPI(secret("MAX_BOT_TOKEN"),identity["max_id"])
                    api.check_post(args.remote_id)
                except DeliveryError:
                    raise ValueError("MAX could not verify that post in the configured channel") from None
            store.resolve(args.job_id,args.outcome,args.remote_id)
        else:
            result = store.jobs(args.jobs) if args.jobs else {
                "jobs":store.stats(),
                "last_poll_unix":(args.data/"last-poll").stat().st_mtime if (args.data/"last-poll").exists() else None,
            }
            print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except (ValueError,OSError) as exc:
        # OSError can embed paths and provider errors can embed request info.
        LOG.error("%s", str(exc) if isinstance(exc,ValueError) else "local I/O or configuration error")
        return 1
    except Exception:
        LOG.error("relay or command failed; check configuration and provider access")
        return 1

if __name__=="__main__":
    sys.exit(main())
