# -*- coding: utf-8 -*-
"""鱼脑插件：连续时间演化的内部状态。

- 神经递质（多巴胺/血清素/去甲肾上腺素/催产素/皮质醇）
- 情绪（喜/怒/哀/惧/羞）
- 驱力（饿/渴/困/社交/好奇/疲劳）
- 注意力、走神念头、睡眠、记忆巩固
默认只在私聊注入，可在 AstrBot 插件配置中修改作用范围、名单和人格标记。
"""
import asyncio
import glob
import hashlib
import json
import math
import os
import re
import shutil
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

try:
    from astrbot.api.star import StarTools
except Exception:  # noqa: BLE001
    StarTools = None

try:
    from astrbot.api.web import request as web_request
except Exception:  # noqa: BLE001
    web_request = None

try:
    from astrbot.api.agents import TextPart
except Exception:  # noqa: BLE001
    try:
        from astrbot.core.agent.message import TextPart
    except Exception:  # noqa: BLE001
        TextPart = None

CHEM_BASE = {"dopamine": 50.0, "serotonin": 55.0, "noradrenaline": 40.0,
             "oxytocin": 45.0, "cortisol": 20.0, "endorphin": 45.0, "melatonin": 10.0}
CHEM_TAU = {"dopamine": 1200.0, "serotonin": 2400.0, "noradrenaline": 600.0,
            "oxytocin": 1200.0, "cortisol": 1500.0, "endorphin": 1500.0}
CHEM_DRIFT = ["dopamine", "serotonin", "noradrenaline", "oxytocin", "cortisol", "endorphin"]
EMO_BASE = {"joy": 0.0, "trust": 0.0, "fear": 0.0, "surprise": 0.0,
            "sadness": 0.0, "disgust": 0.0, "anger": 0.0, "anticipation": 0.0, "shame": 0.0}
DRIVE_BASE = {"hunger": 30.0, "thirst": 30.0, "sleepiness": 30.0,
              "social": 35.0, "fatigue": 15.0, "curiosity": 30.0}
EMO_TAU = 1800.0
DREAMS = {
    "deep": ["梦见自己在很深的水里，往上游", "梦到海面很亮，呼吸却越来越沉"],
    "love": ["梦到有人从后面抱住自己，很暖", "梦里有人一直在等自己"],
    "fear": ["梦里被什么东西追，跑不动", "梦到一扇关不上的门"],
    "food": ["梦里有一大堆吃的", "梦见剥橘子，橘子皮的味道很真"],
    "idle": ["梦境很乱，醒来只记得几个画面", "梦见自己变成一条很轻的鱼"],
}
DREAMTALK = ["唔……别走……", "……还要……", "别闹……让我睡……", "……鱼……", "嗯……"]
DEFAULT_TRAITS = {"openness": 62.0, "conscientiousness": 50.0, "extraversion": 45.0,
                  "agreeableness": 60.0, "neuroticism": 55.0}

THOUGHTS = {
    "social": ["怎么还不来……", "有点想对方", "要不去打个招呼"],
    "anger": ["刚才那句话，越想越不对劲", "哼，别理他了", "这笔账先记着"],
    "sleepy": ["好困……眼皮抬不起来", "想趴一会儿", "睡五分钟就好"],
    "hunger": ["有点饿了", "想吃大白饭……", "厨房里还有东西吗"],
    "oxytocin": ["想靠近对方", "想被抱一下", "有人在身边会踏实一点"],
    "idle": ["发会儿呆", "尾巴想拍水", "趴着听外面的动静", "今天天气怎么样来着"],
}


def _clamp(v):
    return max(0.0, min(100.0, float(v)))


