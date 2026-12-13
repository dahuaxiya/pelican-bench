import unittest
from unittest.mock import patch

import site_directory


class SiteDirectoryTests(unittest.TestCase):
    def test_add_with_selected_site_id_preserves_site_and_key(self):
        """兼容旧版页面附带已选站点 ID 的新增请求；原站点及有效凭据不变。"""
        original = {"id": "existing", "name": "原站点", "url": "https://original.example/v1"}
        channel = {"name": "原站点-主 Key", "group_id": original["id"], "base_url": original["url"],
                   "api_key": "fixture-secret", "enabled": True, "models": ["fixture-model"]}
        cfg = {"site_groups": [original.copy()], "sites": [channel.copy()]}
        revision = site_directory.snapshot(cfg)["revision"]

        with patch.object(site_directory.config, "load", return_value=cfg), \
                patch.object(site_directory.config, "save") as save:
            added = site_directory.update({
                "action": "site-add", "revision": revision, "site_id": original["id"],
                "name": "新站点", "url": "https://new.example/v1",
            })
            self.assertEqual([(site["name"], site["url"]) for site in added["sites"]],
                             [(original["name"], original["url"]), ("新站点", "https://new.example/v1")])
            self.assertNotEqual(added["sites"][1]["id"], original["id"])
            self.assertEqual(added["sites"][1]["keys"], [])
            self.assertEqual(cfg["sites"], [channel])
            with self.assertRaisesRegex(ValueError, "已有同名同地址"):
                site_directory.update({"action": "site-add", "revision": added["revision"],
                                       "site_id": original["id"], "name": original["name"], "url": original["url"]})
            save.assert_called_once()
