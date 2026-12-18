import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime

import edge_tts
import streamlit as st

try:
    from google import genai
    from google.genai import types
    HAS_GENAI = True
except ImportError:
    HAS_GENAI = False

# ==========================================
# 1. 页面配置与数据库初始化
# ==========================================
st.set_page_config(
    page_title="SpeakFlow Studio Pro | 自进化英文口语工作台",
    page_icon="🧬",
    layout="wide",
    initial_sidebar_state="expanded",
)

passcode = os.environ.get("APP_PASSCODE", "")
if passcode:
    if "auth_ok" not in st.session_state:
        st.session_state["auth_ok"] = False
    if not st.session_state["auth_ok"]:
        pwd = st.text_input("请输入 SpeakFlow 访问口令", type="ggcl0081987115")
        if st.button("进入工作台") and pwd == passcode:
            st.session_state["auth_ok"] = True
            st.rerun()
        st.stop()

DB_PATH = "speakflow.db"
CACHE_DIR = "tts_cache"
os.makedirs(CACHE_DIR, exist_ok=True)


def get_conn():
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            en_text TEXT NOT NULL,
            zh_meaning TEXT NOT NULL,
            example_sentence TEXT,
            mastery_level INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS fluency_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic TEXT NOT NULL,
            user_transcript TEXT,
            native_polish TEXT,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS derived_packs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seed_input TEXT NOT NULL,
            shadow_text TEXT NOT NULL,
            follow_up_topics_json TEXT NOT NULL,
            suggested_chunks_json TEXT NOT NULL,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS weakness_stats (
            tag TEXT PRIMARY KEY,
            hit_count INTEGER DEFAULT 1,
            last_note TEXT,
            updated_at TEXT
        )
    """)

    # 新增：每日 15 分钟定制训练计划表
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_plans (
            plan_date TEXT PRIMARY KEY,
            target_weaknesses TEXT,
            target_chunk_ids_json TEXT,
            shadow_script TEXT,
            retell_topic TEXT,
            retell_requirement TEXT,
            stage1_done INTEGER DEFAULT 0,
            stage2_done INTEGER DEFAULT 0,
            stage3_done INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)

    cur.execute("SELECT COUNT(*) FROM chunks")
    if cur.fetchone()[0] == 0:
        seed_chunks = [
            ("救场话术（没听清）", "Sorry, I missed that last part—could you say that again?", "抱歉我没听清最后那部分，能再说一遍吗？", "Sorry, I missed that last part—could you say that again a bit slower?", 0),
            ("缓冲填充词（买时间）", "That's a good question, let me think for a second...", "这问题不错，让我想一秒……", "That's a good question, let me think for a second... I'd probably go with option A.", 0),
            ("高频短语动词", "figure out", "弄明白、解决、想出办法", "It took me two hours to figure out what was wrong with the network.", 0),
            ("高频短语动词", "put up with", "忍受、容忍", "I don't know how you put up with that noise every single day.", 0),
            ("高频短语动词", "wrap my head around", "理清头绪、彻底理解", "I'm still trying to wrap my head around how this new system works.", 0),
            ("高频短语动词", "end up doing", "结果最终做了某事", "We planned to stay for an hour, but we ended up talking until midnight.", 0),
        ]
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        cur.executemany(
            "INSERT INTO chunks (category, en_text, zh_meaning, example_sentence, mastery_level, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(c[0], c[1], c[2], c[3], c[4], now_str) for c in seed_chunks],
        )

    conn.commit()
    conn.close()


init_db()


def record_weakness(tag: str, note: str = ""):
    conn = get_conn()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    cur = conn.cursor()
    cur.execute("SELECT hit_count FROM weakness_stats WHERE tag = ?", (tag,))
    row = cur.fetchone()
    if row:
        cur.execute(
            "UPDATE weakness_stats SET hit_count = ?, last_note = ?, updated_at = ? WHERE tag = ?",
            (row[0] + 1, note or tag, now_str, tag),
        )
    else:
        cur.execute(
            "INSERT INTO weakness_stats (tag, hit_count, last_note, updated_at) VALUES (?, 1, ?, ?)",
            (tag, note or tag, now_str),
        )
    conn.commit()
    conn.close()


def add_chunk_to_db(category: str, en_text: str, zh_meaning: str, example_sentence: str = ""):
    conn = get_conn()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    conn.execute(
        "INSERT INTO chunks (category, en_text, zh_meaning, example_sentence, mastery_level, created_at) VALUES (?, ?, ?, ?, 0, ?)",
        (category.strip(), en_text.strip(), zh_meaning.strip(), example_sentence.strip(), now_str),
    )
    conn.commit()
    conn.close()


# ==========================================
# 2. TTS、连读提示与 Gemini 引擎
# ==========================================
LINKING_PATTERNS = [
    (r"\bgoing to\b", "going to [gonna]"),
    (r"\bwant to\b", "want to [wanna]"),
    (r"\bgot to\b", "got to [gotta]"),
    (r"\bkind of\b", "kind of [kinda]"),
    (r"\bsort of\b", "sort of [sorta]"),
    (r"\bout of\b", "out of [outta]"),
    (r"\bwhat are you\b", "what are you [whatcha]"),
    (r"\bdid you\b", "did you [didja]"),
    (r"\bcould have\b", "could have [coulda]"),
    (r"\bshould have\b", "should have [shoulda]"),
    (r"\bwould have\b", "would have [woulda]"),
    (r"\bfigure out\b", "figure‿out"),
    (r"\bput up with\b", "put‿up‿with"),
    (r"\bend up\b", "end‿up"),
]


def annotate_linking(text: str) -> str:
    annotated = text
    for pattern, repl in LINKING_PATTERNS:
        annotated = re.sub(pattern, f"**:orange[{repl}]**", annotated, flags=re.IGNORECASE)
    return annotated


async def _generate_tts_async(text: str, voice: str, rate_str: str, out_path: str):
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate_str)
    await communicate.save(out_path)


def get_tts_audio(text: str, voice: str = "en-US-AndrewNeural", speed: float = 1.0) -> str:
    rate_pct = int((speed - 1.0) * 100)
    rate_str = f"{rate_pct:+d}%"
    key = hashlib.md5(f"{text}|{voice}|{rate_str}".encode("utf-8")).hexdigest()
    out_path = os.path.join(CACHE_DIR, f"{key}.mp3")
    if not os.path.exists(out_path):
        asyncio.run(_generate_tts_async(text, voice, rate_str, out_path))
    return out_path


def call_gemini(api_key: str, prompt: str, audio_bytes: bytes = None, mime_type: str = "audio/wav", json_mode: bool = False) -> str:
    if not HAS_GENAI:
        return "⚠️ 未安装 `google-genai` 库。"
    if not api_key:
        return "⚠️ 请先在左侧边栏填入 Gemini API Key。"
    try:
        client = genai.Client(api_key=api_key)
        contents = [prompt]
        if audio_bytes:
            contents.append(types.Part.from_bytes(data=audio_bytes, mime_type=mime_type))
        cfg = types.GenerateContentConfig(response_mime_type="application/json") if json_mode else None
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
            config=cfg,
        )
        return resp.text
    except Exception as e:
        return f"❌ 调用 Gemini 失败: {e}"

def translate_any_text(api_key: str, text: str) -> str:
    """万能实时口语翻译：传入任意英文句子或段落，返回中文意译 + 语气说明 + 逐句拆解"""
    if not text or not text.strip():
        return "⚠️ 当前没有可翻译的英文文本。"
    prompt = f"""
