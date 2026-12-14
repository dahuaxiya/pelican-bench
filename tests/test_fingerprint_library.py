"""验证启动时更新的发布边界，不访问真实上游或用户数据目录。"""

import hashlib
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

import fingerprint_library as library


def fixture(day, count=36, *, wrong_header=False):
    """构造与 Dubias 二进制头同结构的最小样本目录和检测器。"""
    built_at = f"2026-12-{day:02d}T00:00:00Z"
    model = {"id": "gpt-6.3-astra", "display_name": "gpt-6.3-astra", "family": "gpt",
             "family_name": "GPT", "response_count": count}
    header = {"schema": library.DETECTOR_SCHEMA, "bank_built_at": built_at,
              "model_ids": [model["id"]], "response_counts": {"$f32": 1, "n": 1},
              "source_reference_sha256": "a" * 64,
              "ranker": {field: {"$f32": 0, "n": 1} for field in (
                  "head_params", "full_params", "lda_weights", "lda_bias", "references", "bank", "blend", "positional")}}
    encoded = json.dumps(header).encode()
    values = struct.pack("<ff", 1.0, count + wrong_header)
    binary = (struct.pack("<I", len(encoded)) + encoded + b"\0" * (-len(encoded) % 4)
              + b"".join(values[plane::4] for plane in range(4)))
    bundle = {"schema": "lmfpd-data-v1", "detector_schema": library.DETECTOR_SCHEMA,
              "built_at": built_at, "models": [model],
              "files": {"shared_detector.bin": {"sha256": hashlib.sha256(binary).hexdigest()}}}
    return bundle, binary


class FingerprintLibraryTests(unittest.TestCase):
    def setUp(self):
        """每个用例独立使用临时安装目录、缓存目录和网络桩。"""
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        bundled = root / "bundled"
        bundled.mkdir()
        self.bundled = {"built_at": "2026-12-08T16:48:54.050Z", "models": []}
        (bundled / "library.json").write_text(json.dumps(self.bundled), encoding="utf-8")
        paths = patch.multiple(library, BUNDLED_DIR=bundled, CACHE_DIR=root / "cache")
        paths.start()
        self.addCleanup(paths.stop)
        self.download = self.enter_download()

    def enter_download(self):
        """替换网络下载函数，让所有用例只能读取明确提供的响应。"""
        download = patch.object(library, "_download")
        self.addCleanup(download.stop)
        return download.start()

    def test_same_or_older_version_does_not_download_binary(self):
        """同版或更旧的目录只触发一次轻量检查，不创建缓存。"""
        for built_at in (self.bundled["built_at"], "2026-12-07T00:00:00Z"):
            with self.subTest(built_at=built_at):
                self.download.reset_mock()
                self.download.return_value = json.dumps({"built_at": built_at}).encode()
                self.assertIsNone(library.update())
                self.download.assert_called_once_with(library.BUNDLE_URL, library.BUNDLE_LIMIT)
                self.assertFalse(library.CACHE_DIR.exists())

    def test_new_version_addresses_detector_by_digest(self):
        """更新只在数据目录落盘；发布新版后，已读取旧目录的页面仍能拿到旧二进制。"""
        earlier_path = None
        for day in (11, 12):
            bundle, binary = fixture(day)
            self.download.side_effect = [json.dumps(bundle).encode(), binary]
            self.assertEqual(library.update(), bundle["built_at"])
            active = library.active()
            self.assertEqual(active["built_at"], bundle["built_at"])
            self.assertEqual(active["models"], bundle["models"])
            digest = bundle["files"]["shared_detector.bin"]["sha256"]
            self.assertEqual(active["detector_url"], f"/api/fingerprint/detector/{digest}")
            path = library.detector_path(digest)
            self.assertEqual(path.read_bytes(), binary)
            if earlier_path:
                self.assertTrue(earlier_path.is_file())
            earlier_path = path
        self.assertIsNone(library.detector_path("../config.json"))

    def test_invalid_artifact_keeps_cached_version(self):
        """校验和、模型顺序或用量不匹配时，不切换已安装的版本。"""
        bundle, binary = fixture(11)
        self.download.side_effect = [json.dumps(bundle).encode(), binary]
        library.update()
        installed = library.active()
        self.download.reset_mock()
        bundle, incompatible = fixture(12, wrong_header=True)
        self.download.side_effect = [json.dumps(bundle).encode(), b"mirror stale", b"github stale"]
        with self.assertRaisesRegex(ValueError, "校验值"):
            library.update()
        self.assertEqual(self.download.call_args_list, [call(library.BUNDLE_URL, library.BUNDLE_LIMIT),
                         *(call(url, library.DETECTOR_LIMIT) for url in library.DETECTOR_URLS)])
        self.download.side_effect = [json.dumps(bundle).encode(), incompatible]
        with self.assertRaisesRegex(ValueError, "不兼容"):
            library.update()
        self.assertEqual(library.active(), installed)
        self.assertEqual(len(list(library.CACHE_DIR.glob("*.bin"))), 1)

    def test_offline_startup_keeps_bundled_library(self):
        """离线时后台只检查一次，内置库继续可用，不写任何缓存。"""
        self.download.side_effect = TimeoutError("offline")
        with patch("builtins.print") as log:
            library._check()
        self.download.assert_called_once()
        log.assert_called_once()
        self.assertEqual(library.active()["detector_url"], "/static/vendor/dubias/detector.bin")
        self.assertFalse(library.CACHE_DIR.exists())

    def test_startup_dispatches_one_daemon_worker(self):
        """启动线程一次后立即返回，不在请求线程执行下载。"""
        with patch.object(library.threading, "Thread") as thread:
            library.check_on_startup()
        thread.assert_called_once_with(target=library._check, name="fingerprint-library-update", daemon=True)
        thread.return_value.start.assert_called_once()
        self.download.assert_not_called()
