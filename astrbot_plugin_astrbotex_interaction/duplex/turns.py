"""Conservative transcript checks. A wake word is a routing hint, never authority."""
import re

_MARKS = re.compile(r"[\s。！？!?，,、；;：:…~～.]+")
# Restrict the automatic rule to clear vocatives followed by a pause or request.
_OTHER = re.compile(
    r"^(?:你好[，,\s]*)?(?:(?:小|老|阿)[赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦许何张谢林刘马徐黄胡郭罗高梁宋唐邓肖杜丁曹曾彭程方董田夏钟魏叶苏吕龙]"
    r"|爸爸|妈妈|爷爷|奶奶|哥哥|姐姐|弟弟|妹妹|同学们|各位同事|大家)"
    r"(?=[，,、！!：:\s]|你|请|帮我|麻烦|咱们)"
)
# Voice-only interruptions may be acknowledged by falling silent. Never consume
# a bare stop, motion instruction, task cancellation or a follow-up request.
_VOICE_STOP = re.compile(
    r"(?:停一下|等一下|等会儿|先停一下)?(?:你)?(?:请)?(?:先)?"
    r"(?:别|不用|不要|停止|暂停)(?:再|继续)?"
    r"(?:说话|说|讲|念|读|数数|数|播报|朗读|播放语音)(?:下去)?(?:了|啦|吧)?"
)


class TurnPolicy:
    def __init__(self, wake_words=""):
        if not isinstance(wake_words, str):
            raise ValueError("invalid duplex wake words")
        self.names = tuple(w.strip().casefold() for w in re.split(r"[,，、]", wake_words) if w.strip())
        if wake_words.strip() and not self.names:
            raise ValueError("empty duplex wake words")

    def decide(self, text, interrupted):
        text = text.strip().casefold()
        if not text:
            return "empty"
        if self.names:
            # A mention in someone else's question must not wake the robot.
            prefix = re.sub(r"^(?:你好|您好|嗨|嘿)[，,\s]*", "", text)
            name = next((word for word in self.names if prefix.startswith(word)), None)
            if name is None:
                return "unaddressed"
            text = prefix[len(name):]
            if name.isascii() and text and text[0].isascii() and text[0].isalnum():
                return "unaddressed"
        elif _OTHER.match(text):
            return "unaddressed"
        if interrupted and _VOICE_STOP.fullmatch(_MARKS.sub("", text)):
            return "voice_stop"
        return "accept"