请将下面这段英文口语内容翻译成自然流畅的中文，并按以下格式输出（简洁清晰）：
1. **整段地道意译**：用日常中文表达原意，不要机翻腔；
2. **场景与语气**：一句话说明说话人大概在什么场景、什么情绪；
3. **关键表达拆解**：挑出 2-3 个最值得记住的短语动词或口语表达（英文 -> 中文意思）。

待翻译英文：
\"{text.strip()}\"
"""
    return call_gemini(api_key, prompt)


def generate_or_refresh_daily_plan(api_key: str, plan_date: str):
    """根据本地弱点画像与最低掌握度语块，生成今日 15 分钟定制训练计划"""
    conn = get_conn()
    w_rows = conn.execute("SELECT tag, hit_count FROM weakness_stats ORDER BY hit_count DESC LIMIT 3").fetchall()
    # 抽取掌握度最低的 5 个语块（同分随机打乱避免每次一模一样）
    low_chunks = conn.execute(
        "SELECT id, category, en_text, zh_meaning, example_sentence, mastery_level FROM chunks ORDER BY mastery_level ASC, RANDOM() LIMIT 5"
    ).fetchall()

    target_weaknesses_str = ", ".join([f"{r[0]}({r[1]}次)" for r in w_rows]) if w_rows else "日常自然连读与短语动词运用"
    chunk_ids = [c[0] for c in low_chunks]
    target_phrases = [c[2] for c in low_chunks]

    # 默认离线兜底模板
    shadow_script = (
        "Honestly, I tried to figure out what was going on with the schedule this morning, "
        "but it kind of depends on when everyone gets back. I don't want to put up with another last-minute delay, "
        "so we might end up moving the meeting to tomorrow. Let me think for a second about the best way to wrap my head around it."
    )
    retell_topic = "Talk about a recent situation where plans changed unexpectedly and how you handled it."
    retell_req = f"请在复述中至少自然融入以下 2 个目标语块：{', '.join(target_phrases[:3])}"

    # 若配置了 API Key，则用 AI 定制编织成一篇高度贴合弱点与低掌握度语块的专属跟读稿与复述题
    if api_key and target_phrases:
        prompt = f"""
You are a personalized English speaking coach. Create a 15-minute daily workout plan based on the learner's database profile:
- Top speaking weaknesses: {target_weaknesses_str}
- Low-mastery target chunks to reinforce today: {json.dumps(target_phrases, ensure_ascii=False)}

