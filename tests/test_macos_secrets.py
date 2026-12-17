"""Секреты на macOS лежат в связке ключей и не попадают в конфиг открытым текстом."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock


class _MemoryKeychain:
    """Тестовый бэкенд связки ключей: тот же протокол, без Security."""

    def __init__(self) -> None:
        self.box: dict[str, str] = {}

    def protect(self, plaintext: str, *, account: str) -> str:
        name = account.strip() or "secret"
        self.box[name] = plaintext
        return f"keychain:{name}"

    def unprotect(self, stored: str) -> str:
        account = stored.split(":", 1)[1]
        if account not in self.box:
            raise OSError("missing")
        return self.box[account]

    def delete(self, account: str) -> None:
        self.box.pop(account, None)


class KeychainSecretTests(unittest.TestCase):
    def test_keychain_reference_hides_secret_and_dpapi_backend_still_wins(self) -> None:
        import library.secrets as sec

        memory = _MemoryKeychain()
        sec.set_secret_backend(memory)
        try:
            stored, encrypted = sec.protect_secret("super-secret", account="ra_api_key")
            self.assertTrue(encrypted)
            self.assertEqual(stored, "keychain:ra_api_key")
            self.assertNotIn("super-secret", stored)
            self.assertEqual(memory.box["ra_api_key"], "super-secret")
            plain, was_protected, failed = sec.unprotect_secret(stored)
            self.assertEqual((plain, was_protected, failed), ("super-secret", True, False))
            self.assertTrue(sec.is_protected_secret(stored))

            sec.set_secret_backend(lambda raw: b"X" + raw, lambda raw: raw[1:])
            wrapped, wrapped_ok = sec.protect_secret("abc", account="ra_api_key")
            self.assertTrue(wrapped_ok)
            self.assertTrue(wrapped.startswith(sec.DPAPI_PREFIX))
            self.assertNotIn("abc", wrapped)
        finally:
            sec.reset_secret_backend()

    def test_keychain_reference_is_not_read_until_backend_is_enabled(self) -> None:
        """Чужой keychain: в app_config.json не вызывает SecItemCopyMatching, пока бэкенд выключен."""
        import sys
        import types

        import library.secrets as sec

        calls: list[str] = []
        security = types.ModuleType("Security")
        security.kSecClass = "class"
        security.kSecClassGenericPassword = "generic"
        security.kSecAttrService = "service"
        security.kSecAttrAccount = "account"
        security.kSecReturnData = "return"
        security.kSecMatchLimit = "limit"
        security.kSecMatchLimitOne = "one"

        def _copy(*_args: object, **_kwargs: object) -> int:
            calls.append("copy")
            raise OSError("SecItemCopyMatching")

        security.SecItemCopyMatching = _copy
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            with mock.patch.dict(sys.modules, {"Security": security}):
                plain, was_protected, failed = sec.unprotect_secret("keychain:ra_api_key")
                decrypted, _needs_migration, unreadable = sec.unprotect_config_secrets(
                    {"ra_api_key": "keychain:ra_api_key"}
                )
            self.assertEqual(calls, [])
            self.assertEqual((plain, was_protected, failed), ("", True, True))
            self.assertEqual(decrypted["ra_api_key"], "")
            self.assertEqual(unreadable, ["ra_api_key"])

            if sys.platform != "darwin":
                return
            sec.enable_keychain_backend()
            with mock.patch.dict(sys.modules, {"Security": security}):
                plain, was_protected, failed = sec.unprotect_secret("keychain:ra_api_key")
            self.assertEqual(calls, ["copy"])
            self.assertEqual((plain, was_protected, failed), ("", True, True))
        finally:
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            import library.keychain_store as keychain_store
            from library.network import INTEGRATION_HEALTH

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()

    def test_store_secret_updates_in_place_and_adds_only_when_missing(self) -> None:
        """Сбой записи не должен стирать уже лежащий секрет: сначала SecItemUpdate, не Delete."""
        import sys
        import types

        from library.keychain_store import store_secret

        calls: list[str] = []

        def _install(update_status: int, add_status: int = 0) -> types.ModuleType:
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"

            def _update(_query, attrs):
                calls.append("update")
                self.assertEqual(attrs["value"], b"new-secret")
                return update_status

            def _add(attrs, _result):
                calls.append("add")
                self.assertEqual(attrs["value"], b"new-secret")
                return add_status

            def _delete(_query):
                calls.append("delete")
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        previous = sys.modules.get("Security")
        try:
            sys.modules["Security"] = _install(0)
            store_secret("ra_api_key", "new-secret")
            self.assertEqual(calls, ["update"])

            calls.clear()
            sys.modules["Security"] = _install(-25300)
            store_secret("ra_api_key", "new-secret")
            self.assertEqual(calls, ["update", "add"])

            for status in (-128, -25293, -25308):
                calls.clear()
                sys.modules["Security"] = _install(status)
                with self.assertRaises(OSError):
                    store_secret("ra_api_key", "new-secret")
                self.assertEqual(calls, ["update"], status)
        finally:
            if previous is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous

    def test_rejected_keychain_write_does_not_store_plaintext(self) -> None:
        """Отмена, отказ и запрет UI не затирают keychain: и не отвечают успехом."""
        import json
        import types

        import launcher.config as l_cfg
        import library.secrets as sec
        from launcher.api_system import SystemApiMixin
        from library.network import INTEGRATION_HEALTH, get_network_policy, get_ra_api_key, set_network_policy

        calls: list[str] = []

        def _security(status: int) -> types.ModuleType:
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"

            def _update(_query, _attrs):
                calls.append("update")
                return status

            def _add(_attrs, _result):
                calls.append("add")
                return 0

            def _delete(_query):
                calls.append("delete")
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        class _Host:
            def __init__(self, path: Path) -> None:
                self._path = path

            def _reject_if_maintenance(self):
                return None

            @property
            def _config_path(self) -> Path:
                return self._path

        previous_security = sys.modules.get("Security")
        previous_policy = get_network_policy()
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            with mock.patch("library.secrets.SUPPORTS_DPAPI", False):
                stored, encrypted = sec.protect_secret("plain-without-backend", account="ra_api_key")
                self.assertEqual((stored, encrypted), ("plain-without-backend", False))

            sec.enable_keychain_backend()
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                original = json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": "keychain:ra_api_key"}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="old-secret")
                l_cfg._set_secret_status(protected=True, unreadable=False)

                for status in (-128, -25293, -25308):
                    calls.clear()
                    sys.modules["Security"] = _security(status)
                    with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                        "library.secrets.keychain_available", return_value=True
                    ):
                        with self.assertRaises(sec.SecretProtectError):
                            sec.protect_secret("new-secret", account="ra_api_key")
                        self.assertEqual(calls, ["update"])

                        calls.clear()
                        with self.assertRaises(sec.SecretProtectError):
                            l_cfg.save_network_policy(
                                {"offline_mode": True, "ra_api_key": "new-secret"},
                                config_path=cfg_path,
                            )
                        self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                        self.assertEqual(get_ra_api_key(), "old-secret")
                        self.assertFalse(get_network_policy()["offline_mode"])
                        self.assertNotIn("delete", calls)
                        self.assertNotIn("add", calls)
                        pub = l_cfg.get_public_network_policy()
                        self.assertTrue(pub["ra_api_key_protected"])

                        calls.clear()
                        res = SystemApiMixin.set_network_policy(
                            _Host(cfg_path),
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                        )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "secret_protect_failed")
                    self.assertNotIn("new-secret", res.get("message") or "")
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    self.assertNotIn("delete", calls)

                plain_original = json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": "PLAIN_KEY"}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(plain_original, encoding="utf-8")
                calls.clear()
                sys.modules["Security"] = _security(-128)
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ):
                    loaded = l_cfg.load_network_policy(config_path=cfg_path)
                self.assertEqual(loaded["ra_api_key"], "PLAIN_KEY")
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), plain_original)
                self.assertEqual(calls, ["update"])
        finally:
            if previous_security is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous_security
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            import library.keychain_store as keychain_store

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()

    def test_config_write_failure_after_keychain_store_is_not_success(self) -> None:
        """Связка не должна пережить сбой app_config.json, а API не закрывает сохранение успехом."""
        import json
        import types

        import launcher.config as l_cfg
        import library.secrets as sec
        from launcher.api_system import SystemApiMixin
        from library.network import INTEGRATION_HEALTH, get_network_policy, get_ra_api_key, set_network_policy

        calls: list[tuple[str, bytes]] = []

        def _security(update_status: int, add_status: int = 0) -> types.ModuleType:
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"

            def _update(_query, attrs):
                calls.append(("update", bytes(attrs["value"])))
                return update_status

            def _add(attrs, _result):
                calls.append(("add", bytes(attrs["value"])))
                return add_status

            def _delete(query):
                calls.append(("delete", str(query["account"]).encode()))
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        def _boxed(initial: dict[str, bytes], *, delete_status: int = 0) -> types.ModuleType:
            items = dict(initial)
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"
            security.items = items

            def _update(query, attrs):
                payload = bytes(attrs["value"])
                calls.append(("update", payload))
                account = query["account"]
                if account not in items:
                    return -25300
                items[account] = payload
                return 0

            def _add(attrs, _result):
                payload = bytes(attrs["value"])
                calls.append(("add", payload))
                items[attrs["account"]] = payload
                return 0

            def _delete(query):
                calls.append(("delete", str(query["account"]).encode()))
                if delete_status != 0:
                    return delete_status
                items.pop(query["account"], None)
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        class _Host:
            def __init__(self, path: Path) -> None:
                self._path = path

            def _reject_if_maintenance(self):
                return None

            @property
            def _config_path(self) -> Path:
                return self._path

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        previous_security = sys.modules.get("Security")
        previous_policy = get_network_policy()
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            sec.enable_keychain_backend()
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                original = json.dumps({"network": {"offline_mode": False}}, ensure_ascii=False)
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="")
                sys.modules["Security"] = _security(-25300)
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ), mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                    self.assertEqual(get_ra_api_key(), "")
                    self.assertFalse(get_network_policy()["offline_mode"])
                    self.assertEqual([name for name, _payload in calls], ["update", "add", "delete"])
                    self.assertEqual(calls[-1][1], b"ra_api_key")
                    self.assertNotIn(b"new-secret", cfg_path.read_bytes())

                    calls.clear()
                    res = SystemApiMixin.set_network_policy(
                        _Host(cfg_path),
                        {"offline_mode": True, "ra_api_key": "new-secret"},
                    )
                self.assertFalse(res["ok"])
                self.assertEqual(res.get("code"), "config_write_failed")
                self.assertNotIn("new-secret", res.get("message") or "")
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                self.assertEqual(get_ra_api_key(), "")

                held = json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": "keychain:ra_api_key"}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(held, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="old-secret")
                calls.clear()
                box = _boxed({"ra_api_key": b"old-secret"})
                sys.modules["Security"] = box
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ), mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual([item[0] for item in calls], ["update", "add", "delete"])
                    self.assertEqual(calls[0][1], b"new-secret")
                    removed = calls[-1][1].decode()
                    self.assertTrue(removed.startswith("ra_api_key_"))
                    self.assertNotEqual(removed, "ra_api_key")
                    self.assertNotIn(removed, box.items)
                    self.assertEqual(box.items, {"ra_api_key": b"old-secret"})
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    self.assertFalse(get_network_policy()["offline_mode"])

                    set_network_policy(offline_mode=False, ra_api_key="")
                    calls.clear()
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual(box.items, {"ra_api_key": b"old-secret"})
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "")

                    set_network_policy(offline_mode=False, ra_api_key="old-secret")
                    calls.clear()
                    refused = _boxed({"ra_api_key": b"old-secret"}, delete_status=-128)
                    sys.modules["Security"] = refused
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                    self.assertEqual(refused.items["ra_api_key"], b"old-secret")
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    res = SystemApiMixin.set_network_policy(
                        _Host(cfg_path),
                        {"offline_mode": True, "ra_api_key": "new-secret"},
                    )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("code"), "config_write_failed")
                    self.assertEqual(refused.items["ra_api_key"], b"old-secret")
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")

                    calls.clear()
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy({"offline_mode": True}, config_path=cfg_path)
                    self.assertEqual(calls, [])
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "old-secret")
                    self.assertFalse(get_network_policy()["offline_mode"])

                calls.clear()
                kept = _boxed({"ra_api_key": b"old-secret"})
                sys.modules["Security"] = kept
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ):
                    saved = l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "new-secret"},
                        config_path=cfg_path,
                    )
                self.assertEqual(saved.get("ra_api_key"), "new-secret")
                written = json.loads(cfg_path.read_text(encoding="utf-8"))
                stored_ref = written["network"]["ra_api_key"]
                self.assertTrue(str(stored_ref).startswith("keychain:"))
                self.assertNotEqual(stored_ref, "keychain:ra_api_key")
                self.assertNotIn("ra_api_key", kept.items)
                account = stored_ref.split(":", 1)[1]
                self.assertEqual(kept.items[account], b"new-secret")

            sec.set_secret_backend(lambda raw: b"B" + raw, lambda raw: raw[1:])
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                original = json.dumps(
                    {"network": {"offline_mode": False, "enabled_sources": {"steam": True}}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, enabled_sources={"steam": True}, ra_api_key="old-secret")
                with mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": True, "enabled_sources": {"steam": False}},
                            config_path=cfg_path,
                        )
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), original)
                self.assertFalse(get_network_policy()["offline_mode"])
                self.assertEqual(get_ra_api_key(), "old-secret")
                self.assertNotIn(b"dpapi:", cfg_path.read_bytes())
        finally:
            if previous_security is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous_security
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            import library.keychain_store as keychain_store

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()

    def test_clear_removes_rotated_keychain_entry_after_json(self) -> None:
        """Смена ключа ротирует имя. Очистка удаляет эту запись после JSON, а не логическое ra_api_key."""
        import json
        import types

        import launcher.config as l_cfg
        import library.secrets as sec
        from library.network import INTEGRATION_HEALTH, get_network_policy, get_ra_api_key, set_network_policy

        deleted: list[str] = []

        def _boxed(initial: dict[str, bytes]) -> types.ModuleType:
            items = dict(initial)
            security = types.ModuleType("Security")
            security.kSecClass = "class"
            security.kSecClassGenericPassword = "generic"
            security.kSecAttrService = "service"
            security.kSecAttrAccount = "account"
            security.kSecValueData = "value"
            security.items = items

            def _update(query, attrs):
                account = query["account"]
                if account not in items:
                    return -25300
                items[account] = bytes(attrs["value"])
                return 0

            def _add(attrs, _result):
                items[attrs["account"]] = bytes(attrs["value"])
                return 0

            def _delete(query):
                deleted.append(query["account"])
                items.pop(query["account"], None)
                return 0

            security.SecItemUpdate = _update
            security.SecItemAdd = _add
            security.SecItemDelete = _delete
            return security

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        previous_security = sys.modules.get("Security")
        previous_policy = get_network_policy()
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            sec.enable_keychain_backend()
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                set_network_policy(offline_mode=False, ra_api_key="")
                box = _boxed({})
                sys.modules["Security"] = box
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ):
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "first-secret"},
                        config_path=cfg_path,
                    )
                    self.assertEqual(box.items, {"ra_api_key": b"first-secret"})
                    deleted.clear()
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "clear_ra_api_key": True},
                        config_path=cfg_path,
                    )
                    self.assertEqual(deleted, ["ra_api_key"])
                    self.assertEqual(box.items, {})
                    self.assertEqual(get_ra_api_key(), "")
                    on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(on_disk["network"]["ra_api_key"], "")

                    l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "second-secret"},
                        config_path=cfg_path,
                    )
                    self.assertEqual(box.items, {"ra_api_key": b"second-secret"})
                    deleted.clear()
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "ra_api_key": "third-secret"},
                        config_path=cfg_path,
                    )
                    held = cfg_path.read_text(encoding="utf-8")
                    written = json.loads(held)
                    stored_ref = written["network"]["ra_api_key"]
                    rotated = stored_ref.split(":", 1)[1]
                    self.assertNotEqual(rotated, "ra_api_key")
                    self.assertEqual(deleted, ["ra_api_key"])
                    self.assertEqual(box.items, {rotated: b"third-secret"})

                    deleted.clear()
                    with mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                        with self.assertRaises(OSError):
                            l_cfg.save_network_policy(
                                {"offline_mode": False, "clear_ra_api_key": True},
                                config_path=cfg_path,
                            )
                    self.assertEqual(deleted, [])
                    self.assertEqual(box.items, {rotated: b"third-secret"})
                    self.assertEqual(cfg_path.read_text(encoding="utf-8"), held)
                    self.assertEqual(get_ra_api_key(), "third-secret")

                    deleted.clear()
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "clear_ra_api_key": True},
                        config_path=cfg_path,
                    )
                    self.assertEqual(deleted, [rotated])
                    self.assertEqual(box.items, {})
                    cleared = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(cleared["network"]["ra_api_key"], "")
                    self.assertEqual(get_ra_api_key(), "")
        finally:
            if previous_security is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous_security
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            import library.keychain_store as keychain_store

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()


    def test_clear_foreign_keychain_ref_does_not_import_security(self) -> None:
        """Ссылка keychain: с другой машины очищается без import Security."""
        import builtins
        import json
        import types

        import launcher.config as l_cfg
        import library.secrets as sec
        from library.network import INTEGRATION_HEALTH, get_network_policy, set_network_policy

        real_import = builtins.__import__

        def _guard(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "Security":
                raise ModuleNotFoundError("No module named 'Security'")
            return real_import(name, globals, locals, fromlist, level)

        def _write(path: Path, account: str) -> None:
            path.write_text(
                json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": f"keychain:{account}"}},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

        previous_policy = get_network_policy()
        previous_security = sys.modules.get("Security")
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                set_network_policy(offline_mode=False, ra_api_key="")
                _write(cfg_path, "ra_api_key_ab12")
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch("builtins.__import__", _guard):
                    saved = l_cfg.save_network_policy(
                        {"offline_mode": False, "clear_ra_api_key": True},
                        config_path=cfg_path,
                    )
                self.assertEqual(saved.get("ra_api_key"), "")
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["network"]["ra_api_key"], "")

                sec.set_secret_backend(lambda raw: b"B" + raw, lambda raw: raw[1:])
                _write(cfg_path, "ra_api_key_ab12")
                with mock.patch("builtins.__import__", _guard):
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "clear_ra_api_key": True},
                        config_path=cfg_path,
                    )
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["network"]["ra_api_key"], "")

                calls: list[str] = []
                security = types.ModuleType("Security")

                def _delete(_query):
                    calls.append("delete")
                    return 0

                security.SecItemDelete = _delete
                sec.reset_secret_backend()
                sec.disable_keychain_backend()
                sys.modules["Security"] = security
                _write(cfg_path, "ra_api_key")
                with mock.patch("library.secrets.SUPPORTS_DPAPI", False), mock.patch(
                    "library.secrets.keychain_available", return_value=True
                ):
                    l_cfg.save_network_policy(
                        {"offline_mode": False, "clear_ra_api_key": True},
                        config_path=cfg_path,
                    )
                self.assertEqual(calls, [])
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["network"]["ra_api_key"], "")
        finally:
            if previous_security is None:
                sys.modules.pop("Security", None)
            else:
                sys.modules["Security"] = previous_security
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            import library.keychain_store as keychain_store

            keychain_store._SECURITY_OK = None
            INTEGRATION_HEALTH.clear()

    def test_clear_and_rollback_use_backend_delete(self) -> None:
        """Очистка и откат вызывают delete бэкенда. ImportError не роняет уже записанный JSON."""
        import json

        import launcher.config as l_cfg
        import library.secrets as sec
        from library.network import INTEGRATION_HEALTH, get_network_policy, get_ra_api_key, set_network_policy

        class _Backend:
            def __init__(self) -> None:
                self.deleted: list[str] = []
                self.fail_delete = False

            def protect(self, plaintext: str, *, account: str) -> str:
                sec.note_keychain_write(account)
                return f"keychain:{account}"

            def unprotect(self, stored: str) -> str:
                _ = stored
                raise OSError("missing")

            def delete(self, account: str) -> None:
                self.deleted.append(account)
                if self.fail_delete:
                    raise ModuleNotFoundError("No module named 'Security'")

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        backend = _Backend()
        previous_policy = get_network_policy()
        sec.reset_secret_backend()
        sec.disable_keychain_backend()
        try:
            sec.set_secret_backend(backend)
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                original = json.dumps(
                    {"network": {"offline_mode": False, "ra_api_key": "keychain:ra_api_key_ab12cd34"}},
                    ensure_ascii=False,
                )
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="kept")
                saved = l_cfg.save_network_policy(
                    {"offline_mode": False, "clear_ra_api_key": True},
                    config_path=cfg_path,
                )
                self.assertEqual(saved.get("ra_api_key"), "")
                self.assertEqual(backend.deleted, ["ra_api_key_ab12cd34"])
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["network"]["ra_api_key"], "")
                self.assertEqual(get_ra_api_key(), "")

                backend.deleted.clear()
                backend.fail_delete = True
                cfg_path.write_text(original, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="kept")
                INTEGRATION_HEALTH.clear()
                l_cfg.save_network_policy(
                    {"offline_mode": False, "clear_ra_api_key": True},
                    config_path=cfg_path,
                )
                self.assertEqual(backend.deleted, ["ra_api_key_ab12cd34"])
                self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["network"]["ra_api_key"], "")
                summary = INTEGRATION_HEALTH.get_summary()
                row = next(item for item in summary["integrations"] if item["key"] == "secrets_dpapi")
                self.assertGreater(row["error_count"], 0)

                backend.deleted.clear()
                empty = json.dumps({"network": {"offline_mode": False}}, ensure_ascii=False)
                cfg_path.write_text(empty, encoding="utf-8")
                set_network_policy(offline_mode=False, ra_api_key="")
                with mock.patch("launcher.config.write_config_atomic", side_effect=_boom):
                    with self.assertRaises(OSError):
                        l_cfg.save_network_policy(
                            {"offline_mode": False, "ra_api_key": "new-secret"},
                            config_path=cfg_path,
                        )
                self.assertEqual(backend.deleted, ["ra_api_key"])
                self.assertEqual(cfg_path.read_text(encoding="utf-8"), empty)
                self.assertEqual(get_ra_api_key(), "")
        finally:
            sec.disable_keychain_backend()
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous_policy.get("offline_mode"),
                enabled_sources=previous_policy.get("enabled_sources"),
                ra_api_key=previous_policy.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            INTEGRATION_HEALTH.clear()

    def test_secret_boot_log_names_system_key_store(self) -> None:
        """Журнал миграции и ошибки секретов не называет DPAPI."""
        import json

        import launcher.config as l_cfg
        import library.secrets as sec
        from library.network import INTEGRATION_HEALTH, get_network_policy, set_network_policy

        def _protect(raw: bytes) -> bytes:
            return b"DP:" + raw

        def _unprotect(blob: bytes) -> bytes:
            if not blob.startswith(b"DP:"):
                raise OSError("foreign")
            return blob[3:]

        previous = get_network_policy()
        sec.set_secret_backend(_protect, _unprotect)
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "app_config.json"
                logs: list[str] = []

                def _capture(line: str) -> None:
                    logs.append(line)

                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False, "ra_api_key": "PLAIN_KEY"}}),
                    encoding="utf-8",
                )
                with mock.patch.object(l_cfg, "boot_log", side_effect=_capture):
                    l_cfg.load_network_policy(config_path=cfg_path)
                self.assertTrue(any("мигрированы в системное хранилище ключей" in line for line in logs))
                self.assertFalse(any("DPAPI" in line for line in logs))

                logs.clear()
                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False, "ra_api_key": "PLAIN_KEY"}}),
                    encoding="utf-8",
                )
                with mock.patch.object(l_cfg, "boot_log", side_effect=_capture), mock.patch.object(
                    l_cfg, "write_config_atomic", side_effect=OSError("disk")
                ):
                    l_cfg.load_network_policy(config_path=cfg_path)
                self.assertTrue(any("мигрировать секреты в системное хранилище ключей" in line for line in logs))
                self.assertFalse(any("DPAPI" in line for line in logs))

                logs.clear()
                cfg_path.write_text(
                    json.dumps({"network": {"offline_mode": False, "ra_api_key": "dpapi:Zm9yZWlnbg=="}}),
                    encoding="utf-8",
                )
                with mock.patch.object(l_cfg, "boot_log", side_effect=_capture):
                    l_cfg.load_network_policy(config_path=cfg_path)
                self.assertTrue(
                    any("расшифровать секреты системного хранилища ключей" in line for line in logs)
                )
                self.assertFalse(any("DPAPI" in line for line in logs))
        finally:
            sec.reset_secret_backend()
            set_network_policy(
                offline_mode=previous.get("offline_mode"),
                enabled_sources=previous.get("enabled_sources"),
                ra_api_key=previous.get("ra_api_key", ""),
            )
            l_cfg._set_secret_status(protected=False, unreadable=False)
            INTEGRATION_HEALTH.clear()


if __name__ == "__main__":
    unittest.main()
