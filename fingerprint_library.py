"""后台更新公开的 Dubias 指纹库，不接触站点配置或模型凭据。"""

from datetime import datetime, timezone
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import re
import struct
from tempfile import TemporaryDirectory
import threading
import time
import urllib.error
import urllib.request

from runtime_paths import CODE_DIR, DATA_DIR

BUNDLE_URL = "https://lm.ikale.io/data/bundle.json"
DETECTOR_URLS = (
    "https://cdn.jsdmirror.com/gh/Ikaleio/dubias@main/data/shared_detector.bin",
    "https://raw.githubusercontent.com/Ikaleio/dubias/main/data/shared_detector.bin",
)
DETECTOR_SCHEMA = "shared-detector-v2"
BUNDLE_LIMIT = 512 * 1024
DETECTOR_LIMIT = 24 * 1024 * 1024
DOWNLOAD_SECONDS = 300
SHA256 = re.compile(r"[a-f0-9]{64}")
BUNDLED_DIR = CODE_DIR / "static/vendor/dubias"
CACHE_DIR = DATA_DIR / "fingerprint-library"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """下载只访问代码中固定的公开 HTTPS 地址，不跟随跳转。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """拒绝 3xx，避免请求被引向本机、内网或其他主机。"""
        return None


def _download(url, limit):
    """读取固定上游文件，限制响应体大小和等待时间。"""
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    chunks = bytearray()
    opener = urllib.request.build_opener(_NoRedirect())
    # 官网会拒绝 urllib 的默认客户端标识，使用 Pelican 自己的名称。
    request = urllib.request.Request(url, headers={"User-Agent": "Pelican-Bench/1 (fingerprint-library)"})
    try:
        response = opener.open(request, timeout=15)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise
    with response:
        while True:
            chunk = response.read1(min(64 * 1024, limit + 1 - len(chunks)))
            if time.monotonic() > deadline:
                raise TimeoutError("下载超时")
            if not chunk:
                return bytes(chunks)
            chunks.extend(chunk)
            if len(chunks) > limit:
                raise ValueError("下载超过大小上限")


def _build_time(metadata):
    """以时间而非字面字符串比较构建版本，拒绝没有时区的日期。"""
    value = metadata.get("built_at")
    if not isinstance(value, str):
        raise ValueError("构建时间缺失")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None:
        raise ValueError("构建时间没有时区")
    return parsed.astimezone(timezone.utc)


def detector_path(digest):
    """只解析不可变检测器的 SHA-256，绝不把请求中的任意路径传给文件读取。"""
    return CACHE_DIR / f"{digest}.bin" if isinstance(digest, str) and SHA256.fullmatch(digest) else None


def active():
    """返回可用的本地库及绑定的检测器地址；没有新库时用随包版本。"""
    bundled = json.loads((BUNDLED_DIR / "library.json").read_text(encoding="utf-8"))
    try:
        cached = json.loads((CACHE_DIR / "library.json").read_text(encoding="utf-8"))
        digest = cached.get("detector_sha256")
        binary = detector_path(digest)
        if (binary and binary.is_file() and binary.stat().st_size == cached.get("detector_bytes")
                and _build_time(cached) > _build_time(bundled)):
            return {**cached, "detector_url": f"/api/fingerprint/detector/{digest}"}
    except (AttributeError, OSError, ValueError):
        pass
    return {**bundled, "detector_url": "/static/vendor/dubias/detector.bin"}


def _metadata(bundle, binary, digest):
    """检查现有浏览器评分器依赖的格式、候选顺序和样本数，不接受仅有同名模型的文件。"""
    if len(binary) < 4:
        raise ValueError("检测器不完整")
    header_size = struct.unpack_from("<I", binary)[0]
    data_offset = (4 + header_size + 3) & ~3
    if not header_size or data_offset >= len(binary) or (len(binary) - data_offset) % 4:
        raise ValueError("检测器头部或参数区不完整")
    header = json.loads(binary[4:4 + header_size])
    models = [{field: model[field] for field in ("id", "display_name", "family", "family_name", "response_count")}
              for model in bundle["models"]]
    ids = [model["id"] for model in models]
    counts = [model["response_count"] for model in models]
    reference = header["source_reference_sha256"]
    if (header["schema"] != DETECTOR_SCHEMA or header["bank_built_at"] != bundle["built_at"]
            or not ids or any(not isinstance(model_id, str) or not model_id for model_id in ids)
            or len(set(ids)) != len(ids) or ids != header["model_ids"]
            or any(type(count) is not int or count < 1 for count in counts)
            or not SHA256.fullmatch(reference)
            or not {"head_params", "full_params", "lda_weights", "lda_bias", "references",
                    "bank", "blend", "positional"} <= header["ranker"].keys()):
        raise ValueError("检测器与样本目录不兼容")
    float_count = (len(binary) - data_offset) // 4
    pending = [header]
    while pending:
        entry = pending.pop()
        if isinstance(entry, list):
            pending.extend(entry)
        elif isinstance(entry, dict):
            if "$f32" not in entry:
                pending.extend(entry.values())
            elif (type(entry["$f32"]) is not int or type(entry["n"]) is not int
                  or entry["$f32"] < 0 or not 0 < entry["n"] <= float_count - entry["$f32"]):
                raise ValueError("检测器参数索引超出文件边界")
    detector_counts = header["response_counts"]
    if isinstance(detector_counts, dict) and "$f32" in detector_counts:
        if detector_counts["n"] != len(counts):
            raise ValueError("检测器与样本目录不兼容")
        offset = detector_counts["$f32"]
        # Dubias 把每个 Float32 的四个字节分别存到四个连续区段。这里只解出样本数，模型参数仍交给浏览器。
        detector_counts = [struct.unpack("<f", bytes(binary[data_offset + plane * float_count + index]
                            for plane in range(4)))[0] for index in range(offset, offset + len(counts))]
    if detector_counts != counts:
        raise ValueError("检测器与样本目录不兼容")
    return {"built_at": bundle["built_at"], "detector_reference": reference,
            "detector_sha256": digest, "detector_bytes": len(binary), "models": models}


def _download_detector(digest):
    """优先用镜像加速；镜像陈旧或不可达时尝试 GitHub，两者都必须匹配官网校验值。"""
    for url in DETECTOR_URLS:
        try:
            binary = _download(url, DETECTOR_LIMIT)
            if hashlib.sha256(binary).hexdigest() == digest:
                return binary
        except (HTTPException, OSError, ValueError):
            continue
    raise ValueError("未能下载到与官网校验值匹配的检测器")


def update():
    """检查一次；仅下载更新的版本，全部验证后再原子发布指向检测器的目录。"""
    bundle = json.loads(_download(BUNDLE_URL, BUNDLE_LIMIT))
    built_at = _build_time(bundle)
    if built_at <= _build_time(active()):
        return None
    if bundle["schema"] != "lmfpd-data-v1" or bundle["detector_schema"] != DETECTOR_SCHEMA:
        raise ValueError("上游指纹库格式不受支持")
    digest = bundle["files"]["shared_detector.bin"]["sha256"]
    binary_path = detector_path(digest)
    if binary_path is None:
        raise ValueError("检测器校验值无效")
    binary = _download_detector(digest)
    metadata = _metadata(bundle, binary, digest)
    CACHE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=CACHE_DIR) as temporary:
        staging = Path(temporary)
        (staging / "detector.bin").write_bytes(binary)
        (staging / "library.json").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
        # 目录最后切换。浏览器拿到旧目录后仍可以按旧 SHA 读取同一代检测器。
        (staging / "detector.bin").replace(binary_path)
        (staging / "library.json").replace(CACHE_DIR / "library.json")
    return bundle["built_at"]


def _check():
    """更新失败只记日志，继续提供原有指纹库。"""
    try:
        version = update()
        if version:
            print(f"[fingerprint] 指纹库已更新：{version}", flush=True)
    except (AttributeError, HTTPException, KeyError, OSError, TypeError, ValueError, RecursionError) as exc:
        print(f"[fingerprint] 检查指纹库失败，保留本地版本：{exc}", flush=True)


def check_on_startup():
    """每次后端启动调用一次；网络请求不阻塞服务，不启动定时轮询。"""
    threading.Thread(target=_check, name="fingerprint-library-update", daemon=True).start()