Return strictly valid JSON:
{{
  "shadow_script": "A natural, engaging 4-6 sentence spoken English paragraph (daily life or workplace scenario) that seamlessly weaves in as many of the target chunks above as possible, with natural contractions and linking opportunities.",
  "retell_topic": "A realistic 3-2-1 spoken retelling prompt in English that naturally invites the user to use those target chunks.",
  "retell_requirement": "A concise Chinese instruction reminding the user which 2-3 target chunks to force themselves to use and what weakness to watch out for."
}}
"""
        raw = call_gemini(api_key, prompt, json_mode=True)
        try:
            parsed = json.loads(raw)
            shadow_script = parsed.get("shadow_script", shadow_script)
            retell_topic = parsed.get("retell_topic", retell_topic)
            retell_req = parsed.get("retell_requirement", retell_req)
        except Exception:
            pass

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    conn.execute(
        """
        INSERT OR REPLACE INTO daily_plans
        (plan_date, target_weaknesses, target_chunk_ids_json, shadow_script, retell_topic, retell_requirement, stage1_done, stage2_done, stage3_done, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, ?)
        """,
        (plan_date, target_weaknesses_str, json.dumps(chunk_ids), shadow_script, retell_topic, retell_req, now_str),
    )
    conn.commit()
    conn.close()

SRT_BLOCK_RE = re.compile(
    r"(\d+)\s*\n"
    r"(\d{1,2}:\d{2}:\d{2}[,\.]\d{1,3})\s*-->\s*(\d{1,2}:\d{2}:\d{2}[,\.]\d{1,3})[^\n]*\n"
    r"(.*?)(?=\n\s*\n|\Z)",
    re.DOTALL,
)


def _srt_time_to_seconds(ts: str) -> float:
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
    return h * 3600 + m * 60 + s


def parse_srt_content(srt_text: str) -> list[dict]:
    """解析 SRT 字幕文本，返回 [{'index': 1, 'start': 1.2, 'end': 4.5, 'time_label': '00:00:01 --> 00:00:04', 'text': '...'}]"""
    items = []
    normalized = srt_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    for match in SRT_BLOCK_RE.finditer(normalized):
        idx_str, start_str, end_str, body = match.groups()
        clean_lines = [line.strip() for line in body.split("\n") if line.strip()]
        # 去除常见纯标签行如 <font ...>
        clean_text = re.sub(r"<[^>]+>", "", " ".join(clean_lines)).strip()
        clean_text = re.sub(r"\s+", " ", clean_text)
        if not clean_text:
            continue
        start_sec = _srt_time_to_seconds(start_str)
        end_sec = _srt_time_to_seconds(end_str)
        items.append({
            "index": int(idx_str),
            "start": start_sec,
            "end": max(end_sec, start_sec + 0.5),
            "time_label": f"{start_str[:8]} → {end_str[:8]}",
            "text": clean_text,
        })
    return items


def extract_media_clip(media_bytes: bytes, ext: str, start_sec: float, end_sec: float, clip_key: str) -> str | None:
    """若本机存在 ffmpeg，按起止秒数截取单句原声音频片段（mp3）"""
    if not shutil.which("ffmpeg"):
        return None
    duration = max(0.5, end_sec - start_sec)
    in_path = os.path.join(CACHE_DIR, f"src_{clip_key}{ext}")
    out_path = os.path.join(CACHE_DIR, f"clip_{clip_key}.mp3")
    if not os.path.exists(in_path):
        with open(in_path, "wb") as f:
            f.write(media_bytes)
    if not os.path.exists(out_path):
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{start_sec:.3f}",
            "-t", f"{duration:.3f}",
            "-i", in_path,
            "-vn", "-acodec", "libmp3lame", "-q:a", "4",
            out_path,
        ]
        try:
            subprocess.run(cmd, check=True)
        except Exception:
            return None
    return out_path if os.path.exists(out_path) else None

# ==========================================
# 3. 侧边栏：导航 + 弱点画像看板
# ==========================================
with st.sidebar:
    st.title("🧬 SpeakFlow Studio Pro")
    st.caption("越练越懂你、越练越有新题的进化工作台")

    module = st.radio(
        "选择训练模块",
        [
            "📅 今日 15 分钟定制训练舱",
            "0️⃣ 种子裂变与弱点反哺中心",
            "1️⃣ 精听拆音与影子跟读",
            "2️⃣ 3-2-1 限时压缩复述",
            "3️⃣ 个人语料与救场话术库",
            "4️⃣ 无压 AI 盲听语音对练",
        ],
    )

    st.divider()
    voice_choice = st.selectbox(
        "母语者声线",
        [
            "en-US-AndrewNeural (美式男声)",
            "en-US-AvaNeural (美式女声)",
            "en-GB-RyanNeural (英式男声)",
            "en-GB-SoniaNeural (英式女声)",
        ],
    )
    voice_id = voice_choice.split(" ")[0]
    tts_speed = st.slider("默认朗读语速", 0.70, 1.30, 1.00, 0.05)

    gemini_key = st.text_input(
        "Gemini API Key",
        value=os.environ.get("GEMINI_API_KEY", ""),
        type="password",
    )

    conn = get_conn()
    w_rows = conn.execute("SELECT tag, hit_count FROM weakness_stats ORDER BY hit_count DESC LIMIT 5").fetchall()
    conn.close()
    if w_rows:
        st.divider()
        st.caption("📊 当前高频弱点画像（驱动每日定制）")
        for tag, cnt in w_rows:
            st.markdown(f"- **{tag}**（命中 {cnt} 次）")


# ==========================================
# 模块 📅：今日 15 分钟定制训练舱
# ==========================================
if module == "📅 今日 15 分钟定制训练舱":
    today_str = datetime.now().strftime("%Y-%m-%d")
    st.header(f"📅 今日 15 分钟定制训练舱（{today_str}）")
    st.markdown("系统自动读取你本地数据库的**高频弱点画像**与**最低掌握度语块**，每日动态拼装专属跟读、抽背与复述闭环。")

    conn = get_conn()
    plan = conn.execute(
        "SELECT target_weaknesses, target_chunk_ids_json, shadow_script, retell_topic, retell_requirement, stage1_done, stage2_done, stage3_done FROM daily_plans WHERE plan_date = ?",
        (today_str,),
    ).fetchone()
    conn.close()

    col_top1, col_top2 = st.columns([3.5, 1])
    with col_top2:
        btn_label = "🔄 重新拼装今日任务" if plan else "⚡ 生成今日 15 分钟训练"
        if st.button(btn_label, type="primary", use_container_width=True):
            with st.spinner("正在扫描弱点画像与低掌握度语块，生成今日专属训练..."):
                generate_or_refresh_daily_plan(gemini_key, today_str)
                st.rerun()

    if not plan:
        with col_top1:
            st.info("今天还没有生成专属训练包，点击右侧按钮立即基于你的数据库画像生成！")
    else:
        t_weak, c_ids_json, s_script, r_topic, r_req, s1_done, s2_done, s3_done = plan
        done_count = int(bool(s1_done)) + int(bool(s2_done)) + int(bool(s3_done))

        with col_top1:
            st.success(f"🎯 **今日主攻弱点画像：** `{t_weak}`")

        st.progress(done_count / 3.0, text=f"今日 15 分钟闭环进度：{done_count} / 3 阶段已完成")

        # 读取今日锁定的低掌握度语块详情
        chunk_ids = json.loads(c_ids_json)
        conn = get_conn()
        if chunk_ids:
            placeholders = ",".join("?" for _ in chunk_ids)
            today_chunks = conn.execute(
                f"SELECT id, category, en_text, zh_meaning, example_sentence, mastery_level FROM chunks WHERE id IN ({placeholders})",
                chunk_ids,
            ).fetchall()
        else:
            today_chunks = []
        conn.close()

        tab_s1, tab_s2, tab_s3 = st.tabs([
            f"{'✅' if s1_done else '1️⃣'} 阶段一：定向影子跟读（5 分钟）",
            f"{'✅' if s2_done else '2️⃣'} 阶段二：低掌握度语块抽背（5 分钟）",
            f"{'✅' if s3_done else '3️⃣'} 阶段三：融合限定复述（5 分钟）",
        ])

        # --- Stage 1: 定向影子跟读 ---
        with tab_s1:
            st.subheader("阶段一：把今日低掌握度语块放进真实语流中跟读")
            st.caption("这段跟读材料已自动嵌入你今天的待强化语块，请先听 1 遍连读重音，再延迟 0.5 秒跟读 3 遍。")
            with st.container(border=True):
                st.markdown(annotate_linking(s_script))
            with st.expander("🌐 看不懂这段？点此万能实时翻译（任意新句均适用）"):
                if st.button("立即翻译这段话", key="btn_tr_daily_s1"):
                    with st.spinner("正在翻译..."):
                        st.session_state["tr_daily_s1"] = translate_any_text(gemini_key, s_script)
                if "tr_daily_s1" in st.session_state:
                    st.info(st.session_state["tr_daily_s1"])

            c_p1, c_p2 = st.columns([1, 2])
            with c_p1:
                if st.button("🔊 生成/播放今日专属示范音频", key="daily_tts_btn", use_container_width=True):
                    st.session_state["daily_shadow_audio"] = get_tts_audio(s_script, voice_id, tts_speed)
            with c_p2:
                if "daily_shadow_audio" in st.session_state:
                    st.audio(st.session_state["daily_shadow_audio"], format="audio/mp3")

            daily_rec1 = st.audio_input("🎤 录制你的跟读并自检", key="daily_rec_s1")
            if daily_rec1 and st.button("🤖 AI 快速诊断今日弱点改善情况", key="daily_ai_s1"):
                with st.spinner("正在诊断..."):
                    fb = call_gemini(
                        gemini_key,
                        f"Evaluate user's shadowing for: \"{s_script}\". Focus specifically on their weakness: {t_weak}. Give concise Chinese feedback.",
                        daily_rec1.getvalue(),
                        "audio/wav",
                    )
                    st.markdown(fb)

            if st.button("✅ 完成阶段一（5 分钟跟读打卡）", key="done_s1_btn"):
                c_db = get_conn()
                c_db.execute("UPDATE daily_plans SET stage1_done = 1 WHERE plan_date = ?", (today_str,))
                c_db.commit()
                c_db.close()
                st.toast("阶段一已打卡完成！")
                st.rerun()

        # --- Stage 2: 低掌握度语块闪电抽背 ---
        with tab_s2:
            st.subheader("阶段二：消灭今日 5 个最低掌握度语块")
            st.caption("看着中文提示，在 3 秒内脱口而出英文表达并造一个短句，过关即点“掌握度 +1”。")

            if not today_chunks:
                st.info("暂无低掌握度语块，可前往语料库添加。")
            else:
                for cid, ccat, cen, czh, cex, cmast in today_chunks:
                    with st.container(border=True):
                        col_c1, col_c2, col_c3 = st.columns([3, 1.5, 1])
                        with col_c1:
                            st.markdown(f"**中文提示：** {czh}  `{ccat}` · 当前掌握度 `{cmast}`")
                            if st.checkbox("👀 揭晓答案与例句", key=f"rev_daily_{cid}"):
                                st.success(f"**{cen}**" + (f"  —  *{cex}*" if cex else ""))
                        with col_c2:
                            if st.button("🔊 听发音", key=f"aud_daily_{cid}"):
                                st.session_state[f"d_chunk_aud_{cid}"] = get_tts_audio(cex or cen, voice_id, tts_speed)
                            if f"d_chunk_aud_{cid}" in st.session_state:
                                st.audio(st.session_state[f"d_chunk_aud_{cid}"], format="audio/mp3")
                        with col_c3:
                            if st.button("⬆️ 掌握度 +1", key=f"up_daily_{cid}"):
                                c_db = get_conn()
                                c_db.execute("UPDATE chunks SET mastery_level = mastery_level + 1 WHERE id = ?", (cid,))
                                c_db.commit()
                                c_db.close()
                                st.toast(f"「{cen}」掌握度 +1！")
                                st.rerun()

            if st.button("✅ 完成阶段二（5 分钟抽背打卡）", key="done_s2_btn"):
                c_db = get_conn()
                c_db.execute("UPDATE daily_plans SET stage2_done = 1 WHERE plan_date = ?", (today_str,))
                c_db.commit()
                c_db.close()
                st.toast("阶段二已打卡完成！")
                st.rerun()

        # --- Stage 3: 融合限定复述 ---
        with tab_s3:
            st.subheader("阶段三：实战融合复述（把刚背的词块逼出来）")
            st.info(f"**今日复述话题：** {r_topic}\n\n**强制输出挑战：** {r_req}")

            c_t3, c_r3 = st.columns([1, 1.5])
            with c_t3:
                sec_opt = st.radio("选择压缩时长", [120, 60], format_func=lambda x: f"{x} 秒极限输出", horizontal=True)
                if st.button(f"▶️ 启动 {sec_opt} 秒倒计时", key="daily_timer_btn", use_container_width=True):
                    ph3 = st.empty()
                    for rem in range(sec_opt, -1, -1):
                        m, s = divmod(rem, 60)
                        ph3.metric("剩余时间", f"{m:02d}:{s:02d}")
                        time.sleep(1)

            with c_r3:
                daily_rec3 = st.audio_input("🎤 录制你的限定复述", key="daily_rec_s3")
                if daily_rec3 and st.button("✨ AI 验收语块使用情况并生成地道版", key="daily_ai_s3", type="primary"):
                    with st.spinner("正在验收你的实战输出..."):
                        target_list_str = ", ".join([c[2] for c in today_chunks])
                        p3 = (
                            f"Topic: {r_topic}\nTarget chunks the user tried to use: {target_list_str}\n"
                            "Evaluate the user's audio in Chinese:\n"
                            "1. 原话听写\n"
                            "2. 成功用出了哪些目标语块，哪些没用上\n"
                            "3. 融合了全部目标语块的母语者自然口语示范版"
                        )
                        res3 = call_gemini(gemini_key, p3, daily_rec3.getvalue(), "audio/wav")
                        st.markdown(res3)

            if st.button("✅ 完成阶段三（今日 15 分钟全部通关！）", key="done_s3_btn"):
                c_db = get_conn()
                c_db.execute("UPDATE daily_plans SET stage3_done = 1 WHERE plan_date = ?", (today_str,))
                c_db.commit()
                c_db.close()
                st.balloons()
                st.toast("恭喜！今日 15 分钟定制训练已全部通关！")
                st.rerun()


# ==========================================
# 模块 0：种子裂变与弱点反哺中心
# ==========================================
elif module == "0️⃣ 种子裂变与弱点反哺中心":
    st.header("0️⃣ 种子裂变与弱点反哺中心")
    st.markdown("输入任意一个**日常/工作场景、技术话题、或刚看过的英文段落**，系统自动裂变出一整套全新的影子跟读稿、复述题和地道短语，并存入本地题库。")

    conn = get_conn()
    w_all = conn.execute("SELECT tag, hit_count, last_note FROM weakness_stats ORDER BY hit_count DESC").fetchall()
    packs = conn.execute("SELECT id, seed_input, shadow_text, follow_up_topics_json, suggested_chunks_json, created_at FROM derived_packs ORDER BY id DESC").fetchall()
    conn.close()

    col_gen, col_hist = st.columns([1.3, 1])

    with col_gen:
        st.subheader("🌱 从“种子”衍生全新训练包")
        seed_input = st.text_area(
            "输入话题、经历或英文素材种子",
            placeholder="例如：排查 Wi-Fi 信号干扰 / 解释为什么某个方案没按原计划推进 / 刚看完的一段精彩打斗或剧情",
            height=100,
        )
        focus_weakness = st.checkbox("🎯 优先针对我当前的高频弱点定制新内容", value=bool(w_all))

        if st.button("⚡ 裂变生成全新训练包", type="primary", use_container_width=True):
            if not seed_input.strip():
                st.warning("请先输入种子话题或素材。")
            else:
                weak_hint = ""
                if focus_weakness and w_all:
                    weak_hint = "User's top speaking weaknesses to target: " + ", ".join([f"{r[0]} ({r[1]}x)" for r in w_all[:4]])

                prompt = f"""
