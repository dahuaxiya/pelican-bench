"""站点目录。执行器继续使用既有渠道名寻址，使历史评测可以重试原渠道。"""

import hashlib
import hmac
import json
import secrets
import uuid
from urllib.parse import urlsplit

import config
import official_channels

_SESSION = secrets.token_bytes(32)


def groups_for(cfg):
    """投影目录和内部渠道；只把同地址且名称有同一前缀的旧配置自动归在一起。

    @param cfg 包含停用渠道的完整配置，不含内置账号
    @return 按稳定标识索引的站点；keys 中的对象引用原始配置
    """
    groups = {entry["id"]: {**entry, "keys": []} for entry in cfg.get("site_groups", [])}
    prefixes = {}
    for channel in cfg["sites"]:
        prefix = (channel["base_url"], channel["name"].partition("-")[0])
        prefixes[prefix] = prefixes.get(prefix, 0) + 1
    for channel in cfg["sites"]:
        prefix = channel["name"].partition("-")[0]
        label = prefix if prefixes[(channel["base_url"], prefix)] > 1 else channel["name"]
        identity = channel.get("group_id") or uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([channel["base_url"], label])).hex
        group = groups.setdefault(identity, {"id": identity, "name": label, "url": channel["base_url"], "keys": []})
        group["keys"].append(channel)
    return groups


def snapshot(cfg):
    """返回页面使用的元数据和并发版本；密钥仅参与服务端版本计算。

    @param cfg 锁内读到的完整普通站点配置
    @return 不含密钥的目录、模型选择与版本标记
    """
    groups = groups_for(cfg)
    version = hmac.new(_SESSION, json.dumps(groups, sort_keys=True).encode(), hashlib.sha256).hexdigest()
    result = []
    for group in groups.values():
        keys = [{"id": key["name"], "name": key.get("key_label") or key["name"].removeprefix(group["name"] + "-"),
                 "enabled": key.get("enabled", True), "has_key": bool(key["api_key"]),
                 "models": key["models"], "configured": key.get("model_selection", False)}
                for key in group["keys"]]
        result.append({**group, "keys": keys})
    return {"revision": version, "sites": result}


def update(data):
    """只修改当前操作涉及的站点或 Key；每次在同一把锁下核对版本并原子保存。

    @param data 操作、当前版本及单个站点或 Key 的字段
    @return 保存后的公开目录
    """
    with config._LOCK:
        cfg = config.load(include_official=False, include_disabled=True)
        if data.get("revision") != snapshot(cfg)["revision"]:
            raise ValueError("目录已更新，请刷新页面后重试")
        groups = groups_for(cfg)
        action = data.get("action")
        # 旧版页面新增时也会发送当前选中站点。新增必须分配新 ID，不能更新旧站点或清空它的 Key。
        group = None if action == "site-add" else groups.get(data.get("site_id"))
        if action != "site-add" and group is None:
            raise ValueError("找不到站点")
        name = str(data.get("name") or "").strip()
        if action in ("site-add", "site-edit", "key-add", "key-edit") and not (0 < len(name) <= 200):
            raise ValueError("请输入名称（最多 200 字）")
        if action in ("site-add", "site-edit"):
            url = str(data.get("url") or "").strip().rstrip("/")
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("请输入不含凭据、查询参数或片段的 HTTP(S) 接口地址")
            if any(other is not group and other["name"] == name and other["url"] == url for other in groups.values()):
                raise ValueError("已有同名同地址的站点")
            if group is None:
                group = {"id": uuid.uuid4().hex, "keys": []}
                groups[group["id"]] = group
            for key in group["keys"]:
                # 保存旧标签，避免修改站点名称后 Key 标签随历史渠道名改变。
                key.setdefault("key_label", key["name"].removeprefix(group["name"] + "-"))
                if url != key["base_url"]:
                    key.update(base_url=url, api_key="", enabled=False)
            group.update(name=name, url=url)
        elif action == "site-delete":
            del groups[group["id"]]
        elif action in ("key-add", "key-edit", "key-delete"):
            _update_key(groups, group, data, action, name)
        else:
            raise ValueError("未知目录操作")
        cfg["site_groups"] = [{k: group[k] for k in ("id", "name", "url")} for group in groups.values()]
        cfg["sites"] = [{**key, "group_id": group["id"]} for group in groups.values() for key in group["keys"]]
        cfg["site_directory_version"] = uuid.uuid4().hex
        config.save(cfg)
        return snapshot(cfg)


def _update_key(groups, group, data, action, name):
    """在指定站点内更新 Key；显示名称和模型选择可变，历史渠道 ID 固定。

    @param groups 全部站点，创建渠道时检查全局名称冲突
    @param group 已验证的目标站点
    @param data 包含密钥、启停状态及可选模型选择的请求
    @param action 创建、编辑或删除操作
    @param name 已校验的显示名称
    """
    keys = group["keys"]
    key = next((item for item in keys if item["name"] == data.get("key_id")), None)
    if action != "key-add" and key is None:
        raise ValueError("找不到此站点的 Key")
    if action == "key-delete":
        keys.remove(key)
        return
    if any(item is not key and (item.get("key_label") or item["name"].removeprefix(group["name"] + "-")) == name for item in keys):
        raise ValueError("站点内 Key 名称重复")
    secret = data.get("secret", "")
    if not isinstance(secret, str) or len(secret) > 65536 or not isinstance(data.get("enabled"), bool):
        raise ValueError("密钥或启停参数无效")
    if action == "key-add":
        # 新渠道带独立后缀，删掉旧 Key 后重建同名 Key 也不能接管旧任务。
        identity = group["name"] + "-" + name + "-" + uuid.uuid4().hex[:8]
        if not secret.strip() or official_channels.reserved({"name": identity, "base_url": group["url"]}):
            raise ValueError("请填写 API Key")
        key = config._normalise_site({"name": identity, "base_url": group["url"]})
        keys.append(key)
    if data["enabled"] and not (secret.strip() or key["api_key"]):
        raise ValueError("启用前请填写 API Key")
    key.update(key_label=name, enabled=data["enabled"], api_key=secret.strip() or key["api_key"])
    if "models" in data:
        models = data["models"]
        if not isinstance(models, list) or any(not isinstance(model, str) or not model.strip() for model in models):
            raise ValueError("模型必须是名称列表")
        key.update(models=list(dict.fromkeys(models)), model_selection=True)
