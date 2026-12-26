#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio, json, os, sys, time
import aiohttp
import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
TOKEN = CFG["token"]
API = "https://www.kookapp.cn/api/v3"
GUILD = CFG["guild_id"]
BOT_ID = str(CFG.get("bot_id", ""))
VOICE_TTS = CFG.get("voice", "zh-CN-XiaoxiaoNeural")
HEADERS = {"Authorization": "Bot " + TOKEN}
TTS_TMP = os.path.join(HERE, "tts")
os.makedirs(TTS_TMP, exist_ok=True)

sessions = {}
locks = {}
last_announce = {}
LEAVE_IDLE = 60


async def api(session, method, path, **kw):
    async with session.request(method, API + path, **kw) as r:
        try:
            return await r.json()
        except Exception:
            return {"code": -1, "message": "bad json"}


async def run(argv):
    p = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.DEVNULL,
                                             stderr=asyncio.subprocess.PIPE)
    _, err = await p.communicate()
    if p.returncode != 0:
        print("[ffmpeg错误]", err.decode(errors="replace")[-300:])


async def get_name(session, user_id):
    if user_id in name_cache:
        return name_cache[user_id]
    d = await api(session, "GET", "/user/view", params={"user_id": user_id, "guild_id": GUILD})
    info = d.get("data") or {}
    name = info.get("nickname") or info.get("username") or "新朋友"
    name_cache[user_id] = name
    return name


async def tts(text, path):
    import edge_tts
    await edge_tts.Communicate(text, CFG.get("voice", VOICE_TTS),
                               rate=CFG.get("rate", "+0%"),
                               pitch=CFG.get("pitch", "+0Hz")).save(path)


async def keepalive(session, channel_id):
    while True:
        await asyncio.sleep(25)
        if channel_id not in sessions:
            return
        await api(session, "POST", "/voice/keep-alive", json={"channel_id": channel_id})


async def monitor(session, channel_id):
    if channel_id in (CFG.get("always_in") or []):
        return
    """房里没人了就退出，避免机器人一直挂在空房"""
    empty_since = None
    while True:
        await asyncio.sleep(15)
        if channel_id not in sessions:
            return
        d = await api(session, "GET", "/channel/user-list", params={"channel_id": channel_id})
        data = d.get("data") or []
        if isinstance(data, dict):
            data = data.get("items") or []
        humans = [u for u in data if str(u.get("id")) != BOT_ID and not u.get("bot")]
        if humans:
            empty_since = None
        else:
            empty_since = empty_since or time.time()
            if time.time() - empty_since > LEAVE_IDLE:
                await api(session, "POST", "/voice/leave", json={"channel_id": channel_id})
                sessions.pop(channel_id, None)
                print(f"[退出] #{channel_id} 空房了")
                for ch in CFG.get("always_in") or []:   # 回常驻房
                    if ch not in sessions:
                        await ensure_joined(session, ch)
                return


async def ensure_joined(session, channel_id):
    if channel_id in sessions:
        return sessions[channel_id]
    j = {}
    for attempt in range(3):
        j = await api(session, "POST", "/voice/join", json={"channel_id": channel_id})
        if j.get("code") == 0:
            break
        print("[进房重试]", attempt + 1, j.get("message"))
        await api(session, "POST", "/voice/leave", json={"channel_id": channel_id})
        await asyncio.sleep(2)
    if j.get("code") != 0:
        return None
    v = j["data"]
    sessions[channel_id] = dict(ip=v["ip"], port=v["port"], rtcp=v.get("rtcp_port", "0"),
                                ssrc=int(v.get("audio_ssrc", 0)), pt=v.get("audio_pt", "111"))
    asyncio.create_task(keepalive(session, channel_id))
    asyncio.create_task(monitor(session, channel_id))
    print(f"[进房] #{channel_id}")
    return sessions[channel_id]