You are an English spoken-fluency coach. Based on the user's seed topic/material below, generate a fresh spoken English training pack in JSON format.
Seed: "{seed_input.strip()}"
{weak_hint}

Return strictly valid JSON with this schema:
{{
  "shadow_text": "A natural, conversational spoken English paragraph (4-6 sentences) using everyday phrasal verbs, contractions, and natural connectors.",
  "follow_up_topics": [
    "3-2-1 speaking topic 1 based on the seed",
    "3-2-1 speaking topic 2 exploring a twist or opinion",
    "3-2-1 speaking topic 3 connecting to real personal experience"
  ],
  "suggested_chunks": [
    {{
      "category": "高频短语动词 或 工作/生活万能句型 或 缓冲填充词（买时间）",
      "en_text": "short reusable phrase or sentence skeleton",
      "zh_meaning": "简明中文释义",
      "example_sentence": "natural spoken example sentence"
    }}
  ]
}}
Include 4 to 5 items in suggested_chunks.
"""
                with st.spinner("正在裂变生成全新的跟读稿、复述题与语块..."):
                    raw_json = call_gemini(gemini_key, prompt, json_mode=True)
                    try:
                        data = json.loads(raw_json)
                        c_db = get_conn()
                        c_db.execute(
                            "INSERT INTO derived_packs (seed_input, shadow_text, follow_up_topics_json, suggested_chunks_json, created_at) VALUES (?, ?, ?, ?, ?)",
                            (
                                seed_input.strip(),
                                data["shadow_text"],
                                json.dumps(data["follow_up_topics"], ensure_ascii=False),
                                json.dumps(data["suggested_chunks"], ensure_ascii=False),
                                datetime.now().strftime("%Y-%m-%d %H:%M"),
                            ),
                        )
                        c_db.commit()
                        c_db.close()
                        st.success("已生成并保存全新训练包！可在右侧查看或一键导入各训练模块。")
                        st.rerun()
                    except Exception as e:
                        st.error(f"解析生成结果失败：{e}\n\n原始输出：{raw_json}")

    with col_hist:
        st.subheader("📦 已衍生的训练包（持续累积）")
        if not packs:
            st.info("还没有衍生训练包，在左侧输入一个种子试试吧。")
        for pid, s_in, s_txt, f_json, c_json, c_at in packs:
            with st.expander(f"#{pid} {s_in[:28]}... ({c_at})", expanded=(pid == packs[0][0])):
                st.markdown("**跟读文本：**")
                st.write(s_txt)
                if st.button("📥 加载到“影子跟读”模块", key=f"load_sh_{pid}"):
                    st.session_state["injected_shadow_text"] = s_txt
                    st.toast("已载入影子跟读模块，切换侧边栏即可练习！")

                topics_list = json.loads(f_json)
                st.markdown("**衍生的 3-2-1 复述题：**")
                for t_idx, t_str in enumerate(topics_list):
                    st.markdown(f"- {t_str}")
                    if st.button("🎯 设为当前 3-2-1 复述题", key=f"load_tp_{pid}_{t_idx}"):
                        st.session_state["current_topic"] = t_str
                        st.toast("已设为 3-2-1 当前话题！")

                chunks_list = json.loads(c_json)
                st.markdown("**推荐入库语块：**")
                for ch_idx, ch in enumerate(chunks_list):
                    st.markdown(f"- **{ch['en_text']}**（{ch['zh_meaning']}）")
                    if st.button("➕ 存入我的语料库", key=f"save_ch_{pid}_{ch_idx}"):
                        add_chunk_to_db(ch["category"], ch["en_text"], ch["zh_meaning"], ch.get("example_sentence", ""))
                        st.toast(f"已收录：{ch['en_text']}")


# ==========================================
# 模块 1：精听拆音与影子跟读（支持本地音视频 + SRT 字幕按句切分）
# ==========================================
elif module == "1️⃣ 精听拆音与影子跟读":
    st.header("1️⃣ 精听拆音与影子跟读（Shadowing Lab）")
    st.markdown("支持**导入本地音/视频 + SRT 字幕按句切分**，或直接粘贴文本/加载裂变素材进行连读拆解与跟读对比。")

    col_left, col_right = st.columns([1.3, 1])

    with col_left:
        st.subheader("第一步：导入本地素材或选择跟读文本")
        source_mode = st.radio(
            "素材来源方式：",
            ["📂 导入本地音/视频 & SRT 字幕", "✍️ 文本粘贴 / 预设 / 裂变素材"],
            horizontal=True,
        )

        srt_segments = []
        uploaded_media = None

        if source_mode == "📂 导入本地音/视频 & SRT 字幕":
            u_media = st.file_uploader(
                "上传本地音频或视频文件（可选）",
                type=["mp3", "wav", "m4a", "mp4", "mkv", "webm"],
                key="shadow_media_uploader",
            )
            u_srt = st.file_uploader(
                "上传 SRT 字幕文件（推荐，用于按句/按时间轴切分）",
                type=["srt"],
                key="shadow_srt_uploader",
            )

            if u_media is not None:
                uploaded_media = u_media
                media_ext = os.path.splitext(u_media.name)[1].lower() or ".mp3"
                if media_ext in [".mp4", ".mkv", ".webm"]:
                    st.video(u_media.getvalue())
                else:
                    st.audio(u_media.getvalue())

            if u_srt is not None:
                raw_srt_bytes = u_srt.getvalue()
                srt_text = None
                for enc in ["utf-8-sig", "utf-8", "gb18030", "latin-1"]:
                    try:
                        srt_text = raw_srt_bytes.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                if srt_text:
                    srt_segments = parse_srt_content(srt_text)
                    st.success(f"已解析 {len(srt_segments)} 条字幕片段。")
                else:
                    st.error("无法识别 SRT 文件编码，请确认文件为文本格式。")

            if not shutil.which("ffmpeg") and uploaded_media is not None and srt_segments:
                st.caption("💡 提示：当前系统未检测到 `ffmpeg`，仍可播放完整音视频并按句听 TTS 示范；安装 `ffmpeg` 后可直接截取原声单句片段。")

            raw_text = "\n".join([seg["text"] for seg in srt_segments]) if srt_segments else ""

        else:
            preset_scripts = {
                "日常闲聊：周末计划与吐槽": (
                    "Honestly, I had a super hectic week at work, so I'm just gonna chill at home this weekend. "
                    "I kind of wanted to check out that new coffee shop downtown, but I'm way too tired to deal with the crowd. "
                    "What about you? Do you have anything fun planned?"
                ),
                "职场沟通：排查技术故障": (
                    "Hey, sorry to bother you, do you have a quick second? "
                    "I'm trying to figure out why the network keeps dropping on the third floor. "
                    "It was working fine yesterday, so I think it might have something to do with the latest update."
                ),
            }
            chosen_preset = st.selectbox("选择预设或使用裂变注入文本", ["自定义 / 裂变注入"] + list(preset_scripts.keys()))
            if "injected_shadow_text" in st.session_state and chosen_preset == "自定义 / 裂变注入":
                default_text = st.session_state["injected_shadow_text"]
            elif chosen_preset in preset_scripts:
                default_text = preset_scripts[chosen_preset]
            else:
                default_text = "I used to translate every single word in my head before speaking. Once I started practicing with short chunks, everything became way easier."

            raw_text = st.text_area("跟读文本（自动按句切分）", value=default_text, height=120)
            with st.expander("🌐 看不懂当前文本？点此万能实时翻译"):
                if st.button("立即翻译当前文本", key="btn_tr_shadow"):
                    with st.spinner("正在翻译..."):
                        st.session_state["tr_shadow_res"] = translate_any_text(gemini_key, raw_text)
                if "tr_shadow_res" in st.session_state:
                    st.info(st.session_state["tr_shadow_res"])
            plain_sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw_text.strip()) if s.strip()]
            srt_segments = [
                {"index": i + 1, "start": None, "end": None, "time_label": f"第 {i + 1} 句", "text": s}
                for i, s in enumerate(plain_sents)
            ]

        # 按句展示拆解与复读控件
        if srt_segments:
            st.markdown("#### 🔍 逐句切分、连读提示与单句复读")
            max_show = st.slider("单页最多显示句数（长字幕可分批浏览）", 5, max(10, len(srt_segments)), min(20, len(srt_segments)), 5)
            start_pos = st.number_input("起始句序号（从 1 开始）", min_value=1, max_value=len(srt_segments), value=1, step=1)
            visible_segs = srt_segments[start_pos - 1 : start_pos - 1 + max_show]

            for seg in visible_segs:
                s_idx = seg["index"]
                s_txt = seg["text"]
                with st.container(border=True):
                    st.markdown(f"**`{seg['time_label']}`**  {annotate_linking(s_txt)}")
                    c_orig, c_tts = st.columns([1, 1])

                    with c_orig:
                        if uploaded_media is not None and seg["start"] is not None:
                            if st.button("✂️ 播放原声片段", key=f"clip_btn_{s_idx}"):
                                m_ext = os.path.splitext(uploaded_media.name)[1].lower() or ".mp3"
                                c_key = hashlib.md5(f"{uploaded_media.name}|{seg['start']}|{seg['end']}".encode()).hexdigest()[:12]
                                clip_path = extract_media_clip(uploaded_media.getvalue(), m_ext, seg["start"], seg["end"], c_key)
                                st.session_state[f"clip_path_{s_idx}"] = clip_path or "NO_FFMPEG"

                            cached_clip = st.session_state.get(f"clip_path_{s_idx}")
                            if cached_clip and cached_clip != "NO_FFMPEG" and os.path.exists(cached_clip):
                                st.audio(cached_clip, format="audio/mp3")
                            elif cached_clip == "NO_FFMPEG":
                                st.caption("未检测到 `ffmpeg`，请用右侧 TTS 示范或播放原文件。")

                    with c_tts:
                        if st.button("🔊 TTS 跟读示范", key=f"tts_btn_{s_idx}"):
                            st.session_state[f"tts_path_{s_idx}"] = get_tts_audio(s_txt, voice_id, tts_speed)
                        if f"tts_path_{s_idx}" in st.session_state:
                            st.audio(st.session_state[f"tts_path_{s_idx}"], format="audio/mp3")

    with col_right:
        st.subheader("第二步：整段跟读与录音对比")
        if raw_text.strip():
            if st.button("🎧 生成当前文本标准 TTS 示范音频", use_container_width=True):
                # 整段合成时做适度长度保护，避免超长字幕等待过久
                capped_text = raw_text[:2500]
                st.session_state["full_shadow_audio"] = get_tts_audio(capped_text, voice_id, tts_speed)

        if "full_shadow_audio" in st.session_state:
            st.audio(st.session_state["full_shadow_audio"], format="audio/mp3")

        user_shadow_audio = st.audio_input("🎤 录制你的影子跟读", key="shadow_rec")
        if user_shadow_audio and st.button("🤖 AI 评估跟读并记录弱点"):
            with st.spinner("正在评估跟读..."):
                ref_excerpt = raw_text[:1500] if raw_text.strip() else "General spoken English shadowing"
                prompt = (
                    f"Listen to the user's shadowing attempt for: \"{ref_excerpt}\"\n"
                    "Respond in Chinese with:\n"
                    "1. 发音与连读反馈\n"
                    "2. 在最后一行用 `WEAKNESS_TAG: <短标签>` 标出最需改进的一项（如：连读吞音、重音节奏、元音饱满度）"
                )
                fb = call_gemini(gemini_key, prompt, user_shadow_audio.getvalue(), "audio/wav")
                st.markdown(fb)
                m = re.search(r"WEAKNESS_TAG:\s*(.+)", fb)
                if m:
                    record_weakness(m.group(1).strip(), ref_excerpt[:60])


# ==========================================
# 模块 2：3-2-1 限时压缩复述
# ==========================================
elif module == "2️⃣ 3-2-1 限时压缩复述":
    st.header("2️⃣ 3-2-1 限时压缩复述教练")

    topics_pool = [
        "Describe a technical problem or daily trouble you solved recently and how you fixed it.",
        "Talk about a movie, anime, or book you really enjoyed recently, and explain why it's worth watching.",
        "What does your typical workday or weekend look like? What part do you enjoy the most?",
        "If you could travel anywhere for two weeks without worrying about money, where would you go and why?",
    ]
    if "current_topic" not in st.session_state:
        st.session_state["current_topic"] = topics_pool[0]

    c1, c2 = st.columns([4, 1])
    with c1:
        st.session_state["current_topic"] = st.text_input("当前复述话题", value=st.session_state["current_topic"])
    with c2:
        st.write("")
        st.write("")
        if st.button("🎲 随机换题", use_container_width=True):
            st.session_state["current_topic"] = random.choice(topics_pool)
            st.rerun()

    round_choice = st.radio(
        "选择轮次：",
        ["第 1 轮：3 分钟（自由展开）", "第 2 轮：2 分钟（理顺逻辑）", "第 3 轮：1 分钟（极速提炼）"],
        horizontal=True,
    )
    target_seconds = 180 if "3 分钟" in round_choice else (120 if "2 分钟" in round_choice else 60)

    col_t, col_r = st.columns([1, 1.5])
    with col_t:
        if st.button(f"▶️ 启动 {target_seconds} 秒倒计时", use_container_width=True):
            ph = st.empty()
            for rem in range(target_seconds, -1, -1):
                mins, secs = divmod(rem, 60)
                ph.metric("剩余时间", f"{mins:02d}:{secs:02d}")
                time.sleep(1)

    with col_r:
        fluency_audio = st.audio_input("🎤 录制本轮复述", key=f"fluency_{target_seconds}")
        if fluency_audio and st.button("✨ AI 听写 + 地道改写 + 提取可入库语块", type="primary"):
            with st.spinner("正在分析你的复述并提炼新语块..."):
                prompt = f"""
