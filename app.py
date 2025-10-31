from flask import Flask, request, jsonify
import json
import os
import aiohttp
import asyncio
import requests
import binascii
import logging
from datetime import datetime
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from google.protobuf.json_format import MessageToJson
import like_pb2, like_count_pb2, uid_generator_pb2
from google.protobuf.message import DecodeError

# ----------------- إعدادات -----------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

app = Flask(__name__)

ACCOUNTS_FILE = 'accounts.json'
TOKEN_FETCH_TIMEOUT = 10  # seconds
REQUEST_TIMEOUT = 15  # seconds


# ----------------- مساعدة ملفات الحسابات -----------------
def load_accounts():
    """
    يرجع dict من uid -> password أو {} إذا الملف مش موجود أو فارغ.
    """
    if not os.path.exists(ACCOUNTS_FILE):
        logging.warning("accounts.json غير موجود. أنشئه بالمحتوى: {\"UID\": \"password\"}")
        return {}
    try:
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                logging.error("accounts.json ليس بشكل dict")
                return {}
            return data
    except Exception as e:
        logging.exception("فشل تحميل accounts.json: %s", e)
        return {}


# ----------------- جلب التوكن من API -----------------
async def fetch_token(session, uid, password):
    """
    يحاول يجيب توكن من الخدمة الخارجية.
    """
    url = f"https://steve-jwt-v3.vercel.app/token?uid={uid}&password={password}"
    try:
        async with session.get(url, timeout=TOKEN_FETCH_TIMEOUT) as res:
            text = await res.text()
            if res.status != 200:
                logging.warning("fetch_token: non-200 for uid %s -> %s", uid, res.status)
                return None
            try:
                data = json.loads(text)
                if isinstance(data, list) and data and "token" in data[0]:
                    return data[0]["token"]
                elif isinstance(data, dict) and "token" in data:
                    return data["token"]
                else:
                    logging.warning("fetch_token: unexpected json for uid %s -> %s", uid, text)
                    return None
            except Exception:
                logging.exception("fetch_token: invalid json for uid %s", uid)
                return None
    except Exception:
        logging.exception("fetch_token: request failed for uid %s", uid)
        return None


async def get_tokens_live():
    """
    يجمع التوكنات لكل الحسابات في accounts.json (async).
    """
    accounts = load_accounts()
    if not accounts:
        logging.info("get_tokens_live: no accounts found")
        return []

    tokens = []
    async with aiohttp.ClientSession() as session:
        tasks = [fetch_token(session, uid, password) for uid, password in accounts.items()]
        results = await asyncio.gather(*tasks)
        tokens = [token for token in results if token]
    logging.info("get_tokens_live: fetched %d tokens", len(tokens))
    return tokens


# ----------------- تشفير AES -----------------
def encrypt_message(plaintext_bytes: bytes) -> str:
    """
    يشفّر bytes و يرجع hex string.
    """
    key = b'Yg&tc%DEuh6%Zc^8'
    iv = b'6oyZDr22E3ychjM%'
    cipher = AES.new(key, AES.MODE_CBC, iv)
    ct = cipher.encrypt(pad(plaintext_bytes, AES.block_size))
    return binascii.hexlify(ct).decode()


# ----------------- بروتوباف مساعدة -----------------
def create_uid_proto(uid):
    pb = uid_generator_pb2.uid_generator()
    pb.saturn_ = int(uid)
    pb.garena = 1
    return pb.SerializeToString()


def create_like_proto(uid):
    pb = like_pb2.like()
    pb.uid = int(uid)
    return pb.SerializeToString()


def decode_protobuf(binary):
    try:
        pb = like_count_pb2.Info()
        pb.ParseFromString(binary)
        return pb
    except DecodeError:
        logging.exception("decode_protobuf: failed to parse protobuf")
        return None
    except Exception:
        logging.exception("decode_protobuf: unexpected error")
        return None


