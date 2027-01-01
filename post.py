"""Posts due reels from the `media` branch to Instagram (official API)."""
import base64, json, os, shutil, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

REPO = os.environ["GITHUB_REPOSITORY"]
GH = os.environ.get("GITHUB_API_URL", "https://api.github.com")
IG = os.environ.get("IG_API_URL", "https://graph.instagram.com/v25.0")
RAW = "https://raw.githubusercontent.com"
BRANCH = "media"
PER_RUN = 2          # reels per account per run
MAX_TRIES = 3
POLL = float(os.environ.get("POLL_SECONDS", "10"))
now = lambda: datetime.now(timezone.utc)
iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
parse = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))


class ApiError(Exception):
    def __init__(self, status, body):
        self.status = status
        err = body.get("error", {}) if isinstance(body, dict) else {}
        err = err if isinstance(err, dict) else {}
        self.code, self.subcode = err.get("code"), err.get("error_subcode")
        self.text = err.get("error_user_msg") or err.get("message") or str(body)[:300]
        super().__init__(f"{status}: {self.text}")


def http(method, url, headers=None, data=None, raw=False, timeout=300):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            b = r.read()
    except urllib.error.HTTPError as e:
        b = e.read()
        try:
            body = json.loads(b)
        except ValueError:
            body = b.decode("utf-8", "replace")
        raise ApiError(e.code, body) from None
    return b if raw else (json.loads(b) if b else {})


# ---------- GitHub ----------
def gh(method, path, body=None, raw=False):
    h = {"Authorization": "Bearer " + os.environ["GH_TOKEN"], "User-Agent": "reel-poster",
         "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json"}
    return http(method, f"{GH}/repos/{REPO}/{path}", h,
                json.dumps(body).encode() if body is not None else None, raw)


def tree():
    try:
        t = gh("GET", f"git/trees/{BRANCH}?recursive=1")
    except ApiError as e:
        if e.status in (404, 409):
            return {}
        raise
    return {x["path"]: x["sha"] for x in t["tree"] if x["type"] == "blob"}


def read(path, sha):
    return gh("GET", f"git/blobs/{sha}", raw=True)


def current_sha(path):
    try:
        return gh("GET", f"contents/{urllib.parse.quote(path)}?ref={BRANCH}")["sha"]
    except ApiError as e:
        if e.status == 404:
            return None
        raise


def change(path, obj=None):
    """Write JSON, or delete when obj is None. Retries when the page writes at the same time."""
    for i in range(6):
        sha = current_sha(path)
        body = {"message": "poster", "branch": BRANCH}
        if sha:
            body["sha"] = sha
        try:
            if obj is None:
                if sha:
                    gh("DELETE", f"contents/{urllib.parse.quote(path)}", body)
                return
            body["content"] = base64.b64encode(json.dumps(obj, ensure_ascii=False, indent=1).encode()).decode()
            gh("PUT", f"contents/{urllib.parse.quote(path)}", body)
            return
        except ApiError as e:
            if e.status not in (409, 422, 500, 502, 503) or i == 5:
                raise
            time.sleep(1 + i)


def compact():
    """Drop old video history once a day so the repo stays small."""
    ref = gh("GET", f"git/ref/heads/{BRANCH}")["object"]["sha"]
    c = gh("GET", f"git/commits/{ref}")
    if not c["parents"]:
        return
    n = gh("POST", "git/commits", {"message": "compact", "tree": c["tree"]["sha"], "parents": []})
    if gh("GET", f"git/ref/heads/{BRANCH}")["object"]["sha"] == ref:
        gh("PATCH", f"git/refs/heads/{BRANCH}", {"sha": n["sha"], "force": True})


# ---------- Instagram ----------
def ig(method, path, token, **params):
    url = f"{IG}/{path}"
    h = {"Authorization": "Bearer " + token}
    if method == "GET":
        return http("GET", url + "?" + urllib.parse.urlencode(params), h)
    return http("POST", url, h, urllib.parse.urlencode(params).encode())


def fit(src):
    """Instagram's API rejects video wider than 1920px, so 4K reels become 1080x1920."""
    if not shutil.which("ffmpeg"):
        subprocess.run("sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg", shell=True, check=True,
                       stdout=subprocess.DEVNULL)
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,codec_name,pix_fmt", "-of", "json", src], capture_output=True, text=True, check=True)
    s = json.loads(p.stdout)["streams"][0]
    if s["width"] <= 1920 and s["codec_name"] == "h264" and s.get("pix_fmt") == "yuv420p":
        return src
    out = src + ".fit.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vf", "scale='min(1080,iw)':-2:flags=lanczos",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-maxrate", "20M", "-bufsize", "30M",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                    "-movflags", "+faststart", out], check=True)
    return out


def container(uid, token, item, file, public_url):
    p = {"media_type": "REELS", "caption": item.get("caption", "")}
    if item.get("trial", True):
        p["trial_params"] = json.dumps({"graduation_strategy": "SS_PERFORMANCE" if item.get("auto", True) else "MANUAL"})
    try:
        c = ig("POST", f"{uid}/media", token, upload_type="resumable", **p)
        data = open(file, "rb").read()
        http("POST", c["uri"], {"Authorization": "OAuth " + token, "offset": "0", "file_size": str(len(data)),
                                "Content-Type": "application/octet-stream"}, data, timeout=600)
        cid = c["id"]
    except ApiError as e:
        if kind(e) != "item" or e.code == 190:
            raise
        print("direct upload failed, using public link:", e)
        cid = ig("POST", f"{uid}/media", token, video_url=public_url, **p)["id"]
    for _ in range(60):
        s = ig("GET", cid, token, fields="status_code,status")
        if s.get("status_code") == "FINISHED":
            return cid
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise ApiError(400, {"error": {"message": "Instagram video process nahi kar paya: " + str(s.get("status"))}})
        time.sleep(POLL)
    raise ApiError(400, {"error": {"message": "Instagram ne video process karne mein zyada time liya"}})