async def speak(session, channel_id, text, bgm=None, vol=None, mode=None):
    resident = CFG.get("resident", True)
    if not resident and channel_id in sessions:
        await api(session, "POST", "/voice/leave", json={"channel_id": channel_id})
        sessions.pop(channel_id, None)
    s = await ensure_joined(session, channel_id)
    if not s:
        return False
    lock = locks.setdefault(channel_id, asyncio.Lock())
    async with lock:
        mp3 = os.path.join(TTS_TMP, f"a_{int(time.time() * 1000)}.mp3")
        try:
            await tts(text, mp3)
            tee = (f"[select=a:f=rtp:ssrc={s['ssrc']}:payload_type={s['pt']}]"
                   f"rtp://{s['ip']}:{s['port']}?rtcpport={s['rtcp']}")
            bgm = bgm or CFG.get("bgm") or ""
            bgm = os.path.join(HERE, bgm) if bgm else ""
            mode = mode or CFG.get("bgm_mode", "mix")
            if bgm and os.path.exists(bgm) and mode == "before":
                # 先放一段纯音乐，放完再接人声
                secs = float(CFG.get("bgm_before_seconds", 12))
                bvol = float(CFG.get("bgm_before_volume", 0.75))
                pre = mp3 + ".pre.mp3"
                full = mp3 + ".full.mp3"
                await run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                           "-i", bgm, "-t", str(secs), "-af",
                           f"volume={bvol},afade=t=in:st=0:d=0.8,"
                           f"afade=t=out:st={max(secs - 1.5, 0)}:d=1.5",
                           "-ac", "2", "-ar", "48000", pre])
                await run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                           "-i", pre, "-i", mp3,
                           "-filter_complex",
                           "[1:a]adelay=400|400[d];[0:a][d]concat=n=2:v=0:a=1[a]",
                           "-map", "[a]", "-ac", "2", "-ar", "48000", full])
                cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-i", full,
                       "-map", "0:a:0", "-acodec", "libopus", "-ab", "64k", "-ac", "2",
                       "-ar", "48000", "-f", "tee", tee]
                for f in (pre, full):
                    asyncio.get_event_loop().call_later(30, lambda x=f: os.path.exists(x) and os.remove(x))
            elif bgm and os.path.exists(bgm) and mode == "mixfull":
                
                vol = float(vol if vol is not None else CFG.get("bgm_volume", 0.16))
                cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
                       "-re", "-i", mp3, "-re", "-i", bgm,
                       "-filter_complex",
                       f"[1:a]volume={vol},afade=t=in:st=0:d=0.5[bg];"
                       f"[0:a][bg]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
                       f"alimiter=limit=0.95[a]",
                       "-map", "[a]", "-acodec", "libopus", "-ab", "64k", "-ac", "2",
                       "-ar", "48000", "-f", "tee", tee]
            elif bgm and os.path.exists(bgm):
                vol = float(vol if vol is not None else CFG.get("bgm_volume", 0.16))
                cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
                       "-re", "-i", mp3,
                       "-stream_loop", "-1", "-re", "-i", bgm,
                       "-filter_complex",
                       f"[1:a]volume={vol},afade=t=in:st=0:d=0.5[bg];"
                       f"[0:a][bg]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                       f"alimiter=limit=0.95[a]",
                       "-map", "[a]", "-acodec", "libopus", "-ab", "64k", "-ac", "2",
                       "-ar", "48000", "-f", "tee", tee]
            else:
                cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-i", mp3,
                       "-map", "0:a:0", "-acodec", "libopus", "-ab", "48k", "-ac", "2",
                       "-ar", "48000", "-f", "tee", tee]
            p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                     stderr=asyncio.subprocess.DEVNULL)
            await p.wait()
        finally:
            if os.path.exists(mp3):
                os.remove(mp3)
        print(f"[播报] #{channel_id}: {text}")
        if not resident:                              # 说完就退，下次重新进房
            await api(session, "POST", "/voice/leave", json={"channel_id": channel_id})
            sessions.pop(channel_id, None)
        return True


