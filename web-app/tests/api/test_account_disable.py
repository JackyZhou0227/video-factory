from __future__ import annotations

import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text, update

from app.api import admin as admin_api
from app.api import auth as auth_api
from app.db.engine import create_engine_from_url
from app.db.models import User
from app.services import auth_store
from tests.pg_test_utils import TEST_DATABASE_URL, with_captcha


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(auth_api.router, prefix="/api")
    app.include_router(admin_api.router, prefix="/api")
    return app


class AccountDisableTests(unittest.TestCase):
    def setUp(self):
        from app.core.config import app_config

        self._app_config = app_config
        self._original_auth = dict(app_config.get("auth") or {})
        app_config["auth"] = {**self._original_auth, "registration_enabled": True}
        auth_store.reset_rate_limits()
        self.app = _build_app()
        self.client = TestClient(self.app)

        auth_store.create_initial_admin("rootadmin", "root-pass-123", display_name="超管")
        self.admin_login()

    def tearDown(self):
        self._app_config["auth"] = self._original_auth
        self.client.close()

    def admin_login(self):
        response = self.client.post(
            "/api/auth/login",
            json=with_captcha(self.client, {"username": "rootadmin", "password": "root-pass-123"}),
        )
        self.assertEqual(response.status_code, 200, response.text)

    def create_org(self, name: str) -> str:
        response = self.client.post("/api/admin/organizations", json={"name": name})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["organization"]["id"]

    def login_as(self, username: str, password: str) -> None:
        self.client.cookies.clear()
        response = self.client.post(
            "/api/auth/login",
            json=with_captcha(self.client, {"username": username, "password": password}),
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_disable_revokes_session_and_login_distinguishes_bad_password(self):
        org_id = self.create_org("研发部")
        member = auth_store.create_user("member", "member-pass-123", display_name="成员", org_id=org_id)
        token, _ = auth_store.create_session(member["id"])

        response = self.client.put(
            f"/api/admin/users/{member['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["user"]["status"], "disabled")
        again = self.client.put(
            f"/api/admin/users/{member['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(again.status_code, 200, again.text)
        self.assertIsNone(auth_store.get_user_by_session_token(token))

        self.client.cookies.clear()
        self.client.cookies.set("vf_session", token)
        me = self.client.get("/api/auth/me")
        self.assertFalse(me.json()["authenticated"])

        wrong = self.client.post(
            "/api/auth/login",
            json=with_captcha(self.client, {"username": "member", "password": "wrong-pass-123"}),
        )
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(wrong.json()["detail"], "用户名或密码不正确")

        denied = self.client.post(
            "/api/auth/login",
            json=with_captcha(self.client, {"username": "member", "password": "member-pass-123"}),
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"], "账号已禁用，请联系管理员")

        self.admin_login()
        enabled = self.client.put(
            f"/api/admin/users/{member['id']}/status",
            json={"status": "active"},
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.login_as("member", "member-pass-123")

    def test_direct_status_change_invalidates_existing_session(self):
        member = auth_store.create_user("directuser", "direct-pass-123")
        token, _ = auth_store.create_session(member["id"])
        with auth_store._orm_session() as session:
            session.execute(
                update(User).where(User.id == member["id"]).values(status="disabled")
            )
        self.assertIsNone(auth_store.get_user_by_session_token(token))

    def test_pending_and_disabled_transitions_stay_separate(self):
        org_id = self.create_org("研发部")
        pending = auth_store.create_user(
            "applicant", "apply-pass-123", org_id=org_id, status="pending"
        )
        rejected = self.client.put(
            f"/api/admin/users/{pending['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(rejected.json()["detail"], "待审批账号请批准或驳回")

        approved = self.client.put(
            f"/api/admin/users/{pending['id']}/status",
            json={"status": "active"},
        )
        self.assertEqual(approved.status_code, 200, approved.text)

        member = auth_store.create_user("member", "member-pass-123", org_id=org_id)
        self.client.put(f"/api/admin/users/{member['id']}/status", json={"status": "disabled"})
        back_to_pending = self.client.put(
            f"/api/admin/users/{member['id']}/status",
            json={"status": "pending"},
        )
        self.assertEqual(back_to_pending.status_code, 422)
        self.assertEqual(back_to_pending.json()["detail"], "已禁用账号只能重新启用")

        still_active = auth_store.create_user("plain", "plain-pass-123", org_id=org_id)
        to_pending = self.client.put(
            f"/api/admin/users/{still_active['id']}/status",
            json={"status": "pending"},
        )
        self.assertEqual(to_pending.status_code, 200, to_pending.text)
        self.assertEqual(to_pending.json()["user"]["status"], "pending")

    def test_cannot_disable_self_or_last_loginable_admin(self):
        me = self.client.get("/api/auth/me")
        admin_id = me.json()["user"]["id"]
        second = auth_store.create_user("otheradmin", "other-pass-123")
        auth_store.update_user_role(second["id"], "admin")

        self_disable = self.client.put(
            f"/api/admin/users/{admin_id}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(self_disable.status_code, 422)
        self.assertEqual(self_disable.json()["detail"], "不能禁用自己")
        self.assertEqual(auth_store.get_user_by_id(admin_id)["status"], "active")

        disabled = self.client.put(
            f"/api/admin/users/{second['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)

        last_admin = self.client.put(
            f"/api/admin/users/{admin_id}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(last_admin.status_code, 422)
        self.assertEqual(last_admin.json()["detail"], "至少保留一个可登录的超级管理员")
        self.assertEqual(auth_store.get_user_by_id(admin_id)["status"], "active")

    def test_org_admin_can_only_toggle_ordinary_users_in_own_org(self):
        org_a = self.create_org("研发部")
        org_b = self.create_org("市场部")
        boss = auth_store.create_user("orgboss", "boss-pass-123", org_id=org_a)
        auth_store.update_user_role(boss["id"], "org_admin")
        member = auth_store.create_user("member", "member-pass-123", org_id=org_a)
        peer = auth_store.create_user("peeradmin", "peer-pass-123", org_id=org_a)
        auth_store.update_user_role(peer["id"], "org_admin")
        outsider = auth_store.create_user("outsider", "outsider-pass-123", org_id=org_b)

        self.login_as("orgboss", "boss-pass-123")
        self_disable = self.client.put(
            f"/api/admin/users/{boss['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(self_disable.status_code, 422)
        self.assertEqual(self_disable.json()["detail"], "不能禁用自己")

        disabled = self.client.put(
            f"/api/admin/users/{member['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        enabled = self.client.put(
            f"/api/admin/users/{member['id']}/status",
            json={"status": "active"},
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)

        peer_denied = self.client.put(
            f"/api/admin/users/{peer['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(peer_denied.status_code, 403)
        self.assertEqual(peer_denied.json()["detail"], "无权禁用组织管理员")

        peer_pending = self.client.put(
            f"/api/admin/users/{peer['id']}/status",
            json={"status": "pending"},
        )
        self.assertEqual(peer_pending.status_code, 403)
        self.assertEqual(peer_pending.json()["detail"], "无权操作组织管理员")
        self.assertEqual(auth_store.get_user_by_id(peer["id"])["status"], "active")

        outsider_denied = self.client.put(
            f"/api/admin/users/{outsider['id']}/status",
            json={"status": "disabled"},
        )
        self.assertEqual(outsider_denied.status_code, 403)
        self.assertEqual(outsider_denied.json()["detail"], "无权操作其他组织的用户")

        self.admin_login()
        self.client.put(f"/api/admin/users/{peer['id']}/status", json={"status": "disabled"})
        self.login_as("orgboss", "boss-pass-123")
        enable_peer = self.client.put(
            f"/api/admin/users/{peer['id']}/status",
            json={"status": "active"},
        )
        self.assertEqual(enable_peer.status_code, 403)
        self.assertEqual(enable_peer.json()["detail"], "无权启用组织管理员")

    def test_disabled_user_can_be_reset_and_keeps_existing_task(self):
        member = auth_store.create_user("member", "member-pass-123", display_name="成员")
        engine = create_engine_from_url(TEST_DATABASE_URL)
        try:
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO generation_tasks "
                    "(id, user_id, task_type, generation_type, requested_count, status, "
                    "storage_path, extra_info_json, artifacts_json, created_at, updated_at) "
                    "VALUES ('task-1', :user_id, 'voice_generation', 'voice', 1, 'running', "
                    "'/output/tasks/voice_generation/task-1', '{}', '[]', "
                    "'2026-11-25T00:00:00+00:00', '2026-11-25T00:00:00+00:00')"
                ), {"user_id": member["id"]})
        finally:
            engine.dispose()

        self.client.put(f"/api/admin/users/{member['id']}/status", json={"status": "disabled"})
        reset = self.client.put(
            f"/api/admin/users/{member['id']}/password",
            json={"password": "new-pass-12345"},
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        role_change = self.client.put(
            f"/api/admin/users/{member['id']}/role",
            json={"role": "user"},
        )
        self.assertEqual(role_change.status_code, 200, role_change.text)

        self.client.cookies.clear()
        login = self.client.post(
            "/api/auth/login",
            json=with_captcha(self.client, {"username": "member", "password": "new-pass-12345"}),
        )
        self.assertEqual(login.status_code, 403)
        self.assertEqual(login.json()["detail"], "账号已禁用，请联系管理员")

        engine = create_engine_from_url(TEST_DATABASE_URL)
        try:
            with engine.connect() as connection:
                task_status = connection.execute(
                    text("SELECT status FROM generation_tasks WHERE id = 'task-1'")
                ).scalar_one()
        finally:
            engine.dispose()
        self.assertEqual(task_status, "running")

        self.admin_login()
        listed = self.client.get("/api/admin/users", params={"status_filter": "disabled"})
        self.assertEqual(
            [item["username"] for item in listed.json()["users"]["items"]],
            ["member"],
        )


if __name__ == "__main__":
    unittest.main()
