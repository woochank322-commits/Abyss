import json
import logging
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime
from threading import Lock
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, request, abort
import speech_recognition as sr

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    MessagingApiBlob,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent,
    AudioMessageContent,
    MemberJoinedEvent,
)

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("velvet_auth_bot")

CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
UPSTASH_REDIS_REST_URL = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip()
UPSTASH_REDIS_REST_TOKEN = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()

if not CHANNEL_ACCESS_TOKEN or not CHANNEL_SECRET:
    raise ValueError("LINE_CHANNEL_ACCESS_TOKEN과 LINE_CHANNEL_SECRET 환경 변수를 설정해주세요.")

app = Flask(__name__)
configuration = Configuration(access_token=CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(CHANNEL_SECRET)

KST = ZoneInfo("Asia/Seoul")

PROFILE_STORE_PATH = "/tmp/velvet_user_profiles.json"
REDIS_PROFILE_KEY = "velvet:auth:profiles"
FALLBACK_MATCH_WINDOW_SEC = 1800  # 같은 방 내 30분 이내 단독 대기 프로필 폴백 허용
profile_lock = Lock()

redis_client = None
if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
    try:
        from upstash_redis import Redis
        redis_client = Redis(url=UPSTASH_REDIS_REST_URL, token=UPSTASH_REDIS_REST_TOKEN)
        logger.info("[STORAGE] Upstash Redis connected for auth profiles")
    except Exception as e:
        logger.warning("[STORAGE] Redis init failed, falling back to /tmp JSON: %s", e)

MSG_1 = (
    "🌸ロマンチック👺\n"
    "저희 방을 들어오시기전에 몇가지 인증 부탁드립니다!\n\n"
    "인증 1\n\n"
    "이름(두글자):\n"
    "성별:\n"
    "나이:\n"
    "키/몸무게:\n"
    "신체 사이즈:\n"
    "야단라 경험 유무:\n"
    "->(만약 있다면)전방 임티,방장:\n\n"
    "작성해주세요🙇‍♂"
)

MSG_2 = (
    "인증2\n\n"
    "나이인증\n"
    "•토스나 민증(학생증)으로 나이인증을 해주세요!\n"
    "•생년월일을 제외한 개인정보는 가려주세요\n\n"
    "성별인증\n"
    "•음성메세지나 음성통화에서 목소리를 밝혀주세요!\n"
    "•멘트 예시: 덕팔님 안녕하세요 오늘 날짜는 (오늘날짜)입니다\n\n"
    "🌸선택해주세요👹"
)

MSG_3 = (
    "인증완료🔥\n\n"
    "닉변,프본 변경후 관리자를 태그해주세요!\n\n"
    "🌸 모든 절차를 완료하신 후 방으로 초대 됩니다!\n\n"
    "좋은 인연과 즐거운 추억 만들어 가요.\n"
    "즐거운 방 활동 되세요! 🙇‍♂️🔥"
)

MSG_4 = (
    "지금 현재 인증이 어려우신 것 같습니다.!\n"
    "관리자 호출 후 문의 부탁드립니다.🫶"
)

MANUAL_REPLIES = {
    "/1": MSG_1,
    "/2": MSG_2,
    "/3": MSG_3,
    "/4": MSG_4,
}

GENDER_EMOJI_MAP = {
    "남": "🐲",
    "여": "🍥",
}

# 본문 크기를 유지하는 수학 굵은 숫자(Mathematical Bold Digits: U+1D7CE ~ U+1D7D7)
BOLD_DIGIT_MAP = str.maketrans("0123456789", "𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗")


def load_profiles() -> dict:
    if redis_client is not None:
        try:
            raw = redis_client.get(REDIS_PROFILE_KEY)
            if raw:
                data = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning("[PROFILE] redis load failed: %s", e)

    if not os.path.exists(PROFILE_STORE_PATH):
        return {}
    try:
        with open(PROFILE_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_profiles(profiles: dict):
    if redis_client is not None:
        try:
            redis_client.set(REDIS_PROFILE_KEY, json.dumps(profiles, ensure_ascii=False))
        except Exception as e:
            logger.warning("[PROFILE] redis save failed: %s", e)

    try:
        with open(PROFILE_STORE_PATH, "w", encoding="utf-8") as f:
            json.dump(profiles, f, ensure_ascii=False)
    except Exception as e:
        logger.warning("[PROFILE] failed to persist profiles: %s", e)


user_profiles = load_profiles()


def set_user_profile(user_id: str | None, chat_id: str | None, profile: dict):
    now_ts = time.time()
    enriched = {
        **profile,
        "user_id": user_id or "",
        "chat_id": chat_id or "",
        "saved_at": now_ts,
    }
    key = user_id if user_id else f"anon_{chat_id or 'default'}_{int(now_ts * 1000)}"
    with profile_lock:
        latest = load_profiles()
        user_profiles.clear()
        user_profiles.update(latest)
        user_profiles[key] = enriched
        save_profiles(user_profiles)


def get_user_profile(user_id: str | None, chat_id: str | None = None) -> tuple[str | None, dict | None]:
    now_ts = time.time()
    with profile_lock:
        latest = load_profiles()
        user_profiles.clear()
        user_profiles.update(latest)

        if user_id and user_id in user_profiles and isinstance(user_profiles[user_id], dict):
            return user_id, user_profiles[user_id]

        if chat_id:
            recent_room_profiles = [
                (k, v)
                for k, v in user_profiles.items()
                if isinstance(v, dict)
                and v.get("chat_id") == chat_id
                and (now_ts - float(v.get("saved_at", 0))) <= FALLBACK_MATCH_WINDOW_SEC
            ]
            if len(recent_room_profiles) == 1:
                return recent_room_profiles[0]

    return None, None


def clear_user_profile(storage_key: str | None):
    if not storage_key:
        return
    with profile_lock:
        latest = load_profiles()
        user_profiles.clear()
        user_profiles.update(latest)
        if storage_key in user_profiles:
            del user_profiles[storage_key]
            save_profiles(user_profiles)


def to_bold_digits(text: str) -> str:
    return text.translate(BOLD_DIGIT_MAP)


def is_valid_hangul_two_chars(nickname: str) -> bool:
    return bool(re.match(r"^[가-힣]{2}$", nickname))


def normalize_year2(raw_year: str) -> str | None:
    """
    4자리 연도(2005, 2010) -> 뒤 2자리('05', '10')
    '살'/'세' 포함 -> 무조건 한국 나이로 계산
    00~12 (또는 '년생' 명시) -> 그대로 년생('00'~'12')
    그 외 숫자(13~99 등) -> 한국 나이로 계산해 2자리 년생 변환 (예: 17 -> 10, 22 -> 05)
    """
    raw_clean = (raw_year or "").strip()
    digits = re.sub(r"[^\d]", "", raw_clean)
    if not digits:
        return None

    cur_year = datetime.now(KST).year

    # 4자리 연도 (예: 2005, 2010)
    if len(digits) == 4 and (digits.startswith("19") or digits.startswith("20")):
        return digits[-2:]

    if len(digits) in (1, 2):
        val = int(digits)

        # 1) '살' 또는 '세'가 붙었으면 무조건 나이로 계산
        if "살" in raw_clean or "세" in raw_clean:
            birth_year = cur_year - val + 1
            return str(birth_year)[-2:]

        # 2) '년생'이 명시된 2자리 숫자는 그대로 반환
        if len(digits) == 2 and "년생" in raw_clean:
            return digits

        # 3) 00~12 (정수 0~12)는 년생으로 그대로 유지 (단, 한 자리 숫자는 앞에 0 채움)
        if 0 <= val <= 12:
            return f"{val:02d}"

        # 4) 00~12가 아닌 나머지 숫자(예: 15, 17, 22, 27 등)는 나이로 간주해 년생으로 변환
        birth_year = cur_year - val + 1
        return str(birth_year)[-2:]

    return None


def normalize_gender(raw_gender: str) -> str | None:
    cleaned = re.sub(r"[^가-힣]", "", raw_gender or "")
    if cleaned in ("여", "여자", "여성"):
        return "여"
    if cleaned in ("남", "남자", "남성"):
        return "남"
    return None


def build_nickname(nickname: str, gender: str, year2: str) -> str:
    emoji = GENDER_EMOJI_MAP[gender]
    return f"{nickname}{emoji}{to_bold_digits(year2)}"


def _extract_field_value(line: str) -> str:
    cleaned = re.sub(r"^[•·\-*>\s]+", "", line).strip()
    if ":" in cleaned:
        return cleaned.split(":", 1)[1].strip()
    if "：" in cleaned:
        return cleaned.split("：", 1)[1].strip()
    return ""


def _extract_two_char_hangul_nickname(raw_nick: str) -> str | None:
    cleaned = raw_nick.strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"\([^)]*\)", " ", cleaned).strip()
    if is_valid_hangul_two_chars(cleaned):
        return cleaned
    for tok in re.split(r"[\s/,|]+", cleaned):
        tok_clean = re.sub(r"[^가-힣]", "", tok)
        if is_valid_hangul_two_chars(tok_clean):
            return tok_clean
    return None


def parse_step1_form(text: str) -> dict | None:
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(raw_lines) < 3:
        return None

    content_lines = [
        l for l in raw_lines
        if "ロマンチック" not in l
        and "인증 부탁드립니다" not in l
        and "작성해주세요" not in l
        and l != "인증 1"
    ]
    if len(content_lines) < 3:
        return None

    nick_line = next((l for l in content_lines if l.startswith("이름") or "두글자" in l), None)
    gender_line = next((l for l in content_lines if l.startswith("성별")), None)
    age_line = next((l for l in content_lines if l.startswith("나이") or l.startswith("년생")), None)

    if nick_line and gender_line and age_line:
        nick_val = _extract_field_value(nick_line)
        gender_val = _extract_field_value(gender_line)
        age_val = _extract_field_value(age_line)

        nickname = _extract_two_char_hangul_nickname(nick_val)
        gender = normalize_gender(gender_val)
        year2 = normalize_year2(age_val)

        if nickname and gender and year2:
            return {
                "nickname": nickname,
                "gender": gender,
                "year2": year2,
            }

    if 5 <= len(content_lines) <= 8:
        nickname = _extract_two_char_hangul_nickname(content_lines[0])
        gender = normalize_gender(content_lines[1])
        year2 = normalize_year2(content_lines[2])
        if nickname and gender and year2:
            return {
                "nickname": nickname,
                "gender": gender,
                "year2": year2,
            }

    return None


def convert_m4a_to_wav_16k_mono(audio_bytes: bytes, tmpdir: str) -> str:
    in_path = os.path.join(tmpdir, "voice.m4a")
    wav_path = os.path.join(tmpdir, "voice.wav")

    with open(in_path, "wb") as f:
        f.write(audio_bytes)

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            in_path,
            "-af",
            "volume=2.5",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            wav_path,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return wav_path


def transcribe_korean_speech(wav_path: str) -> str | None:
    recognizer = sr.Recognizer()
    with sr.AudioFile(wav_path) as source:
        audio_data = recognizer.record(source)
    try:
        return recognizer.recognize_google(audio_data, language="ko-KR")
    except sr.UnknownValueError:
        logger.warning("[STT] Google STT could not understand audio")
        return None
    except sr.RequestError as e:
        logger.warning("[STT] Google STT request failed: %s", e)
        return None
    except Exception as e:
        logger.warning("[STT] unexpected error: %s", e)
        return None


def korean_number_to_int(word: str) -> int | None:
    word = word.strip()
    if not word:
        return None
    if word.isdigit():
        return int(word)

    month_special = {"유": 6, "시": 10}
    if word in month_special:
        return month_special[word]

    tens_map = {"십": 10, "이십": 20, "삼십": 30}
    ones_map = {
        "": 0,
        "일": 1, "이": 2, "삼": 3, "사": 4, "오": 5,
        "육": 6, "칠": 7, "팔": 8, "구": 9,
    }
    for tens_str, tens_val in tens_map.items():
        if word.startswith(tens_str):
            rem = word[len(tens_str):]
            if rem in ones_map:
                return tens_val + ones_map[rem]

    if word in ones_map and ones_map[word] > 0:
        return ones_map[word]
    return None


def extract_spoken_month_day(text: str) -> list[tuple[int, int]]:
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return []

    one_pat = r"(?:일|이|삼|사|오|육|칠|팔|구)"
    num_pat = rf"(?:\d{{1,2}}|(?:이십|삼십|십){one_pat}?|{one_pat}|유|시)"
    months = re.findall(rf"({num_pat})월", compact)
    days = re.findall(rf"({num_pat})일", compact)

    if not months or not days:
        return []

    pairs = []
    for m_raw in months:
        m_val = korean_number_to_int(m_raw)
        if m_val is None or not (1 <= m_val <= 12):
            continue
        for d_raw in days:
            d_val = korean_number_to_int(d_raw)
            if d_val is not None and 1 <= d_val <= 31:
                pairs.append((m_val, d_val))
    return pairs


def verify_current_kst_date(transcript: str | None, now_kst: datetime) -> bool:
    if not transcript:
        return False
    spoken_pairs = extract_spoken_month_day(transcript)
    if not spoken_pairs:
        return False
    return (now_kst.month, now_kst.day) in spoken_pairs


def download_line_audio(message_id: str) -> bytes:
    with ApiClient(configuration) as api_client:
        blob_api = MessagingApiBlob(api_client)
        return blob_api.get_message_content(message_id)


def reply_messages(reply_token: str, texts: list[str]):
    messages = [TextMessage(text=t) for t in texts[:5]]
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_api.reply_message_with_http_info(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=messages,
            )
        )