# ----------------- طلبات HTTP للخادم الخارجي -----------------
def make_request(enc_uid_hex, token):
    url = "https://clientbp.ggblueshark.com/GetPlayerPersonalShow"
    headers = {
        'User-Agent': "Dalvik/2.1.0 (Linux; U; Android 9; ASUS_Z01QD Build/PI)",
        'Connection': "Keep-Alive",
        'Accept-Encoding': "gzip",
        'Authorization': f"Bearer {token}",
        'Content-Type': "application/x-www-form-urlencoded",
        'Expect': "100-continue",
        'X-Unity-Version': "2018.4.11f1",
        'X-GA': "v1 1",
        'ReleaseVersion': "OB51"
    }
    try:
        res = requests.post(url, data=bytes.fromhex(enc_uid_hex), headers=headers, timeout=REQUEST_TIMEOUT, verify=False)
        if res.status_code != 200:
            logging.warning("make_request: non-200 status %s", res.status_code)
            return None
        if not res.content:
            logging.warning("make_request: empty content")
            return None
        return decode_protobuf(res.content)
    except Exception:
        logging.exception("make_request: request failed")
        return None


async def send_request(enc_uid_hex, token):
    url = "https://clientbp.ggblueshark.com/LikeProfile"
    headers = {
        'User-Agent': "Dalvik/2.1.0 (Linux; U; Android 9; ASUS_Z01QD Build/PI)",
        'Connection': "Keep-Alive",
        'Accept-Encoding': "gzip",
        'Authorization': f"Bearer {token}",
        'Content-Type': "application/x-www-form-urlencoded",
        'Expect': "100-continue",
        'X-Unity-Version': "2018.4.11f1",
        'X-GA': "v1 1",
        'ReleaseVersion': "OB51"
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=bytes.fromhex(enc_uid_hex), headers=headers, timeout=REQUEST_TIMEOUT) as r:
                return r.status
    except Exception:
        logging.exception("send_request: failed for a token")
        return None


async def send_likes(uid, tokens):
    enc_uid_hex = encrypt_message(create_like_proto(uid))
    tasks = [send_request(enc_uid_hex, token) for token in tokens]
    return await asyncio.gather(*tasks)


# ----------------- نقطة النهاية /like -----------------
@app.route('/like', methods=['GET'])
def like_handler():
    uid = request.args.get("uid")
    if not uid:
        return jsonify({"error": "Missing UID"}), 400

    # جلب التوكنات (بشكل متزامن)
    try:
        tokens = asyncio.run(get_tokens_live())
    except Exception:
        logging.exception("like_handler: failed to run get_tokens_live")
        tokens = []

    if not tokens:
        logging.error("like_handler: no valid tokens available")
        return jsonify({"error": "No valid tokens available"}), 503

    # جلب بيانات اللاعب قبل الإرسال
    try:
        enc_uid_for_info = encrypt_message(create_uid_proto(uid))
    except Exception:
        logging.exception("like_handler: failed to create/encrypt uid proto")
        return jsonify({"error": "Internal server error (encryption)"}), 500

    before = make_request(enc_uid_for_info, tokens[0])
    if not before:
        logging.error("like_handler: failed to retrieve player info with token[0]")
        return jsonify({"error": "Failed to retrieve player info"}), 502

    try:
        before_data = json.loads(MessageToJson(before))
        likes_before = int(before_data.get("AccountInfo", {}).get("Likes", 0))
        nickname = before_data.get("AccountInfo", {}).get("PlayerNickname", "Unknown")
    except Exception:
        logging.exception("like_handler: failed to parse before player info")
        return jsonify({"error": "Failed to parse player info"}), 500

    # إرسال اللايكات
    try:
        responses = asyncio.run(send_likes(uid, tokens))
    except Exception:
        logging.exception("like_handler: failed during send_likes")
        responses = []

    success_count = sum(1 for r in responses if r == 200)

    # جلب البيانات بعد الإرسال (حاول مجدداً)
    after = make_request(enc_uid_for_info, tokens[0])
    likes_after = 0
    if after:
        try:
            after_data = json.loads(MessageToJson(after))
            likes_after = int(after_data.get("AccountInfo", {}).get("Likes", 0))
        except Exception:
            logging.exception("like_handler: failed to parse after player info")

    status_code = 1 if likes_after > likes_before else 2

    return jsonify({
        "PlayerNickname": nickname,
        "UID": uid,
        "LikesBefore": likes_before,
        "LikesAfter": likes_after,
        "LikesGivenByAPI": likes_after - likes_before,
        "SuccessfulRequests": success_count,
        "status": status_code
    })


@app.route('/')
def home():
    return jsonify({"status": "online ✅", "message": "Like API running"})


if __name__ == '__main__':
    app.run(debug=True)