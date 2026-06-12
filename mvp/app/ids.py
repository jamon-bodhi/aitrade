"""ULID 生成：时间有序 + 随机，26 字符 Crockford Base32。主键不用自增。"""
import os
import time

_B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid(prefix: str = "") -> str:
    ts = int(time.time() * 1000)
    t = ""
    for _ in range(10):
        t = _B32[ts & 31] + t
        ts >>= 5
    rnd = os.urandom(10)
    acc = int.from_bytes(rnd, "big")
    r = ""
    for _ in range(16):
        r = _B32[acc & 31] + r
        acc >>= 5
    u = t + r
    return f"{prefix}_{u}" if prefix else u