def get_chat_id(event) -> str:
    source = getattr(event, "source", None)
    return (
        getattr(source, "group_id", None)
        or getattr(source, "room_id", None)
        or getattr(source, "user_id", None)
        or ""
    )


@app.route("/", methods=["GET"])
def health_check():
    return "VELVET HOUR Auth Bot is running.", 200


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)

    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)

    return "OK"


@handler.add(MemberJoinedEvent)
def handle_member_joined(event):
    reply_messages(event.reply_token, [MSG_1])


@handler.add(MessageEvent, message=AudioMessageContent)
def handle_audio_message(event):
    user_id = getattr(event.source, "user_id", None)
    chat_id = get_chat_id(event)
    profile_key, profile = get_user_profile(user_id, chat_id=chat_id)
    now_kst = datetime.now(KST)

    try:
        audio_bytes = download_line_audio(event.message.id)
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = convert_m4a_to_wav_16k_mono(audio_bytes, tmpdir)
            transcript = transcribe_korean_speech(wav_path)
    except Exception:
        logger.exception("[VOICE] audio processing error user_id=%s", user_id)
        reply_messages(event.reply_token, [MSG_4])
        return

    spoken_pairs = extract_spoken_month_day(transcript or "")
    date_ok = verify_current_kst_date(transcript, now_kst)

    logger.info(
        "[VOICE] user_id=%s kst=%s parsed_pairs=%s date_ok=%s transcript=%r profile=%s",
        user_id,
        now_kst.strftime("%Y-%m-%d %H:%M:%S"),
        spoken_pairs,
        date_ok,
        transcript,
        profile,
    )

    if date_ok:
        outputs = [MSG_3]
        if profile:
            outputs.append(build_nickname(profile["nickname"], profile["gender"], profile["year2"]))
            clear_user_profile(profile_key)
        reply_messages(event.reply_token, outputs)
    else:
        reply_messages(event.reply_token, [MSG_4])


@handler.add(MessageEvent, message=TextMessageContent)
def handle_message(event):
    user_text = event.message.text.strip()
    user_id = getattr(event.source, "user_id", None)
    chat_id = get_chat_id(event)

    if user_text in MANUAL_REPLIES:
        outputs = [MANUAL_REPLIES[user_text]]
        if user_text == "/3":
            p_key, p = get_user_profile(user_id, chat_id=chat_id)
            if p:
                outputs.append(build_nickname(p["nickname"], p["gender"], p["year2"]))
                clear_user_profile(p_key)
        reply_messages(event.reply_token, outputs)
        return

    parsed = parse_step1_form(user_text)
    if parsed:
        set_user_profile(user_id, chat_id, parsed)
        reply_messages(
            event.reply_token,
            [MSG_2],
        )
        return

    parts = [p for p in re.split(r"[\s/]+", user_text) if p]
    if len(parts) == 3:
        nick, gender, raw_year = parts
        year2 = normalize_year2(raw_year)
        if is_valid_hangul_two_chars(nick) and gender in GENDER_EMOJI_MAP and year2:
            reply_messages(event.reply_token, [build_nickname(nick, gender, year2)])


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
