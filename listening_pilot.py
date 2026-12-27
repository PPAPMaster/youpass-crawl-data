"""Listening pilot: capture one manually opened, authorized YouPass exercise.

Does not modify Reading progress. Captures response bodies, including audio that the
browser actually loads. Do not distribute copyrighted content without permission.
"""
import asyncio, hashlib, json, re, time
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import async_playwright
from capture import PROFILE, sanitize

ROOT=Path(__file__).resolve().parent
OUT=ROOT/"captured_listening"/("pilot_"+time.strftime("%Y%m%d_%H%M%S"))
HOSTS=("youpass.vn","e-learning.youpass.vn","api.youpass.vn")
AUDIO_TYPES=("audio/","application/octet-stream")
AUDIO_EXT=(".mp3",".m4a",".aac",".wav",".ogg",".opus")
MAX_AUDIO=120*1024*1024
MAX_JSON=12*1024*1024

def authorized(url):
    u=urlparse(url)
    h=(u.hostname or "").lower()
    return u.scheme=="https" and (h=="youpass.vn" or h.endswith(".youpass.vn"))

async def main():
    OUT.mkdir(parents=True,exist_ok=True)
    manifest={"responses":[],"audio":[],"notes":[]}
    tasks=set()
    async with async_playwright() as p:
        ctx=await p.chromium.launch_persistent_context(str(PROFILE),channel="chrome",headless=False)
        page=ctx.pages[0] if ctx.pages else await ctx.new_page()
        async def handle(r):
            try:
                if not authorized(r.url) or r.status!=200: return
                u=urlparse(r.url)
                typ=r.headers.get("content-type","").split(";")[0].lower()
                name=re.sub(r"[^A-Za-z0-9_-]","_",u.path.strip("/"))[-65:] or "root"
                is_audio=typ.startswith("audio/") or u.path.lower().endswith(AUDIO_EXT)
                is_json="json" in typ
                if not is_audio and not is_json:return
                length=int(r.headers.get("content-length","0") or 0)
                if length>(MAX_AUDIO if is_audio else MAX_JSON):return
                body=await r.body()
                if len(body)>(MAX_AUDIO if is_audio else MAX_JSON):return
                digest=hashlib.sha256(body).hexdigest()[:16]
                if is_audio:
                    ext=next((e for e in AUDIO_EXT if u.path.lower().endswith(e)), ".mp3" if "mpeg" in typ else ".bin")
                    target=OUT/f"audio_{name}_{digest}{ext}"
                    if not target.exists(): await asyncio.to_thread(target.write_bytes,body)
                    manifest["audio"].append({"file":target.name,"source_path":u.path,"bytes":len(body),"type":typ})
                    print("[AUDIO]",target.name,len(body),flush=True)
                else:
                    data=sanitize(json.loads(body))
                    target=OUT/f"json_{name}_{digest}.json"
                    if not target.exists():await asyncio.to_thread(target.write_text,json.dumps({"source_path":u.path,"data":data},ensure_ascii=False,indent=2),encoding="utf-8")
                    manifest["responses"].append({"file":target.name,"source_path":u.path})
                    print("[JSON]",target.name,flush=True)
            except Exception as e:
                print("[SKIP]",type(e).__name__,str(e)[:90],flush=True)
        def on_response(r):
            task=asyncio.create_task(handle(r))
            tasks.add(task);task.add_done_callback(tasks.discard)
        ctx.on("response",on_response)
        try:
            await page.goto("https://youpass.vn/luyen-thi/ielts/listening?quiz_type=quiz&status=unfinished",wait_until="domcontentloaded",timeout=45000)
            print("Open ONE FREE Listening exercise, choose Practice, play audio and reveal answers/transcript if available.")
            print("When finished, return here and press ENTER. Allow up to 90 seconds for audio to load.")
            await asyncio.to_thread(input,"Press ENTER to finish capture: ")
            if tasks:await asyncio.wait(tasks,timeout=90)
            manifest["notes"].append("Files reflect only responses observed in this pilot. Absence of audio/transcript does not prove the site lacks them.")
            (OUT/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding="utf-8")
            print("[PILOT COMPLETE]",OUT,"JSON",len(manifest["responses"]),"audio",len(manifest["audio"]),flush=True)
        finally:
            ctx.remove_listener("response",on_response)
            await ctx.close()

if __name__=="__main__":
    asyncio.run(main())