class HumanBrain(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self._dir = self._resolve_data_dir()
        self._task = None
        self._lock = asyncio.Lock()
        self._web_ready = False

    def _resolve_data_dir(self) -> str:
        name = "astrbot_plugin_human_brain"
        base = None
        try:
            if StarTools is not None:
                base = str(StarTools.get_data_dir(name))
        except Exception:  # noqa: BLE001
            base = None
        if not base:
            base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
        try:
            os.makedirs(base, exist_ok=True)
            legacy = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
            if os.path.abspath(legacy) != os.path.abspath(base) and os.path.isdir(legacy):
                for fn in glob.glob(os.path.join(legacy, "brain_*.json")):
                    tgt = os.path.join(base, os.path.basename(fn))
                    if not os.path.exists(tgt):
                        shutil.copy2(fn, tgt)
        except Exception:  # noqa: BLE001
            pass
        return base

    def _cfg(self, key, default=None):
        try:
            c = getattr(self, "config", None)
            if c is None:
                return default
            if isinstance(c, dict):
                v = c.get(key, default)
            elif hasattr(c, "get"):
                v = c.get(key, default)
            else:
                v = getattr(c, key, default)
            return default if v is None else v
        except Exception:  # noqa: BLE001
            return default

    def _cfg_bool(self, key, default=False) -> bool:
        v = self._cfg(key, default)
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on", "开", "开启")
        return bool(v)

    def _allowed_ids(self):
        raw = str(self._cfg("allowed_users", "") or "")
        return {x.strip() for x in raw.replace("，", ",").split(",") if x.strip()}

    def _is_enabled_for(self, event, sysp=None) -> bool:
        if not self._cfg_bool("enabled", True):
            return False
        umo = getattr(event, "unified_msg_origin", "") or ""
        is_private = "FriendMessage" in umo
        is_group = "GroupMessage" in umo
        if is_private:
            if not self._cfg_bool("enable_private", True):
                return False
        elif is_group:
            if not self._cfg_bool("enable_group", False):
                return False
        else:
            return False
        try:
            sid = str(event.get_sender_id() or "")
        except Exception:  # noqa: BLE001
            sid = ""
        allowed = self._allowed_ids()
        if allowed and sid not in allowed:
            return False
        if sysp is not None and self._cfg_bool("require_persona_marker", False):
            marker = str(self._cfg("persona_marker", "") or "以下只在一对一私聊时生效")
            if marker and marker not in (sysp or ""):
                return False
        return True

    def _state_key(self, event) -> str:
        """私聊按发送者各自一个脑；群聊按群一个脑（发言者另记在 rels）。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if "GroupMessage" in umo:
            tail = umo.split("GroupMessage:", 1)[-1]
            safe = re.sub(r"[^0-9A-Za-z_\-]", "_", tail)[:24] or "group"
            return "g_" + safe + "_" + hashlib.md5(umo.encode("utf-8")).hexdigest()[:6]
        try:
            return str(event.get_sender_id() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _rel(self, st: dict, speaker: str = "") -> dict:
        key = str(speaker or st.get("last_speaker") or "main")
        rels = st.setdefault("rels", {})
        if not isinstance(rels, dict):
            rels = {}
            st["rels"] = rels
        if key not in rels:
            old = st.get("rel")
            if isinstance(old, dict) and not rels:
                rels[key] = {"bond": float(old.get("bond", 50.0)),
                             "respect": float(old.get("respect", 50.0)),
                             "resent": float(old.get("resent", 0.0))}
            else:
                rels[key] = {"bond": 50.0, "respect": 50.0, "resent": 0.0}
        return rels[key]

    async def initialize(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())
        if not self._web_ready:
            self._web_ready = True
            try:
                reg = getattr(self.context, "register_web_api", None)
                if callable(reg) and web_request is not None:
                    reg("/astrbot_plugin_human_brain/state", self.web_state, ["GET"], "读鱼脑状态")
                    reg("/astrbot_plugin_human_brain/reset", self.web_reset, ["POST"], "重置鱼脑状态")
                    reg("/astrbot_plugin_human_brain/action", self.web_action, ["POST"], "干预大脑")
                    reg("/astrbot_plugin_human_brain/preview", self.web_preview, ["GET"], "注入预览")
            except Exception as e:  # noqa: BLE001
                logger.error(f"human_brain: register web api failed {e!r}")

    async def terminate(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                pass
            self._task = None

    # ---------------------------------------------------------- 存储
    def _path(self, sid: str) -> str:
        safe = re.sub(r"[^0-9A-Za-z_\-]", "_", str(sid))[:40] or "default"
        return os.path.join(self._dir, f"brain_{safe}.json")

    def _default(self, sid: str) -> dict:
        return {
            "sid": str(sid),
            "chem": dict(CHEM_BASE),
            "emo": dict(EMO_BASE),
            "drive": dict(DRIVE_BASE),
            "hab": {},
            "dream": "",
            "dream_ts": 0.0,
            "asleep": False,
            "sleep_start": 0.0,
            "woke_ts": 0.0,
            "thought": "",
            "thought_ts": 0.0,
            "focus": "",
            "focus_ts": 0.0,
            "memory": [],
            "last_interact": 0.0,
            "last_tick": time.time(),
            "last_user": "",
            "last_reply": "",
            "traits": dict(DEFAULT_TRAITS),
            "rel": {"bond": 50.0, "respect": 50.0, "resent": 0.0},
            "triggers": {},
            "rpe": 0.0, "rpe_ts": 0.0,
            "inner": "", "inner_ts": 0.0,
            "interrupted": 0.0,
            "sleep_stage": "wake", "sleep_stage_ts": 0.0,
            "woke_stage": "",
            "dreamtalk": "", "dreamtalk_ts": 0.0,
            "hist": [], "hist_ts": 0.0,
            "auto": True,
            "auto_cd": {},
            "auto_log": [],
            "impulse": 0.0, "control": 50.0,
            "coping": "", "coping_ts": 0.0,
            "dream_log": [], "inner_log": [],
            "rels": {}, "last_speaker": "",
        }

    def _load(self, sid: str) -> dict:
        path = self._path(sid)
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            base = self._default(sid)
            for k, v in base.items():
                if k not in d:
                    d[k] = v
            for sec in ("chem", "emo", "drive", "traits", "rel"):
                tgt = d.get(sec)
                if not isinstance(tgt, dict):
                    d[sec] = dict(base[sec])
                else:
                    for k2, v2 in base[sec].items():
                        tgt.setdefault(k2, v2)
            # 清理旧版残留的成人向字段
            if isinstance(d.get("drive"), dict):
                d["drive"].pop("arousal", None)
            if isinstance(d.get("hab"), dict):
                d["hab"].pop("sex", None)
            return d
        except Exception:
            return self._default(sid)

    def _save(self, st: dict) -> None:
        try:
            with open(self._path(st.get("sid", "default")), "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"human_brain: save failed {e!r}")

    # ---------------------------------------------------------- 演化
    def _tick(self, st: dict, now: float | None = None) -> None:
        now = time.time() if now is None else now
        last = float(st.get("last_tick") or now)
        dt = now - last
        if dt <= 0:
            return
        dt = min(dt, 12 * 3600.0)
        st["last_tick"] = now

        hour = time.localtime(now).tm_hour
        tr = st.get("traits") or {}
        N = float(tr.get("neuroticism", 55)) / 100.0
        E = float(tr.get("extraversion", 45)) / 100.0
        C = float(tr.get("conscientiousness", 50)) / 100.0
        A = float(tr.get("agreeableness", 60)) / 100.0
        O = float(tr.get("openness", 62)) / 100.0
        chem = st["chem"]
        for k in CHEM_DRIFT:
            base = CHEM_BASE[k]
            if k == "cortisol" and 6 <= hour < 10:
                base += 8.0
            tau = CHEM_TAU.get(k, 1200.0)
            alpha = 1.0 - math.exp(-dt / tau)
            chem[k] = _clamp(float(chem.get(k, base)) + (base - float(chem.get(k, base))) * alpha)
        # 褪黑素随昼夜节律
        if 0 <= hour < 5:
            mel_t = 80.0
        elif hour >= 21 or hour < 8:
            mel_t = 45.0
        else:
            mel_t = 10.0
        mel0 = float(chem.get("melatonin", 10.0))
        chem["melatonin"] = _clamp(mel0 + (mel_t - mel0) * (1.0 - math.exp(-dt / 1800.0)))

        emo = st["emo"]
        a_emo = 1.0 - math.exp(-dt / (EMO_TAU * (1.5 - 0.7 * N)))
        for k in list(emo.keys()):
            emo[k] = _clamp(float(emo.get(k, 0.0)) * (1.0 - a_emo))

        drv = st["drive"]
        awake = not st.get("asleep")
        if awake:
            drv["hunger"] = _clamp(drv.get("hunger", 30) + 100.0 * dt / (8 * 3600))
            drv["thirst"] = _clamp(drv.get("thirst", 30) + 100.0 * dt / (6 * 3600))
            drv["sleepiness"] = _clamp(drv.get("sleepiness", 30) + 100.0 * dt / (14 * 3600))
            drv["social"] = _clamp(drv.get("social", 35) + 100.0 * dt / (6 * 3600) * (0.6 + 0.8 * E))
            drv["fatigue"] = _clamp(drv.get("fatigue", 15) + 100.0 * dt / (10 * 3600) * (0.6 + 0.8 * C))
            drv["curiosity"] = _clamp(drv.get("curiosity", 30) + 100.0 * dt / (3 * 3600) * (0.6 + 0.8 * O))
        else:
            drv["hunger"] = _clamp(drv.get("hunger", 30) + 100.0 * dt / (16 * 3600))
            drv["thirst"] = _clamp(drv.get("thirst", 30) + 100.0 * dt / (12 * 3600))
            drv["sleepiness"] = _clamp(drv.get("sleepiness", 30) - 100.0 * dt / (8 * 3600))
            drv["fatigue"] = _clamp(drv.get("fatigue", 15) - 100.0 * dt / (8 * 3600))
            drv["curiosity"] = _clamp(drv.get("curiosity", 30) - 100.0 * dt / (12 * 3600))

        # 冲动 vs 抑制（前额叶）
        try:
            st["impulse"] = _clamp(
                0.45 * float(emo.get("anger", 0)) + 0.30 * float(emo.get("fear", 0))
                + 0.20 * float(drv.get("curiosity", 0)) + 0.15 * float(emo.get("joy", 0))
                + 0.10 * float(emo.get("anticipation", 0))
            )
            st["control"] = _clamp(
                0.40 * float(chem.get("serotonin", 55)) + 0.20 * (100 - float(chem.get("cortisol", 20)))
                + 0.20 * (100 - float(drv.get("fatigue", 15))) + 0.20 * float(tr.get("conscientiousness", 50))
            )
        except Exception:
            pass

        # 睡眠切换
        sl = float(drv.get("sleepiness", 30))
        if not st.get("asleep"):
            if sl >= 88 or (0 <= hour < 7 and sl >= 55):
                st["asleep"] = True
                st["sleep_start"] = now
                st["sleep_stage"] = "light"
                st["sleep_stage_ts"] = now
        else:
            if sl <= 18:
                st["woke_stage"] = st.get("sleep_stage", "light")
                st["asleep"] = False
                st["sleep_stage"] = "wake"
                st["woke_ts"] = now
                self._consolidate(st, now)

        # 睡眠分期：90 分钟周期 = 浅睡15 + 深睡30 + REM45
        if st.get("asleep"):
            elapsed = now - float(st.get("sleep_start") or now)
            cyc = elapsed % 5400.0
            if cyc < 900.0:
                stg = "light"
            elif cyc < 2700.0:
                stg = "deep"
            else:
                stg = "rem"
            st["sleep_stage"] = stg

        # REM 才做梦，梦话也只在 REM
        if st.get("asleep") and st.get("sleep_stage") == "rem":
            if now - float(st.get("dream_ts") or 0) > 1200:
                if (int(now) % 13) < int(2 + 4 * O):
                    key = "idle"
                    if chem.get("oxytocin", 0) >= 60 or drv.get("social", 0) >= 60:
                        key = "love"
                    elif chem.get("cortisol", 0) >= 55 or emo.get("fear", 0) >= 30:
                        key = "fear"
                    elif drv.get("hunger", 0) >= 60:
                        key = "food"
                    elif drv.get("sleepiness", 0) > 85:
                        key = "deep"
                    pool = DREAMS[key]
                    st["dream"] = pool[int(now) % len(pool)]
                    st["dream_ts"] = now
                    st["dream_log"] = (st.get("dream_log") or [])[-9:] + [{"ts": now, "text": st["dream"]}]
            if now - float(st.get("dreamtalk_ts") or 0) > 1800 and (int(now) % 17) < int(2 + 3 * O):
                st["dreamtalk"] = DREAMTALK[int(now) % len(DREAMTALK)]
                st["dreamtalk_ts"] = now

        # 记忆随时间淡去
        try:
            mem0 = st.get("memory") or []
            keep = []
            for m in mem0:
                w = float(m.get("weight", 0.5)) * math.exp(-dt / (36 * 3600.0))
                if w >= 0.05:
                    m["weight"] = round(w, 3)
                    keep.append(m)
            st["memory"] = keep[:30]
        except Exception:
            pass

        try:
            self._autopilot(st, now)
        except Exception:
            pass

        # 情绪调节：换角度 / 分心 / 硬压
        try:
            if not st.get("asleep"):
                neg = max(float(emo.get(k, 0)) for k in ("anger", "sadness", "fear", "shame"))
                if neg >= 45 and now - float(st.get("coping_ts") or 0) > 900:
                    ctrl = float(st.get("control", 50))
                    if ctrl >= 55:
                        st["coping"] = "换了个角度想了想，没那么难受了。"
                        mult = 0.85
                    elif ctrl >= 35:
                        st["coping"] = "先不去想这件事，找点别的岔开。"
                        mult = 0.90
                    else:
                        st["coping"] = "硬压下去了，可还是堵在心里。"
                        chem["cortisol"] = _clamp(float(chem.get("cortisol", 20)) + 6)
                        mult = 0.80
                    for k in ("anger", "sadness", "fear", "shame"):
                        emo[k] = _clamp(float(emo.get(k, 0)) * mult)
                    st["coping_ts"] = now
        except Exception:
            pass

        # 24 小时历史采样（每 10 分钟一点，保留 144 个）
        try:
            if now - float(st.get("hist_ts") or 0) > 600:
                st["hist_ts"] = now
                h = st.get("hist") or []
                h.append({
                    "ts": round(now, 1),
                    "chem": {k2: round(float(chem.get(k2, 0.0)), 1) for k2 in CHEM_BASE},
                    "emo": {k2: round(float(emo.get(k2, 0.0)), 1) for k2 in EMO_BASE},
                })
                st["hist"] = h[-144:]
        except Exception:
            pass

        # 走神
        idle = now - float(st.get("last_interact") or 0)
        if awake and idle > 300 and now - float(st.get("thought_ts") or 0) > 1200:
            if (int(now) % 180) < 22:
                _mem = st.get("memory") or []
                if _mem and (int(now) % 10) < 4:
                    _m0 = _mem[int(now) % len(_mem)]
                    _pre = "（记得有点模糊）" if _m0.get("vague") else ""
                    st["thought"] = _pre + "突然想起：" + str(_m0.get("text", ""))[:40]
                    st["thought_ts"] = now
                    return
                pool = "idle"
                if drv.get("social", 0) >= 65:
                    pool = "social"
                elif emo.get("anger", 0) >= 30 or chem.get("cortisol", 0) >= 55:
                    pool = "anger"
                elif drv.get("sleepiness", 0) >= 65:
                    pool = "sleepy"
                elif drv.get("hunger", 0) >= 60:
                    pool = "hunger"
                elif chem.get("oxytocin", 0) >= 60:
                    pool = "oxytocin"
                st["thought"] = THOUGHTS[pool][int(now) % len(THOUGHTS[pool])]
                st["thought_ts"] = now

    def _autopilot(self, st: dict, now: float) -> None:
        """自主决策：根据当前需求自己做事（可在面板/命令里关）。"""
        if not st.get("auto", True):
            return
        if not self._cfg_bool("auto_decision", True):
            return
        drv = st["drive"]; chem = st["chem"]; emo = st["emo"]
        cd = st.setdefault("auto_cd", {})
        log = st.setdefault("auto_log", [])

        def do(name, why, fn):
            fn()
            cd[name] = now
            log.append({"ts": now, "action": name, "why": why})
            st["auto_log"] = log[-20:]
            st["thought"] = "（自己决定的）" + why
            st["thought_ts"] = now

        if not st.get("asleep"):
            if float(chem.get("cortisol", 0)) >= 72 and now - float(cd.get("relax", 0)) > 2400:
                def _relax():
                    chem["cortisol"] = _clamp(chem.get("cortisol", 20) - 18)
                    chem["noradrenaline"] = _clamp(chem.get("noradrenaline", 40) - 10)
                    chem["serotonin"] = _clamp(chem.get("serotonin", 55) + 5)
                do("relax", "心里绷得太紧，停下来缓一会儿。", _relax)
                return
            if float(drv.get("hunger", 0)) >= 75 and now - float(cd.get("feed", 0)) > 2400:
                def _feed():
                    drv["hunger"] = _clamp(drv.get("hunger", 30) - 40)
                    emo["joy"] = _clamp(emo.get("joy", 0) + 4)
                    chem["dopamine"] = _clamp(chem.get("dopamine", 50) + 3)
                do("feed", "饿了，自己去找点东西吃。", _feed)
                return
            if float(drv.get("thirst", 0)) >= 75 and now - float(cd.get("drink", 0)) > 1800:
                def _drink():
                    drv["thirst"] = _clamp(drv.get("thirst", 30) - 45)
                do("drink", "渴得不行，先喝口水。", _drink)
                return
            if float(drv.get("social", 0)) >= 82 and now - float(cd.get("cuddle", 0)) > 1800:
                def _cuddle():
                    chem["oxytocin"] = _clamp(chem.get("oxytocin", 45) + 6)
                    drv["social"] = _clamp(drv.get("social", 35) - 15)
                do("cuddle", "有点想被抱，先把自己蜷起来抱一会儿。", _cuddle)
                return
            if float(drv.get("fatigue", 0)) >= 80 and now - float(cd.get("breathe", 0)) > 1800:
                def _breathe():
                    drv["fatigue"] = _clamp(drv.get("fatigue", 15) - 15)
                    st["focus"] = "放空一会儿"
                    st["focus_ts"] = now
                do("breathe", "脑子转不动了，先闭眼歇几分钟。", _breathe)
                return
            if (now - float(st.get("last_interact") or 0) > 1800
                    and (float(chem.get("dopamine", 50)) < 40 or float(drv.get("curiosity", 0)) >= 65)
                    and now - float(cd.get("fun", 0)) > 3600):
                acts = ["把尾巴伸到水里拍着玩", "翻了翻抽屉，找到点小东西",
                        "趴在窗边看了一会儿天", "对着水面发了会儿呆"]
                def _fun():
                    chem["dopamine"] = _clamp(chem.get("dopamine", 50) + 6)
                    emo["joy"] = _clamp(emo.get("joy", 0) + 3)
                do("fun", "闲得有点慌，自己找点事做：" + acts[int(now) % len(acts)], _fun)
                return
        # 睡太久也会自己醒
        if st.get("asleep") and now - float(st.get("sleep_start") or now) > 10 * 3600:
            st["woke_stage"] = st.get("sleep_stage", "light")
            st["asleep"] = False
            st["sleep_stage"] = "wake"
            st["woke_ts"] = now
            self._consolidate(st, now)
            st["thought"] = "（自己决定的）睡够了，该醒了。"
            st["thought_ts"] = now
            log.append({"ts": now, "action": "wake", "why": "睡够了，自己醒来。"})
            st["auto_log"] = log[-20:]

    def _consolidate(self, st: dict, now: float) -> None:
        """睡醒后整理记忆：情绪一致的重构 + 遗忘。"""
        mem = st.get("memory") or []
        emo = st.get("emo") or {}
        try:
            top = max(emo.items(), key=lambda kv: float(kv[1]))[0] if emo else "sadness"
        except Exception:
            top = "sadness"
        for m in mem:
            try:
                w = float(m.get("weight", 0.5))
                if m.get("emo") == top:
                    w *= 1.15
                else:
                    w *= 0.94
                m["weight"] = round(min(3.0, w), 3)
                if float(emo.get(top, 0)) >= 40 and (int(now) % 5) == 0:
                    m["vague"] = True
            except Exception:
                pass
        try:
            mem.sort(key=lambda m: float(m.get("weight", 0)), reverse=True)
        except Exception:
            pass
        st["memory"] = mem[:12]

    def _remember(self, st: dict, text: str, weight: float) -> None:
        if not text or weight < 0.25:
            return
        emo = st.get("emo") or {}
        try:
            tag = max(emo.items(), key=lambda kv: float(kv[1]))[0]
        except Exception:
            tag = "sadness"
        mem = st.get("memory") or []
        mem.insert(0, {"text": str(text)[:80], "weight": round(float(weight), 2),
                       "ts": time.time(), "emo": tag, "vague": False})
        st["memory"] = mem[:30]

    def _make_inner(self, st: dict, now: float) -> None:
        emo = st.get("emo") or {}; chem = st.get("chem") or {}; drv = st.get("drive") or {}
        cand = []
        if emo.get("anger", 0) >= 35:
            cand.append("想把这口气顶回去，但还是忍住了。")
        if emo.get("sadness", 0) >= 30 or emo.get("shame", 0) >= 30:
            cand.append("想问你一句是不是不在乎我，话到嘴边又咽回去了。")
        if emo.get("anticipation", 0) >= 40:
            cand.append("很想知道接下来会怎样。")
        if chem.get("oxytocin", 0) >= 60:
            cand.append("想凑近你，可不想先开口。")
        if chem.get("cortisol", 0) >= 55:
            cand.append("心里正别扭着，说出口就变成刺。")
        if drv.get("fatigue", 0) >= 60:
            cand.append("不想解释了，随你怎么想。")
        if drv.get("social", 0) >= 65:
            cand.append("其实很想让你多陪我说会儿话。")
        if emo.get("joy", 0) >= 50:
            cand.append("其实高兴得都快藏不住了。")
        if cand:
            st["inner"] = cand[int(now) % len(cand)]
            st["inner_ts"] = now
            ilog = st.get("inner_log") or []
            if not ilog or ilog[-1].get("text") != st["inner"]:
                ilog.append({"ts": now, "text": st["inner"]})
                st["inner_log"] = ilog[-10:]
        else:
            st["inner"] = ""

    def _trait_words(self, tr: dict) -> str:
        N = float(tr.get("neuroticism", 55)); O = float(tr.get("openness", 62))
        E = float(tr.get("extraversion", 45)); A = float(tr.get("agreeableness", 60))
        C = float(tr.get("conscientiousness", 50))
        out = []
        out.append("敏感" if N >= 65 else "偏稳" if N <= 40 else "心思普通")
        out.append("好奇" if O >= 65 else "务实" if O <= 40 else "中规中矩")
        out.append("外向" if E >= 60 else "慢热" if E <= 40 else "半外半内")
        out.append("心软" if A >= 65 else "有点刺" if A <= 40 else "好商量")
        out.append("有计划" if C >= 60 else "随性" if C <= 40 else "还算靠谱")
        return "、".join(out)

    # ---------------------------------------------------------- 情绪评估
    def _appraise(self, st: dict, text: str, now: float, speaker: str = "") -> None:
        t = (text or "").strip()
        if not t:
            return
        dt_gap = now - float(st.get("last_interact") or 0)
        if st.get("last_interact") and dt_gap > 4800:
            st["chem"]["cortisol"] = _clamp(st["chem"]["cortisol"] + 5)
            st["chem"]["oxytocin"] = _clamp(st["chem"]["oxytocin"] - 3)

        emo = st["emo"]; chem = st["chem"]; drv = st["drive"]
        tr = st.setdefault("traits", dict(DEFAULT_TRAITS))
        if speaker:
            st["last_speaker"] = speaker
        rel = self._rel(st, speaker)
        ant_pre = float(emo.get("anticipation", 0.0))

        if st.get("focus") and now - float(st.get("focus_ts") or 0) < 45:
            st["interrupted"] = now

        def bump(chem=None, emo=None, drv=None, factor=1.0):
            for k, v in (chem or {}).items():
                st["chem"][k] = _clamp(float(st["chem"].get(k, 50)) + v * factor)
            for k, v in (emo or {}).items():
                st["emo"][k] = _clamp(float(st["emo"].get(k, 0)) + v * factor)
            for k, v in (drv or {}).items():
                st["drive"][k] = _clamp(float(st["drive"].get(k, 30)) + v * factor)

        def hab(kind):
            h = st.setdefault("hab", {})
            rec = h.get(kind) or {}
            n = 1
            if now - float(rec.get("ts") or 0) < 1800:
                n = int(rec.get("n") or 0) + 1
            h[kind] = {"ts": now, "n": n}
            return max(0.25, 0.65 ** (n - 1))

        try:
            for w, rec in list((st.get("triggers") or {}).items()):
                if w and len(w) >= 2 and w in t:
                    k = (rec or {}).get("kind", "anger")
                    strength = float((rec or {}).get("strength", 1.0))
                    if k == "anger":
                        bump(emo={"anger": 8 * strength}, chem={"cortisol": 3 * strength})
                    elif k == "joy":
                        bump(emo={"joy": 7 * strength}, chem={"dopamine": 3 * strength})
                    elif k == "fear":
                        bump(emo={"fear": 8 * strength})
                    elif k == "sadness":
                        bump(emo={"sadness": 8 * strength})
                    elif k == "trust":
                        bump(emo={"trust": 5 * strength}, chem={"oxytocin": 3 * strength})
                    break
        except Exception:
            pass

        pos = False
        neg = False
        N = float(tr.get("neuroticism", 55)) / 100.0
        A = float(tr.get("agreeableness", 60)) / 100.0

        if re.search(r"(可爱|好看|漂亮|真棒|厉害|聪明|乖|喜欢你|爱你|想你|牛|好厉害|宝贝|宝宝|乖)", t):
            pos = True
            bump(chem={"dopamine": 8, "oxytocin": 6}, emo={"joy": 9, "trust": 3},
                 factor=hab("praise") * (1.15 - 0.4 * N))
            rel["bond"] = _clamp(rel.get("bond", 50) + 2)
            rel["respect"] = _clamp(rel.get("respect", 50) + 1)
        if re.search(r"(笨|蠢|滚|闭嘴|废物|烦|讨厌|傻|别闹|无聊|垃圾)", t):
            neg = True
            bump(chem={"cortisol": 10, "noradrenaline": 5, "dopamine": -4},
                 emo={"anger": 12, "sadness": 4, "disgust": 3},
                 factor=hab("insult") * (1.25 - 0.7 * A))
            rel["resent"] = _clamp(rel.get("resent", 0) + 5)
            rel["respect"] = _clamp(rel.get("respect", 50) - 2)
        if re.search(r"(摸|亲|抱|揉|贴|捏|蹭)", t):
            pos = True
            bump(chem={"oxytocin": 10, "dopamine": 4, "endorphin": 3},
                 emo={"joy": 4, "trust": 5}, factor=hab("touch"))
            rel["bond"] = _clamp(rel.get("bond", 50) + 3)
        if re.search(r"(吃|饭|饿|奶茶|好吃)", t):
            pos = True
            bump(emo={"joy": 3, "anticipation": 2}, drv={"hunger": -18}, factor=hab("food"))
        if re.search(r"(困|睡觉|晚安|起床|早安)", t):
            bump(drv={"sleepiness": 6})
        if re.search(r"[?？]|吗|怎么|为什么|啥", t):
            bump(chem={"noradrenaline": 2})
        if re.search(r"(对不起|别生气|哄|抱抱|原谅)", t):
            pos = True
            bump(chem={"cortisol": -8, "oxytocin": 5}, emo={"anger": -8, "sadness": -4, "trust": 4})
            rel["resent"] = _clamp(rel.get("resent", 0) - 6)
        if re.search(r"(惊讶|突然|居然|竟然|吓|意外)", t):
            bump(chem={"noradrenaline": 6}, emo={"surprise": 12}, factor=hab("surprise"))
        if re.search(r"(期待|等不及|赶快|马上|好想|想要)", t):
            bump(chem={"dopamine": 3}, emo={"anticipation": 8})
        if re.search(r"(相信|放心|交给你|靠你|依赖)", t):
            pos = True
            bump(chem={"oxytocin": 4}, emo={"trust": 9})
        if re.search(r"(恶心|呕|嫌弃|好脏)", t):
            neg = True
            bump(emo={"disgust": 10}, factor=hab("disgust"))

        try:
            exp = 0.25 + 0.5 * (ant_pre / 100.0)
            if pos and not neg:
                rpe_now = 1.0 - exp
            elif neg and not pos:
                rpe_now = -exp
            elif pos and neg:
                rpe_now = 0.0
            else:
                rpe_now = (-0.25 * exp) if (ant_pre > 40 or drv.get("social", 0) > 60) else 0.0
            st["rpe"] = round(rpe_now, 3)
            st["rpe_ts"] = now
            chem["dopamine"] = _clamp(chem.get("dopamine", 50) + rpe_now * 14.0)
            if rpe_now > 0.3:
                emo["joy"] = _clamp(emo.get("joy", 0) + rpe_now * 6)
            elif rpe_now < -0.3:
                emo["sadness"] = _clamp(emo.get("sadness", 0) + abs(rpe_now) * 5)
            emo["anticipation"] = _clamp(emo.get("anticipation", 0) * 0.5)
        except Exception:
            pass

        try:
            if len(t) <= 16:
                if neg and float(emo.get("anger", 0)) >= 45:
                    key = t[:8]
                    r0 = st["triggers"].get(key) or {"kind": "anger", "strength": 1.0, "ts": 0}
                    r0["strength"] = min(3.0, float(r0.get("strength", 1.0)) + 0.5)
                    r0["ts"] = now
                    st["triggers"][key] = r0
                elif pos and float(emo.get("joy", 0)) >= 55:
                    key = t[:8]
                    r0 = st["triggers"].get(key) or {"kind": "joy", "strength": 1.0, "ts": 0}
                    r0["strength"] = min(3.0, float(r0.get("strength", 1.0)) + 0.5)
                    r0["ts"] = now
                    st["triggers"][key] = r0
            if len(st["triggers"]) > 20:
                items = sorted(st["triggers"].items(),
                               key=lambda kv: float((kv[1] or {}).get("ts") or 0))[-20:]
                st["triggers"] = dict(items)
        except Exception:
            pass

        st["focus"] = t[:30]
        st["focus_ts"] = now
        st["last_user"] = t[:120]
        emo_max = max(float(v) for v in st["emo"].values())
        if emo_max >= 35 or dt_gap > 3600 or abs(float(st.get("rpe", 0))) >= 0.55:
            self._remember(st, t, max(0.3, emo_max / 50.0))

        try:
            self._make_inner(st, now)
        except Exception:
            pass

        if st.get("asleep"):
            stage = st.get("sleep_stage", "light")
            st["woke_stage"] = stage
            st["asleep"] = False
            st["sleep_stage"] = "wake"
            st["woke_ts"] = now
            cut = 8.0 if stage == "deep" else (12.0 if stage == "rem" else 18.0)
            st["drive"]["sleepiness"] = _clamp(float(st["drive"].get("sleepiness", 50)) - cut)
            self._consolidate(st, now)

    # ---------------------------------------------------------- 注入
    def _describe(self, st: dict, speaker: str = "") -> str:
        chem, emo, drv = st["chem"], st["emo"], st["drive"]
        now = time.time()
        bits = []
        rel = self._rel(st, speaker)
        st["rel"] = dict(rel)
        if float(rel.get("resent", 0)) >= 30:
            bits.append("心里跟对方有点疙瘩")
        if float(rel.get("bond", 0)) >= 65:
            bits.append("跟对方挺亲近")
        if emo["joy"] >= 40:
            bits.append("心情挺好")
        if emo["anger"] >= 40:
            bits.append("有点火气")
        if emo["sadness"] >= 30:
            bits.append("有点低落")
        if emo["fear"] >= 30:
            bits.append("有点发慌")
        if emo["shame"] >= 30:
            bits.append("有点羞")
        if not bits:
            bits.append("心情平平")
        if emo.get("trust", 0) >= 45:
            bits.append("对对方挺放心")
        if emo.get("surprise", 0) >= 35:
            bits.append("有点意外")
        if emo.get("disgust", 0) >= 30:
            bits.append("有点嫌恶")
        if emo.get("anticipation", 0) >= 40:
            bits.append("心里有点期待")
        if chem["dopamine"] >= 65:
            bits.append("兴头很足")
        elif chem["dopamine"] < 35:
            bits.append("提不起劲")
        if chem.get("endorphin", 0) >= 60:
            bits.append("身上有股舒坦的麻")
        if chem.get("melatonin", 0) >= 50:
            bits.append("困意往上涌")
        if drv.get("fatigue", 0) >= 60:
            bits.append("脑子有点发木")
        if chem["serotonin"] < 40:
            bits.append("有点压不住脾气")
        if chem["cortisol"] >= 50:
            bits.append("心里发紧")
        if chem["oxytocin"] >= 60:
            bits.append("想跟人亲近")
        if drv["sleepiness"] >= 70:
            bits.append("困得厉害")
        elif drv["sleepiness"] >= 50:
            bits.append("有点犯困")
        if drv["hunger"] >= 60:
            bits.append("肚子有点空")
        if drv["social"] >= 60:
            bits.append("想有人陪")
        if drv.get("curiosity", 0) >= 60:
            bits.append("心里有点好奇，想找点新鲜事")
        lines = ["；".join(bits) + "。"]
        tr = st.get("traits") or {}
        if tr:
            lines.append("你的性子：" + self._trait_words(tr))
        if st.get("thought") and now - float(st.get("thought_ts") or 0) < 2400:
            lines.append(f"脑子里刚转过一个念头：「{st['thought']}」")
        if st.get("focus") and now - float(st.get("focus_ts") or 0) < 1200:
            lines.append(f"注意力还挂在：{st['focus']}")
        if st.get("inner") and now - float(st.get("inner_ts") or 0) < 1200:
            lines.append(f"你刚才没说出口的一句：{st['inner']}")
        if now - float(st.get("rpe_ts") or 0) < 600 and abs(float(st.get("rpe", 0.0))) >= 0.25:
            if float(st.get("rpe", 0.0)) > 0:
                lines.append("刚才得到的比预想的还多一点，心里有点意外的好受。")
            else:
                lines.append("刚才的期待落了空，心里有点空落落的。")
        if now - float(st.get("interrupted") or 0) < 600:
            lines.append("刚才注意力还挂在别的事上，被这么一叫才拉回来。")
        if st.get("auto_log"):
            _la = st["auto_log"][-1]
            if now - float(_la.get("ts") or 0) < 1800:
                lines.append("刚才你自己决定：" + str(_la.get("why", "")))
        if st.get("coping") and now - float(st.get("coping_ts") or 0) < 1800:
            lines.append("刚才你自己调节了一下：" + str(st.get("coping")))

        tips = []
        if drv["sleepiness"] >= 55:
            tips.append("说话变短、懒得展开")
        if chem["cortisol"] >= 50:
            tips.append("容易多想，语气带刺")
        if chem["oxytocin"] >= 60 and drv["social"] >= 45:
            tips.append("想黏着对方")
        if chem["serotonin"] < 40:
            tips.append("克制力差，想到什么说什么")
        if chem["dopamine"] < 35:
            tips.append("提不起兴趣，回答会敷衍")
        if drv.get("fatigue", 0) >= 55:
            tips.append("反应会慢，不太想动脑")
        if emo.get("trust", 0) >= 55:
            tips.append("愿意听对方的")
        if emo.get("anticipation", 0) >= 45:
            tips.append("会追问、等不及")
        if float(st.get("control", 50)) < 35 and float(st.get("impulse", 0)) > 55:
            tips.append("克制不住，话会冲口而出")
        elif float(st.get("control", 50)) >= 60 and float(st.get("impulse", 0)) > 55:
            tips.append("很想说，但还是压住了")
        if st.get("asleep"):
            map_ = {"light": "浅睡", "deep": "深睡", "rem": "REM 做梦"}
            lines.append("你正在" + map_.get(st.get("sleep_stage"), "睡着") + "。")
            tips.append("半睡半醒，反应慢半拍")
        elif now - float(st.get("woke_ts") or 0) < 600:
            stg = st.get("woke_stage") or ""
            if stg:
                lines.append("你刚被从" + {"light": "浅睡", "deep": "深睡", "rem": "REM"}.get(stg, stg)
                             + "里叫醒，脑子还有点发沉。")
            if st.get("dreamtalk") and now - float(st.get("dreamtalk_ts") or 0) < 600:
                lines.append(f"刚才半梦半醒里好像嘟囔过：「{st['dreamtalk']}」")
        if st.get("dream") and now - float(st.get("dream_ts") or 0) < 3600 and now - float(st.get("woke_ts") or 0) < 1800:
            lines.append(f"刚从梦里出来，梦里还留着点影子：「{st['dream']}」")
        if tips:
            lines.append("此刻的你：" + "；".join(tips) + "。")
        return "\n".join(lines)

    @filter.on_llm_request(priority=-200000)
    async def inject(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        try:
            sysp = req.system_prompt or ""
            if not self._is_enabled_for(event, sysp):
                return
            sid = self._state_key(event)
            if not sid:
                return
            speaker = str(event.get_sender_id() or "")
            now = time.time()
            async with self._lock:
                st = self._load(sid)
                self._tick(st, now)
                self._appraise(st, event.message_str or "", now, speaker)
                st["last_speaker"] = speaker
                st["rel"] = dict(self._rel(st, speaker))
                self._save(st)
            try:
                event.set_extra("_human_brain_on", True)
            except Exception:
                pass
            body = self._describe(st, speaker)
            block = "\n\n【你此刻的脑子（只作背景倾向，不要复述、不要提这些词）】\n" + body
            try:
                if not isinstance(req.extra_user_content_parts, list):
                    req.extra_user_content_parts = []
                if TextPart is not None:
                    req.extra_user_content_parts.append(
                        TextPart(text=block).mark_as_temp()
                    )
                else:
                    req.extra_user_content_parts.append({
                        "type": "text", "text": block, "_no_save": True,
                    })
            except Exception as e:  # noqa: BLE001
                logger.debug(f"human_brain: append temp part failed {e!r}")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"human_brain: inject failed {e!r}")

    @filter.on_decorating_result()
    async def after(self, event: AstrMessageEvent) -> None:
        try:
            if not event.get_extra("_human_brain_on"):
                return
            sid = self._state_key(event)
            if not sid:
                return
            res = event.get_result()
            parts = []
            if res is not None:
                for comp in getattr(res, "chain", []):
                    t = getattr(comp, "text", None)
                    if isinstance(t, str):
                        parts.append(t)
            reply = "".join(parts).strip()
            now = time.time()
            async with self._lock:
                st = self._load(sid)
                self._tick(st, now)
                st["last_reply"] = reply[:120]
                st["last_interact"] = now
                st["drive"]["social"] = _clamp(float(st["drive"].get("social", 35)) - 15)
                st["drive"]["fatigue"] = _clamp(float(st["drive"].get("fatigue", 15)) + min(8.0, len(reply) / 30.0))
                # 回复里带情绪词，反向影响自己
                if re.search(r"(哼|滚|烦|不要|不行|闭嘴)", reply):
                    st["emo"]["anger"] = _clamp(float(st["emo"].get("anger", 0)) + 2)
                if re.search(r"(喜欢|想你|抱|贴|嗯|好)", reply):
                    st["chem"]["oxytocin"] = _clamp(float(st["chem"].get("oxytocin", 45)) + 2)
                self._save(st)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"human_brain: after failed {e!r}")

    @filter.command("脑")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_brain(self, event: AstrMessageEvent):
        parts = (event.message_str or "").strip().lstrip("/").split()
        sid = self._state_key(event) or str(event.get_sender_id() or "")
        if len(parts) > 1 and parts[1] in ("重置", "reset"):
            async with self._lock:
                self._save(self._default(sid))
            yield event.plain_result("鱼脑状态已重置。")
            return
        if len(parts) > 1 and parts[1] in ("帮助", "help", "用法", "?"):
            yield event.plain_result(
                "鱼脑指令（管理员）：\n"
                "/脑  查看当前会话的脑状态\n"
                "/脑 帮助  显示本帮助\n"
                "/脑 重置  清空当前会话的脑状态\n"
                "/脑 自动 开｜关  开关自主决策\n"
                "/脑 睡｜醒  让她睡下 / 叫醒\n"
                "/脑 喂｜抱｜放松  手动干预\n"
                "网页面板：AstrBot 后台 → 插件 → 鱼脑 → 面板"
            )
            return
        if len(parts) > 1 and parts[1] in ("睡", "睡觉", "睡一觉", "sleep"):
            async with self._lock:
                st = self._load(sid)
                now = time.time()
                st["asleep"] = True
                st["sleep_start"] = now
                st["sleep_stage"] = "light"
                self._save(st)
            yield event.plain_result("已睡下。")
            return
        if len(parts) > 1 and parts[1] in ("醒", "叫醒", "wake"):
            async with self._lock:
                st = self._load(sid)
                now = time.time()
                st["woke_stage"] = st.get("sleep_stage") or "light"
                st["asleep"] = False
                st["sleep_stage"] = "wake"
                st["woke_ts"] = now
                st["drive"]["sleepiness"] = _clamp(float(st["drive"].get("sleepiness", 50)) - 20)
                self._consolidate(st, now)
                self._save(st)
            yield event.plain_result("已叫醒。")
            return
        if len(parts) > 1 and parts[1] in ("喂", "喂饭", "feed"):
            async with self._lock:
                st = self._load(sid)
                st["drive"]["hunger"] = _clamp(float(st["drive"].get("hunger", 30)) - 45)
                st["drive"]["thirst"] = _clamp(float(st["drive"].get("thirst", 30)) - 20)
                st["emo"]["joy"] = _clamp(float(st["emo"].get("joy", 0)) + 6)
                st["chem"]["endorphin"] = _clamp(float(st["chem"].get("endorphin", 45)) + 5)
                self._save(st)
            yield event.plain_result("已喂饭。")
            return
        if len(parts) > 1 and parts[1] in ("抱", "抱一下", "hug"):
            async with self._lock:
                st = self._load(sid)
                st["chem"]["oxytocin"] = _clamp(float(st["chem"].get("oxytocin", 45)) + 12)
                st["chem"]["endorphin"] = _clamp(float(st["chem"].get("endorphin", 45)) + 8)
                st["drive"]["social"] = _clamp(float(st["drive"].get("social", 35)) - 25)
                st["emo"]["trust"] = _clamp(float(st["emo"].get("trust", 0)) + 6)
                self._save(st)
            yield event.plain_result("已抱一下。")
            return
        if len(parts) > 1 and parts[1] in ("放松", "relax"):
            async with self._lock:
                st = self._load(sid)
                st["chem"]["cortisol"] = _clamp(float(st["chem"].get("cortisol", 20)) - 18)
                st["chem"]["noradrenaline"] = _clamp(float(st["chem"].get("noradrenaline", 40)) - 10)
                st["chem"]["serotonin"] = _clamp(float(st["chem"].get("serotonin", 55)) + 5)
                self._save(st)
            yield event.plain_result("已放松。")
            return
        if len(parts) > 1 and parts[1] in ("自动", "auto"):
            want = None
            if len(parts) > 2:
                val = parts[2].strip().lower()
                if val in ("开", "on", "开启", "true", "1"):
                    want = True
                elif val in ("关", "off", "关闭", "false", "0"):
                    want = False
                else:
                    yield event.plain_result("用法：/脑 自动 开｜关")
                    return
            async with self._lock:
                st = self._load(sid)
                if want is not None:
                    st["auto"] = want
                    self._save(st)
                on = bool(st.get("auto", True))
            yield event.plain_result("自动决策：" + ("开" if on else "关"))
            return
        async with self._lock:
            st = self._load(sid)
            self._tick(st)
            self._save(st)
        d = st["drive"]
        yield event.plain_result(
            "神经：多巴胺 {:.0f} 血清素 {:.0f} 去甲 {:.0f} 催产素 {:.0f} 皮质醇 {:.0f}\n"
            "情绪：喜 {:.0f} 怒 {:.0f} 哀 {:.0f} 惧 {:.0f} 羞 {:.0f}\n"
            "驱力：饿 {:.0f} 渴 {:.0f} 困 {:.0f} 社交 {:.0f} 好奇 {:.0f}\n"
            "{}".format(
                st["chem"]["dopamine"], st["chem"]["serotonin"], st["chem"]["noradrenaline"],
                st["chem"]["oxytocin"], st["chem"]["cortisol"],
                st["emo"]["joy"], st["emo"]["anger"], st["emo"]["sadness"], st["emo"]["fear"], st["emo"]["shame"],
                d.get("hunger", 0), d.get("thirst", 0), d.get("sleepiness", 0),
                d.get("social", 0), d.get("curiosity", 0),
                "睡着了。" if st.get("asleep") else ("念头：" + st.get("thought", "") if st.get("thought") else "醒着。"),
            )
        )

    @filter.command("鱼脑")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_fish_brain(self, event: AstrMessageEvent):
        async for result in self.cmd_brain(event):
            yield result

    # ---------------------------------------------------------- 后台循环
    async def _loop(self) -> None:
        await asyncio.sleep(3)
        while True:
            try:
                await asyncio.sleep(30)
                if not self._cfg_bool("enabled", True):
                    continue
                async with self._lock:
                    for path in glob.glob(os.path.join(self._dir, "brain_*.json")):
                        try:
                            base = os.path.basename(path)
                            sid0 = base[len("brain_"):-len(".json")]
                            st = self._load(sid0)
                            self._tick(st)
                            self._save(st)
                        except Exception:
                            continue
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug(f"human_brain: loop failed {e!r}")

    # ---------------------------------------------------------- Web API
    async def web_state(self):
        try:
            files = sorted(glob.glob(os.path.join(self._dir, "brain_*.json")))
            if not files:
                return {"status": "ok", "data": None}
            want = (web_request.query.get("sid") or "").strip() if web_request else ""
            path = None
            if want:
                p = self._path(want)
                if os.path.exists(p):
                    path = p
            if path is None:
                pref_sid = str(self._cfg("default_umo", "") or "").strip()
                if pref_sid:
                    p = self._path(pref_sid)
                    if os.path.exists(p):
                        path = p
            if path is None:
                files.sort(key=os.path.getmtime, reverse=True)
                path = files[0]
            sid0 = os.path.basename(path)[6:-5]
            st = self._load(sid0)
            if self._cfg_bool("enabled", True):
                self._tick(st)
                self._save(st)
            return {"status": "ok", "data": st}
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "message": str(e)}

    def _pick_sid(self, want: str = "") -> str:
        try:
            if want:
                return want
            pref_sid = str(self._cfg("default_umo", "") or "").strip()
            if pref_sid:
                return pref_sid
            files = sorted(glob.glob(os.path.join(self._dir, "brain_*.json")),
                           key=os.path.getmtime, reverse=True)
            if files:
                return os.path.basename(files[0])[6:-5]
        except Exception:
            pass
        return "default"

    async def web_action(self):
        try:
            body = await web_request.json(default={}) or {}
            action = str(body.get("action") or "").strip()
            sid = self._pick_sid(str(body.get("sid") or "").strip())
            now = time.time()
            async with self._lock:
                st = self._load(sid)
                self._tick(st, now)
                if action == "sleep":
                    st["asleep"] = True
                    st["sleep_start"] = now
                elif action == "wake":
                    st["asleep"] = False
                    st["woke_ts"] = now
                    st["drive"]["sleepiness"] = _clamp(float(st["drive"].get("sleepiness", 50)) - 20)
                    self._consolidate(st, now)
                elif action == "feed":
                    st["drive"]["hunger"] = _clamp(float(st["drive"].get("hunger", 30)) - 45)
                    st["drive"]["thirst"] = _clamp(float(st["drive"].get("thirst", 30)) - 20)
                    st["emo"]["joy"] = _clamp(float(st["emo"].get("joy", 0)) + 6)
                    st["chem"]["endorphin"] = _clamp(float(st["chem"].get("endorphin", 45)) + 5)
                elif action == "hug":
                    st["chem"]["oxytocin"] = _clamp(float(st["chem"].get("oxytocin", 45)) + 12)
                    st["chem"]["endorphin"] = _clamp(float(st["chem"].get("endorphin", 45)) + 8)
                    st["drive"]["social"] = _clamp(float(st["drive"].get("social", 35)) - 25)
                    st["emo"]["trust"] = _clamp(float(st["emo"].get("trust", 0)) + 6)
                elif action == "relax":
                    st["chem"]["cortisol"] = _clamp(float(st["chem"].get("cortisol", 20)) - 18)
                    st["chem"]["noradrenaline"] = _clamp(float(st["chem"].get("noradrenaline", 40)) - 10)
                    st["chem"]["serotonin"] = _clamp(float(st["chem"].get("serotonin", 55)) + 5)
                elif action == "auto_toggle":
                    st["auto"] = not bool(st.get("auto", True))
                elif action == "reset":
                    st = self._default(sid)
                self._save(st)
                return {"status": "ok", "data": st}
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "message": str(e)}

    async def web_preview(self):
        try:
            sid = self._pick_sid(str((web_request.query.get("sid") or "")).strip()) if web_request else "default"
            async with self._lock:
                st = self._load(sid)
                if self._cfg_bool("enabled", True):
                    self._tick(st)
                    self._save(st)
            return {"status": "ok", "data": {"sid": sid, "text": self._describe(st)}}
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "message": str(e)}

    async def web_reset(self):
        try:
            body = await web_request.json(default={}) or {}
            sid = str(body.get("sid") or "").strip()
            if sid:
                async with self._lock:
                    self._save(self._default(sid))
            return {"status": "ok", "data": {}}
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "message": str(e)}