The user is doing a 3-2-1 spoken English retelling on topic: "{st.session_state['current_topic']}".
Return strictly valid JSON:
{{
  "transcript": "accurate transcription of what the user said",
  "native_version": "natural, idiomatic spoken English version keeping the user's meaning",
  "weakness_tag": "short Chinese tag for main speaking bottleneck e.g. 脑内翻译停顿 / 缺少短语动词 / 句式单一",
  "new_chunks": [
    {{
      "category": "高频短语动词 或 工作/生活万能句型",
      "en_text": "reusable phrase",
      "zh_meaning": "中文释义",
      "example_sentence": "natural example"
    }}
  ]
}}
Provide 2 to 3 items in new_chunks based on what the user tried to express.
"""
                raw_out = call_gemini(gemini_key, prompt, fluency_audio.getvalue(), "audio/wav", json_mode=True)
                try:
                    res = json.loads(raw_out)
                    st.session_state["fluency_analysis"] = res
                    if res.get("weakness_tag"):
                        record_weakness(res["weakness_tag"], res.get("transcript", "")[:60])
                except Exception as e:
                    st.error(f"解析失败：{e}\n{raw_out}")

    if "fluency_analysis" in st.session_state:
        res = st.session_state["fluency_analysis"]
        st.divider()
        st.markdown(f"**你的原话听写：** {res.get('transcript', '')}")
        st.success(f"**母语者自然口语改写：** {res.get('native_version', '')}")
        if res.get("weakness_tag"):
            st.caption(f"已自动记录弱点标签：`{res['weakness_tag']}`")

        st.markdown("#### 📥 将本次衍生出的地道语块一键存入语料库：")
        for idx, ch in enumerate(res.get("new_chunks", [])):
            col_a, col_b = st.columns([4, 1])
            with col_a:
                st.markdown(f"- **{ch['en_text']}**（{ch['zh_meaning']}）— *{ch.get('example_sentence', '')}*")
            with col_b:
                if st.button("➕ 入库", key=f"imp_chunk_{idx}"):
                    add_chunk_to_db(ch["category"], ch["en_text"], ch["zh_meaning"], ch.get("example_sentence", ""))
                    st.toast(f"已加入语料库：{ch['en_text']}")


# ==========================================
# 模块 3：个人语料与救场话术库
# ==========================================
elif module == "3️⃣ 个人语料与救场话术库":
    st.header("3️⃣ 个人高频语料与“救场话术”库")
    tab_browse, tab_quiz, tab_add = st.tabs(["📚 语料库浏览", "🎯 弱点加权抽背 & 变体挑战", "➕ 手动添加"])

    conn = get_conn()
    rows = conn.execute("SELECT id, category, en_text, zh_meaning, example_sentence, mastery_level FROM chunks ORDER BY id DESC").fetchall()

    with tab_browse:
        for cid, cat, en_txt, zh_txt, ex_txt, mastery in rows:
            with st.container(border=True):
                c1, c2, c3 = st.columns([3.5, 1.5, 1])
                with c1:
                    st.markdown(f"`{cat}` **掌握度: {mastery}** — **{en_txt}**")
                    st.caption(f"释义：{zh_txt}" + (f" | 例句：{ex_txt}" if ex_txt else ""))
                with c2:
                    if st.button("🔊 听发音", key=f"b_tts_{cid}"):
                        st.session_state[f"b_aud_{cid}"] = get_tts_audio(ex_txt or en_txt, voice_id, tts_speed)
                    if f"b_aud_{cid}" in st.session_state:
                        st.audio(st.session_state[f"b_aud_{cid}"], format="audio/mp3")
                with c3:
                    if st.button("🗑️ 删除", key=f"b_del_{cid}"):
                        conn.execute("DELETE FROM chunks WHERE id = ?", (cid,))
                        conn.commit()
                        st.rerun()

    with tab_quiz:
        if rows:
            weights = [max(1, 6 - r[5]) for r in rows]
            if "weighted_q" not in st.session_state or st.button("🔄 抽新一道（低掌握度优先）"):
                st.session_state["weighted_q"] = random.choices(rows, weights=weights, k=1)[0]
                st.session_state["q_revealed"] = False
                st.session_state["q_variant"] = ""

            qid, qcat, qen, qzh, qex, qmast = st.session_state["weighted_q"]
            st.info(f"**类别：** `{qcat}` | **当前掌握度：** `{qmast}`\n\n### 中文提示：{qzh}")

            col_q1, col_q2, col_q3 = st.columns(3)
            with col_q1:
                if st.button("👀 显示答案"):
                    st.session_state["q_revealed"] = True
            with col_q2:
                if st.button("✅ 已掌握（掌握度 +1）"):
                    conn.execute("UPDATE chunks SET mastery_level = mastery_level + 1 WHERE id = ?", (qid,))
                    conn.commit()
                    st.toast("掌握度 +1！")
                    st.rerun()
            with col_q3:
                if st.button("🧬 AI 生成新语境变体句"):
                    v_prompt = f"Create 2 new natural spoken English sentences using '{qen}' ({qzh}) in different everyday situations, with brief Chinese translations."
                    st.session_state["q_variant"] = call_gemini(gemini_key, v_prompt)

            if st.session_state.get("q_revealed"):
                st.success(f"**目标表达：** {qen}\n\n**例句：** {qex or '无'}")
                st.audio(get_tts_audio(qex or qen, voice_id, tts_speed), format="audio/mp3")

            if st.session_state.get("q_variant"):
                st.markdown("**新语境变体：**")
                st.markdown(st.session_state["q_variant"])

    with tab_add:
        with st.form("manual_add"):
            cat_in = st.selectbox("分类", ["破冰开场白", "救场话术（没听清）", "缓冲填充词（买时间）", "高频短语动词", "工作/生活万能句型"])
            en_in = st.text_input("英文表达")
            zh_in = st.text_input("中文释义")
            ex_in = st.text_input("例句（可选）")
            if st.form_submit_button("保存"):
                if en_in and zh_in:
                    add_chunk_to_db(cat_in, en_in, zh_in, ex_in)
                    st.success("已保存！")
                    st.rerun()

    conn.close()


# ==========================================
# 模块 4：无压 AI 盲听语音对练
# ==========================================
elif module == "4️⃣ 无压 AI 盲听语音对练":
    st.header("4️⃣ 无压 AI 盲听语音对练")

    scene_options = {
        "☕ 咖啡馆/茶水间轻松破冰": "You are a friendly coworker chatting casually during a coffee break. Keep replies short (1-3 sentences) and end with a natural follow-up question.",
        "💻 技术/项目问题沟通": "You are an IT colleague discussing a troubleshooting issue or system update. Use natural spoken English, 2-3 sentences per turn.",
        "🎬 聊兴趣爱好与动漫/电影": "You are a friend chatting about favorite anime, action movies, or weekend hobbies. Use natural idioms and phrasal verbs, 2-3 sentences per turn.",
        "🔥 自定义自由话题对练": st.session_state.get("custom_roleplay_prompt", "You are a helpful native English conversation partner. Keep responses natural, concise, and conversational."),
    }

    selected_scene = st.selectbox("选择场景", list(scene_options.keys()))
    if selected_scene == "🔥 自定义自由话题对练":
        custom_p = st.text_input("输入自定义角色/话题设定", value=st.session_state.get("custom_roleplay_prompt", ""))
        if custom_p:
            st.session_state["custom_roleplay_prompt"] = custom_p
            scene_options[selected_scene] = custom_p

    if st.button("🔄 开启新对话"):
        st.session_state["chat_history"] = []
        st.rerun()

    if "chat_history" not in st.session_state:
        st.session_state["chat_history"] = []

    if len(st.session_state["chat_history"]) == 0 and st.button("🎙️ 让对方先开口", type="primary"):
        with st.spinner("对方正在开口..."):
            ai_first = call_gemini(gemini_key, f"{scene_options[selected_scene]}\nStart with a casual spoken opening line and question. Output ONLY the English line.")
            st.session_state["chat_history"].append({"role": "ai", "text": ai_first.strip(), "coach": ""})
            st.rerun()

    reveal_all = st.checkbox("👀 显示所有英文原文字幕（建议先盲听）", value=False)
    for idx, msg in enumerate(st.session_state["chat_history"]):
        if msg["role"] == "ai":
            with st.chat_message("assistant"):
                st.audio(get_tts_audio(msg["text"], voice_id, tts_speed), format="audio/mp3")
                if st.button("🐢 0.75x 慢速重听", key=f"slow_{idx}"):
                    st.audio(get_tts_audio(msg["text"], voice_id, 0.75), format="audio/mp3")
                if reveal_all:
                    st.write(msg["text"])
        else:
            with st.chat_message("user"):
                st.write(msg["text"])
                if msg.get("coach"):
                    with st.expander("💡 教练润色与建议", expanded=True):
                        st.markdown(msg["coach"])

    if len(st.session_state["chat_history"]) > 0:
        st.divider()
        u_audio = st.audio_input("🎤 语音回复", key=f"u_aud_{len(st.session_state['chat_history'])}")
        u_text = st.text_input("或文字回复", key=f"u_txt_{len(st.session_state['chat_history'])}")
        if st.button("📤 发送回复", type="primary") and (u_audio or u_text.strip()):
            with st.spinner("对方正在回复..."):
                hist_str = "\n".join([f"{'Partner' if m['role']=='ai' else 'User'}: {m['text']}" for m in st.session_state["chat_history"][-6:]])
                prompt = (
                    f"{scene_options[selected_scene]}\nRecent chat:\n{hist_str}\nText input: {u_text}\n"
                    "Return strictly in 3 parts separated by '|||':\n"
                    "USER_SAID: <transcription>\n|||\n"
                    "PARTNER_REPLY: <natural spoken reply, 1-3 sentences>\n|||\n"
                    "COACH_TIP: <concise Chinese tip on more natural phrasing + WEAKNESS_TAG: <short tag>>"
                )
                raw_r = call_gemini(gemini_key, prompt, u_audio.getvalue() if u_audio else None, "audio/wav")
                if "|||" in raw_r:
                    parts = [p.strip() for p in raw_r.split("|||")]
                    u_s = parts[0].replace("USER_SAID:", "").strip()
                    p_r = parts[1].replace("PARTNER_REPLY:", "").strip()
                    c_t = parts[2].replace("COACH_TIP:", "").strip() if len(parts) > 2 else ""
                    m = re.search(r"WEAKNESS_TAG:\s*(.+)", c_t)
                    if m:
                        record_weakness(m.group(1).strip(), u_s[:60])
                    st.session_state["chat_history"].append({"role": "user", "text": u_s, "coach": c_t})
                    st.session_state["chat_history"].append({"role": "ai", "text": p_r, "coach": ""})
                    st.rerun()
                else:
                    st.error(raw_r)