#!/usr/bin/env python3
"""微信 ClawBot / iLink 桥客户端。

基于 iLink 协议自研实现。

外联域名仅：ilinkai.weixin.qq.com（及登录后服务端返回的 baseurl/redirect_host，
均为腾讯 iLink 域名）、novac2c.cdn.weixin.qq.com（媒体 CDN）。

用法：
  ilink_own.py qrcode            获取绑定二维码，保存 bind-qr.png 与 data/qr_state.json
  ilink_own.py login [秒数]      轮询扫码状态，confirmed 后保存 data/session.json (0o600)
  ilink_own.py poll              长轮询收消息，落 data/inbox.jsonl（pending），白名单只认主人
  ilink_own.py send --text "..." [--to <user_id>] [--context-token <t>]   发文本（默认发主人）
  ilink_own.py typing [--off]    设置/取消「正在输入」
  ilink_own.py health            检查 session 与配置（不打印凭证）
"""
import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SESSION_FILE = DATA / "session.json"
QR_STATE_FILE = DATA / "qr_state.json"
INBOX_FILE = DATA / "inbox.jsonl"
CURSOR_FILE = DATA / "cursor.json"
SEEN_FILE = DATA / "seen_ids.json"
INBOX_MAX_BYTES = 5 * 1024 * 1024
SEEN_MAX = 2000
TEXT_CHUNK = 1500
LOG_FILE = DATA / "gateway.log"
ATTACH_DIR = DATA / "attachments"

DEFAULT_BASE = "https://ilinkai.weixin.qq.com"
CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"
# channel_version 前三段为协议版本，自有版本放后缀
CHANNEL_VERSION = "3.0.1/wechat-ilink-bridge-1.0"
BOT_AGENT = "wechat-ilink-bridge/1.0"
CLIENT_VERSION = str((3 << 16) | (0 << 8) | 1)  # 0x00MMNNPP


def log(msg: str) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}\n"
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line)


def base_info() -> dict:
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def app_headers() -> dict:
    return {
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": CLIENT_VERSION,
    }


def auth_headers(token: str | None) -> dict:
    h = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": base64.b64encode(
            str(secrets.randbits(32)).encode()
        ).decode(),
        **app_headers(),
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def http_json(method: str, url: str, headers: dict, body: dict | None,
              timeout: float = 40) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode()) if raw else {}