def in_scope(channel_id):
    watch = CFG.get("watch_channels") or []
    return channel_id in watch if watch else True


async def follow_vip(session, channel_id):
    """大王走到哪，机器人跟到哪"""
    for ch in list(sessions.keys()):
        if ch != channel_id:
            await api(session, "POST", "/voice/leave", json={"channel_id": ch})
            sessions.pop(ch, None)
            print(f"[跟走] 离开 #{ch}")


async def on_join(session, body):
    user_id = str(body.get("user_id"))
    channel_id = str(body.get("channel_id"))
    if user_id == BOT_ID:
        return
    vip_map = {str(k): v for k, v in (CFG.get("vip_map") or {}).items()}
    if user_id in vip_map:
        await follow_vip(session, channel_id)
        vtext = vip_map[user_id].format(nick=await get_name(session, user_id))
        vbgm = (CFG.get("vip_bgm") or {}).get(user_id)
        await speak(session, channel_id, vtext, bgm=vbgm,
                    vol=((CFG.get("vip_bgm_vol") or {}).get(user_id)
                         or (CFG.get("vip_bgm_volume") if vbgm else None)),
                    mode=(CFG.get("vip_bgm_mode") or {}).get(user_id))
        return
    if not in_scope(channel_id):
        return
    now = time.time()
    if now - last_announce.get(user_id, 0) < CFG.get("cooldown", 30):
        return
    last_announce[user_id] = now
    nick = await get_name(session, user_id)
    text = CFG.get("template", "欢迎 {nick} 进入频道").format(nick=nick, channel=None)
    await speak(session, channel_id, text)


async def gateway_loop():
    while True:
        try:
            async with aiohttp.ClientSession(headers=HEADERS) as s:
                g = await api(s, "GET", "/gateway/index", params={"compress": 0})
                url = g["data"]["url"]
                async with websockets.connect(url, max_size=2 ** 23) as ws:
                    print("[网关] 已连接")
                    sn = 0
                    while True:
                        pkt = json.loads(await asyncio.wait_for(ws.recv(), timeout=90))
                        st = pkt.get("s")
                        if st == 1:
                            sn = pkt.get("sn", 0)
                            interval = (pkt.get("d") or {}).get("ping_interval", 30000) / 1000

                            async def pinger(iv=interval):
                                nonlocal sn
                                while True:
                                    await asyncio.sleep(iv)
                                    await ws.send(json.dumps({"s": 2, "sn": sn}))
                            asyncio.create_task(pinger())
                        elif st == 0:
                            sn = pkt.get("sn", sn)
                            d = pkt.get("d") or {}
                            extra = d.get("extra") or {}
                            if extra.get("type") == "joined_channel":
                                asyncio.create_task(on_join(s, extra.get("body") or {}))
                        elif st == 5:
                            print("[网关] 服务端要求重连")
                            break
        except Exception as e:
            print("[网关] 断开:", repr(e))
        sessions.clear()
        await asyncio.sleep(5)


async def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--test":
        ch = sys.argv[2]
        txt = sys.argv[3] if len(sys.argv) > 3 else "熊的树播报测试，听到我说话就说明装好啦"
        async with aiohttp.ClientSession(headers=HEADERS) as s:
            ok = await speak(s, ch, txt)
            await api(s, "POST", "/voice/leave", json={"channel_id": ch})
        print("测试结果:", "成功" if ok else "失败")
        return
    print("熊的树播报 已启动，监听中…")
    async def prejoin():
        await asyncio.sleep(3)
        if not CFG.get("resident", True):
            return
        async with aiohttp.ClientSession(headers=HEADERS) as s:
            for ch in CFG.get("always_in") or []:
                await ensure_joined(s, ch)
    asyncio.create_task(prejoin())
    await gateway_loop()

if __name__ == "__main__":
    asyncio.run(main())