def kind(e):
    t = e.text.lower()
    if e.code == 190:
        return "token"
    if "follower requirement" in t or "not enough followers" in t:
        return "followers"
    if ("maximum number" in t or "too many" in t or "limit" in t and "reach" in t or "restrict" in t or "spam" in t
            or "blocked" in t or e.code in (4, 9, 17, 32, 368, 613) or e.subcode in (2207042, 2207051, 2207050)):
        return "limit"
    return "item"


# ---------- main ----------
def main():
    files = tree()
    status = json.loads(read("status.json", files["status.json"])) if "status.json" in files else {}
    before = json.dumps(status, sort_keys=True)
    accs, log = status.setdefault("accounts", {}), status.setdefault("log", [])
    bad = False
    for a in json.load(open("accounts.json")):
        st = accs.setdefault(a["id"], {})
        prefix = f"queue/{a['id']}/"
        jobs = [p for p in sorted(files) if p.startswith(prefix) and p.endswith(".json")]
        # Names start with the due time (20270101T0930Z-xxxx), so only due ones are opened.
        due = [p for p in jobs if p[len(prefix):len(prefix) + 14] <= now().strftime("%Y%m%dT%H%MZ")]
        token = (os.environ.get(a["secret"]) or "").strip()
        st["connected"] = bool(token)
        if not due or not token:
            continue
        if st.get("paused_until") and parse(st["paused_until"]) > now():
            continue
        st.pop("paused_until", None)
        try:
            me = ig("GET", "me", token, fields="user_id,username")
            if a.get("username") and me["username"].lower() != a["username"].lower():
                st["error"] = f"Galat token: ye @{me['username']} ka hai"
                bad = True
                continue
            st["username"] = me["username"]
            st.pop("error", None)
        except ApiError as e:
            st["error"] = "Token expire ya galat hai, nayi banao" if kind(e) == "token" else e.text
            bad = True
            continue
        done = 0
        for path in due:
            if done >= PER_RUN:
                break
            item = json.loads(read(path, files[path]))
            if item.get("status") in ("failed", "check"):
                continue
            video = path[:-5] + ".mp4"
            if item.get("status") == "publishing":
                item.update(status="check", error="Beech mein ruk gaya. Instagram par dekho, post hui ya nahi.")
                change(path, item)
                continue
            if video not in files:
                item.update(status="failed", error="Video file nahi mili")
                change(path, item)
                continue
            done += 1
            sent = False
            try:
                with tempfile.TemporaryDirectory() as d:
                    f = os.path.join(d, "v.mp4")
                    open(f, "wb").write(read(video, files[video]))
                    cid = container(me["user_id"], token, item, fit(f),
                                    f"{RAW}/{REPO}/{BRANCH}/{urllib.parse.quote(video)}")
                item["status"] = "publishing"      # guards against posting the same reel twice
                change(path, item)
                sent = True
                mid = ig("POST", f"{me['user_id']}/media_publish", token, creation_id=cid)["id"]
            except ApiError as e:
                k = kind(e)
                print(a["id"], path, k, e)
                if sent and (e.status >= 500):
                    item.update(status="check", error="Pakka nahi ki post hui. Instagram par dekho.")
                    change(path, item)
                    continue
                if k in ("limit", "followers"):
                    st["paused_until"] = iso(now() + timedelta(hours=24))
                    st["error"] = e.text
                    item.pop("status", None)
                    change(path, item)
                    break
                if k == "token":
                    st["error"] = "Token expire ya galat hai, nayi banao"
                    item.pop("status", None)
                    change(path, item)
                    bad = True
                    break
                item["tries"] = item.get("tries", 0) + 1
                item["error"] = e.text
                item["status"] = "failed" if item["tries"] >= MAX_TRIES else "retry"
                change(path, item)
                continue
            except Exception as e:                 # network cut, broken video, etc.
                print(a["id"], path, repr(e))
                item["tries"] = item.get("tries", 0) + 1
                item["error"] = "Pakka nahi ki post hui. Instagram par dekho." if sent else str(e)[:200]
                item["status"] = "check" if sent else ("failed" if item["tries"] >= MAX_TRIES else "retry")
                change(path, item)
                continue
            print(a["id"], "posted", mid)
            log.insert(0, {"account": a["id"], "name": item.get("name", ""), "at": iso(now()), "id": mid,
                           "trial": item.get("trial", True), "hash": item.get("hash", "")})
            del log[1000:]
            change(path)
            change(video)
            change("status.json", status)
    if files and now().hour >= 21 and status.get("compacted") != now().strftime("%Y-%m-%d"):
        status["compacted"] = now().strftime("%Y-%m-%d")
        change("status.json", status)
        compact()
    elif files and json.dumps(status, sort_keys=True) != before:
        change("status.json", status)
    if bad:
        sys.exit("Ek account ka token theek karna hai. Upar ka message dekho.")   # GitHub emails the owner


if __name__ == "__main__":
    main()