def save_private_json(path: Path, obj: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


def load_session() -> dict:
    if not SESSION_FILE.exists():
        sys.exit("no session; run qrcode + login first")
    return json.loads(SESSION_FILE.read_text(encoding="utf-8"))


def api_base(session: dict | None = None) -> str:
    if session and session.get("baseurl"):
        return session["baseurl"].rstrip("/")
    return DEFAULT_BASE


def bot_post(session: dict, path: str, body: dict, timeout: float = 40) -> dict:
    body = {**body, "base_info": base_info()}
    return http_json("POST", api_base(session) + path,
                     auth_headers(session["bot_token"]), body, timeout)


# ---------------- 登录 ----------------

def fetch_qrcode() -> dict:
    """POST get_bot_qrcode?bot_type=3，本人绑定，body 只有 local_token_list。"""
    resp = http_json(
        "POST", f"{DEFAULT_BASE}/ilink/bot/get_bot_qrcode?bot_type=3",
        auth_headers(None), {"local_token_list": []}, timeout=20)
    if not resp.get("qrcode"):
        raise RuntimeError(f"get_bot_qrcode failed: {resp}")
    return resp


def cmd_qrcode(_args) -> None:
    resp = fetch_qrcode()
    content = resp.get("qrcode_img_content") or resp["qrcode"]
    save_private_json(QR_STATE_FILE, {
        "qrcode": resp["qrcode"],
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    })
    try:
        import qrcode as qrcode_lib
        img = qrcode_lib.make(content)
        img.save(ROOT / "bind-qr.png")
        print(f"QR_SAVED {ROOT / 'bind-qr.png'}")
    except ImportError:
        print(f"QR_CONTENT {content}")
    log("qrcode fetched")


def cmd_login(args) -> None:
    state = json.loads(QR_STATE_FILE.read_text(encoding="utf-8"))
    qrcode_val = state["qrcode"]
    base = DEFAULT_BASE
    deadline = time.time() + args.seconds
    refreshes = 0
    verify_code = None
    while time.time() < deadline:
        params = {"qrcode": qrcode_val}
        if verify_code:
            params["verify_code"] = verify_code
        url = f"{base}/ilink/bot/get_qrcode_status?" + urllib.parse.urlencode(params)
        try:
            resp = http_json("GET", url, app_headers(), None, timeout=40)
        except Exception as e:  # 超时/网络错误按 wait 继续
            log(f"login poll error: {e}")
            time.sleep(2)
            continue
        status = resp.get("status", "wait")
        log(f"login status={status}")
        if status == "confirmed":
            session = {
                "bot_token": resp["bot_token"],
                "ilink_bot_id": resp.get("ilink_bot_id", ""),
                "baseurl": resp.get("baseurl") or DEFAULT_BASE,
                "owner_user_id": resp.get("ilink_user_id", ""),
                "saved_at": datetime.now(timezone.utc).isoformat(),
            }
            save_private_json(SESSION_FILE, session)
            QR_STATE_FILE.unlink(missing_ok=True)
            print("LOGIN_OK")
            return
        if status == "scaned_but_redirect" and resp.get("redirect_host"):
            base = f"https://{resp['redirect_host']}"
        elif status == "binded_redirect":
            print("ALREADY_BOUND")
            return
        elif "need_verifycode" in status:
            # 手机上显示数字时，由操作者写入 data/verify_code.txt
            pin_file = DATA / "verify_code.txt"
            print("NEED_VERIFYCODE write PIN to data/verify_code.txt", flush=True)
            for _ in range(120):
                if pin_file.exists():
                    verify_code = pin_file.read_text().strip()
                    pin_file.unlink()
                    break
                time.sleep(1)
        elif status in ("expired", "verify_code_blocked"):
            refreshes += 1
            verify_code = None
            if refreshes > 3:
                print("QR_EXPIRED_TOO_MANY")
                return
            resp2 = fetch_qrcode()
            qrcode_val = resp2["qrcode"]
            save_private_json(QR_STATE_FILE, {
                "qrcode": qrcode_val,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            })
            try:
                import qrcode as qrcode_lib
                qrcode_lib.make(resp2.get("qrcode_img_content") or qrcode_val).save(
                    ROOT / "bind-qr.png")
            except ImportError:
                pass
            print("QR_REFRESHED", flush=True)
        elif status == "scaned":
            verify_code = None
            print("SCANED", flush=True)
        time.sleep(1)
    print("LOGIN_TIMEOUT")


# ---------------- 收消息 ----------------

def extract_text(msg: dict) -> tuple[str, list[dict]]:
    texts, attachments = [], []
    for item in msg.get("item_list") or []:
        t = item.get("type")
        if t == 1 and item.get("text_item"):
            texts.append(item["text_item"].get("text", ""))
        elif t == 3 and item.get("voice_item"):
            vt = item["voice_item"].get("text")
            texts.append(f"[语音] {vt}" if vt else "[语音]")
            attachments.append({"kind": "voice", "item": item})
        elif t in (2, 4, 5):
            kind = {2: "image", 4: "file", 5: "video"}[t]
            attachments.append({"kind": kind, "item": item})
            name = (item.get("file_item") or {}).get("file_name", "")
            texts.append(f"[{kind}{':' + name if name else ''}]")
    return "\n".join(x for x in texts if x), attachments


def aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    plain = dec.update(data) + dec.finalize()
    pad = plain[-1]
    return plain[:-pad] if 0 < pad <= 16 else plain


def aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(data) + enc.finalize()


def decode_aes_key(raw: str) -> bytes:
    """CDN aes_key 两种形式：16 字节原始密钥 base64，或 32 位 hex 字符串的 base64。"""
    decoded = base64.b64decode(raw)
    if len(decoded) == 16:
        return decoded
    return bytes.fromhex(decoded.decode())


def download_media(att: dict, msg_id: str) -> dict | None:
    item = att["item"]
    kind = att["kind"]
    sub = item.get(f"{kind}_item") or {}
    media = sub.get("media") or {}
    url = media.get("full_url")
    if not url and media.get("encrypt_query_param"):
        url = (f"{CDN_BASE}/download?encrypted_query_param="
               + urllib.parse.quote(media["encrypt_query_param"], safe=""))
    if not url:
        return None
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            blob = resp.read()
        key_hex = sub.get("aeskey") if kind == "image" else None
        if key_hex:
            blob = aes_ecb_decrypt(bytes.fromhex(key_hex), blob)
        elif media.get("aes_key"):
            blob = aes_ecb_decrypt(decode_aes_key(media["aes_key"]), blob)
        ATTACH_DIR.mkdir(parents=True, exist_ok=True)
        ext = {"image": ".jpg", "voice": ".silk", "video": ".mp4"}.get(kind, "")
        name = sub.get("file_name") or f"{msg_id}_{kind}{ext}"
        path = ATTACH_DIR / Path(name).name
        path.write_bytes(blob)
        return {"kind": kind, "filename": path.name, "localPath": str(path),
                "size": len(blob)}
    except Exception as e:
        log(f"media download failed kind={kind}: {e}")
        return {"kind": kind, "filename": None, "localPath": None, "error": str(e)}


def load_seen() -> list[str]:
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def rotate_inbox() -> None:
    """inbox 超过上限时归档为 inbox.<时间戳>.jsonl，避免无限增长。"""
    try:
        if INBOX_FILE.exists() and INBOX_FILE.stat().st_size > INBOX_MAX_BYTES:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            INBOX_FILE.replace(DATA / f"inbox.{stamp}.jsonl")
            log("inbox rotated")
    except Exception as e:
        log(f"inbox rotate failed: {e}")


def cmd_poll(_args) -> None:
    session = load_session()
    owner = session.get("owner_user_id", "")
    seen = load_seen()
    seen_set = set(seen)
    rotate_inbox()
    cursor = ""
    if CURSOR_FILE.exists():
        cursor = json.loads(CURSOR_FILE.read_text()).get("get_updates_buf", "")
    try:
        bot_post(session, "/ilink/bot/msg/notifystart", {}, timeout=15)
    except Exception as e:
        log(f"notifystart failed: {e}")
    log("poll started")
    failures = 0
    while True:
        try:
            resp = bot_post(session, "/ilink/bot/getupdates",
                            {"get_updates_buf": cursor}, timeout=45)
        except Exception as e:
            failures += 1
            log(f"getupdates error ({failures}): {e}")
            time.sleep(min(30, 2 * failures))
            continue
        ret, errcode = resp.get("ret", 0), resp.get("errcode", 0)
        if ret == -14 or errcode == -14:
            log("session paused by server (-14), sleep 3600s")
            time.sleep(3600)
            continue
        if ret not in (0, None) or errcode not in (0, None):
            failures += 1
            log(f"getupdates ret={ret} errcode={errcode} errmsg={resp.get('errmsg')}")
            time.sleep(min(30, 2 * failures))
            continue
        failures = 0
        if resp.get("get_updates_buf"):
            cursor = resp["get_updates_buf"]
            save_private_json(CURSOR_FILE, {"get_updates_buf": cursor})
        for msg in resp.get("msgs") or []:
            if msg.get("message_type") != 1:  # 只处理用户消息
                continue
            sender = msg.get("from_user_id", "")
            if owner and sender != owner:
                log(f"drop non-owner message from={sender}")
                continue
            if not owner and sender:  # 首条消息绑定主人
                owner = sender
                session["owner_user_id"] = owner
                save_private_json(SESSION_FILE, session)
                log("owner bound from first message")
            msg_id = str(msg.get("message_id") or msg.get("client_id")
                         or uuid.uuid4().hex)
            if msg_id in seen_set:  # 崩溃重拉去重，同一条只入队一次
                continue
            seen.append(msg_id)
            seen_set.add(msg_id)
            if len(seen) > SEEN_MAX:
                seen = seen[-SEEN_MAX:]
                seen_set = set(seen)
            save_private_json(SEEN_FILE, seen)
            content, atts = extract_text(msg)
            saved_atts = [download_media(a, msg_id) for a in atts]
            record = {
                "status": "pending",
                "receivedAt": datetime.now(timezone.utc).isoformat(),
                "type": "WECHAT_MESSAGE",
                "msgId": msg_id,
                "content": content,
                "authorOpenId": sender,
                "groupOpenId": msg.get("group_id"),
                "contextToken": msg.get("context_token", ""),
                "timestamp": datetime.fromtimestamp(
                    (msg.get("create_time_ms") or time.time() * 1000) / 1000,
                    tz=timezone.utc).isoformat(),
                "attachments": [a for a in saved_atts if a],
            }
            with open(INBOX_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            log(f"inbox <- {msg_id} {content[:60]!r}")
            # 立刻亮「正在输入」，让用户知道已收到（不等 agent 唤醒）
            try:
                cfg = bot_post(session, "/ilink/bot/getconfig",
                               {"ilink_user_id": sender}, timeout=10)
                ticket = cfg.get("typing_ticket", "")
                if ticket:
                    bot_post(session, "/ilink/bot/sendtyping", {
                        "ilink_user_id": sender,
                        "typing_ticket": ticket,
                        "status": 1,
                    }, timeout=10)
            except Exception as e:
                log(f"typing on receipt failed: {e}")


# ---------------- 发消息 ----------------

def send_text(session: dict, to_user: str, text: str,
              context_token: str = "") -> dict:
    msg = {
        "from_user_id": "",
        "to_user_id": to_user,
        "client_id": uuid.uuid4().hex,
        "message_type": 2,
        "message_state": 2,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }
    if context_token:
        msg["context_token"] = context_token
    resp = bot_post(session, "/ilink/bot/sendmessage", {"msg": msg}, timeout=30)
    if resp.get("ret") not in (0, None):
        raise RuntimeError(f"sendmessage ret={resp.get('ret')} {resp.get('errmsg')}")
    return resp


def chunk_text(text: str, limit: int = TEXT_CHUNK) -> list[str]:
    """长文本按段落边界切段，每段不超过 limit 字。"""
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for para in text.split("\n"):
        piece = para if not cur else cur + "\n" + para
        if len(piece) <= limit:
            cur = piece
            continue
        if cur:
            chunks.append(cur)
        while len(para) > limit:
            chunks.append(para[:limit])
            para = para[limit:]
        cur = para
    if cur:
        chunks.append(cur)
    return chunks


def cmd_send(args) -> None:
    session = load_session()
    to_user = args.to or session.get("owner_user_id", "")
    if not to_user:
        sys.exit("no recipient; owner not bound yet")
    text = args.text
    if text is None or text == "-":
        text = sys.stdin.read()
    if not text.strip():
        sys.exit("empty text")
    chunks = chunk_text(text)
    for i, chunk in enumerate(chunks, 1):
        body = chunk if len(chunks) == 1 else f"（{i}/{len(chunks)}）\n{chunk}"
        send_text(session, to_user, body, args.context_token or "")
    print(json.dumps({"ok": True, "to": to_user, "chunks": len(chunks),
                      "timestamp": datetime.now(timezone.utc).isoformat()}))


def cmd_typing(args) -> None:
    session = load_session()
    owner = session.get("owner_user_id", "")
    cfg = bot_post(session, "/ilink/bot/getconfig",
                   {"ilink_user_id": owner}, timeout=20)
    ticket = cfg.get("typing_ticket", "")
    if not ticket:
        sys.exit(f"getconfig no typing_ticket: ret={cfg.get('ret')}")
    bot_post(session, "/ilink/bot/sendtyping", {
        "ilink_user_id": owner,
        "typing_ticket": ticket,
        "status": 2 if args.off else 1,
    }, timeout=20)
    print("TYPING_OK")


def cmd_send_file(args) -> None:
    """媒体发送：getuploadurl -> AES-128-ECB 加密上传 CDN -> sendmessage 媒体引用。"""
    session = load_session()
    to_user = args.to or session.get("owner_user_id", "")
    path = Path(args.file)
    raw = path.read_bytes()
    suffix = path.suffix.lower()
    media_type = 1 if suffix in (".jpg", ".jpeg", ".png", ".gif", ".webp") else \
        2 if suffix in (".mp4", ".mov") else 3
    item_type = {1: 2, 2: 5, 3: 4}[media_type]
    aes_key = secrets.token_bytes(16)
    cipher_size = (len(raw) // 16 + 1) * 16
    filekey = uuid.uuid4().hex
    resp = bot_post(session, "/ilink/bot/getuploadurl", {
        "filekey": filekey,
        "media_type": media_type,
        "to_user_id": to_user,
        "rawsize": len(raw),
        "rawfilemd5": hashlib.md5(raw).hexdigest(),
        "filesize": cipher_size,
        "no_need_thumb": True,
        "aeskey": aes_key.hex(),
    }, timeout=30)
    upload_url = resp.get("upload_full_url")
    if not upload_url and resp.get("upload_param"):
        upload_url = (f"{CDN_BASE}/upload?encrypted_query_param="
                      + urllib.parse.quote(resp["upload_param"], safe="")
                      + f"&filekey={filekey}")
    if not upload_url:
        sys.exit(f"getuploadurl failed: {resp}")
    req = urllib.request.Request(
        upload_url, data=aes_ecb_encrypt(aes_key, raw), method="POST",
        headers={"Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=120) as r:
        encrypted_param = r.headers.get("x-encrypted-param")
        if r.status != 200 or not encrypted_param:
            sys.exit(f"cdn upload failed status={r.status}")
    media_ref = {
        "encrypt_query_param": encrypted_param,
        "aes_key": base64.b64encode(aes_key.hex().encode()).decode(),
        "encrypt_type": 1,
    }
    sub_key = {1: "image_item", 2: "video_item", 3: "file_item"}[media_type]
    sub = {"media": media_ref}
    if media_type == 1:
        sub.update({"aeskey": aes_key.hex(), "mid_size": cipher_size})
    elif media_type == 2:
        sub["video_size"] = cipher_size
    else:
        sub.update({"file_name": path.name, "len": str(len(raw))})
    msg = {
        "from_user_id": "", "to_user_id": to_user,
        "client_id": uuid.uuid4().hex, "message_type": 2, "message_state": 2,
        "item_list": [{"type": item_type, sub_key: sub}],
    }
    if args.context_token:
        msg["context_token"] = args.context_token
    resp = bot_post(session, "/ilink/bot/sendmessage", {"msg": msg}, timeout=30)
    if resp.get("ret") not in (0, None):
        sys.exit(f"sendmessage ret={resp.get('ret')} {resp.get('errmsg')}")
    print(json.dumps({"ok": True, "file": path.name}))


def cmd_health(args) -> None:
    if not SESSION_FILE.exists():
        print("NO_SESSION")
        return
    s = load_session()
    result = {
        "has_token": bool(s.get("bot_token")),
        "bot_id_set": bool(s.get("ilink_bot_id")),
        "owner_bound": bool(s.get("owner_user_id")),
        "baseurl": api_base(s),
        "session_mode": oct(SESSION_FILE.stat().st_mode & 0o777),
    }
    if args.probe:
        # 主动探测 token 是否还有效（getconfig），过期时明确报 TOKEN_EXPIRED
        try:
            cfg = bot_post(s, "/ilink/bot/getconfig",
                           {"ilink_user_id": s.get("owner_user_id", "")},
                           timeout=15)
            result["probe_ret"] = cfg.get("ret")
            # 实测：无 context_token 时 getconfig 返回 ret=-4，属参数问题非过期；
            # 只有 -14（会话暂停/失效）才判定 TOKEN_EXPIRED，其余如实报 ret。
            if cfg.get("ret") in (0, None):
                result["token_valid"] = True
            elif cfg.get("ret") == -14 or cfg.get("errcode") == -14:
                result["token_valid"] = False
                result["verdict"] = "TOKEN_EXPIRED"
            else:
                result["token_valid"] = None
                result["verdict"] = "PROBE_INCONCLUSIVE"
        except Exception as e:
            result["token_valid"] = False
            result["probe_error"] = str(e)
    print(json.dumps(result))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("qrcode")
    lp = sub.add_parser("login")
    lp.add_argument("seconds", nargs="?", type=int, default=600)
    sub.add_parser("poll")
    sp = sub.add_parser("send")
    sp.add_argument("--text", help="文本内容；省略或传 - 时从 stdin 读取，长文本自动分段")
    sp.add_argument("--to")
    sp.add_argument("--context-token")
    tp = sub.add_parser("typing")
    tp.add_argument("--off", action="store_true")
    fp = sub.add_parser("send-file")
    fp.add_argument("--file", required=True)
    fp.add_argument("--to")
    fp.add_argument("--context-token")
    hp = sub.add_parser("health")
    hp.add_argument("--probe", action="store_true",
                    help="主动探测 token 是否有效，过期报 TOKEN_EXPIRED")
    args = p.parse_args()
    {
        "qrcode": cmd_qrcode, "login": cmd_login, "poll": cmd_poll,
        "send": cmd_send, "typing": cmd_typing, "send-file": cmd_send_file,
        "health": cmd_health,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
