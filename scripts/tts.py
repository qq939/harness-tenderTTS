#!/usr/bin/env python3
"""Edge-TTS worker for the voice chatbot.

Modes:
  --list                  print the full Edge neural voice catalog as JSON
  --say --out FILE        read text from stdin, synthesize MP3 into FILE

Options for --say:
  --voice  zh-CN-XiaoxiaoNeural
  --rate   +0%      (signed percentage, -50% .. +100%)
  --pitch  +0Hz     (signed Hz,       -50Hz .. +50Hz)
  --volume +0%      (signed percentage)

Only the standard library + edge-tts is required.
"""
import argparse
import asyncio
import json
import sys


def norm_rate(v: str) -> str:
    v = (v or "0").strip()
    if not v.endswith("%"):
        v += "%"
    if not (v.startswith("+") or v.startswith("-")):
        v = "+" + v
    return v


def norm_pitch(v: str) -> str:
    v = (v or "0").strip()
    if v.endswith("%"):
        # convert percentage to a sane Hz value
        try:
            hz = int(float(v[:-1]) * 0.5)
        except ValueError:
            hz = 0
        v = str(hz)
    if not v.endswith("Hz"):
        v += "Hz"
    if not (v.startswith("+") or v.startswith("-")):
        v = "+" + v
    return v


def norm_volume(v: str) -> str:
    v = (v or "0").strip()
    if not v.endswith("%"):
        v += "%"
    if not (v.startswith("+") or v.startswith("-")):
        v = "+" + v
    return v


async def list_voices():
    import edge_tts
    voices = await edge_tts.list_voices()
    out = []
    for v in voices:
        tag = v.get("VoiceTag") or {}
        out.append({
            "shortName": v.get("ShortName"),
            "name": v.get("FriendlyName") or v.get("ShortName"),
            "locale": v.get("Locale"),
            "gender": v.get("Gender"),
            "categories": tag.get("ContentCategories") or [],
            "personalities": tag.get("VoicePersonalities") or [],
            "status": v.get("Status", "GA"),
        })
    print(json.dumps({"ok": True, "count": len(out), "voices": out}, ensure_ascii=False))


async def say(args):
    import edge_tts
    text = sys.stdin.read().strip()
    if not text:
        print(json.dumps({"ok": False, "error": "empty text"}))
        return 2
    if len(text) > 2000:
        text = text[:2000]
    communicate = edge_tts.Communicate(
        text,
        args.voice,
        rate=norm_rate(args.rate),
        pitch=norm_pitch(args.pitch),
        volume=norm_volume(args.volume),
    )
    with open(args.out, "wb") as fh:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                fh.write(chunk["data"])
    print(json.dumps({"ok": True, "out": args.out}))
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--list", action="store_true")
    p.add_argument("--say", action="store_true")
    p.add_argument("--out")
    p.add_argument("--voice", default="zh-CN-XiaoxiaoNeural")
    p.add_argument("--rate", default="+0%")
    p.add_argument("--pitch", default="+0Hz")
    p.add_argument("--volume", default="+0%")
    args = p.parse_args()
    try:
        if args.list:
            asyncio.run(list_voices())
            return 0
        if args.say:
            if not args.out:
                print(json.dumps({"ok": False, "error": "--out is required"}))
                return 2
            return asyncio.run(say(args))
        print(json.dumps({"ok": False, "error": "use --list or --say"}))
        return 2
    except Exception as exc:  # network / voice errors are reported to Node
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
