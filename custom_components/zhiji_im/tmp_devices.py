"""临时绑定设备（HA-TmpBind）的本地登记簿。

为什么要登记：云端**没有**"列出账号下所有已绑定设备"的接口，本地无法枚举出
历史上用过哪些临时 deviceId。每次重绑扫码都用一个新的随机 ID，一旦流程在
「删临时设备」之前崩掉（HA 重启、进程被杀、超时），这个 ID 就永久留在账号的
智能设备列表里，且再也找不到它。

做法：生成临时 ID 后立刻写进 `.storage/zhiji_im.tmp_devices`；绑定成功拿到新
token、以及每次集成加载时，按登记簿逐个 unbind，成功（或返回 22081 未绑定/
不属本账号，说明已无需处理）后销账。这样即使崩溃也能自愈。
"""
from __future__ import annotations

import json
import logging
import os
import time

_LOGGER = logging.getLogger(__name__)

_FILENAME = os.path.join(".storage", "zhiji_im.tmp_devices")
# 登记簿上限：正常情况只有 0~1 条，留点余量防止异常场景无限增长
_MAX_KEEP = 20


def _path(config_dir: str) -> str:
    return os.path.join(config_dir, _FILENAME)


def load(config_dir: str) -> list[str]:
    """读取待清理的临时 deviceId 列表（按登记顺序，旧→新）。"""
    try:
        with open(_path(config_dir), encoding="utf-8") as fh:
            data = json.load(fh)
        return [str(x) for x in (data.get("ids") or []) if x]
    except FileNotFoundError:
        return []
    except Exception:  # noqa: BLE001
        _LOGGER.debug("读取临时 deviceId 登记簿失败", exc_info=True)
        return []


def _save(config_dir: str, ids: list[str]) -> None:
    path = _path(config_dir)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"ids": ids[-_MAX_KEEP:], "updated": int(time.time())}, fh)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("写入临时 deviceId 登记簿失败", exc_info=True)


def add(config_dir: str, device_id: str) -> None:
    """登记一个刚生成、准备用于临时承接扫码的 deviceId。"""
    if not device_id:
        return
    ids = load(config_dir)
    if device_id not in ids:
        ids.append(device_id)
        _save(config_dir, ids)


def discard(config_dir: str, device_ids) -> None:
    """从登记簿移除已处理完的 deviceId（解绑成功或确认无需解绑）。"""
    drop = {d for d in (device_ids or []) if d}
    if not drop:
        return
    ids = [x for x in load(config_dir) if x not in drop]
    _save(config_dir, ids)
