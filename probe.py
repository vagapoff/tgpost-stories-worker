import json, os, re, subprocess, sys, time, urllib.request, urllib.parse, http.cookiejar
url = sys.argv[1]
m = re.search(r"/(?:reel|reels|p)/([A-Za-z0-9_-]+)", url)
sc = m.group(1)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
res = {}
def ok_file(p):
    return os.path.exists(p) and os.path.getsize(p) > 100000
def fetch(u, data=None, headers=None, opener=None):
    req = urllib.request.Request(u, data=data, headers={"User-Agent": UA, **(headers or {})})
    o = opener or urllib.request.build_opener()
    with o.open(req, timeout=30) as r:
        return r.status, r.read()
def dl(u, p):
    st, b = fetch(u)
    open(p, "wb").write(b)
    return len(b)
# A: yt-dlp
t = time.time()
r = subprocess.run(["yt-dlp", "-q", "--no-warnings", "-f", "b[ext=mp4]/bv*+ba/b", "--merge-output-format", "mp4", "-o", "a.mp4", url], capture_output=True, text=True)
res["A_ytdlp"] = {"ok": ok_file("a.mp4"), "sec": round(time.time()-t,1), "err": (r.stderr or "")[-300:]}
# A2: yt-dlp with impersonate
t = time.time()
r = subprocess.run(["yt-dlp", "-q", "--no-warnings", "--impersonate", "chrome", "-o", "a2.mp4", url], capture_output=True, text=True)
res["A2_ytdlp_imp"] = {"ok": ok_file("a2.mp4"), "sec": round(time.time()-t,1), "err": (r.stderr or "")[-300:]}
# B: GraphQL anonymous
try:
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    fetch("https://www.instagram.com/", opener=op)
    csrf = next((c.value for c in cj if c.name == "csrftoken"), "")
    body = urllib.parse.urlencode({"doc_id": "8845758582119845", "variables": json.dumps({"shortcode": sc})}).encode()
    st, b = fetch("https://www.instagram.com/graphql/query", data=body, opener=op, headers={"X-CSRFToken": csrf, "X-IG-App-ID": "936619743392459", "Content-Type": "application/x-www-form-urlencoded", "Referer": url})
    j = json.loads(b)
    media = (j.get("data") or {}).get("xdt_shortcode_media") or {}
    vu = media.get("video_url")
    res["B_graphql"] = {"csrf": bool(csrf), "video_url": bool(vu)}
    if vu:
        res["B_graphql"]["bytes"] = dl(vu, "b.mp4")
    else:
        res["B_graphql"]["body"] = b[:200].decode("utf-8", "ignore")
except Exception as e:
    res["B_graphql"] = {"err": str(e)[:300]}
# C: embed page
try:
    st, b = fetch(f"https://www.instagram.com/reel/{sc}/embed/captioned/")
    s = b.decode("utf-8", "ignore")
    mm = re.search(r'video_url\\?"\s*:\s*\\?"([^"\\]+(?:\\.[^"\\]*)*)', s)
    res["C_embed"] = {"status": st, "len": len(s), "has_video_url": bool(mm)}
    if mm:
        vu = json.loads('"' + mm.group(1).replace('\\/', '/') + '"')
        vu = vu.replace("\\u0026", "&")
        res["C_embed"]["bytes"] = dl(vu, "c.mp4")
except Exception as e:
    res["C_embed"] = {"err": str(e)[:300]}
for f in ["a.mp4", "a2.mp4", "b.mp4", "c.mp4"]:
    if ok_file(f):
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height:format=duration", "-of", "compact", f], capture_output=True, text=True)
        res["probe_" + f] = p.stdout.strip().replace("\n", " ; ")
print("RESULT " + json.dumps(res, ensure_ascii=False))
